"""FastAPI application for ForgeLab.

Provides REST API endpoints for worlds, tasks, runs, curriculum,
experiments, and metrics. Long-running agent executions are handled by a
separate worker so the API doesn't block.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any, Literal, cast

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis import Redis
from sqlalchemy import func, text, update
from sqlalchemy.engine import CursorResult
from starlette.concurrency import run_in_threadpool

from forge import __version__
from forge.agents.mock_agent import MockAgent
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
from forge.core.schemas import (
    AgentConfig,
    RunConfig,
    RunStatus,
    TaskSpec,
    WorldSpec,
)
from forge.curriculum.selector import CurriculumSelector
from forge.db.models import (
    CurriculumRecord,
    ExperimentRecord,
    JobRecord,
    RunRecord,
    TaskRecord,
    WorldRecord,
    check_schema,
    get_configured_database_url,
    get_session,
    init_db,
)
from forge.diagnosis.classifier import FailureClassifier
from forge.experiments.manager import ExperimentConfig, ExperimentManager
from forge.runner.orchestrator import RunOrchestrator
from forge.storage.artifacts import create_artifact_store
from forge.task_factory.generator import TaskGenerator
from forge.validators.world_validator import TaskValidator, WorldValidator
from forge.world_factory.generator import WorldGenerator
from forge.world_factory.seeder import get_mutation
from forge.world_factory.templates import get_template

logger = logging.getLogger(__name__)


def _load_api_auth_token() -> str | None:
    environment = os.environ.get("FORGELAB_ENVIRONMENT", "development").strip().lower()
    token = os.environ.get("FORGELAB_API_TOKEN", "").strip()
    if not token:
        if environment not in {"development", "dev", "test"}:
            raise RuntimeError("FORGELAB_API_TOKEN must be configured outside development and test environments")
        return None
    if not token.isascii():
        raise RuntimeError("FORGELAB_API_TOKEN must contain only ASCII characters")
    if len(token) < 32:
        raise RuntimeError("FORGELAB_API_TOKEN must contain at least 32 characters")
    return token


def _load_auto_migrate() -> bool:
    environment = os.environ.get("FORGELAB_ENVIRONMENT", "development").strip().lower()
    configured = os.environ.get("FORGELAB_AUTO_MIGRATE")
    if configured is None:
        return environment in {"development", "dev", "test"}

    value = configured.strip().lower()
    if value in {"0", "false", "no", "off"}:
        return False
    if value in {"1", "true", "yes", "on"}:
        if environment not in {"development", "dev", "test"}:
            raise RuntimeError("FORGELAB_AUTO_MIGRATE cannot be enabled outside development and test environments")
        return True
    raise RuntimeError("FORGELAB_AUTO_MIGRATE must be a boolean value")


AUTH_MODE = os.environ.get("FORGELAB_AUTH_MODE", "token").strip().lower()
if AUTH_MODE not in {"token", "aws_alb_oidc"}:
    raise RuntimeError("FORGELAB_AUTH_MODE must be 'token' or 'aws_alb_oidc'")
if AUTH_MODE == "aws_alb_oidc":
    API_AUTH_TOKEN = None
    ALB_OIDC_SETTINGS: AwsAlbOidcSettings | None = load_aws_alb_oidc_settings()
    TRUSTED_ORIGINS = load_trusted_origins()
    ALLOWED_OIDC_SUBJECTS = load_allowed_oidc_subjects()
else:
    API_AUTH_TOKEN = _load_api_auth_token()
    ALB_OIDC_SETTINGS = None
    TRUSTED_ORIGINS = frozenset()
    ALLOWED_OIDC_SUBJECTS = frozenset()
AUTO_MIGRATE = _load_auto_migrate()


class AgentRunJobRequest(BaseModel):
    task_id: str = Field(min_length=1)
    agent_id: str = Field(default="mock-success", min_length=1, max_length=128)
    experiment_id: str | None = None
    max_attempts: int = Field(default=3, ge=1, le=5)


class TrainingPreferencePair(BaseModel):
    preferred_run_id: str = Field(min_length=1)
    rejected_run_id: str = Field(min_length=1)


class TrainingJobRequest(BaseModel):
    algorithm: Literal["grpo", "sft", "dpo"] = "grpo"
    run_ids: list[str] = Field(default_factory=list, max_length=1000)
    preferences: list[TrainingPreferencePair] = Field(default_factory=list, max_length=1000)
    held_out_task_ids: list[str] = Field(default_factory=list, max_length=1000)
    model_name: str | None = Field(default=None, min_length=1, max_length=256)
    model_revision: str | None = Field(default=None, min_length=1, max_length=128)
    learning_rate: float = Field(default=1e-5, gt=0, le=0.1, allow_inf_nan=False)
    max_steps: int = Field(default=10, ge=1, le=10000)
    num_generations: int = Field(default=2, ge=2, le=8)
    max_prompt_length: int = Field(default=512, ge=8, le=8192)
    max_completion_length: int = Field(default=256, ge=1, le=8192)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    max_attempts: int = Field(default=1, ge=1, le=3)


# ---------------------------------------------------------------------------
# App state
# ---------------------------------------------------------------------------

BASE_DIR = Path(os.environ.get("FORGELAB_BASE_DIR", str(Path.cwd())))
DATABASE_URL = get_configured_database_url(BASE_DIR)

# Local and test environments initialize their schema automatically. Production
# upgrades run as a separate, serialized deployment task.
if AUTO_MIGRATE:
    init_db(DATABASE_URL)
else:
    logger.info("Automatic database migrations are disabled; run the migration release task before serving traffic")

# Component instances
artifact_store = create_artifact_store(BASE_DIR)
world_generator = WorldGenerator(output_dir=str(BASE_DIR / "worlds"), artifact_store=artifact_store)
task_generator = TaskGenerator()
world_validator = WorldValidator()
task_validator = TaskValidator()
orchestrator = RunOrchestrator(artifacts_dir=str(BASE_DIR / "runs"), artifact_store=artifact_store)
classifier = FailureClassifier()
curriculum_selector = CurriculumSelector()
_owner_curriculum_selectors: dict[str, CurriculumSelector] = {}
_curriculum_selector_lock = Lock()
experiment_manager = ExperimentManager()

app = FastAPI(
    title="ForgeLab",
    description="Generate coding tasks and evaluate agents.",
    version=__version__,
)


@app.middleware("http")
async def require_api_authentication(request: Request, call_next):
    if request.url.path in {"/health", "/ready"} or request.method == "OPTIONS":
        return await call_next(request)

    if AUTH_MODE == "aws_alb_oidc":
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = normalize_trusted_origin(request.headers.get("origin", ""))
            if origin not in TRUSTED_ORIGINS:
                return JSONResponse(status_code=403, content={"detail": "Request origin is not allowed"})
        oidc_token = request.headers.get("x-amzn-oidc-data", "")
        if not oidc_token or ALB_OIDC_SETTINGS is None:
            return JSONResponse(status_code=401, content={"detail": "Authentication required"})
        try:
            claims = await run_in_threadpool(verify_aws_alb_oidc_token, oidc_token, ALB_OIDC_SETTINGS)
        except InvalidAwsAlbTokenError:
            return JSONResponse(status_code=401, content={"detail": "Authentication required"})
        except AwsAlbKeyUnavailableError:
            return JSONResponse(status_code=503, content={"detail": "Authentication verification unavailable"})
        if claims["sub"] not in ALLOWED_OIDC_SUBJECTS:
            return JSONResponse(status_code=403, content={"detail": "Access denied"})
        request.state.authenticated_user = claims
        request.state.user_id = claims["sub"]
        return await call_next(request)

    api_token = API_AUTH_TOKEN
    if api_token is None:
        return await call_next(request)
    authorization = request.headers.get("authorization", "")
    scheme, separator, supplied_token = authorization.partition(" ")
    valid_token = separator and scheme.lower() == "bearer" and supplied_token and supplied_token.isascii()
    valid_token = bool(
        valid_token and supplied_token == supplied_token.strip() and hmac.compare_digest(supplied_token, api_token)
    )
    if not valid_token:
        return JSONResponse(
            status_code=401,
            content={"detail": "Authentication required"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.user_id = "token"
    return await call_next(request)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@app.get("/health")
async def health():
    return {"status": "ok", "version": __version__}


@app.get("/ready")
def readiness() -> JSONResponse:
    checks: dict[str, str] = {}

    try:
        session = get_session(DATABASE_URL)
        try:
            session.execute(text("SELECT 1"))
        finally:
            session.close()
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "error"

    try:
        schema = check_schema(DATABASE_URL)
        checks["schema"] = "ok" if schema["up_to_date"] else "error"
    except Exception:
        checks["schema"] = "error"

    redis_url = os.environ.get("FORGELAB_REDIS_URL") or os.environ.get("FORGELAB_DEMO_REDIS_URL")
    if redis_url:
        redis_client = None
        try:
            redis_client = Redis.from_url(redis_url, socket_connect_timeout=1, socket_timeout=1)
            redis_client.ping()
            checks["queue"] = "ok"
        except Exception:
            checks["queue"] = "error"
        finally:
            if redis_client is not None:
                try:
                    redis_client.close()
                except Exception:
                    checks["queue"] = "error"
    else:
        environment = os.environ.get("FORGELAB_ENVIRONMENT", "development").strip().lower()
        checks["queue"] = "not_configured" if environment in {"development", "dev", "test"} else "error"

    try:
        artifact_store.check_readiness()
        checks["artifacts"] = "ok"
    except Exception:
        checks["artifacts"] = "error"

    ready = all(status != "error" for status in checks.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "not_ready", "version": __version__, "checks": checks},
    )


def _world_spec_from_record(record: WorldRecord) -> WorldSpec:
    metadata = json.loads(record.metadata_json) if record.metadata_json else {}
    metadata["world_dir"] = record.world_dir or metadata.get("world_dir", "")
    return WorldSpec(
        world_id=record.world_id,
        world_type=record.world_type,
        template_name=record.template_name,
        template_version=record.template_version,
        mutation_id=record.mutation_id,
        seed=record.seed,
        metadata=metadata,
    )


def _current_owner_id(request: Request) -> str | None:
    if AUTH_MODE != "aws_alb_oidc":
        return None
    owner_id = getattr(request.state, "user_id", None)
    if not isinstance(owner_id, str) or not owner_id:
        raise HTTPException(status_code=401, detail="Authentication required")
    return owner_id


def _scope_to_owner(query, model: Any, owner_id: str | None):
    if owner_id is not None:
        return query.filter(model.owner_id == owner_id)
    return query


def _owned_record(session, model: Any, field: str, value: str, owner_id: str | None):
    query = session.query(model).filter(getattr(model, field) == value)
    return _scope_to_owner(query, model, owner_id).first()


def _update_curriculum(result: Any, owner_id: str | None):
    with _curriculum_selector_lock:
        if owner_id is None:
            selector = curriculum_selector
        else:
            selector = _owner_curriculum_selectors.setdefault(owner_id, CurriculumSelector())
        selector.update(result)
        return selector.get_state(), selector.get_history()


def _submit_agent_run_job(request: AgentRunJobRequest, owner_id: str | None = None) -> dict[str, str]:
    session = get_session(DATABASE_URL)
    try:
        task_record = _owned_record(session, TaskRecord, "task_id", request.task_id, owner_id)
        if not task_record:
            raise HTTPException(status_code=404, detail=f"Task {request.task_id} not found")
        world_record = _owned_record(session, WorldRecord, "world_id", task_record.world_id, owner_id)
        if not world_record:
            raise HTTPException(status_code=404, detail=f"World {task_record.world_id} not found")
        if request.experiment_id and not _owned_record(
            session, ExperimentRecord, "experiment_id", request.experiment_id, owner_id
        ):
            raise HTTPException(status_code=404, detail=f"Experiment {request.experiment_id} not found")

        job_id = f"job-{uuid.uuid4().hex[:12]}"
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        queue_job_id = f"{job_id}-attempt-1"
        payload = {
            "run_id": run_id,
            "task_id": request.task_id,
            "agent_id": request.agent_id,
            "experiment_id": request.experiment_id,
        }
        session.add(
            RunRecord(
                run_id=run_id,
                task_id=request.task_id,
                agent_id=request.agent_id,
                experiment_id=request.experiment_id,
                status=RunStatus.PENDING.value,
                owner_id=owner_id,
            )
        )
        session.add(
            JobRecord(
                job_id=job_id,
                job_type="agent_run",
                status="queued",
                payload_json=json.dumps(payload),
                max_attempts=request.max_attempts,
                queue_job_id=queue_job_id,
                owner_id=owner_id,
            )
        )
        session.commit()
    finally:
        session.close()

    try:
        from forge.jobs.queue import enqueue_job

        enqueue_job(job_id, 1, "agent_run")
    except Exception as exc:
        session = get_session(DATABASE_URL)
        try:
            job = session.query(JobRecord).filter_by(job_id=job_id).first()
            if job:
                job.status = "failed"
                job.error = f"Queue dispatch failed ({type(exc).__name__})"
                job.finished_at = datetime.utcnow()
                job.updated_at = datetime.utcnow()
            run = session.query(RunRecord).filter_by(run_id=run_id).first()
            if run:
                run.status = RunStatus.FAILED.value
                run.error = "Queue dispatch failed"
                run.finished_at = datetime.utcnow()
            session.commit()
        finally:
            session.close()
        logger.exception("Could not dispatch job %s", job_id)
        raise HTTPException(status_code=503, detail=f"Job {job_id} could not be queued") from exc

    return {"job_id": job_id, "run_id": run_id, "status": "queued"}


def _verified_grpo_samples(session, run_ids: list[str], held_out_task_ids: list[str], owner_id: str | None = None):
    from forge.training.data import prepare_verified_grpo_samples

    query = (
        session.query(RunRecord, TaskRecord)
        .join(TaskRecord, RunRecord.task_id == TaskRecord.task_id)
        .filter(
            RunRecord.passed == 1,
            RunRecord.verification_json.isnot(None),
            RunRecord.trajectory_json.isnot(None),
        )
    )
    if run_ids:
        query = query.filter(RunRecord.run_id.in_(run_ids))
    if owner_id is not None:
        query = query.filter(RunRecord.owner_id == owner_id, TaskRecord.owner_id == owner_id)
    query = query.order_by(RunRecord.run_id)
    return prepare_verified_grpo_samples(query.all(), held_out_task_ids=set(held_out_task_ids))


def _verified_dpo_pairs(
    session,
    preferences: list[TrainingPreferencePair],
    held_out_task_ids: list[str],
    owner_id: str | None = None,
):
    from forge.training.data import prepare_verified_dpo_pairs

    run_ids = {run_id for pair in preferences for run_id in (pair.preferred_run_id, pair.rejected_run_id)}
    query = (
        session.query(RunRecord, TaskRecord)
        .join(TaskRecord, RunRecord.task_id == TaskRecord.task_id)
        .filter(
            RunRecord.run_id.in_(run_ids),
            RunRecord.passed == 1,
            RunRecord.verification_json.isnot(None),
            RunRecord.trajectory_json.isnot(None),
        )
        .order_by(RunRecord.run_id)
    )
    if owner_id is not None:
        query = query.filter(RunRecord.owner_id == owner_id, TaskRecord.owner_id == owner_id)
    records = query.all()
    pairs = prepare_verified_dpo_pairs(
        records,
        [pair.model_dump() for pair in preferences],
        held_out_task_ids=set(held_out_task_ids),
    )
    if len(pairs) != len(preferences):
        raise HTTPException(
            status_code=422,
            detail="Each DPO preference must pair distinct verified, non-held-out runs for the same task",
        )
    return pairs


# ---------------------------------------------------------------------------
# Worlds
# ---------------------------------------------------------------------------


@app.get("/api/v1/worlds")
async def list_worlds(owner_id: str | None = Depends(_current_owner_id)):
    """List all generated worlds."""
    session = get_session(DATABASE_URL)
    try:
        records = _scope_to_owner(session.query(WorldRecord), WorldRecord, owner_id).all()
        return [r.to_dict() for r in records]
    finally:
        session.close()


@app.post("/api/v1/worlds/generate")
async def generate_world(
    template_name: str = "task_manager_api",
    mutation_id: str = "pagination_boundary",
    seed: int | None = None,
    owner_id: str | None = Depends(_current_owner_id),
):
    """Generate a new world from a template with a bug mutation."""
    if get_template(template_name) is None:
        raise HTTPException(status_code=422, detail="Unknown template")
    if get_mutation(mutation_id) is None:
        raise HTTPException(status_code=422, detail="Unknown mutation")

    try:
        spec = world_generator.generate(
            template_name=template_name,
            mutation_id=mutation_id,
            seed=seed or int(uuid.uuid4().node) % 10000,
        )
        # Store in database
        session = get_session(DATABASE_URL)
        try:
            record = WorldRecord(
                world_id=spec.world_id,
                world_type=spec.world_type,
                template_name=spec.template_name,
                template_version=spec.template_version,
                mutation_id=spec.mutation_id,
                seed=spec.seed,
                world_dir=spec.metadata.get("world_dir", ""),
                initial_commit=spec.metadata.get("initial_commit", ""),
                manifest=json.dumps(spec.metadata.get("manifest", {})),
                metadata_json=json.dumps(spec.metadata),
                owner_id=owner_id,
            )
            session.add(record)
            session.commit()
        finally:
            session.close()
        return spec.to_dict()
    except Exception as exc:
        logger.exception("World generation failed")
        raise HTTPException(status_code=500, detail="World generation failed") from exc


@app.get("/api/v1/worlds/{world_id}")
async def get_world(world_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get a world by ID."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, WorldRecord, "world_id", world_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"World {world_id} not found")
        return record.to_dict()
    finally:
        session.close()


@app.post("/api/v1/worlds/{world_id}/validate")
async def validate_world(world_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Validate a generated world."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, WorldRecord, "world_id", world_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"World {world_id} not found")
        world_spec = _world_spec_from_record(record)
        artifact_key = world_spec.metadata.get("world_artifact_key")
        if artifact_key:
            with tempfile.TemporaryDirectory(prefix="forgelab-world-validation-") as temp_dir:
                world_spec.metadata["world_dir"] = str(
                    artifact_store.materialize_directory(artifact_key, Path(temp_dir) / "world")
                )
                status, issues = world_validator.validate(world_spec)
        else:
            status, issues = world_validator.validate(world_spec)
        return {"status": status.value, "issues": issues, "valid": status.value == "valid"}
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@app.get("/api/v1/tasks")
async def list_tasks(
    validated_only: bool = Query(False, description="Only return validated tasks"),
    owner_id: str | None = Depends(_current_owner_id),
):
    """List all tasks."""
    session = get_session(DATABASE_URL)
    try:
        query = _scope_to_owner(session.query(TaskRecord), TaskRecord, owner_id)
        if validated_only:
            query = query.filter_by(validated=1)
        records = query.all()
        return [r.to_dict() for r in records]
    finally:
        session.close()


@app.post("/api/v1/tasks/generate")
async def generate_task(
    world_id: str,
    task_id: str | None = None,
    owner_id: str | None = Depends(_current_owner_id),
):
    """Generate a task for a world."""
    session = get_session(DATABASE_URL)
    try:
        world_record = _owned_record(session, WorldRecord, "world_id", world_id, owner_id)
        if not world_record:
            raise HTTPException(status_code=404, detail=f"World {world_id} not found")
        # Build WorldSpec from record
        world_spec = _world_spec_from_record(world_record)
        task = task_generator.generate_from_world(world_spec, task_id=task_id)
        # Store in database
        record = TaskRecord(
            task_id=task.task_id,
            world_id=task.world_id,
            schema_version=task.schema_version,
            category=task.category.value if hasattr(task.category, "value") else str(task.category),
            description=task.description,
            constraints_json=json.dumps(task.constraints),
            verification_method=task.verification_method,
            difficulty_level=task.difficulty_level,
            capabilities_json=json.dumps(task.capabilities),
            metadata_json=json.dumps(task.to_dict()),
            owner_id=owner_id,
        )
        session.add(record)
        session.commit()
        return task.to_dict()
    finally:
        session.close()


@app.get("/api/v1/tasks/{task_id}")
async def get_task(task_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get a task by ID."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, TaskRecord, "task_id", task_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
        return record.to_dict()
    finally:
        session.close()


@app.post("/api/v1/tasks/{task_id}/validate")
async def validate_task(task_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Validate a task specification."""
    session = get_session(DATABASE_URL)
    try:
        task_record = _owned_record(session, TaskRecord, "task_id", task_id, owner_id)
        if not task_record:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
        world_record = _owned_record(session, WorldRecord, "world_id", task_record.world_id, owner_id)
        if not world_record:
            raise HTTPException(status_code=404, detail=f"World {task_record.world_id} not found")
        # Reconstruct objects
        task_data = json.loads(task_record.metadata_json) if task_record.metadata_json else {}
        task = TaskSpec.from_dict(task_data)
        world_spec = WorldSpec(
            world_id=world_record.world_id,
            world_type=world_record.world_type,
            template_name=world_record.template_name,
            template_version=world_record.template_version,
            mutation_id=world_record.mutation_id,
            seed=world_record.seed,
            metadata={"world_dir": world_record.world_dir},
        )
        status, issues = task_validator.validate(task, world_spec)
        result = {"status": status.value, "issues": issues, "valid": status.value == "valid"}
        if result["valid"]:
            task_record.validated = 1
            task_record.validation_notes = json.dumps(result)
            session.commit()
        return result
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


