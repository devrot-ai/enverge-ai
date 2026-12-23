"""Regression tests for database configuration and migration safety."""

from importlib.resources import files

from sqlalchemy import inspect, text


def test_in_memory_database_runs_migrations_on_same_connection():
    from forge.db.models import SCHEMA_VERSION, get_engine, init_db

    database_url = "sqlite:///:memory:"
    session = init_db(database_url)
    try:
        version = session.execute(text("SELECT value FROM _schema_meta WHERE key = 'schema_version'")).scalar_one()
        assert version == SCHEMA_VERSION
        assert "alembic_version" in inspect(get_engine(database_url)).get_table_names()
    finally:
        session.close()


def test_schema_version_mismatch_preserves_existing_records(tmp_path):
    from forge.db.models import WorldRecord, get_session, init_db, migrate_db

    db_path = str(tmp_path / "legacy.db")
    session = init_db(db_path)
    session.add(
        WorldRecord(
            world_id="legacy-world",
            world_type="python_repository",
            template_name="task_manager_api",
            mutation_id="pagination_boundary",
        )
    )
    session.commit()
    session.execute(text("UPDATE _schema_meta SET value = '0.9' WHERE key = 'schema_version'"))
    session.commit()
    session.close()

    assert migrate_db(db_path)

    session = get_session(db_path)
    try:
        assert session.query(WorldRecord).filter_by(world_id="legacy-world").one()
    finally:
        session.close()


def test_legacy_schema_is_stamped_without_losing_records(tmp_path):
    from forge.db.models import Base, WorldRecord, get_engine, get_session, migrate_db

    db_path = str(tmp_path / "legacy-no-alembic.db")
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)
    session = get_session(db_path)
    session.add(
        WorldRecord(
            world_id="legacy-world",
            world_type="python_repository",
            template_name="task_manager_api",
            mutation_id="pagination_boundary",
        )
    )
    session.commit()
    session.close()

    assert migrate_db(db_path)

    session = get_session(db_path)
    try:
        assert session.query(WorldRecord).filter_by(world_id="legacy-world").one()
    finally:
        session.close()
    assert "alembic_version" in inspect(engine).get_table_names()


def test_partial_schema_is_rejected_without_modification(tmp_path):
    import pytest

    from forge.db.models import get_engine, migrate_db

    db_path = str(tmp_path / "partial.db")
    engine = get_engine(db_path)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE worlds (world_id TEXT PRIMARY KEY)"))

    with pytest.raises(RuntimeError, match="unrecognized or partial"):
        migrate_db(db_path)

    assert inspect(engine).get_table_names() == ["worlds"]


def test_pre_job_legacy_schema_upgrades_and_preserves_rows(tmp_path):
    from forge.db.models import Base, WorldRecord, get_engine, get_session, migrate_db

    db_path = str(tmp_path / "pre-jobs.db")
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)
    session = get_session(db_path)
    session.add(
        WorldRecord(
            world_id="legacy-world",
            world_type="python_repository",
            template_name="task_manager_api",
            mutation_id="pagination_boundary",
        )
    )
    session.commit()
    session.close()
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE jobs"))

    assert migrate_db(db_path)

    session = get_session(db_path)
    try:
        assert session.query(WorldRecord).filter_by(world_id="legacy-world").one()
    finally:
        session.close()
    assert "jobs" in inspect(engine).get_table_names()


def test_resource_ownership_migration_preserves_existing_rows(tmp_path):
    from alembic import command

    from forge.db.models import (
        _alembic_config,
        get_database_url,
        get_engine,
        get_session,
        migrate_db,
    )

    database_url = get_database_url(tmp_path / "pre-ownership.db")
    command.upgrade(_alembic_config(database_url), "c7a13e5f04b2")
    engine = get_engine(database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO worlds (world_id, world_type, template_name, mutation_id) "
                "VALUES ('legacy-world', 'python_repository', 'task_manager_api', 'pagination_boundary')"
            )
        )

    assert migrate_db(database_url)

    session = get_session(database_url)
    try:
        world = session.execute(text("SELECT world_id, owner_id FROM worlds")).one()
        assert world == ("legacy-world", None)
    finally:
        session.close()

    for table in ("worlds", "tasks", "runs", "curriculum_states", "experiments", "jobs"):
        assert "owner_id" in {column["name"] for column in inspect(engine).get_columns(table)}


