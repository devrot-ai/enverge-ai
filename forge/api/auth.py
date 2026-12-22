"""Authentication helpers for trusted AWS Application Load Balancer OIDC headers."""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, cast
from urllib.parse import urlsplit
from urllib.request import urlopen

import jwt
from jwt.exceptions import PyJWTError


class AwsAlbKeyUnavailableError(RuntimeError):
    """The regional ALB signing key could not be retrieved."""


class InvalidAwsAlbTokenError(ValueError):
    """The ALB identity token is invalid or does not match this service."""


_KEY_FETCH_MIN_INTERVAL_SECONDS = 1.0
_key_fetch_lock = threading.Lock()
_last_key_fetch_at = 0.0


@dataclass(frozen=True)
class AwsAlbOidcSettings:
    region: str
    signer_arn: str
    issuer: str
    client_id: str


def load_aws_alb_oidc_settings() -> AwsAlbOidcSettings:
    """Load and validate the expected ALB and identity-provider values."""
    settings = AwsAlbOidcSettings(
        region=os.environ.get("FORGELAB_ALB_REGION", "").strip(),
        signer_arn=os.environ.get("FORGELAB_ALB_EXPECTED_SIGNER_ARN", "").strip(),
        issuer=os.environ.get("FORGELAB_ALB_EXPECTED_ISSUER", "").strip(),
        client_id=os.environ.get("FORGELAB_ALB_EXPECTED_CLIENT_ID", "").strip(),
    )
    if not re.fullmatch(r"[a-z0-9-]{1,32}", settings.region):
        raise RuntimeError("FORGELAB_ALB_REGION must be a valid AWS region name")
    if not settings.signer_arn.startswith("arn:aws:elasticloadbalancing:"):
        raise RuntimeError("FORGELAB_ALB_EXPECTED_SIGNER_ARN must be the expected ALB ARN")
    if not settings.issuer.startswith("https://") or not settings.client_id:
        raise RuntimeError("ALB OIDC mode requires an HTTPS issuer and expected client ID")
    return settings


def normalize_trusted_origin(value: str) -> str | None:
    """Normalize an HTTPS origin without accepting paths, credentials, or wildcards."""
    try:
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            return None
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    normalized_port = f":{port}" if port and port != 443 else ""
    return f"https://{host}{normalized_port}"


def load_trusted_origins() -> frozenset[str]:
    """Load the HTTPS origins allowed to make state-changing OIDC requests."""
    configured = os.environ.get("FORGELAB_TRUSTED_ORIGINS", "")
    normalized = [normalize_trusted_origin(value) for value in configured.split(",") if value.strip()]
    if not normalized or any(origin is None for origin in normalized):
        raise RuntimeError("FORGELAB_TRUSTED_ORIGINS must contain comma-separated HTTPS origins without paths")
    return frozenset(origin for origin in normalized if origin is not None)


def load_allowed_oidc_subjects() -> frozenset[str]:
    """Load the explicit OIDC subject allowlist required by production deployments."""
    configured = os.environ.get("FORGELAB_ALB_ALLOWED_SUBJECTS", "")
    subjects = [subject.strip() for subject in configured.split(",")]
    if not subjects or any(not re.fullmatch(r"[^\s,]{1,256}", subject) for subject in subjects):
        raise RuntimeError("FORGELAB_ALB_ALLOWED_SUBJECTS must contain comma-separated OIDC subject IDs")
    if len(set(subjects)) != len(subjects):
        raise RuntimeError("FORGELAB_ALB_ALLOWED_SUBJECTS must not contain duplicate subject IDs")
    return frozenset(subjects)


@lru_cache(maxsize=32)
def _load_alb_public_key(region: str, key_id: str) -> bytes:
    global _last_key_fetch_at

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key_id):
        raise InvalidAwsAlbTokenError("Invalid ALB signing key ID")
    url = f"https://public-keys.auth.elb.{region}.amazonaws.com/{key_id}"
    with _key_fetch_lock:
        now = time.monotonic()
        if now - _last_key_fetch_at < _KEY_FETCH_MIN_INTERVAL_SECONDS:
            raise AwsAlbKeyUnavailableError("ALB signing-key lookup is temporarily rate-limited")
        _last_key_fetch_at = now
        try:
            with urlopen(url, timeout=3) as response:
                key = cast(bytes, response.read(16_385))
        except OSError as exc:
            raise AwsAlbKeyUnavailableError("Could not retrieve the ALB signing key") from exc
    if not key.startswith(b"-----BEGIN PUBLIC KEY-----") or len(key) > 16_384:
        raise AwsAlbKeyUnavailableError("The ALB signing key response was invalid")
    return key


def verify_aws_alb_oidc_token(token: str, settings: AwsAlbOidcSettings) -> dict[str, Any]:
    """Verify an ALB-signed identity token and return its verified user claims."""
    if not token or len(token) > 16_384:
        raise InvalidAwsAlbTokenError("Invalid ALB identity token size")
    try:
        header = jwt.get_unverified_header(token)
    except PyJWTError as exc:
        raise InvalidAwsAlbTokenError("Malformed ALB identity token") from exc

    key_id = header.get("kid")
    expiration = header.get("exp")
    if (
        header.get("alg") != "ES256"
        or header.get("signer") != settings.signer_arn
        or header.get("iss") != settings.issuer
        or header.get("client") != settings.client_id
        or not isinstance(key_id, str)
        or isinstance(expiration, bool)
        or not isinstance(expiration, (int, float))
        or expiration <= time.time()
    ):
        raise InvalidAwsAlbTokenError("ALB identity token metadata did not match the configured service")

    public_key = _load_alb_public_key(settings.region, key_id)
    try:
        claims = jwt.decode(
            token,
            public_key,
            algorithms=["ES256"],
            options={"verify_aud": False, "verify_exp": False, "verify_iss": False},
        )
    except PyJWTError as exc:
        raise InvalidAwsAlbTokenError("ALB identity token signature verification failed") from exc
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise InvalidAwsAlbTokenError("ALB identity token has no user subject")
    return claims


__all__ = [
    "AwsAlbKeyUnavailableError",
    "AwsAlbOidcSettings",
    "InvalidAwsAlbTokenError",
    "load_allowed_oidc_subjects",
    "load_aws_alb_oidc_settings",
    "load_trusted_origins",
    "normalize_trusted_origin",
    "verify_aws_alb_oidc_token",
]