@app.get("/api/v1/agents")
async def list_agents():
    """List available agents."""
    return [
        {"agent_id": "mock-success", "name": "MockAgent (Success)", "type": "mock", "scenario": "success"},
        {"agent_id": "mock-partial", "name": "MockAgent (Partial)", "type": "mock", "scenario": "partial"},
        {"agent_id": "mock-failure", "name": "MockAgent (Failure)", "type": "mock", "scenario": "failure"},
        {"agent_id": "mock-no-change", "name": "MockAgent (No Change)", "type": "mock", "scenario": "no_change"},
    ]


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


@app.post("/api/v1/training/jobs")
async def create_training_job(
    request: TrainingJobRequest,
    owner_id: str | None = Depends(_current_owner_id),
):
    """Queue GRPO/SFT training or DPO from verified ForgeLab runs."""
    session = get_session(DATABASE_URL)
    try:
        if request.algorithm == "dpo":
            if request.run_ids or not request.preferences:
                raise HTTPException(status_code=422, detail="DPO requires preferences and does not accept run_ids")
            preference_pairs = _verified_dpo_pairs(session, request.preferences, request.held_out_task_ids, owner_id)
            selected_run_ids = sorted(
                {run_id for pair in preference_pairs for run_id in (pair["preferred_run_id"], pair["rejected_run_id"])}
            )
        else:
            if request.preferences:
                raise HTTPException(status_code=422, detail="Preference pairs are only valid for DPO")
            samples = _verified_grpo_samples(session, request.run_ids, request.held_out_task_ids, owner_id)
            minimum_samples = request.num_generations if request.algorithm == "grpo" else 1
            if len(samples) < minimum_samples:
                raise HTTPException(
                    status_code=422,
                    detail="Not enough verified training samples after excluding failed and held-out runs",
                )
            selected_run_ids = [sample["run_id"] for sample in samples]
            preference_pairs = []
        job_id = f"job-{uuid.uuid4().hex[:12]}"
        queue_job_id = f"{job_id}-attempt-1"
        job_type = f"{request.algorithm}_train"
        payload = {
            "algorithm": request.algorithm,
            "run_ids": selected_run_ids,
            "preference_pairs": preference_pairs,
            "held_out_task_ids": request.held_out_task_ids,
            "model_name": request.model_name
            or os.environ.get("FORGELAB_TRAINING_MODEL", "HuggingFaceTB/SmolLM2-135M-Instruct"),
            "model_revision": request.model_revision or os.environ.get("FORGELAB_TRAINING_MODEL_REVISION"),
            "learning_rate": request.learning_rate,
            "max_steps": request.max_steps,
            "num_generations": request.num_generations,
            "max_prompt_length": request.max_prompt_length,
            "max_completion_length": request.max_completion_length,
            "seed": request.seed,
        }
        session.add(
            JobRecord(
                job_id=job_id,
                job_type=job_type,
                status="queued",
                payload_json=json.dumps(payload),
                max_attempts=request.max_attempts,
                queue_job_id=queue_job_id,
                owner_id=owner_id,
            )
        )
        session.commit()
    finally:
        session.close()

    try:
        from forge.jobs.queue import enqueue_job

        enqueue_job(job_id, 1, job_type)
    except Exception as exc:
        session = get_session(DATABASE_URL)
        try:
            record = session.query(JobRecord).filter_by(job_id=job_id).first()
            if record:
                record.status = "failed"
                record.error = f"Queue dispatch failed ({type(exc).__name__})"
                record.finished_at = datetime.utcnow()
                record.updated_at = datetime.utcnow()
            session.commit()
        finally:
            session.close()
        raise HTTPException(status_code=503, detail=f"Job {job_id} could not be queued") from exc

    return {"job_id": job_id, "status": "queued", "algorithm": request.algorithm, "run_ids": selected_run_ids}


