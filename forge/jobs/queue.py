"""Redis/RQ dispatch for durable ForgeLab jobs."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from redis import Redis
from rq import Queue
from sqlalchemy import update
from sqlalchemy.engine import CursorResult

from forge.db.models import JobRecord, RunRecord, get_configured_database_url, get_session


def queue_name_for_job(job_type: str) -> str:
    if job_type in {"grpo_train", "sft_train", "dpo_train"}:
        return os.environ.get("FORGELAB_TRAINING_QUEUE", "forgelab-training")
    return os.environ.get("FORGELAB_JOB_QUEUE", "forgelab")


def get_queue(name: str | None = None) -> Queue:
    redis_url = os.environ.get("FORGELAB_REDIS_URL") or os.environ.get("FORGELAB_DEMO_REDIS_URL")
    if not redis_url:
        raise RuntimeError("Set FORGELAB_REDIS_URL to enable background jobs")
    return Queue(
        name or os.environ.get("FORGELAB_JOB_QUEUE", "forgelab"),
        connection=Redis.from_url(redis_url),
        default_timeout=int(os.environ.get("FORGELAB_JOB_TIMEOUT_SECONDS", "14400")),
    )


def enqueue_job(job_id: str, attempt: int, job_type: str = "agent_run") -> str:
    queue = get_queue(queue_name_for_job(job_type))
    queue_job_id = f"{job_id}-attempt-{attempt}"
    queued = queue.enqueue(
        "forge.jobs.worker.process_job",
        job_id,
        job_id=queue_job_id,
        result_ttl=86400,
        failure_ttl=604800,
    )
    return queued.id


def recover_queued_jobs(queue: Queue | None = None) -> int:
    """Re-dispatch durable queued jobs that were not published before a restart."""
    queue = queue or get_queue()
    base_dir = Path(os.environ.get("FORGELAB_BASE_DIR", str(Path.cwd())))
    database_url = get_configured_database_url(base_dir)
    session = get_session(database_url)
    try:
        timeout = int(os.environ.get("FORGELAB_JOB_TIMEOUT_SECONDS", "14400"))
        stale_after = max(60, int(os.environ.get("FORGELAB_JOB_STALE_AFTER_SECONDS", str(timeout + 60))))
        cutoff = datetime.utcnow() - timedelta(seconds=stale_after)
        stale_jobs = session.query(JobRecord).filter(JobRecord.status == "running", JobRecord.started_at < cutoff).all()
        for job in stale_jobs:
            old_started_at = job.started_at
            if job.attempts < job.max_attempts:
                session.execute(
                    update(JobRecord)
                    .where(
                        JobRecord.job_id == job.job_id,
                        JobRecord.status == "running",
                        JobRecord.started_at == old_started_at,
                    )
                    .values(
                        status="queued",
                        started_at=None,
                        updated_at=datetime.utcnow(),
                        queue_job_id=f"{job.job_id}-attempt-{job.attempts + 1}",
                    )
                )
            else:
                error = "Worker stopped before completing the job; retry limit reached"
                failed = session.execute(
                    update(JobRecord)
                    .where(
                        JobRecord.job_id == job.job_id,
                        JobRecord.status == "running",
                        JobRecord.started_at == old_started_at,
                    )
                    .values(status="failed", error=error, finished_at=datetime.utcnow(), updated_at=datetime.utcnow())
                )
                if cast(CursorResult[Any], failed).rowcount:
                    payload = json.loads(job.payload_json)
                    run = session.query(RunRecord).filter_by(run_id=payload.get("run_id")).first()
                    if run:
                        run.status = "failed"
                        run.error = error
                        run.finished_at = datetime.utcnow()
        session.commit()
        session.expire_all()
        jobs = [
            (
                job.job_id,
                job.queue_job_id or f"{job.job_id}-attempt-{job.attempts + 1}",
                job.job_type,
            )
            for job in session.query(JobRecord).filter_by(status="queued").all()
        ]
    finally:
        session.close()

    recovered = 0
    for job_id, queue_job_id, job_type in jobs:
        target_queue_name = queue_name_for_job(job_type)
        if queue is not None and getattr(queue, "name", target_queue_name) != target_queue_name:
            continue
        target_queue = queue or get_queue(target_queue_name)
        existing = target_queue.fetch_job(queue_job_id)
        if existing:
            status = existing.get_status(refresh=True)
            status_value = getattr(status, "value", status)
            if isinstance(status_value, str) and status_value in {"queued", "started", "deferred", "scheduled"}:
                continue
            existing.delete()
        target_queue.enqueue(
            "forge.jobs.worker.process_job",
            job_id,
            job_id=queue_job_id,
            result_ttl=86400,
            failure_ttl=604800,
        )
        recovered += 1
    return recovered
