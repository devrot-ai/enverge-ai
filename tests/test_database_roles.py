"""Tests for the production database migration credential boundary."""

import pytest


def test_runtime_role_must_differ_from_migration_owner(monkeypatch):
    from forge.db import roles

    monkeypatch.setattr(roles, "create_engine", lambda *args, **kwargs: pytest.fail("database must not be opened"))

    with pytest.raises(ValueError, match="must differ from the migration owner"):
        roles.provision_runtime_role(
            "postgresql+psycopg://forgelab_owner@localhost/forgelab", "forgelab_owner", "test-password"
        )


def test_production_migration_requires_runtime_database_credentials(monkeypatch):
    from forge.db import migrate

    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "production")
    monkeypatch.delenv("FORGELAB_DATABASE_APP_USERNAME", raising=False)
    monkeypatch.delenv("FORGELAB_DATABASE_APP_PASSWORD", raising=False)
    monkeypatch.setattr(migrate, "get_configured_database_url", lambda: "postgresql+psycopg://owner@db/forgelab")

    with pytest.raises(RuntimeError, match="Runtime database credentials must be configured"):
        migrate.main()


def test_migration_provisions_runtime_role_before_upgrading_schema(monkeypatch):
    from forge.db import migrate

    monkeypatch.setenv("FORGELAB_ENVIRONMENT", "production")
    monkeypatch.setenv("FORGELAB_DATABASE_APP_USERNAME", "forgelab_app")
    monkeypatch.setenv("FORGELAB_DATABASE_APP_PASSWORD", "test-password")
    monkeypatch.setattr(migrate, "get_configured_database_url", lambda: "postgresql+psycopg://owner@db/forgelab")
    calls = []
    monkeypatch.setattr(migrate, "provision_runtime_role", lambda *args: calls.append(("role", args)))
    monkeypatch.setattr(migrate, "migrate_db", lambda url: calls.append(("migration", url)))

    migrate.main()

    assert calls == [
        ("role", ("postgresql+psycopg://owner@db/forgelab", "forgelab_app", "test-password")),
        ("migration", "postgresql+psycopg://owner@db/forgelab"),
    ]