@app.post("/api/v1/jobs")
async def create_job(
    request: AgentRunJobRequest,
    owner_id: str | None = Depends(_current_owner_id),
):
    """Queue an agent run and return its durable job identifier."""
    return _submit_agent_run_job(request, owner_id)


@app.get("/api/v1/jobs")
async def list_jobs(
    status: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    owner_id: str | None = Depends(_current_owner_id),
):
    """List background jobs, optionally filtered by lifecycle state."""
    session = get_session(DATABASE_URL)
    try:
        query = _scope_to_owner(session.query(JobRecord), JobRecord, owner_id)
        if status:
            query = query.filter_by(status=status)
        records = query.order_by(JobRecord.created_at.desc()).limit(limit).all()
        return [record.to_dict() for record in records]
    finally:
        session.close()


@app.get("/api/v1/jobs/summary")
async def summarize_jobs(owner_id: str | None = Depends(_current_owner_id)):
    """Return owner-scoped job health counts without exposing job payloads."""
    session = get_session(DATABASE_URL)
    now = datetime.utcnow()
    try:
        status_rows = (
            _scope_to_owner(session.query(JobRecord.status, func.count()), JobRecord, owner_id)
            .group_by(JobRecord.status)
            .all()
        )
        counts_by_status = {status: int(count) for status, count in status_rows}

        type_status_rows = (
            _scope_to_owner(session.query(JobRecord.job_type, JobRecord.status, func.count()), JobRecord, owner_id)
            .group_by(JobRecord.job_type, JobRecord.status)
            .all()
        )
        counts_by_type_and_status: dict[str, dict[str, int]] = {}
        for job_type, status, count in type_status_rows:
            counts_by_type_and_status.setdefault(job_type, {})[status] = int(count)

        queued_query = _scope_to_owner(
            session.query(func.min(JobRecord.updated_at)).filter(JobRecord.status == "queued"), JobRecord, owner_id
        )
        oldest_queued_at = queued_query.scalar()
        running_query = _scope_to_owner(
            session.query(func.min(JobRecord.started_at)).filter(JobRecord.status == "running"), JobRecord, owner_id
        )
        oldest_running_started_at = running_query.scalar()
        failed_last_hour_query = _scope_to_owner(
            session.query(JobRecord).filter(
                JobRecord.status == "failed",
                JobRecord.updated_at >= now - timedelta(hours=1),
            ),
            JobRecord,
            owner_id,
        )

        return {
            "total": sum(counts_by_status.values()),
            "counts_by_status": counts_by_status,
            "counts_by_type_and_status": counts_by_type_and_status,
            "failed_last_hour": failed_last_hour_query.count(),
            "oldest_queued_at": oldest_queued_at.isoformat() if oldest_queued_at else None,
            "oldest_queued_age_seconds": (
                max(0, int((now - oldest_queued_at).total_seconds())) if oldest_queued_at else None
            ),
            "oldest_running_started_at": (oldest_running_started_at.isoformat() if oldest_running_started_at else None),
            "oldest_running_age_seconds": (
                max(0, int((now - oldest_running_started_at).total_seconds())) if oldest_running_started_at else None
            ),
        }
    finally:
        session.close()


