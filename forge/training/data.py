"""Verified run selection for model-training jobs."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from forge.db.models import RunRecord, TaskRecord


def prepare_verified_grpo_samples(
    records: Iterable[tuple[RunRecord, TaskRecord]],
    *,
    held_out_task_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Convert successful, verified trajectories into GRPO prompt/target samples."""
    held_out_task_ids = held_out_task_ids or set()
    samples = []
    held_out_splits = {"held_out", "holdout", "validation", "test"}

    for run, task in records:
        if not run.passed or not run.verification_json or not run.trajectory_json:
            continue
        verification = json.loads(run.verification_json)
        if verification.get("passed") is not True:
            continue

        task_data = json.loads(task.metadata_json) if task.metadata_json else {}
        task_metadata = task_data.get("metadata", task_data)
        split = str(task_metadata.get("split", "train")).strip().lower()
        if task.task_id in held_out_task_ids or task_metadata.get("held_out") is True or split in held_out_splits:
            continue

        trajectory = json.loads(run.trajectory_json)
        steps = trajectory.get("steps", [])
        target_actions = []
        for step in steps:
            if not isinstance(step, dict) or step.get("error"):
                continue
            tool_name = step.get("tool_name")
            tool_arguments = step.get("tool_arguments") or {}
            action = step.get("action")
            if tool_name:
                target_actions.append({"tool": tool_name, "arguments": tool_arguments})
            elif action:
                target_actions.append({"action": action})
        if not target_actions:
            continue

        prompt = (
            "Repair the coding task using the provided repository context. Return the repair action sequence as JSON.\n\n"
            f"Task: {task.description}"
        )
        run_metadata = json.loads(run.metadata_json) if run.metadata_json else {}
        samples.append(
            {
                "prompt": prompt,
                "target_completion": json.dumps(target_actions, ensure_ascii=False, sort_keys=True),
                "run_id": run.run_id,
                "task_id": task.task_id,
                "agent_id": run.agent_id,
                "seed": run_metadata.get("seed"),
                "training_split": "train",
            }
        )
    return samples


def prepare_verified_dpo_pairs(
    records: Iterable[tuple[RunRecord, TaskRecord]],
    preferences: list[dict[str, str]],
    *,
    held_out_task_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Build same-task chosen/rejected pairs from explicitly preferred verified runs."""
    samples = prepare_verified_grpo_samples(records, held_out_task_ids=held_out_task_ids)
    samples_by_run = {sample["run_id"]: sample for sample in samples}
    pairs = []
    for preference in preferences:
        chosen = samples_by_run.get(preference["preferred_run_id"])
        rejected = samples_by_run.get(preference["rejected_run_id"])
        if not chosen or not rejected or chosen["run_id"] == rejected["run_id"]:
            continue
        if chosen["task_id"] != rejected["task_id"]:
            continue
        if chosen["target_completion"] == rejected["target_completion"]:
            continue
        pairs.append(
            {
                "prompt": chosen["prompt"],
                "chosen": chosen["target_completion"],
                "rejected": rejected["target_completion"],
                "preferred_run_id": chosen["run_id"],
                "rejected_run_id": rejected["run_id"],
                "task_id": chosen["task_id"],
            }
        )
    return pairs
