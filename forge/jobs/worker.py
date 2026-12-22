"""Idempotent handlers for background jobs."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy import update
from sqlalchemy.engine import CursorResult

from forge.agents.mock_agent import MockAgent
from forge.core.schemas import AgentConfig, RunConfig, RunStatus, TaskSpec, WorldSpec
from forge.curriculum.selector import CurriculumSelector
from forge.db.models import (
    CurriculumRecord,
    JobRecord,
    RunRecord,
    TaskRecord,
    WorldRecord,
    get_configured_database_url,
    get_session,
)
from forge.runner.orchestrator import RunOrchestrator
from forge.storage.artifacts import create_artifact_store
from forge.training.data import prepare_verified_dpo_pairs, prepare_verified_grpo_samples
from forge.training.trl_integration import (
    GRPOTrainingConfig,
    train_verified_dpo,
    train_verified_grpo,
    train_verified_sft,
)

logger = logging.getLogger(__name__)


def _database_url() -> str:
    base_dir = Path(os.environ.get("FORGELAB_BASE_DIR", str(Path.cwd())))
    return get_configured_database_url(base_dir)


def _execute_agent_run(payload: dict[str, Any]) -> dict[str, Any]:
    run_id = payload["run_id"]
    task_id = payload["task_id"]
    agent_id = payload.get("agent_id", "mock-success")
    experiment_id = payload.get("experiment_id")
    session_owner_id = payload.get("owner_id")
    session = get_session(_database_url())
    try:
        task_query = session.query(TaskRecord).filter_by(task_id=task_id)
        if session_owner_id is not None:
            task_query = task_query.filter(TaskRecord.owner_id == session_owner_id)
        task_record = task_query.first()
        if not task_record:
            raise ValueError(f"Task {task_id} was not found")
        world_query = session.query(WorldRecord).filter_by(world_id=task_record.world_id)
        if session_owner_id is not None:
            world_query = world_query.filter(WorldRecord.owner_id == session_owner_id)
        world_record = world_query.first()
        if not world_record:
            raise ValueError(f"World {task_record.world_id} was not found")
        task_data = json.loads(task_record.metadata_json) if task_record.metadata_json else {}
        world_metadata = json.loads(world_record.metadata_json) if world_record.metadata_json else {}
        world_metadata["world_dir"] = world_record.world_dir or world_metadata.get("world_dir", "")
        task_spec = TaskSpec.from_dict(task_data)
        world_spec = WorldSpec(
            world_id=world_record.world_id,
            world_type=world_record.world_type,
            template_name=world_record.template_name,
            template_version=world_record.template_version,
            mutation_id=world_record.mutation_id,
            seed=world_record.seed,
            metadata=world_metadata,
        )
        run_query = session.query(RunRecord).filter_by(run_id=run_id)
        if session_owner_id is not None:
            run_query = run_query.filter(RunRecord.owner_id == session_owner_id)
        run_record = run_query.first()
        if not run_record:
            raise ValueError(f"Run {run_id} was not found")
        run_record.status = RunStatus.RUNNING.value
        run_record.started_at = datetime.utcnow()
        session.commit()
    finally:
        session.close()

    scenario = "success"
    if "partial" in agent_id:
        scenario = "partial"
    elif "failure" in agent_id:
        scenario = "failure"
    elif "no-change" in agent_id or "no_change" in agent_id:
        scenario = "no_change"
    agent = MockAgent(config=AgentConfig(agent_id=agent_id, agent_type="mock"), scenario=scenario)
    run_config = RunConfig(run_id=run_id, task_id=task_id, agent_id=agent_id, experiment_id=experiment_id)
    base_dir = Path(os.environ.get("FORGELAB_BASE_DIR", str(Path.cwd())))
    artifact_store = create_artifact_store(base_dir)
    result = RunOrchestrator(artifacts_dir=str(base_dir / "runs"), artifact_store=artifact_store).run(
        task_spec, world_spec, agent, run_config
    )

    session = get_session(_database_url())
    try:
        record = session.query(RunRecord).filter_by(run_id=run_id).first()
        if record:
            record.status = result.status.value if isinstance(result.status, RunStatus) else result.status
            record.trajectory_json = json.dumps(result.trajectory.to_dict()) if result.trajectory else None
            record.verification_json = json.dumps(result.verification.to_dict()) if result.verification else None
            record.diagnosis_json = json.dumps(result.diagnosis.to_dict()) if result.diagnosis else None
            record.finished_at = datetime.utcnow()
            record.duration_seconds = result.duration_seconds
            record.agent_believes_success = int(bool(result.agent_believes_success))
            record.passed = int(bool(result.passed))
            record.error = result.error
            record.step_count = result.step_count or (len(result.trajectory.steps) if result.trajectory else 0)
            record.metadata_json = json.dumps(result.metadata)
            session.commit()

            selector = CurriculumSelector()
            selector.update(result)
            state = selector.get_state()
            previous_query = session.query(CurriculumRecord)
            if record.owner_id is not None:
                previous_query = previous_query.filter(CurriculumRecord.owner_id == record.owner_id)
            previous = previous_query.order_by(CurriculumRecord.updated_at.desc()).first()
            task_pool = json.loads(previous.task_pool_json) if previous and previous.task_pool_json else []
            if task_spec.task_id not in task_pool:
                task_pool.append(task_spec.task_id)
            session.add(
                CurriculumRecord(
                    curriculum_id=f"cur-{uuid.uuid4().hex[:12]}",
                    strategy=state.strategy.value if hasattr(state.strategy, "value") else str(state.strategy),
                    capability_scores_json=json.dumps(state.capability_scores),
                    task_pool_json=json.dumps(task_pool),
                    selected_tasks_json=json.dumps(selector.get_history()),
                    generation=previous.generation + 1 if previous else 1,
                    owner_id=record.owner_id,
                    updated_at=datetime.utcnow(),
                )
            )
            session.commit()
    finally:
        session.close()

    return {
        "run_id": run_id,
        "status": result.status.value if isinstance(result.status, RunStatus) else result.status,
        "passed": result.passed,
        "artifact_uris": result.metadata.get("artifact_uris", {}),
    }


def _execute_model_training(job_id: str, payload: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    database_url = _database_url()
    session = get_session(database_url)
    try:
        run_ids = payload["run_ids"]
        records_query = (
            session.query(RunRecord, TaskRecord)
            .join(TaskRecord, RunRecord.task_id == TaskRecord.task_id)
            .filter(RunRecord.run_id.in_(run_ids))
        )
        if owner_id is not None:
            records_query = records_query.filter(
                RunRecord.owner_id == owner_id,
                TaskRecord.owner_id == owner_id,
            )
        records: list[tuple[RunRecord, TaskRecord]] = [(run, task) for run, task in records_query.all()]
        if payload["algorithm"] == "dpo":
            preference_pairs = prepare_verified_dpo_pairs(
                records,
                payload.get("preference_pairs", []),
                held_out_task_ids=set(payload.get("held_out_task_ids", [])),
            )
            if len(preference_pairs) != len(payload.get("preference_pairs", [])):
                raise ValueError("Verified DPO preference records changed or no longer meet eligibility rules")
            samples = []
        else:
            samples = prepare_verified_grpo_samples(
                records,
                held_out_task_ids=set(payload.get("held_out_task_ids", [])),
            )
            preference_pairs = []
    finally:
        session.close()

    config = GRPOTrainingConfig(
        model_name=payload["model_name"],
        output_dir="",
        model_revision=payload.get("model_revision"),
        learning_rate=payload["learning_rate"],
        max_steps=payload["max_steps"],
        num_generations=payload["num_generations"],
        max_prompt_length=payload["max_prompt_length"],
        max_completion_length=payload["max_completion_length"],
        seed=payload["seed"],
    )
    if payload["algorithm"] == "grpo" and len(samples) < config.num_generations:
        raise ValueError("Verified training records changed or no longer meet the GRPO prompt requirement")
    if payload["algorithm"] == "sft" and not samples:
        raise ValueError("Verified training records changed or no longer meet the SFT sample requirement")
    if payload["algorithm"] == "dpo" and not preference_pairs:
        raise ValueError("Verified training records changed or no longer meet the DPO pair requirement")

    base_dir = Path(os.environ.get("FORGELAB_BASE_DIR", str(Path.cwd())))
    artifact_store = create_artifact_store(base_dir)
    with tempfile.TemporaryDirectory(prefix=f"forgelab-{payload['algorithm']}-{job_id}-") as output_dir:
        config.output_dir = output_dir
        if payload["algorithm"] == "grpo":
            result = train_verified_grpo(samples, config)
        elif payload["algorithm"] == "sft":
            result = train_verified_sft(samples, config)
        elif payload["algorithm"] == "dpo":
            result = train_verified_dpo(preference_pairs, config)
        else:
            raise ValueError(f"Unsupported training algorithm: {payload['algorithm']}")
        result["model_uri"] = artifact_store.store_directory(f"models/{job_id}", output_dir)
        result.pop("output_dir", None)
    return result


def process_job(job_id: str) -> dict[str, Any]:
    """Claim and process a queued job; repeated deliveries become no-ops."""
    database_url = _database_url()
    session = get_session(database_url)
    try:
        job = session.query(JobRecord).filter_by(job_id=job_id).first()
        if not job:
            return {"job_id": job_id, "status": "missing"}
        if job.status != "queued":
            return {"job_id": job_id, "status": job.status}
        job_type = job.job_type
        payload = json.loads(job.payload_json)
        owner_id = job.owner_id
        if os.environ.get("FORGELAB_AUTH_MODE", "token").strip().lower() == "aws_alb_oidc" and not owner_id:
            error = "Job has no owner; refusing to process it in OIDC mode"
            job.status = "failed"
            job.error = error
            job.finished_at = datetime.utcnow()
            job.updated_at = datetime.utcnow()
            session.commit()
            return {"job_id": job_id, "status": "failed", "error": error}
        if job_type == "agent_run":
            payload["owner_id"] = owner_id
        now = datetime.utcnow()
        claimed = session.execute(
            update(JobRecord)
            .where(JobRecord.job_id == job_id, JobRecord.status == "queued")
            .values(status="running", attempts=JobRecord.attempts + 1, started_at=now, updated_at=now, error=None)
        )
        if cast(CursorResult[Any], claimed).rowcount != 1:
            session.rollback()
            return {"job_id": job_id, "status": "already_claimed"}
        session.commit()
    finally:
        session.close()

    try:
        if job_type == "agent_run":
            result = _execute_agent_run(payload)
        elif job_type in {"grpo_train", "sft_train", "dpo_train"}:
            result = _execute_model_training(job_id, payload, owner_id)
        else:
            raise ValueError(f"Unsupported job type: {job_type}")
    except Exception as exc:
        logger.exception("Background job %s failed", job_id)
        session = get_session(database_url)
        try:
            record = session.query(JobRecord).filter_by(job_id=job_id).first()
            if record:
                record.status = "failed"
                record.error = str(exc)
                record.finished_at = datetime.utcnow()
                record.updated_at = datetime.utcnow()
            run_query = session.query(RunRecord).filter_by(run_id=payload.get("run_id"))
            if owner_id is not None:
                run_query = run_query.filter(RunRecord.owner_id == owner_id)
            run = run_query.first()
            if run:
                run.status = "failed"
                run.error = str(exc)
                run.finished_at = datetime.utcnow()
            session.commit()
        finally:
            session.close()
        return {"job_id": job_id, "status": "failed", "error": str(exc)}

    session = get_session(database_url)
    try:
        record = session.query(JobRecord).filter_by(job_id=job_id).first()
        if record and record.status == "running":
            record.status = "succeeded"
            record.result_json = json.dumps(result)
            record.error = None
            record.finished_at = datetime.utcnow()
            record.updated_at = datetime.utcnow()
            session.commit()
    finally:
        session.close()
    return {"job_id": job_id, "status": "succeeded", "result": result}
