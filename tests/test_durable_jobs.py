"""Tests for the durable job lifecycle and worker idempotency."""

import asyncio
import importlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from forge.db.models import JobRecord, RunRecord, TaskRecord, WorldRecord, get_database_url, get_session, init_db


def _insert_job(database_url, *, job_id="job-1", max_attempts=3):
    session = get_session(database_url)
    session.add(
        JobRecord(
            job_id=job_id,
            job_type="agent_run",
            status="queued",
            payload_json=json.dumps({"run_id": f"run-{job_id}", "task_id": "task-1"}),
            max_attempts=max_attempts,
        )
    )
    session.commit()
    session.close()


def test_job_summary_reports_queue_health_without_cross_owner_data(tmp_path, monkeypatch):
    api = importlib.import_module("forge.api.app")
    database_url = get_database_url(tmp_path / "job-summary.db")
    monkeypatch.setattr(api, "DATABASE_URL", database_url)
    init_db(database_url).close()
    now = datetime.utcnow()
    session = get_session(database_url)
    session.add_all(
        [
            JobRecord(
                job_id="alice-queued",
                job_type="agent_run",
                status="queued",
                payload_json="{}",
                owner_id="alice",
                created_at=now - timedelta(minutes=5),
                updated_at=now - timedelta(seconds=90),
            ),
            JobRecord(
                job_id="alice-running",
                job_type="grpo_train",
                status="running",
                payload_json="{}",
                owner_id="alice",
                created_at=now - timedelta(minutes=10),
                updated_at=now - timedelta(minutes=4),
                started_at=now - timedelta(minutes=4),
            ),
            JobRecord(
                job_id="alice-failed-recent",
                job_type="dpo_train",
                status="failed",
                payload_json="{}",
                owner_id="alice",
                created_at=now - timedelta(minutes=10),
                updated_at=now - timedelta(minutes=5),
            ),
            JobRecord(
                job_id="alice-failed-old",
                job_type="agent_run",
                status="failed",
                payload_json="{}",
                owner_id="alice",
                created_at=now - timedelta(hours=3),
                updated_at=now - timedelta(hours=2),
            ),
            JobRecord(
                job_id="bob-queued",
                job_type="agent_run",
                status="queued",
                payload_json='{"private":"bob-only"}',
                owner_id="bob",
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=1),
            ),
            JobRecord(
                job_id="bob-failed",
                job_type="agent_run",
                status="failed",
                payload_json="{}",
                owner_id="bob",
                created_at=now - timedelta(minutes=10),
                updated_at=now - timedelta(minutes=2),
            ),
        ]
    )
    session.commit()
    session.close()

    summary = asyncio.run(api.summarize_jobs(owner_id="alice"))

    assert summary["total"] == 4
    assert summary["counts_by_status"] == {"failed": 2, "queued": 1, "running": 1}
    assert summary["counts_by_type_and_status"] == {
        "agent_run": {"failed": 1, "queued": 1},
        "dpo_train": {"failed": 1},
        "grpo_train": {"running": 1},
    }
    assert summary["failed_last_hour"] == 1
    assert summary["oldest_queued_at"] is not None
    assert 85 <= summary["oldest_queued_age_seconds"] <= 95
    assert summary["oldest_running_started_at"] is not None
    assert 235 <= summary["oldest_running_age_seconds"] <= 245
    assert "bob" not in str(summary)
    assert "private" not in str(summary)

    monkeypatch.setattr(api, "AUTH_MODE", "token")
    monkeypatch.setattr(api, "API_AUTH_TOKEN", None)
    response = TestClient(api.app).get("/api/v1/jobs/summary")
    assert response.status_code == 200
    assert response.json()["total"] == 6


