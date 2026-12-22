"""API ownership boundaries for authenticated OIDC users."""

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from forge.db.models import (
    ExperimentRecord,
    JobRecord,
    RunRecord,
    TaskRecord,
    WorldRecord,
    get_database_url,
    get_session,
    init_db,
)

api = importlib.import_module("forge.api.app")


def test_oidc_users_only_read_their_owned_resources(tmp_path, monkeypatch):
    database_url = get_database_url(tmp_path / "ownership.db")
    monkeypatch.setattr(api, "DATABASE_URL", database_url)
    init_db(database_url).close()

    session = get_session(database_url)
    world = WorldRecord(
        world_id="world-alice",
        world_type="python_repository",
        template_name="task_manager_api",
        mutation_id="pagination_boundary",
    )
    world.owner_id = "alice"
    legacy_world = WorldRecord(
        world_id="legacy-unowned-world",
        world_type="python_repository",
        template_name="task_manager_api",
        mutation_id="pagination_boundary",
    )
    task = TaskRecord(
        task_id="task-alice",
        world_id="world-alice",
        category="bug_repair",
        description="Alice's task",
    )
    task.owner_id = "alice"
    run = RunRecord(
        run_id="run-alice",
        task_id="task-alice",
        agent_id="mock-success",
        status="completed",
        trajectory_json=json.dumps({"steps": [{"action": "apply repair"}]}),
        verification_json=json.dumps({"passed": True}),
        passed=1,
    )
    run.owner_id = "alice"
    experiment = ExperimentRecord(experiment_id="exp-alice", name="Alice's experiment")
    experiment.owner_id = "alice"
    job = JobRecord(
        job_id="job-alice",
        job_type="agent_run",
        status="succeeded",
        payload_json=json.dumps({"run_id": "run-alice"}),
    )
    job.owner_id = "alice"
    session.add_all([world, legacy_world, task, run, experiment, job])
    session.commit()
    session.close()

    monkeypatch.setattr(api, "AUTH_MODE", "aws_alb_oidc")
    monkeypatch.setattr(api, "ALB_OIDC_SETTINGS", object())
    monkeypatch.setattr(api, "ALLOWED_OIDC_SUBJECTS", frozenset({"alice", "bob"}))
    monkeypatch.setattr(api, "TRUSTED_ORIGINS", frozenset({"https://api.example.com"}))
    monkeypatch.setattr(api, "verify_aws_alb_oidc_token", lambda token, _settings: {"sub": token})

    paths = [
        "/api/v1/worlds/world-alice",
        "/api/v1/tasks/task-alice",
        "/api/v1/runs/run-alice",
        "/api/v1/runs/run-alice/trajectory",
        "/api/v1/jobs/job-alice",
        "/api/v1/experiments/exp-alice",
    ]
    list_paths = [
        "/api/v1/worlds",
        "/api/v1/tasks",
        "/api/v1/runs",
        "/api/v1/jobs",
        "/api/v1/experiments",
    ]

    with TestClient(api.app) as client:
        for path in paths:
            assert client.get(path, headers={"x-amzn-oidc-data": "alice"}).status_code == 200
            assert client.get(path, headers={"x-amzn-oidc-data": "bob"}).status_code == 404
        for path in list_paths:
            assert len(client.get(path, headers={"x-amzn-oidc-data": "alice"}).json()) == 1
            assert client.get(path, headers={"x-amzn-oidc-data": "bob"}).json() == []

        for subject in ("alice", "bob"):
            headers = {"x-amzn-oidc-data": subject}
            assert client.get("/api/v1/worlds/legacy-unowned-world", headers=headers).status_code == 404
        assert client.get("/api/v1/runs/run-alice", headers={"x-amzn-oidc-data": "bob"}).status_code == 404
        assert (
            client.post(
                "/api/v1/jobs/job-alice/retry",
                headers={"x-amzn-oidc-data": "bob", "Origin": "https://api.example.com"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/runs?task_id=task-alice",
                headers={"x-amzn-oidc-data": "bob", "Origin": "https://api.example.com"},
            ).status_code
            == 404
        )
        training_response = client.post(
            "/api/v1/training/jobs",
            headers={"x-amzn-oidc-data": "bob", "Origin": "https://api.example.com"},
            json={"algorithm": "sft", "run_ids": ["run-alice"]},
        )
        assert training_response.status_code == 422
        assert client.get("/api/v1/metrics/overview", headers={"x-amzn-oidc-data": "bob"}).json()["total_runs"] == 0
        assert client.get("/api/v1/curriculum", headers={"x-amzn-oidc-data": "bob"}).json()["generation"] == 0

    from forge.jobs import worker

    monkeypatch.setattr(worker, "_database_url", lambda: database_url)
    monkeypatch.setattr(worker, "train_verified_sft", lambda *_args: pytest.fail("foreign data reached trainer"))
    with pytest.raises(ValueError, match="no longer meet the SFT sample requirement"):
        worker._execute_model_training(
            "job-foreign-data",
            {
                "algorithm": "sft",
                "run_ids": ["run-alice"],
                "held_out_task_ids": [],
                "model_name": "tiny-test-model",
                "model_revision": None,
                "learning_rate": 1e-5,
                "max_steps": 1,
                "num_generations": 2,
                "max_prompt_length": 8,
                "max_completion_length": 8,
                "seed": 1,
            },
            owner_id="bob",
        )


def test_oidc_worker_rejects_legacy_job_without_owner(tmp_path, monkeypatch):
    from forge.jobs import worker

    database_url = get_database_url(tmp_path / "ownerless-job.db")
    monkeypatch.setattr(worker, "_database_url", lambda: database_url)
    monkeypatch.setenv("FORGELAB_AUTH_MODE", "aws_alb_oidc")
    init_db(database_url).close()

    session = get_session(database_url)
    session.add(
        JobRecord(
            job_id="job-legacy-ownerless",
            job_type="agent_run",
            status="queued",
            payload_json=json.dumps({"run_id": "run-legacy-ownerless", "task_id": "task-legacy-ownerless"}),
            owner_id=None,
        )
    )
    session.commit()
    session.close()

    executed_payloads = []
    monkeypatch.setattr(worker, "_execute_agent_run", lambda payload: executed_payloads.append(payload) or {})

    result = worker.process_job("job-legacy-ownerless")

    session = get_session(database_url)
    try:
        record = session.query(JobRecord).filter_by(job_id="job-legacy-ownerless").one()
        assert result["status"] == "failed"
        assert "owner" in record.error.lower()
        assert executed_payloads == []
    finally:
        session.close()
