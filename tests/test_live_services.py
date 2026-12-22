"""Integration checks against the configured PostgreSQL, Redis, and S3 services."""

import json
import os
import uuid

import pytest
from redis import Redis
from rq import Queue, SimpleWorker, Worker
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from forge.db.models import JobRecord, get_session, init_db
from forge.db.roles import provision_runtime_role
from forge.jobs.worker import process_job
from forge.storage.artifacts import S3ArtifactStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FORGELAB_SERVICE_INTEGRATION") != "1",
        reason="requires PostgreSQL, Redis, and S3-compatible test services",
    ),
]


def test_postgres_job_record_survives_redis_worker_delivery():
    database_url = os.environ["FORGELAB_DATABASE_URL"]
    redis_url = os.environ["FORGELAB_REDIS_URL"]
    init_db(database_url).close()

    job_id = f"ci-{uuid.uuid4().hex}"
    session = get_session(database_url)
    session.add(
        JobRecord(
            job_id=job_id,
            job_type="agent_run",
            status="queued",
            payload_json=json.dumps({"run_id": f"run-{job_id}", "task_id": "missing-ci-task"}),
            max_attempts=1,
        )
    )
    session.commit()
    session.close()

    connection = Redis.from_url(redis_url)
    queue = Queue(f"forgelab-ci-{job_id}", connection=connection)
    rq_job = queue.enqueue(process_job, job_id, job_timeout=30, result_ttl=60)
    try:
        worker_type = SimpleWorker if os.name == "nt" else Worker
        worker = worker_type([queue], connection=connection, name=f"worker-{job_id}")
        assert worker.work(burst=True, logging_level="WARNING")
        rq_job.refresh()
        status = rq_job.get_status()
        assert getattr(status, "value", status) == "finished"

        session = get_session(database_url)
        try:
            record = session.query(JobRecord).filter_by(job_id=job_id).one()
            assert record.status == "failed"
            assert record.attempts == 1
            assert "missing-ci-task" in record.error
        finally:
            session.close()
    finally:
        queue.empty()
        rq_job.delete()
        connection.close()
        session = get_session(database_url)
        try:
            session.query(JobRecord).filter_by(job_id=job_id).delete()
            session.commit()
        finally:
            session.close()


def test_s3_compatible_store_round_trips_directory_and_file(tmp_path):
    store = S3ArtifactStore(
        bucket=os.environ["FORGELAB_S3_BUCKET"],
        endpoint_url=os.environ["FORGELAB_S3_ENDPOINT_URL"],
        region_name=os.environ["FORGELAB_S3_REGION"],
        access_key_id=os.environ["FORGELAB_S3_ACCESS_KEY_ID"],
        secret_access_key=os.environ["FORGELAB_S3_SECRET_ACCESS_KEY"],
    )
    source = tmp_path / "world"
    source.mkdir()
    (source / "README.md").write_text("service-backed artifact check\n", encoding="utf-8")
    prefix = f"ci/{uuid.uuid4().hex}"

    assert store.store_directory(f"{prefix}/world", source) == f"s3://{store.bucket}/{prefix}/world"
    materialized = store.materialize_directory(f"{prefix}/world", tmp_path / "restored")
    store.write_bytes(f"{prefix}/result.json", b'{"passed": true}')

    assert (materialized / "README.md").read_text(encoding="utf-8") == "service-backed artifact check\n"
    assert store.read_bytes(f"{prefix}/result.json") == b'{"passed": true}'
    assert store.artifact_uri(f"{prefix}/result.json") == f"s3://{store.bucket}/{prefix}/result.json"


def test_postgres_runtime_role_can_use_tables_but_not_create_them():
    database_url = os.environ["FORGELAB_DATABASE_URL"]
    runtime_username = f"flci_{uuid.uuid4().hex[:20]}"
    runtime_password = uuid.uuid4().hex
    table_name = f"runtime_role_check_{uuid.uuid4().hex}"
    init_db(database_url).close()
    admin_engine = create_engine(database_url)
    runtime_session = None

    try:
        with admin_engine.begin() as connection:
            connection.execute(text("GRANT CREATE ON SCHEMA public TO PUBLIC"))
        provision_runtime_role(database_url, runtime_username, runtime_password)
        provision_runtime_role(database_url, runtime_username, runtime_password)
        with admin_engine.begin() as connection:
            connection.execute(text(f'CREATE TABLE "{table_name}" (id INTEGER PRIMARY KEY, value TEXT NOT NULL)'))

        runtime_url = make_url(database_url).set(username=runtime_username, password=runtime_password)
        runtime_session = get_session(runtime_url.render_as_string(hide_password=False))
        runtime_session.execute(text(f'INSERT INTO "{table_name}" (id, value) VALUES (1, :value)'), {"value": "ok"})
        assert runtime_session.execute(text(f'SELECT value FROM "{table_name}" WHERE id = 1')).scalar_one() == "ok"

        with pytest.raises(DBAPIError):
            runtime_session.execute(text(f'CREATE TABLE "{table_name}_denied" (id INTEGER)'))
        runtime_session.rollback()
    finally:
        if runtime_session is not None:
            runtime_session.close()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP TABLE IF EXISTS "{table_name}_denied"'))
            connection.execute(text(f'DROP TABLE IF EXISTS "{table_name}"'))
            role_exists = connection.execute(
                text("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :username)"),
                {"username": runtime_username},
            ).scalar_one()
            if role_exists:
                connection.execute(text(f'DROP OWNED BY "{runtime_username}"'))
                connection.execute(text(f'DROP ROLE "{runtime_username}"'))
        admin_engine.dispose()


def test_postgres_runtime_role_refuses_inherited_memberships():
    database_url = os.environ["FORGELAB_DATABASE_URL"]
    runtime_username = f"flci_{uuid.uuid4().hex[:20]}"
    member_username = f"flci_member_{uuid.uuid4().hex[:16]}"
    admin_engine = create_engine(database_url)

    try:
        with admin_engine.begin() as connection:
            connection.execute(text(f"CREATE ROLE \"{runtime_username}\" LOGIN PASSWORD 'test-password'"))
            connection.execute(text(f'CREATE ROLE "{member_username}" NOLOGIN'))
            connection.execute(text(f'GRANT "{runtime_username}" TO "{member_username}"'))

        with pytest.raises(RuntimeError, match="role memberships"):
            provision_runtime_role(database_url, runtime_username, "test-password")
    finally:
        with admin_engine.begin() as connection:
            connection.execute(text(f'REVOKE "{runtime_username}" FROM "{member_username}"'))
            connection.execute(text(f'DROP ROLE IF EXISTS "{member_username}"'))
            connection.execute(text(f'DROP ROLE IF EXISTS "{runtime_username}"'))
        admin_engine.dispose()