def test_worker_claims_job_once_and_persists_result(tmp_path, monkeypatch):
    from forge.jobs import worker

    database_url = get_database_url(tmp_path / "jobs.db")
    monkeypatch.setenv("FORGELAB_DATABASE_URL", database_url)
    init_db(database_url).close()
    _insert_job(database_url)
    executions = []

    def execute(payload):
        executions.append(payload)
        return {"run_id": payload["run_id"], "passed": True}

    monkeypatch.setattr(worker, "_execute_agent_run", execute)

    first_result = worker.process_job("job-1")
    duplicate_result = worker.process_job("job-1")
    session = get_session(database_url)
    try:
        record = session.query(JobRecord).filter_by(job_id="job-1").one()
        assert record.status == "succeeded"
        assert record.attempts == 1
        assert json.loads(record.result_json) == {"run_id": "run-job-1", "passed": True}
    finally:
        session.close()

    assert first_result["status"] == "succeeded"
    assert duplicate_result["status"] == "succeeded"
    assert len(executions) == 1


def test_worker_records_handler_failure_for_manual_retry(tmp_path, monkeypatch):
    from forge.jobs import worker

    database_url = get_database_url(tmp_path / "failed-job.db")
    monkeypatch.setenv("FORGELAB_DATABASE_URL", database_url)
    init_db(database_url).close()
    _insert_job(database_url, max_attempts=2)

    def fail(_payload):
        raise RuntimeError("training setup unavailable")

    monkeypatch.setattr(worker, "_execute_agent_run", fail)

    result = worker.process_job("job-1")
    session = get_session(database_url)
    try:
        record = session.query(JobRecord).filter_by(job_id="job-1").one()
        assert record.status == "failed"
        assert record.attempts == 1
        assert record.error == "training setup unavailable"
    finally:
        session.close()

    assert result["status"] == "failed"
    assert worker.process_job("job-1")["status"] == "failed"


def test_api_creates_and_retries_durable_agent_jobs(tmp_path, monkeypatch):
    api = importlib.import_module("forge.api.app")
    database_url = get_database_url(tmp_path / "api-jobs.db")
    monkeypatch.setattr(api, "DATABASE_URL", database_url)
    init_db(database_url).close()
    session = get_session(database_url)
    session.add(
        api.WorldRecord(
            world_id="world-1",
            world_type="python_repository",
            template_name="task_manager_api",
            mutation_id="pagination_boundary",
        )
    )
    session.add(
        api.TaskRecord(
            task_id="task-1",
            world_id="world-1",
            category="bug_repair",
            description="Repair the pagination bug",
        )
    )
    session.commit()
    session.close()
    dispatched = []
    monkeypatch.setattr(
        "forge.jobs.queue.enqueue_job",
        lambda job_id, attempt, job_type: dispatched.append((job_id, attempt, job_type)),
    )

    client = TestClient(api.app)
    response = client.post("/api/v1/jobs", json={"task_id": "task-1", "max_attempts": 2})

    assert response.status_code == 200
    job = response.json()
    assert job["status"] == "queued"
    assert dispatched == [(job["job_id"], 1, "agent_run")]
    assert client.get(f"/api/v1/jobs/{job['job_id']}").json()["payload"]["run_id"] == job["run_id"]

    session = get_session(database_url)
    record = session.query(JobRecord).filter_by(job_id=job["job_id"]).one()
    record.status = "failed"
    record.attempts = 1
    session.commit()
    session.close()

    retry = client.post(f"/api/v1/jobs/{job['job_id']}/retry")
    assert retry.status_code == 200
    assert retry.json()["attempt"] == 2
    assert dispatched[-1] == (job["job_id"], 2, "agent_run")


def test_startup_recovery_requeues_unpublished_jobs(tmp_path, monkeypatch):
    from forge.jobs.queue import recover_queued_jobs

    class QueueJob:
        def get_status(self, refresh=True):
            return "queued"

    class FakeQueue:
        def __init__(self):
            self.jobs = {}
            self.enqueued = []

        def fetch_job(self, job_id):
            return self.jobs.get(job_id)

        def enqueue(self, function, *args, **kwargs):
            queue_job_id = kwargs["job_id"]
            self.enqueued.append((function, queue_job_id))
            self.jobs[queue_job_id] = QueueJob()

    database_url = get_database_url(tmp_path / "recovery.db")
    monkeypatch.setenv("FORGELAB_DATABASE_URL", database_url)
    init_db(database_url).close()
    _insert_job(database_url)
    queue = FakeQueue()

    assert recover_queued_jobs(queue) == 1
    assert recover_queued_jobs(queue) == 0
    assert queue.enqueued == [("forge.jobs.worker.process_job", "job-1-attempt-1")]