def test_database_url_supports_sqlite_paths_and_postgresql_urls(tmp_path):
    from forge.db.models import get_database_url, get_engine

    assert get_database_url("postgres://user:pass@localhost/forgelab") == (
        "postgresql+psycopg://user:pass@localhost/forgelab"
    )
    assert get_engine(str(tmp_path / "first.db")) is not get_engine(str(tmp_path / "second.db"))
    assert get_database_url(tmp_path / "forgelab.db").startswith("sqlite:")


def test_database_url_can_be_built_from_secret_injected_fields(monkeypatch):
    from forge.db.models import get_configured_database_url

    monkeypatch.delenv("FORGELAB_DATABASE_URL", raising=False)
    monkeypatch.delenv("FORGELAB_DB_URL", raising=False)
    monkeypatch.setenv("FORGELAB_DATABASE_HOST", "postgres.internal")
    monkeypatch.setenv("FORGELAB_DATABASE_USERNAME", "forgelab")
    monkeypatch.setenv("FORGELAB_DATABASE_PASSWORD", "pa@ss/word")
    monkeypatch.setenv("FORGELAB_DATABASE_NAME", "forgelab")
    monkeypatch.setenv("FORGELAB_DATABASE_PORT", "5432")

    assert get_configured_database_url() == (
        "postgresql+psycopg://forgelab:pa%40ss%2Fword@postgres.internal:5432/forgelab?sslmode=require"
    )


def test_database_url_rejects_incomplete_secret_injected_fields(monkeypatch):
    import pytest

    from forge.db.models import get_configured_database_url

    monkeypatch.delenv("FORGELAB_DATABASE_URL", raising=False)
    monkeypatch.delenv("FORGELAB_DB_URL", raising=False)
    monkeypatch.setenv("FORGELAB_DATABASE_HOST", "postgres.internal")
    monkeypatch.setenv("FORGELAB_DATABASE_USERNAME", "forgelab")
    monkeypatch.delenv("FORGELAB_DATABASE_PASSWORD", raising=False)
    monkeypatch.setenv("FORGELAB_DATABASE_NAME", "forgelab")

    with pytest.raises(RuntimeError, match="FORGELAB_DATABASE_PASSWORD"):
        get_configured_database_url()


def test_postgresql_engine_uses_a_bounded_connection_timeout(monkeypatch):
    from forge.db import models

    captured = {}
    engine = object()

    def create_engine(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return engine

    monkeypatch.setattr(models, "_engines", {})
    monkeypatch.setattr(models, "create_engine", create_engine)
    monkeypatch.delenv("FORGELAB_DATABASE_CONNECT_TIMEOUT_SECONDS", raising=False)

    assert models.get_engine("postgresql+psycopg://user:pass@db/forgelab") is engine

    assert captured["connect_args"]["connect_timeout"] == 3
    assert captured["pool_pre_ping"] is True


def test_alembic_revision_sources_are_packaged():
    versions = files("forge.db.migrations.versions")

    assert versions.joinpath("initial_schema.py").is_file()
    assert versions.joinpath("durable_jobs.py").is_file()
    assert versions.joinpath("resource_ownership.py").is_file()


def test_migration_entry_point_updates_schema_metadata(tmp_path, monkeypatch):
    from forge.db.migrate import main
    from forge.db.models import SCHEMA_VERSION, check_schema, get_database_url, get_session

    database_url = get_database_url(tmp_path / "entry-point.db")
    monkeypatch.setenv("FORGELAB_DATABASE_URL", database_url)

    main()

    assert check_schema(database_url)["up_to_date"] is True
    session = get_session(database_url)
    try:
        version = session.execute(text("SELECT value FROM _schema_meta WHERE key = 'schema_version'")).scalar_one()
        assert version == SCHEMA_VERSION
    finally:
        session.close()