@app.get("/api/v1/jobs/{job_id}")
async def get_job(job_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get a job's durable state and result."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, JobRecord, "job_id", job_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
        return record.to_dict()
    finally:
        session.close()


@app.post("/api/v1/jobs/{job_id}/retry")
async def retry_job(job_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Queue another attempt for a failed job if its retry budget remains."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, JobRecord, "job_id", job_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
        if record.status != "failed":
            raise HTTPException(status_code=409, detail="Only failed jobs can be retried")
        if record.attempts >= record.max_attempts:
            raise HTTPException(status_code=409, detail="Job retry limit reached")
        attempt = record.attempts + 1
        job_type = record.job_type
        queue_job_id = f"{job_id}-attempt-{attempt}"
        claimed = session.execute(
            update(JobRecord)
            .where(
                JobRecord.job_id == job_id,
                JobRecord.status == "failed",
                JobRecord.attempts < JobRecord.max_attempts,
                *((JobRecord.owner_id == owner_id,) if owner_id is not None else ()),
            )
            .values(
                status="queued",
                error=None,
                finished_at=None,
                updated_at=datetime.utcnow(),
                queue_job_id=queue_job_id,
            )
        )
        if cast(CursorResult[Any], claimed).rowcount != 1:
            raise HTTPException(status_code=409, detail="Job state changed; refresh and try again")
        payload = json.loads(record.payload_json)
        session.commit()
    finally:
        session.close()

    try:
        from forge.jobs.queue import enqueue_job

        enqueue_job(job_id, attempt, job_type)
    except Exception as exc:
        session = get_session(DATABASE_URL)
        try:
            record = session.query(JobRecord).filter_by(job_id=job_id).first()
            if record and record.queue_job_id == queue_job_id:
                record.status = "failed"
                record.error = f"Queue dispatch failed ({type(exc).__name__})"
                record.finished_at = datetime.utcnow()
                record.updated_at = datetime.utcnow()
            run = session.query(RunRecord).filter_by(run_id=payload.get("run_id")).first()
            if run:
                run.status = RunStatus.FAILED.value
                run.error = "Queue dispatch failed"
                run.finished_at = datetime.utcnow()
            session.commit()
        finally:
            session.close()
        raise HTTPException(status_code=503, detail=f"Job {job_id} could not be queued") from exc

    return {"job_id": job_id, "status": "queued", "attempt": attempt}


@app.post("/api/v1/runs")
async def create_run(
    task_id: str,
    background_tasks: BackgroundTasks,
    agent_id: str = "mock-success",
    experiment_id: str | None = None,
    owner_id: str | None = Depends(_current_owner_id),
):
    """Create and start a new agent run."""
    redis_url = os.environ.get("FORGELAB_REDIS_URL") or os.environ.get("FORGELAB_DEMO_REDIS_URL")
    if redis_url:
        return _submit_agent_run_job(
            AgentRunJobRequest(task_id=task_id, agent_id=agent_id, experiment_id=experiment_id), owner_id
        )
    environment = os.environ.get("FORGELAB_ENVIRONMENT", "development").strip().lower()
    if environment not in {"development", "dev", "test"}:
        raise HTTPException(status_code=503, detail="Background job queue is not configured")

    session = get_session(DATABASE_URL)
    try:
        task_record = _owned_record(session, TaskRecord, "task_id", task_id, owner_id)
        if not task_record:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
        world_record = _owned_record(session, WorldRecord, "world_id", task_record.world_id, owner_id)
        if not world_record:
            raise HTTPException(status_code=404, detail=f"World {task_record.world_id} not found")
        if experiment_id and not _owned_record(session, ExperimentRecord, "experiment_id", experiment_id, owner_id):
            raise HTTPException(status_code=404, detail=f"Experiment {experiment_id} not found")
    finally:
        session.close()

    # Create run ID
    run_id = f"run-{uuid.uuid4().hex[:12]}"

    # Determine agent scenario
    scenario = "success"
    if "partial" in agent_id:
        scenario = "partial"
    elif "failure" in agent_id:
        scenario = "failure"
    elif "no-change" in agent_id or "no_change" in agent_id:
        scenario = "no_change"

    # Build objects
    world_spec = _world_spec_from_record(world_record)
    task_data = json.loads(task_record.metadata_json) if task_record.metadata_json else {}
    task_spec = TaskSpec.from_dict(task_data)
    agent = MockAgent(
        config=AgentConfig(agent_id=agent_id, agent_type="mock"),
        scenario=scenario,
    )
    run_config = RunConfig(
        run_id=run_id,
        task_id=task_id,
        agent_id=agent_id,
        experiment_id=experiment_id,
    )

    # Store pending run
    session = get_session(DATABASE_URL)
    try:
        record = RunRecord(
            run_id=run_id,
            task_id=task_id,
            agent_id=agent_id,
            experiment_id=experiment_id,
            status="running",
            started_at=datetime.utcnow(),
            owner_id=owner_id,
        )
        session.add(record)
        session.commit()
    finally:
        session.close()

    # Run in background
    if background_tasks:
        background_tasks.add_task(_execute_run, run_id, task_spec, world_spec, agent, run_config)
    else:
        # Synchronous execution for testing
        _execute_run(run_id, task_spec, world_spec, agent, run_config)

    return {"run_id": run_id, "status": "running"}


def _execute_run(run_id: str, task_spec: TaskSpec, world_spec: WorldSpec, agent: MockAgent, run_config: RunConfig):
    """Execute a run and store the result."""
    try:
        result = orchestrator.run(task_spec, world_spec, agent, run_config)

        # Store result
        session = get_session(DATABASE_URL)
        try:
            record = session.query(RunRecord).filter_by(run_id=run_id).first()
            if record:
                record.status = result.status.value if isinstance(result.status, RunStatus) else result.status
                record.trajectory_json = json.dumps(result.trajectory.to_dict()) if result.trajectory else None
                record.verification_json = json.dumps(result.verification.to_dict()) if result.verification else None
                record.diagnosis_json = json.dumps(result.diagnosis.to_dict()) if result.diagnosis else None
                record.finished_at = datetime.utcnow()
                record.duration_seconds = result.duration_seconds
                record.agent_believes_success = 1 if result.agent_believes_success else 0
                record.passed = 1 if result.passed else 0
                record.error = result.error
                record.step_count = result.step_count or (len(result.trajectory.steps) if result.trajectory else 0)
                record.metadata_json = json.dumps(result.metadata)
                owner_id = record.owner_id
                session.commit()

                # Update adaptive curriculum state and persist snapshot
                state, selected_tasks = _update_curriculum(result, owner_id)
                existing_cur = (
                    _scope_to_owner(session.query(CurriculumRecord), CurriculumRecord, owner_id)
                    .order_by(CurriculumRecord.updated_at.desc())
                    .first()
                )
                task_pool = (
                    json.loads(existing_cur.task_pool_json) if existing_cur and existing_cur.task_pool_json else []
                )
                if task_spec.task_id and task_spec.task_id not in task_pool:
                    task_pool.append(task_spec.task_id)
                next_gen = (existing_cur.generation + 1) if existing_cur else 1
                cur_record = CurriculumRecord(
                    curriculum_id=f"cur-{uuid.uuid4().hex[:12]}",
                    strategy=state.strategy.value if hasattr(state.strategy, "value") else str(state.strategy),
                    capability_scores_json=json.dumps(state.capability_scores),
                    task_pool_json=json.dumps(task_pool),
                    selected_tasks_json=json.dumps(selected_tasks),
                    generation=next_gen,
                    owner_id=owner_id,
                    updated_at=datetime.utcnow(),
                )
                session.add(cur_record)
                session.commit()
        finally:
            session.close()
    except Exception as e:
        logger.error(f"Run {run_id} failed: {e}")
        session = get_session(DATABASE_URL)
        try:
            record = session.query(RunRecord).filter_by(run_id=run_id).first()
            if record:
                record.status = "failed"
                record.error = str(e)
                record.finished_at = datetime.utcnow()
                session.commit()
        finally:
            session.close()


@app.get("/api/v1/runs")
async def list_runs(
    status: str | None = None,
    agent_id: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    owner_id: str | None = Depends(_current_owner_id),
):
    """List all runs with optional filters."""
    session = get_session(DATABASE_URL)
    try:
        query = _scope_to_owner(session.query(RunRecord), RunRecord, owner_id)
        if status:
            query = query.filter_by(status=status)
        if agent_id:
            query = query.filter_by(agent_id=agent_id)
        records = query.order_by(RunRecord.started_at.desc()).limit(limit).all()
        return [r.to_dict() for r in records]
    finally:
        session.close()


@app.get("/api/v1/runs/{run_id}")
async def get_run(run_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get a run by ID."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, RunRecord, "run_id", run_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        return record.to_dict()
    finally:
        session.close()


@app.get("/api/v1/runs/{run_id}/trajectory")
async def get_trajectory(run_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get the trajectory for a run."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, RunRecord, "run_id", run_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        if not record.trajectory_json:
            raise HTTPException(status_code=404, detail="No trajectory found")
        return json.loads(record.trajectory_json)
    finally:
        session.close()


@app.get("/api/v1/runs/{run_id}/diagnosis")
async def get_diagnosis(run_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get the failure diagnosis for a run."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, RunRecord, "run_id", run_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        if not record.diagnosis_json:
            raise HTTPException(status_code=404, detail="No diagnosis found")
        return json.loads(record.diagnosis_json)
    finally:
        session.close()


@app.get("/api/v1/runs/{run_id}/verification")
async def get_verification(run_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get the verification result for a run."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, RunRecord, "run_id", run_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        if not record.verification_json:
            raise HTTPException(status_code=404, detail="No verification found")
        return json.loads(record.verification_json)
    finally:
        session.close()


@app.get("/api/v1/runs/{run_id}/status")
async def get_run_status(run_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get the current status of a run for real-time polling.

    Returns minimal status info suitable for frequent polling.
    """
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, RunRecord, "run_id", run_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        return {
            "run_id": record.run_id,
            "status": record.status,
            "passed": bool(record.passed) if record.status in ("completed", "failed") else None,
            "step_count": record.step_count,
            "duration_seconds": record.duration_seconds,
            "started_at": record.started_at.isoformat() if record.started_at else None,
            "finished_at": record.finished_at.isoformat() if record.finished_at else None,
        }
    finally:
        session.close()


@app.get("/api/v1/runs/{run_id}/diff")
async def get_run_diff(run_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get the code diff for a run, showing agent workspace changes.

    Compares the original world code with the agent's modified workspace.
    """
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, RunRecord, "run_id", run_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

        # Get trajectory to extract file changes
        if not record.trajectory_json:
            return {"files": [], "total_added": 0, "total_removed": 0, "files_changed": 0}

        trajectory = json.loads(record.trajectory_json)
        steps = trajectory.get("steps", [])

        # Extract file reads and writes from trajectory
        file_states: dict[str, dict[str, str]] = {}  # filename -> {original, modified}
        for step in steps:
            tool = step.get("tool_name", "")
            args = step.get("tool_arguments", {})
            result = step.get("tool_result", "")

            if tool == "read_file" and (args.get("file_path") or args.get("path")):
                fname = args.get("file_path") or args.get("path")
                if fname not in file_states:
                    file_states[fname] = {}
                if "original" not in file_states[fname] and isinstance(result, str):
                    file_states[fname]["original"] = result

            elif tool == "write_file" and (args.get("file_path") or args.get("path")):
                fname = args.get("file_path") or args.get("path")
                content = args.get("content", "")
                if fname not in file_states:
                    file_states[fname] = {}
                file_states[fname]["modified"] = content

        # Compute diffs
        from forge.evaluation.diff_viewer import DiffViewer

        viewer = DiffViewer()
        files_diff = []
        total_added = 0
        total_removed = 0
        files_changed = 0

        for fname, states in file_states.items():
            original = states.get("original", "")
            modified = states.get("modified", "")
            if original and modified and original != modified:
                file_diff = viewer.diff_content(fname, original, modified)
                if file_diff.changed:
                    files_changed += 1
                    total_added += file_diff.added_count
                    total_removed += file_diff.removed_count
                    files_diff.append(
                        {
                            "filename": file_diff.filename,
                            "added": file_diff.added_count,
                            "removed": file_diff.removed_count,
                            "hunks": [
                                {
                                    "added_lines": h.added_lines,
                                    "removed_lines": h.removed_lines,
                                    "start_line": h.start_line,
                                }
                                for h in file_diff.hunks
                            ],
                        }
                    )

        return {
            "files": files_diff,
            "total_added": total_added,
            "total_removed": total_removed,
            "files_changed": files_changed,
        }
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Curriculum
# ---------------------------------------------------------------------------


@app.get("/api/v1/curriculum")
async def get_curriculum(owner_id: str | None = Depends(_current_owner_id)):
    """Get the current curriculum state."""
    session = get_session(DATABASE_URL)
    try:
        records = (
            _scope_to_owner(session.query(CurriculumRecord), CurriculumRecord, owner_id)
            .order_by(CurriculumRecord.updated_at.desc())
            .all()
        )
        if not records:
            return {
                "curriculum_id": "default",
                "strategy": "static",
                "capability_scores": {},
                "task_pool": [],
                "selected_tasks": [],
                "generation": 0,
            }
        return records[0].to_dict()
    finally:
        session.close()


@app.get("/api/v1/curriculum/history")
async def get_curriculum_history(
    limit: int = Query(50, ge=1, le=500),
    owner_id: str | None = Depends(_current_owner_id),
):
    """Get curriculum history."""
    session = get_session(DATABASE_URL)
    try:
        records = (
            _scope_to_owner(session.query(CurriculumRecord), CurriculumRecord, owner_id)
            .order_by(CurriculumRecord.updated_at.desc())
            .limit(limit)
            .all()
        )
        return [r.to_dict() for r in records]
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Experiments
# ---------------------------------------------------------------------------


@app.post("/api/v1/experiments")
async def create_experiment(
    name: str,
    description: str = "",
    hypothesis: str = "",
    config: dict[str, Any] | None = None,
    owner_id: str | None = Depends(_current_owner_id),
):
    """Create a new experiment."""
    exp_id = f"exp-{uuid.uuid4().hex[:12]}"
    exp_config = ExperimentConfig(
        experiment_id=exp_id,
        name=name,
        description=description,
        hypothesis=hypothesis,
        metadata=config or {},
    )
    experiment_manager.create_experiment(exp_config)
    # Store in database
    session = get_session(DATABASE_URL)
    try:
        record = ExperimentRecord(
            experiment_id=exp_id,
            name=name,
            description=description,
            hypothesis=hypothesis,
            config_json=json.dumps(config or {}),
            started_at=datetime.utcnow(),
            owner_id=owner_id,
        )
        session.add(record)
        session.commit()
    finally:
        session.close()
    return {"experiment_id": exp_id, "name": name, "status": "created"}


@app.get("/api/v1/experiments")
async def list_experiments(owner_id: str | None = Depends(_current_owner_id)):
    """List all experiments."""
    session = get_session(DATABASE_URL)
    try:
        records = _scope_to_owner(session.query(ExperimentRecord), ExperimentRecord, owner_id).all()
        return [r.to_dict() for r in records]
    finally:
        session.close()


@app.get("/api/v1/experiments/{experiment_id}")
async def get_experiment(experiment_id: str, owner_id: str | None = Depends(_current_owner_id)):
    """Get an experiment by ID."""
    session = get_session(DATABASE_URL)
    try:
        record = _owned_record(session, ExperimentRecord, "experiment_id", experiment_id, owner_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Experiment {experiment_id} not found")
        return record.to_dict()
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@app.get("/api/v1/metrics/overview")
async def get_metrics_overview(owner_id: str | None = Depends(_current_owner_id)):
    """Get overview metrics."""
    session = get_session(DATABASE_URL)
    try:
        worlds = _scope_to_owner(session.query(WorldRecord), WorldRecord, owner_id)
        tasks = _scope_to_owner(session.query(TaskRecord), TaskRecord, owner_id)
        runs = _scope_to_owner(session.query(RunRecord), RunRecord, owner_id)
        total_worlds = worlds.count()
        total_tasks = tasks.count()
        validated_tasks = tasks.filter_by(validated=1).count()
        total_runs = runs.count()
        completed_runs = runs.filter_by(status="completed").count()
        passed_runs = runs.filter_by(passed=1).count()
        failed_runs = runs.filter_by(status="failed").count()

        # Failure category breakdown
        diagnoses: list[dict[str, Any]] = []
        for run in runs.filter(RunRecord.diagnosis_json.isnot(None)).all():
            if run.diagnosis_json:
                diag = json.loads(run.diagnosis_json)
                diagnoses.append(diag)

        category_counts: dict[str, int] = {}
        for diag in diagnoses:
            cat = diag.get("primary_category", "unknown")
            category_counts[cat] = category_counts.get(cat, 0) + 1

        success_rate = passed_runs / total_runs if total_runs > 0 else 0.0

        return {
            "total_worlds": total_worlds,
            "total_tasks": total_tasks,
            "validated_tasks": validated_tasks,
            "total_runs": total_runs,
            "completed_runs": completed_runs,
            "passed_runs": passed_runs,
            "failed_runs": failed_runs,
            "success_rate": round(success_rate, 3),
            "failure_categories": category_counts,
            "invalid_task_rate": (
                round(category_counts.get("invalid_task", 0) / total_runs, 3) if total_runs > 0 else 0.0
            ),
            "environment_failure_rate": (
                round(category_counts.get("environment_failure", 0) / total_runs, 3) if total_runs > 0 else 0.0
            ),
            "verifier_failure_rate": (
                round(category_counts.get("verifier_failure", 0) / total_runs, 3) if total_runs > 0 else 0.0
            ),
        }
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    logger.error(f"Unhandled exception: {exc}")
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )
