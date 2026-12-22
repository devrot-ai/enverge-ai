import importlib
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from forge.api.auth import (
    AwsAlbKeyUnavailableError,
    AwsAlbOidcSettings,
    InvalidAwsAlbTokenError,
    load_allowed_oidc_subjects,
    load_aws_alb_oidc_settings,
    load_trusted_origins,
    normalize_trusted_origin,
    verify_aws_alb_oidc_token,
)

api_auth = importlib.import_module("forge.api.auth")
api_app = importlib.import_module("forge.api.app")

SETTINGS = AwsAlbOidcSettings(
    region="us-east-1",
    signer_arn="arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/forgelab/abc123",
    issuer="https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
    client_id="forgelab-client-id",
)


def _signed_token(private_key, **header_overrides):
    header = {
        "kid": "test-key",
        "signer": SETTINGS.signer_arn,
        "iss": SETTINGS.issuer,
        "client": SETTINGS.client_id,
        "exp": int(time.time()) + 60,
    }
    header.update(header_overrides)
    return jwt.encode(
        {"sub": "user-123", "email": "researcher@example.com"}, private_key, algorithm="ES256", headers=header
    )


def _public_key_pem(private_key):
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def test_aws_alb_token_verifies_signature_and_pinned_identity(monkeypatch):
    private_key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(api_auth, "_load_alb_public_key", lambda region, key_id: _public_key_pem(private_key))

    claims = verify_aws_alb_oidc_token(_signed_token(private_key), SETTINGS)

    assert claims["sub"] == "user-123"
    assert claims["email"] == "researcher@example.com"


@pytest.mark.parametrize(
    "header",
    [
        {"signer": "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/other/def456"},
        {"iss": "https://attacker.example"},
        {"client": "another-client"},
        {"exp": int(time.time()) - 1},
    ],
)
def test_aws_alb_token_rejects_mismatched_metadata(monkeypatch, header):
    private_key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(api_auth, "_load_alb_public_key", lambda region, key_id: _public_key_pem(private_key))

    with pytest.raises(InvalidAwsAlbTokenError):
        verify_aws_alb_oidc_token(_signed_token(private_key, **header), SETTINGS)


def test_aws_alb_token_rejects_a_signature_from_another_key(monkeypatch):
    signing_key = ec.generate_private_key(ec.SECP256R1())
    unrelated_key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(api_auth, "_load_alb_public_key", lambda region, key_id: _public_key_pem(unrelated_key))

    with pytest.raises(InvalidAwsAlbTokenError):
        verify_aws_alb_oidc_token(_signed_token(signing_key), SETTINGS)


def test_aws_alb_auth_mode_requires_its_expected_values(monkeypatch):
    monkeypatch.setenv("FORGELAB_ALB_REGION", SETTINGS.region)
    monkeypatch.setenv("FORGELAB_ALB_EXPECTED_SIGNER_ARN", SETTINGS.signer_arn)
    monkeypatch.setenv("FORGELAB_ALB_EXPECTED_ISSUER", SETTINGS.issuer)
    monkeypatch.setenv("FORGELAB_ALB_EXPECTED_CLIENT_ID", SETTINGS.client_id)

    assert load_aws_alb_oidc_settings() == SETTINGS

    monkeypatch.delenv("FORGELAB_ALB_EXPECTED_SIGNER_ARN")
    with pytest.raises(RuntimeError, match="SIGNER_ARN"):
        load_aws_alb_oidc_settings()


def test_trusted_origins_are_https_origins_only(monkeypatch):
    monkeypatch.setenv("FORGELAB_TRUSTED_ORIGINS", "https://api.example.com/, https://api.example.com:8443")

    assert load_trusted_origins() == frozenset({"https://api.example.com", "https://api.example.com:8443"})
    assert normalize_trusted_origin("HTTPS://API.EXAMPLE.COM:443/") == "https://api.example.com"
    assert normalize_trusted_origin("http://api.example.com") is None
    assert normalize_trusted_origin("https://api.example.com/path") is None

    monkeypatch.setenv("FORGELAB_TRUSTED_ORIGINS", "*")
    with pytest.raises(RuntimeError, match="HTTPS origins"):
        load_trusted_origins()


def test_allowed_oidc_subjects_require_a_valid_nonempty_list(monkeypatch):
    monkeypatch.setenv("FORGELAB_ALB_ALLOWED_SUBJECTS", " user-123, user-456 ")
    assert load_allowed_oidc_subjects() == frozenset({"user-123", "user-456"})

    for configured in ("", "user-123,", "user one", "x" * 257, "user-123,user-123"):
        monkeypatch.setenv("FORGELAB_ALB_ALLOWED_SUBJECTS", configured)
        with pytest.raises(RuntimeError, match="FORGELAB_ALB_ALLOWED_SUBJECTS"):
            load_allowed_oidc_subjects()


