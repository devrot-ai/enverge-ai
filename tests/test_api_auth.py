import importlib

import pytest
from fastapi.testclient import TestClient

api_app = importlib.import_module("forge.api.app")

AUTH_TOKEN = "test-token-with-at-least-thirty-two-characters"


def test_versioned_api_rejects_requests_without_authentication(monkeypatch):
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", AUTH_TOKEN)

    response = TestClient(api_app.app).get("/api/v1/tasks")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_versioned_api_accepts_configured_bearer_token(monkeypatch):
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", AUTH_TOKEN)

    response = TestClient(api_app.app).get("/api/v1/tasks", headers={"Authorization": f"Bearer {AUTH_TOKEN}"})

    assert response.status_code == 200


def test_versioned_api_rejects_an_invalid_bearer_token(monkeypatch):
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", AUTH_TOKEN)

    response = TestClient(api_app.app).get("/api/v1/tasks", headers={"Authorization": "Bearer invalid"})

    assert response.status_code == 401


def test_health_endpoint_remains_public_when_auth_is_enabled(monkeypatch):
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", AUTH_TOKEN)

    response = TestClient(api_app.app).get("/health")

    assert response.status_code == 200


def test_production_requires_a_configured_api_token(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "production")
    monkeypatch.delenv("FORGELAB_API_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="FORGELAB_API_TOKEN"):
        api_app._load_api_auth_token()


def test_api_token_must_have_at_least_32_characters(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "development")
    monkeypatch.setenv("FORGELAB_API_TOKEN", "too-short")

    with pytest.raises(RuntimeError, match="32 characters"):
        api_app._load_api_auth_token()


def test_api_token_must_be_ascii(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "development")
    monkeypatch.setenv("FORGELAB_API_TOKEN", "é" * 32)

    with pytest.raises(RuntimeError, match="ASCII"):
        api_app._load_api_auth_token()


def test_development_can_run_without_an_api_token(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "development")
    monkeypatch.delenv("FORGELAB_API_TOKEN", raising=False)

    assert api_app._load_api_auth_token() is None


def test_development_api_allows_requests_without_a_token(monkeypatch):
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)

    response = TestClient(api_app.app).get("/api/v1/tasks")

    assert response.status_code == 200


def test_world_generation_does_not_expose_internal_errors(monkeypatch):
    monkeypatch.setattr(api_app, "AUTH_MODE", "token")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)

    def fail_generation(**_kwargs):
        raise RuntimeError("credential=private-value; path=C:/private/workspace")

    monkeypatch.setattr(api_app.world_generator, "generate", fail_generation)

    response = TestClient(api_app.app).post("/api/v1/worlds/generate")

    assert response.status_code == 500
    assert response.json() == {"detail": "World generation failed"}
    assert "private-value" not in response.text
    assert "private/workspace" not in response.text


@pytest.mark.parametrize(
    ("query", "detail"),
    [("template_name=missing", "Unknown template"), ("mutation_id=missing", "Unknown mutation")],
)
def test_world_generation_rejects_unknown_inputs(query, detail, monkeypatch):
    monkeypatch.setattr(api_app, "AUTH_MODE", "token")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)

    response = TestClient(api_app.app).post(f"/api/v1/worlds/generate?{query}")

    assert response.status_code == 422
    assert response.json() == {"detail": detail}


def test_auto_migrations_are_enabled_by_default_in_development(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "development")
    monkeypatch.delenv("FORGELAB_AUTO_MIGRATE", raising=False)

    assert api_app._load_auto_migrate() is True


def test_auto_migrations_are_disabled_by_default_in_production(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "production")
    monkeypatch.delenv("FORGELAB_AUTO_MIGRATE", raising=False)

    assert api_app._load_auto_migrate() is False


def test_production_cannot_enable_automatic_migrations(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "production")
    monkeypatch.setenv("FORGELAB_AUTO_MIGRATE", "true")

    with pytest.raises(RuntimeError, match="outside development and test"):
        api_app._load_auto_migrate()


def test_auto_migration_setting_rejects_invalid_values(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "development")
    monkeypatch.setenv("FORGELAB_AUTO_MIGRATE", "sometimes")

    with pytest.raises(RuntimeError, match="boolean value"):
        api_app._load_auto_migrate()


def test_readiness_fails_when_database_schema_is_not_up_to_date(monkeypatch):
    class Session:
        def execute(self, statement):
            return None

        def close(self):
            return None

    monkeypatch.setattr(api_app, "get_session", lambda database_url: Session())
    monkeypatch.setattr(api_app, "check_schema", lambda database_url: {"up_to_date": False})
    monkeypatch.delenv("FORGELAB_REDIS_URL", raising=False)
    monkeypatch.delenv("FORGELAB_DEMO_REDIS_URL", raising=False)

    response = TestClient(api_app.app).get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["schema"] == "error"


@pytest.mark.parametrize(
    ("environment", "expected_status", "expected_queue_status"),
    [("production", 503, "error"), ("development", 200, "not_configured")],
)
def test_readiness_queue_requirement_depends_on_environment(
    environment, expected_status, expected_queue_status, monkeypatch
):
    class Session:
        def execute(self, statement):
            return None

        def close(self):
            return None

    monkeypatch.setenv("FORGELAB_ENVIRONMENT", environment)
    monkeypatch.delenv("FORGELAB_REDIS_URL", raising=False)
    monkeypatch.delenv("FORGELAB_DEMO_REDIS_URL", raising=False)
    monkeypatch.setattr(api_app, "get_session", lambda database_url: Session())
    monkeypatch.setattr(api_app, "check_schema", lambda database_url: {"up_to_date": True})
    monkeypatch.setattr(api_app.artifact_store, "check_readiness", lambda: None)

    response = TestClient(api_app.app).get("/ready")

    assert response.status_code == expected_status
    assert response.json()["checks"]["queue"] == expected_queue_status


def test_production_run_submission_never_falls_back_to_api_process(monkeypatch):
    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "production")
    monkeypatch.delenv("FORGELAB_REDIS_URL", raising=False)
    monkeypatch.delenv("FORGELAB_DEMO_REDIS_URL", raising=False)
    monkeypatch.setattr(api_app, "AUTH_MODE", "token")
    monkeypatch.setattr(api_app, "API_AUTH_TOKEN", None)
    monkeypatch.setattr(api_app, "get_session", lambda database_url: pytest.fail("API process accessed run database"))
    monkeypatch.setattr(api_app, "_execute_run", lambda *_args: pytest.fail("API process executed agent run"))

    response = TestClient(api_app.app, raise_server_exceptions=False).post("/api/v1/runs?task_id=task-production")

    assert response.status_code == 503
    assert response.json()["detail"] == "Background job queue is not configured"
