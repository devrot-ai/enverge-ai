"""SQLAlchemy database models for ForgeLab.

Provides persistent storage for worlds, tasks, runs, trajectories,
verification results, and failure diagnoses using SQLite or PostgreSQL.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    inspect,
)
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


# Current schema version — increment when models change
SCHEMA_VERSION = "3.0"


class _SchemaMeta(Base):
    """Internal table to track database schema version."""

    __tablename__ = "_schema_meta"
    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(String, nullable=False)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class WorldRecord(Base):
    __tablename__ = "worlds"

    world_id: Mapped[str] = mapped_column(String, primary_key=True)
    world_type: Mapped[str] = mapped_column(String, nullable=False)
    template_name: Mapped[str] = mapped_column(String, nullable=False)
    template_version: Mapped[str] = mapped_column(String, default="0.1")
    mutation_id: Mapped[str] = mapped_column(String, nullable=False)
    seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    world_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    initial_commit: Mapped[str | None] = mapped_column(String, nullable=True)
    manifest: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "world_id": self.world_id,
            "world_type": self.world_type,
            "template_name": self.template_name,
            "template_version": self.template_version,
            "mutation_id": self.mutation_id,
            "seed": self.seed,
            "world_dir": self.world_dir,
            "initial_commit": self.initial_commit,
            "manifest": json.loads(self.manifest) if self.manifest else None,
            "metadata": json.loads(self.metadata_json) if self.metadata_json else {},
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class TaskRecord(Base):
    __tablename__ = "tasks"

    task_id: Mapped[str] = mapped_column(String, primary_key=True)
    world_id: Mapped[str | None] = mapped_column(String, ForeignKey("worlds.world_id"), nullable=True)
    schema_version: Mapped[str] = mapped_column(String, default="1.0")
    category: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    constraints_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_method: Mapped[str | None] = mapped_column(String, nullable=True)
    difficulty_level: Mapped[int] = mapped_column(Integer, default=1)
    capabilities_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    validated: Mapped[int] = mapped_column(Integer, default=0)
    validation_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "world_id": self.world_id,
            "schema_version": self.schema_version,
            "category": self.category,
            "description": self.description,
            "constraints": json.loads(self.constraints_json) if self.constraints_json else [],
            "verification_method": self.verification_method,
            "difficulty_level": self.difficulty_level,
            "capabilities": json.loads(self.capabilities_json) if self.capabilities_json else [],
            "validated": bool(self.validated),
            "validation_notes": self.validation_notes,
            "metadata": json.loads(self.metadata_json) if self.metadata_json else {},
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class RunRecord(Base):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    task_id: Mapped[str | None] = mapped_column(String, ForeignKey("tasks.task_id"), nullable=True)
    agent_id: Mapped[str] = mapped_column(String, nullable=False)
    experiment_id: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="pending")
    trajectory_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    diagnosis_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    agent_believes_success: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    step_count: Mapped[int] = mapped_column(Integer, default=0)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "experiment_id": self.experiment_id,
            "status": self.status,
            "trajectory": json.loads(self.trajectory_json) if self.trajectory_json else None,
            "verification": json.loads(self.verification_json) if self.verification_json else None,
            "diagnosis": json.loads(self.diagnosis_json) if self.diagnosis_json else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "duration_seconds": self.duration_seconds,
            "agent_believes_success": bool(self.agent_believes_success),
            "passed": bool(self.passed),
            "error": self.error,
            "step_count": self.step_count,
            "metadata": json.loads(self.metadata_json) if self.metadata_json else {},
        }


class CurriculumRecord(Base):
    __tablename__ = "curriculum_states"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    curriculum_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    strategy: Mapped[str] = mapped_column(String, default="static")
    capability_scores_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    task_pool_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    selected_tasks_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    owner_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "curriculum_id": self.curriculum_id,
            "strategy": self.strategy,
            "capability_scores": json.loads(self.capability_scores_json) if self.capability_scores_json else {},
            "task_pool": json.loads(self.task_pool_json) if self.task_pool_json else [],
            "selected_tasks": json.loads(self.selected_tasks_json) if self.selected_tasks_json else [],
            "generation": self.generation,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class ExperimentRecord(Base):
    __tablename__ = "experiments"

    experiment_id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    hypothesis: Mapped[str | None] = mapped_column(Text, nullable=True)
    config_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String, default="created")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "name": self.name,
            "description": self.description,
            "hypothesis": self.hypothesis,
            "config": json.loads(self.config_json) if self.config_json else {},
            "status": self.status,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "metadata": json.loads(self.metadata_json) if self.metadata_json else {},
        }


class JobRecord(Base):
    __tablename__ = "jobs"

    job_id: Mapped[str] = mapped_column(String, primary_key=True)
    job_type: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="queued", nullable=False, index=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    queue_job_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    owner_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "job_type": self.job_type,
            "status": self.status,
            "payload": json.loads(self.payload_json),
            "result": json.loads(self.result_json) if self.result_json else None,
            "error": self.error,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "queue_job_id": self.queue_job_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


# ---------------------------------------------------------------------------
# Database connection
# ---------------------------------------------------------------------------

_engines: dict[str, Engine] = {}
_session_factories: dict[str, sessionmaker[Session]] = {}


def get_database_url(database: str | os.PathLike[str] | None = None) -> str:
    """Resolve a SQLAlchemy URL, retaining compatibility with SQLite paths."""
    if database is None:
        database = os.environ.get("FORGELAB_DATABASE_URL") or os.environ.get("FORGELAB_DB_URL")
    if database is None:
        database = os.environ.get("FORGELAB_DB") or os.environ.get("FORGELAB_DB_PATH") or "forgelab.db"

    database = os.fspath(database)
    if "://" in database:
        if database.startswith("postgres://"):
            return "postgresql+psycopg://" + database.removeprefix("postgres://")
        if database.startswith("postgresql://"):
            return "postgresql+psycopg://" + database.removeprefix("postgresql://")
        return database
    return URL.create("sqlite", database=database).render_as_string(hide_password=False)


def get_configured_database_url(base_dir: str | os.PathLike[str] | None = None) -> str:
    """Resolve the canonical URL and older path-based environment settings."""
    configured_url = os.environ.get("FORGELAB_DATABASE_URL") or os.environ.get("FORGELAB_DB_URL")
    if configured_url:
        return get_database_url(configured_url)
    database_host = os.environ.get("FORGELAB_DATABASE_HOST")
    if database_host:
        database_username = os.environ.get("FORGELAB_DATABASE_USERNAME")
        database_password = os.environ.get("FORGELAB_DATABASE_PASSWORD")
        database_name = os.environ.get("FORGELAB_DATABASE_NAME")
        if not database_username or not database_password or not database_name:
            raise RuntimeError(
                "FORGELAB_DATABASE_HOST requires FORGELAB_DATABASE_USERNAME, "
                "FORGELAB_DATABASE_PASSWORD, and FORGELAB_DATABASE_NAME"
            )
        try:
            database_port = int(os.environ.get("FORGELAB_DATABASE_PORT", "5432"))
        except ValueError as exc:
            raise ValueError("FORGELAB_DATABASE_PORT must be a positive integer") from exc
        if database_port < 1:
            raise ValueError("FORGELAB_DATABASE_PORT must be a positive integer")
        return URL.create(
            "postgresql+psycopg",
            username=database_username,
            password=database_password,
            host=database_host,
            port=database_port,
            database=database_name,
            query={"sslmode": "require"},
        ).render_as_string(hide_password=False)
    database_path = Path(os.environ.get("FORGELAB_DB") or os.environ.get("FORGELAB_DB_PATH") or "forgelab.db")
    if base_dir is not None and not database_path.is_absolute():
        database_path = Path(base_dir) / database_path
    return get_database_url(database_path)


def get_engine(db_path: str | os.PathLike[str] | None = None) -> Engine:
    """Get or create a SQLAlchemy engine for a path or database URL."""
    url = get_database_url(db_path)
    if url not in _engines:
        parsed_url = make_url(url)
        engine_options: dict[str, Any] = {"echo": False, "pool_pre_ping": True}
        if parsed_url.get_backend_name() == "sqlite" and parsed_url.database in (None, "", ":memory:"):
            engine_options["connect_args"] = {"check_same_thread": False}
            engine_options["poolclass"] = StaticPool
        elif parsed_url.get_backend_name() == "sqlite" and parsed_url.database is not None:
            Path(parsed_url.database).expanduser().parent.mkdir(parents=True, exist_ok=True)
        if parsed_url.get_backend_name() == "postgresql":
            connect_timeout = int(os.environ.get("FORGELAB_DATABASE_CONNECT_TIMEOUT_SECONDS", "3"))
            if connect_timeout < 1:
                raise ValueError("FORGELAB_DATABASE_CONNECT_TIMEOUT_SECONDS must be a positive integer")
            engine_options["connect_args"] = {"connect_timeout": connect_timeout}
        _engines[url] = create_engine(url, **engine_options)
    return _engines[url]


def get_session_factory(db_path: str | os.PathLike[str] | None = None) -> sessionmaker[Session]:
    """Get or create the session factory for a database URL."""
    url = get_database_url(db_path)
    if url not in _session_factories:
        _session_factories[url] = sessionmaker(bind=get_engine(url))
    return _session_factories[url]


def _get_schema_version(session: Session) -> str | None:
    """Read the stored schema version from the database."""
    result = session.query(_SchemaMeta).filter_by(key="schema_version").first()
    return result.value if result else None


def _set_schema_version(session: Session, version: str) -> None:
    """Write the schema version to the database."""
    existing = session.query(_SchemaMeta).filter_by(key="schema_version").first()
    if existing:
        existing.value = version
        session.commit()
    else:
        meta = _SchemaMeta(key="schema_version", value=version)
        try:
            session.add(meta)
            session.commit()
        except Exception:
            # Race condition: another process inserted it — rollback and update
            session.rollback()
            session.query(_SchemaMeta).filter_by(key="schema_version").update({"value": version})
            session.commit()


def check_schema(db_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Check the database schema version against the expected version.

    Returns a dict with:
        - expected: the current code schema version
        - actual: the stored schema version (or None if new database)
        - up_to_date: whether the database matches the code
        - needs_migration: whether a migration is required
    """
    session = get_session(db_path)
    stored = _get_schema_version(session)
    session.close()

    return {
        "expected": SCHEMA_VERSION,
        "actual": stored,
        "up_to_date": stored == SCHEMA_VERSION,
        "needs_migration": stored is not None and stored != SCHEMA_VERSION,
    }