def test_startup_recovery_retries_stale_running_jobs(tmp_path, monkeypatch):
    from forge.jobs.queue import recover_queued_jobs

    class QueueJob:
        def get_status(self, refresh=True):
            return "queued"

    class FakeQueue:
        def __init__(self):
            self.jobs = {}
            self.enqueued = []

        def fetch_job(self, job_id):
            return self.jobs.get(job_id)

        def enqueue(self, function, *args, **kwargs):
            queue_job_id = kwargs["job_id"]
            self.enqueued.append((function, queue_job_id))
            self.jobs[queue_job_id] = QueueJob()

    database_url = get_database_url(tmp_path / "stale-job.db")
    monkeypatch.setenv("FORGELAB_DATABASE_URL", database_url)
    monkeypatch.setenv("FORGELAB_JOB_STALE_AFTER_SECONDS", "60")
    init_db(database_url).close()
    session = get_session(database_url)
    session.add(
        JobRecord(
            job_id="job-stale",
            job_type="agent_run",
            status="running",
            payload_json=json.dumps({"run_id": "run-stale", "task_id": "task-1"}),
            attempts=1,
            max_attempts=3,
            started_at=datetime.utcnow() - timedelta(minutes=2),
        )
    )
    session.commit()
    session.close()
    queue = FakeQueue()

    assert recover_queued_jobs(queue) == 1
    session = get_session(database_url)
    try:
        record = session.query(JobRecord).filter_by(job_id="job-stale").one()
        assert record.status == "queued"
        assert record.queue_job_id == "job-stale-attempt-2"
    finally:
        session.close()
    assert queue.enqueued == [("forge.jobs.worker.process_job", "job-stale-attempt-2")]


def test_training_worker_uses_verified_runs_and_stores_model_artifact(tmp_path, monkeypatch):
    from forge.jobs import worker
    from forge.storage.artifacts import LocalArtifactStore

    database_url = get_database_url(tmp_path / "grpo-worker.db")
    artifact_root = tmp_path / "artifacts"
    monkeypatch.setenv("FORGELAB_DATABASE_URL", database_url)
    monkeypatch.setenv("FORGELAB_ARTIFACT_STORE", "local")
    monkeypatch.setenv("FORGELAB_ARTIFACT_DIR", str(artifact_root))
    init_db(database_url).close()
    session = get_session(database_url)
    tasks = [
        TaskRecord(
            task_id="train-1",
            world_id="world-train-1",
            category="bug_repair",
            description="Repair one",
            metadata_json=json.dumps({"metadata": {"split": "train"}}),
        ),
        TaskRecord(
            task_id="train-2",
            world_id="world-train-2",
            category="bug_repair",
            description="Repair two",
            metadata_json=json.dumps({"metadata": {"split": "train"}}),
        ),
        TaskRecord(
            task_id="test-1",
            world_id="world-test-1",
            category="bug_repair",
            description="Held-out task",
            metadata_json=json.dumps({"metadata": {"split": "test"}}),
        ),
    ]
    session.add_all(
        [
            WorldRecord(
                world_id=task.world_id,
                world_type="python_repository",
                template_name="task_manager_api",
                mutation_id="pagination_boundary",
            )
            for task in tasks
        ]
    )
    session.add_all(tasks)
    for index, task in enumerate(tasks):
        session.add(
            RunRecord(
                run_id=f"run-{task.task_id}",
                task_id=task.task_id,
                agent_id="mock-success",
                status="completed",
                passed=1,
                verification_json=json.dumps({"passed": True}),
                trajectory_json=json.dumps(
                    {
                        "steps": [
                            {"tool_name": "write_file", "tool_arguments": {"path": "fix.py", "content": str(index)}}
                        ]
                    }
                ),
                metadata_json=json.dumps({"seed": index}),
            )
        )
    session.commit()
    session.close()
    received_samples = []

    def fake_train(samples, config):
        received_samples.extend(samples)
        Path(config.output_dir, "weights.bin").write_bytes(b"trained")
        return {"algorithm": "trl_grpo", "run_ids": [sample["run_id"] for sample in samples]}

    monkeypatch.setattr(worker, "train_verified_grpo", fake_train)
    result = worker._execute_model_training(
        "job-grpo",
        {
            "algorithm": "grpo",
            "run_ids": ["run-train-1", "run-train-2", "run-test-1"],
            "preference_pairs": [],
            "held_out_task_ids": [],
            "model_name": "tiny-model",
            "learning_rate": 1e-5,
            "max_steps": 1,
            "num_generations": 2,
            "max_prompt_length": 16,
            "max_completion_length": 8,
            "seed": 42,
        },
    )

    store = LocalArtifactStore(artifact_root)
    assert [sample["task_id"] for sample in received_samples] == ["train-1", "train-2"]
    assert result["run_ids"] == ["run-train-1", "run-train-2"]
    assert store.read_bytes("models/job-grpo/weights.bin") == b"trained"