def test_api_accepts_a_verified_aws_alb_user(monkeypatch):
    private_key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(api_auth, "_load_alb_public_key", lambda region, key_id: _public_key_pem(private_key))
    monkeypatch.setattr(api_app, "AUTH_MODE", "aws_alb_oidc")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)
    monkeypatch.setattr(api_app, "ALB_OIDC_SETTINGS", SETTINGS)
    monkeypatch.setattr(api_app, "ALLOWED_OIDC_SUBJECTS", frozenset({"user-123"}))

    response = TestClient(api_app.app).get("/api/v1/tasks", headers={"x-amzn-oidc-data": _signed_token(private_key)})

    assert response.status_code == 200


def test_api_rejects_a_verified_but_unapproved_aws_alb_user(monkeypatch):
    private_key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(api_auth, "_load_alb_public_key", lambda region, key_id: _public_key_pem(private_key))
    monkeypatch.setattr(api_app, "AUTH_MODE", "aws_alb_oidc")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)
    monkeypatch.setattr(api_app, "ALB_OIDC_SETTINGS", SETTINGS)
    monkeypatch.setattr(api_app, "ALLOWED_OIDC_SUBJECTS", frozenset({"another-user"}))

    response = TestClient(api_app.app).get("/api/v1/tasks", headers={"x-amzn-oidc-data": _signed_token(private_key)})

    assert response.status_code == 403
    assert response.json()["detail"] == "Access denied"


def test_api_fails_closed_when_alb_signing_key_is_unavailable(monkeypatch):
    private_key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(
        api_auth,
        "_load_alb_public_key",
        lambda region, key_id: (_ for _ in ()).throw(AwsAlbKeyUnavailableError()),
    )
    monkeypatch.setattr(api_app, "AUTH_MODE", "aws_alb_oidc")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)
    monkeypatch.setattr(api_app, "ALB_OIDC_SETTINGS", SETTINGS)
    monkeypatch.setattr(api_app, "ALLOWED_OIDC_SUBJECTS", frozenset({"user-123"}))

    response = TestClient(api_app.app).get("/api/v1/tasks", headers={"x-amzn-oidc-data": _signed_token(private_key)})

    assert response.status_code == 503


def test_api_rejects_requests_without_aws_alb_identity(monkeypatch):
    monkeypatch.setattr(api_app, "AUTH_MODE", "aws_alb_oidc")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)
    monkeypatch.setattr(api_app, "ALB_OIDC_SETTINGS", SETTINGS)
    monkeypatch.setattr(api_app, "ALLOWED_OIDC_SUBJECTS", frozenset({"user-123"}))

    response = TestClient(api_app.app).get("/api/v1/tasks")

    assert response.status_code == 401


def test_aws_alb_auth_mode_keeps_health_probe_public(monkeypatch):
    monkeypatch.setattr(api_app, "AUTH_MODE", "aws_alb_oidc")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)
    monkeypatch.setattr(api_app, "ALB_OIDC_SETTINGS", SETTINGS)

    response = TestClient(api_app.app).get("/health")

    assert response.status_code == 200


def test_aws_alb_auth_rejects_cross_site_mutations(monkeypatch):
    monkeypatch.setattr(api_app, "AUTH_MODE", "aws_alb_oidc")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)
    monkeypatch.setattr(api_app, "ALB_OIDC_SETTINGS", SETTINGS)
    monkeypatch.setattr(api_app, "TRUSTED_ORIGINS", frozenset({"https://api.example.com"}))

    response = TestClient(api_app.app).post("/unknown", headers={"Origin": "https://attacker.example"})

    assert response.status_code == 403


def test_aws_alb_auth_accepts_same_origin_mutation(monkeypatch):
    private_key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(api_auth, "_load_alb_public_key", lambda region, key_id: _public_key_pem(private_key))
    monkeypatch.setattr(api_app, "AUTH_MODE", "aws_alb_oidc")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)
    monkeypatch.setattr(api_app, "ALB_OIDC_SETTINGS", SETTINGS)
    monkeypatch.setattr(api_app, "TRUSTED_ORIGINS", frozenset({"https://api.example.com"}))
    monkeypatch.setattr(api_app, "ALLOWED_OIDC_SUBJECTS", frozenset({"user-123"}))

    response = TestClient(api_app.app).post(
        "/unknown",
        headers={"Origin": "https://api.example.com", "x-amzn-oidc-data": _signed_token(private_key)},
    )

    assert response.status_code == 404


def test_unverified_key_ids_cannot_trigger_unbounded_lookups(monkeypatch):
    calls = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self, size):
            return b"-----BEGIN PUBLIC KEY-----\nfixture\n"

    def fetch_key(url, timeout):
        calls.append(url)
        return FakeResponse()

    monkeypatch.setattr(api_auth, "_last_key_fetch_at", 0.0)
    monkeypatch.setattr(api_auth, "urlopen", fetch_key)
    api_auth._load_alb_public_key.cache_clear()
    try:
        assert api_auth._load_alb_public_key("us-east-1", "first-key") == b"-----BEGIN PUBLIC KEY-----\nfixture\n"
        with pytest.raises(AwsAlbKeyUnavailableError, match="rate-limited"):
            api_auth._load_alb_public_key("us-east-1", "second-key")
        assert len(calls) == 1
    finally:
        api_auth._load_alb_public_key.cache_clear()