def _alembic_config(database_url: str) -> Config:
    project_root = Path(__file__).resolve().parents[2]
    checkout_migrations = project_root / "migrations"
    packaged_migrations = Path(__file__).parent / "migrations"
    if (project_root / "alembic.ini").is_file() and checkout_migrations.is_dir():
        config = Config(str(project_root / "alembic.ini"))
        migration_path = checkout_migrations
    else:
        config = Config()
        migration_path = packaged_migrations
    if not migration_path.is_dir():
        raise RuntimeError("ForgeLab Alembic migration files are missing from this installation")
    config.set_main_option("script_location", str(migration_path))
    config.attributes["database_url"] = database_url
    return config


def _adopt_legacy_schema(config: Config, connection: Connection) -> None:
    """Stamp a complete legacy schema; reject partial schemas without changing them."""
    initial_revision = "5e039e828d39"
    legacy_tables = {"_schema_meta", "curriculum_states", "experiments", "worlds", "tasks", "runs"}
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    if "alembic_version" in tables or not tables:
        if connection.in_transaction():
            connection.rollback()
        return

    expected_tables = set(Base.metadata.tables)
    if expected_tables.issubset(tables):
        tables_to_check = expected_tables
        stamp_revision = "c7a13e5f04b2"
    elif legacy_tables.issubset(tables):
        tables_to_check = legacy_tables
        stamp_revision = initial_revision
    else:
        raise RuntimeError(
            "Database contains an unrecognized or partial ForgeLab schema; "
            "export its data and apply an explicit Alembic migration before startup."
        )

    ownership_columns_present = True
    for table in Base.metadata.sorted_tables:
        if table.name not in tables_to_check:
            continue
        actual_columns = {column["name"] for column in inspector.get_columns(table.name)}
        expected_columns = {column.name for column in table.columns if column.name != "owner_id"}
        if not expected_columns.issubset(actual_columns):
            raise RuntimeError(
                f"Database table '{table.name}' is missing columns; "
                "startup refused to avoid changing or dropping existing data."
            )
        if "owner_id" in table.columns and "owner_id" not in actual_columns:
            ownership_columns_present = False

    if expected_tables.issubset(tables) and ownership_columns_present:
        stamp_revision = "head"

    if connection.in_transaction():
        connection.rollback()
    command.stamp(config, stamp_revision)


def migrate_db(db_path: str | os.PathLike[str] | None = None) -> bool:
    """Upgrade the database through Alembic without deleting existing records."""
    database_url = get_database_url(db_path)
    config = _alembic_config(database_url)
    with get_engine(database_url).connect() as connection:
        config.attributes["connection"] = connection
        _adopt_legacy_schema(config, connection)
        command.upgrade(config, "head")
    session = get_session(database_url)
    try:
        _set_schema_version(session, SCHEMA_VERSION)
    finally:
        session.close()
    return True


def init_db(db_path: str | os.PathLike[str] | None = None) -> Session:
    """Apply migrations, record the application schema version, and return a session."""
    migrate_db(db_path)
    factory = get_session_factory(db_path)
    session = factory()
    _set_schema_version(session, SCHEMA_VERSION)
    return session


def get_session(db_path: str | os.PathLike[str] | None = None) -> Session:
    """Get a new database session."""
    factory = get_session_factory(db_path)
    return factory()