def test_training_api_queues_grpo_sft_and_dpo_from_eligible_runs(tmp_path, monkeypatch):
    api = importlib.import_module("forge.api.app")
    database_url = get_database_url(tmp_path / "training-api.db")
    monkeypatch.setattr(api, "DATABASE_URL", database_url)
    init_db(database_url).close()
    session = get_session(database_url)
    tasks = []
    for task_id, split in (("train-1", "train"), ("train-2", "train"), ("held-out", "test")):
        world_id = f"world-{task_id}"
        session.add(
            WorldRecord(
                world_id=world_id,
                world_type="python_repository",
                template_name="task_manager_api",
                mutation_id="pagination_boundary",
            )
        )
        task = api.TaskRecord(
            task_id=task_id,
            world_id=world_id,
            category="bug_repair",
            description=f"Repair {task_id}",
            metadata_json=json.dumps({"metadata": {"split": split}}),
        )
        tasks.append(task)
        session.add(task)
    session.flush()
    for task in tasks:
        session.add(
            RunRecord(
                run_id=f"run-{task.task_id}",
                task_id=task.task_id,
                agent_id="mock-success",
                status="completed",
                passed=1,
                verification_json=json.dumps({"passed": True}),
                trajectory_json=json.dumps(
                    {"steps": [{"tool_name": "write_file", "tool_arguments": {"path": "fix.py", "content": "ok"}}]}
                ),
            )
        )
    session.add(
        RunRecord(
            run_id="run-train-1-alt",
            task_id="train-1",
            agent_id="mock-success",
            status="completed",
            passed=1,
            verification_json=json.dumps({"passed": True}),
            trajectory_json=json.dumps(
                {"steps": [{"tool_name": "write_file", "tool_arguments": {"path": "fix.py", "content": "better"}}]}
            ),
        )
    )
    session.add(
        RunRecord(
            run_id="run-unverified",
            task_id="train-1",
            agent_id="mock-agent",
            status="completed",
            passed=0,
            verification_json=json.dumps({"passed": False}),
            trajectory_json=json.dumps({"steps": [{"action": "bad"}]}),
        )
    )
    session.commit()
    session.close()
    queued = []
    monkeypatch.setattr(
        "forge.jobs.queue.enqueue_job",
        lambda job_id, attempt, job_type: queued.append((job_id, attempt, job_type)),
    )

    client = TestClient(api.app)
    response = client.post("/api/v1/training/jobs", json={"num_generations": 2})

    assert response.status_code == 200
    assert response.json()["run_ids"] == ["run-train-1", "run-train-1-alt", "run-train-2"]
    assert queued == [(response.json()["job_id"], 1, "grpo_train")]

    sft = client.post("/api/v1/training/jobs", json={"algorithm": "sft"})
    assert sft.status_code == 200
    assert sft.json()["algorithm"] == "sft"
    assert queued[-1] == (sft.json()["job_id"], 1, "sft_train")

    dpo = client.post(
        "/api/v1/training/jobs",
        json={
            "algorithm": "dpo",
            "preferences": [{"preferred_run_id": "run-train-1", "rejected_run_id": "run-train-1-alt"}],
        },
    )
    assert dpo.status_code == 200
    assert dpo.json()["algorithm"] == "dpo"
    assert dpo.json()["run_ids"] == ["run-train-1", "run-train-1-alt"]
    assert queued[-1] == (dpo.json()["job_id"], 1, "dpo_train")
    session = get_session(database_url)
    try:
        record = session.query(JobRecord).filter_by(job_id=response.json()["job_id"]).one()
        assert record.job_type == "grpo_train"
        assert json.loads(record.payload_json)["run_ids"] == ["run-train-1", "run-train-1-alt", "run-train-2"]
    finally:
        session.close()


class ProbeSession:
    def execute(self, statement):
        assert str(statement) == "SELECT 1"

    def close(self):
        pass


def _configure_healthy_readiness_dependencies(api, monkeypatch):
    monkeypatch.setattr(api, "get_session", lambda _database_url: ProbeSession())
    monkeypatch.setattr(api.artifact_store, "check_readiness", lambda: None, raising=False)
    monkeypatch.delenv("FORGELAB_REDIS_URL", raising=False)
    monkeypatch.delenv("FORGELAB_DEMO_REDIS_URL", raising=False)


def test_liveness_remains_independent_of_dependency_readiness():
    api = importlib.import_module("forge.api.app")

    response = TestClient(api.app).get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_readiness_reports_configured_local_dependencies(monkeypatch):
    api = importlib.import_module("forge.api.app")
    _configure_healthy_readiness_dependencies(api, monkeypatch)

    response = TestClient(api.app).get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "version": api.__version__,
        "checks": {"database": "ok", "schema": "ok", "queue": "not_configured", "artifacts": "ok"},
    }


def test_readiness_returns_503_when_database_is_unavailable(monkeypatch):
    api = importlib.import_module("forge.api.app")

    def unavailable_database(_database_url):
        raise OSError("database offline")

    monkeypatch.setattr(api, "get_session", unavailable_database)
    monkeypatch.setattr(api, "check_schema", unavailable_database)
    monkeypatch.setattr(api.artifact_store, "check_readiness", lambda: None, raising=False)
    monkeypatch.delenv("FORGELAB_REDIS_URL", raising=False)
    monkeypatch.delenv("FORGELAB_DEMO_REDIS_URL", raising=False)

    response = TestClient(api.app).get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {
        "database": "error",
        "schema": "error",
        "queue": "not_configured",
        "artifacts": "ok",
    }


def test_readiness_checks_redis_when_configured(monkeypatch):
    api = importlib.import_module("forge.api.app")
    _configure_healthy_readiness_dependencies(api, monkeypatch)

    def unavailable_redis():
        raise ConnectionError

    redis_client = SimpleNamespace(ping=unavailable_redis, close=lambda: None)
    monkeypatch.setattr(api, "Redis", SimpleNamespace(from_url=lambda *_args, **_kwargs: redis_client))
    monkeypatch.setenv("FORGELAB_REDIS_URL", "redis://example.invalid:6379/0")

    response = TestClient(api.app).get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "ok", "schema": "ok", "queue": "error", "artifacts": "ok"}


def test_readiness_reports_artifact_store_failures(monkeypatch):
    api = importlib.import_module("forge.api.app")
    _configure_healthy_readiness_dependencies(api, monkeypatch)

    def unavailable_artifacts():
        raise OSError("artifact store offline")

    monkeypatch.setattr(api.artifact_store, "check_readiness", unavailable_artifacts)

    response = TestClient(api.app).get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {
        "database": "ok",
        "schema": "ok",
        "queue": "not_configured",
        "artifacts": "error",
    }
