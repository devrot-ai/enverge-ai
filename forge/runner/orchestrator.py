"""Run orchestrator: executes the complete agent run lifecycle.

Manages workspace setup, agent execution, verification, and cleanup.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from forge.agents.base import BaseAgent
from forge.core.schemas import (
    FailureCategory,
    FailureDiagnosis,
    RunConfig,
    RunResult,
    RunStatus,
    TaskSpec,
    VerificationResult,
    WorldSpec,
)
from forge.evaluation.verifier import Verifier
from forge.storage.artifacts import ArtifactStore, LocalArtifactStore, create_artifact_store, local_store_for_uri
from forge.validators.world_validator import WorldValidator

logger = logging.getLogger(__name__)


class RunOrchestrator:
    """Orchestrates the complete agent run lifecycle.

    Lifecycle:
    1. Create run identifier
    2. Load validated task
    3. Create fresh agent workspace
    4. Initialize agent
    5. Execute agent interaction loop
    6. Record trajectory
    7. Freeze agent workspace
    8. Send to independent verifier
    9. Create final RunResult
    10. Store artifacts
    11. Clean up
    """

    def __init__(
        self,
        artifacts_dir: str | None = None,
        artifact_store: ArtifactStore | None = None,
    ):
        self.artifacts_dir = (Path(artifacts_dir) if artifacts_dir else Path("runs")).resolve()
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        if artifact_store is not None:
            self.artifact_store = artifact_store
        elif os.environ.get("FORGELAB_ARTIFACT_STORE", "local").lower() == "local" and not os.environ.get(
            "FORGELAB_ARTIFACT_DIR"
        ):
            self.artifact_store = LocalArtifactStore(self.artifacts_dir)
        else:
            self.artifact_store = create_artifact_store(self.artifacts_dir.parent)
        self.verifier = Verifier()
        self.world_validator = WorldValidator()

    def run(
        self,
        task: TaskSpec,
        world: WorldSpec,
        agent: BaseAgent,
        run_config: RunConfig,
    ) -> RunResult:
        """Execute a complete agent run.

        Args:
            task: The task specification.
            world: The world specification.
            agent: The agent to execute.
            run_config: Run configuration.

        Returns:
            Complete RunResult with trajectory, verification, and diagnosis.
        """
        result = RunResult(
            run_id=run_config.run_id,
            task_id=task.task_id,
            agent_id=agent.agent_id,
            status=RunStatus.RUNNING,
        )
        result.started_at = datetime.utcnow().isoformat()

        workspace_dir = None
        materialized_world_dir = None

        try:
            artifact_key = world.metadata.get("world_artifact_key")
            if artifact_key:
                materialized_world_dir = self.artifacts_dir / f"source_{run_config.run_id}_{uuid.uuid4().hex}"
                world_store: ArtifactStore = (
                    local_store_for_uri(world.metadata.get("world_artifact_uri", ""), artifact_key)
                    or self.artifact_store
                )
                world_dir = world_store.materialize_directory(artifact_key, materialized_world_dir)
            else:
                world_dir = Path(world.metadata.get("world_dir", ""))
            workspace_dir = self._create_workspace(world_dir, run_config.run_id)

            # Execute agent
            logger.info(f"Running agent {agent.agent_id} on task {task.task_id}")
            trajectory = agent.execute(task, workspace_dir, run_config)
            result.trajectory = trajectory
            result.step_count = len(trajectory.steps)
            result.agent_made_changes = any(
                s.tool_name in ("write_file", "edit_file") and not s.error for s in trajectory.steps
            )
            result.metadata["capabilities"] = list(task.capabilities or [])
            result.metadata["mutation_id"] = world.mutation_id
            result.metadata["template_name"] = world.template_name
            result.metadata["world_seed"] = world.seed
            result.metadata["task_seed"] = task.metadata.get("seed")
            result.metadata["run_seed"] = run_config.seed
            if run_config.experiment_id:
                result.metadata["experiment_id"] = run_config.experiment_id

            agent_stats = {}
            get_stats = getattr(agent, "get_stats", None)
            if callable(get_stats):
                try:
                    stats = get_stats()
                    if isinstance(stats, dict):
                        agent_stats = stats
                except Exception:
                    logger.debug("Unable to collect agent stats for run %s", run_config.run_id, exc_info=True)
            agent_config = {"agent_type": getattr(agent, "agent_type", None)}
            for key in ("provider", "model", "max_steps", "temperature"):
                value = getattr(agent, key, None)
                if value is None:
                    value = agent_stats.get(key)
                if value is not None:
                    agent_config[key] = value
            result.metadata["agent_config"] = agent_config

            token_usage = getattr(trajectory, "total_token_usage", None) or agent_stats.get("token_usage")
            if isinstance(token_usage, dict):
                result.metadata["token_usage"] = token_usage.copy()
                if hasattr(trajectory, "total_token_usage") and not trajectory.total_token_usage:
                    trajectory.total_token_usage = token_usage.copy()
                if token_usage.get("cost_usd") is not None:
                    result.metadata["cost_usd"] = token_usage["cost_usd"]

            # Check if agent believes it succeeded
            for step in trajectory.steps:
                if step.tool_name == "finish_task":
                    result.agent_believes_success = step.tool_arguments.get("success", False)
                    break

            # Verify independently
            verification = self.verifier.verify(
                workspace_dir,
                world,
                hidden_tests_dir=world_dir / ".hidden_tests",
                run_id=run_config.run_id,
            )
            result.verification = verification

            # Determine status
            result.passed = verification.passed
            if verification.passed:
                result.status = RunStatus.COMPLETED
            else:
                result.status = RunStatus.FAILED

            # Diagnose if failed
            if not verification.passed:
                diagnosis = self._diagnose(result, task, world, verification)
                result.diagnosis = diagnosis

        except Exception as e:
            logger.error(f"Run {run_config.run_id} failed: {e}")
            result.status = RunStatus.FAILED
            result.diagnosis = FailureDiagnosis(
                run_id=run_config.run_id,
                primary_category=FailureCategory.INFRASTRUCTURE_FAILURE,
                supporting_evidence=[str(e)],
                confidence=0.9,
                recommended_action="Check infrastructure and retry",
            )
        finally:
            result.finished_at = datetime.utcnow().isoformat()
            result.duration_seconds = self._compute_duration(result.started_at, result.finished_at)

            try:
                self._store_artifacts(result)
            finally:
                if workspace_dir is not None:
                    self._cleanup_workspace(workspace_dir)
                if materialized_world_dir is not None:
                    self._cleanup_workspace(materialized_world_dir)

        return result

    def _create_workspace(self, world_dir: Path, run_id: str) -> Path:
        """Create a fresh workspace by copying the world directory.

        Args:
            world_dir: Source world directory.
            run_id: Run identifier for naming.

        Returns:
            Path to the new workspace.
        """
        workspace_dir = self.artifacts_dir / f"workspace_{run_id}"
        shutil.copytree(world_dir, workspace_dir, symlinks=True, ignore=_ignore_agent_private_files)
        return workspace_dir

    def _diagnose(
        self,
        result: RunResult,
        task: TaskSpec,
        world: WorldSpec,
        verification: VerificationResult,
    ) -> FailureDiagnosis:
        """Diagnose why a run failed.

        Args:
            result: The run result.
            task: The task specification.
            world: The world specification.
            verification: The verification result.

        Returns:
            Failure diagnosis.
        """
        evidence: list[str] = []
        contradictory: list[str] = []

        # Check if verification itself might be broken
        if not verification.existing_tests_passed:
            evidence.append("Existing tests failed - possible environment issue")

        if not verification.hidden_tests_passed:
            evidence.append("Hidden tests failed - agent did not fix the bug")

        # Check trajectory for errors
        if result.trajectory:
            error_steps = [s for s in result.trajectory.steps if s.error]
            if error_steps:
                evidence.append(f"Agent encountered {len(error_steps)} errors during execution")

        # Determine category
        if not verification.existing_tests_passed:
            category = FailureCategory.ENVIRONMENT_FAILURE
            confidence = 0.7
        elif not result.agent_believes_success and not verification.hidden_tests_passed:
            category = FailureCategory.AGENT_FAILURE
            confidence = 0.9
        else:
            category = FailureCategory.AGENT_FAILURE
            confidence = 0.8

        return FailureDiagnosis(
            run_id=result.run_id,
            primary_category=category,
            supporting_evidence=evidence,
            contradictory_evidence=contradictory,
            confidence=confidence,
            affected_component="agent" if category == FailureCategory.AGENT_FAILURE else "environment",
            recommended_action=self._get_recommendation(category),
        )

    def _get_recommendation(self, category: FailureCategory) -> str:
        """Get a recommendation based on failure category."""
        recommendations = {
            FailureCategory.AGENT_FAILURE: "Generate targeted tasks for agent's weak capabilities",
            FailureCategory.ENVIRONMENT_FAILURE: "Repair the world template and revalidate",
            FailureCategory.INVALID_TASK: "Revise the task specification",
            FailureCategory.VERIFIER_FAILURE: "Repair the hidden tests",
            FailureCategory.INFRASTRUCTURE_FAILURE: "Check system resources and retry",
            FailureCategory.UNCERTAIN: "Collect more data before deciding",
        }
        return recommendations.get(category, "Investigate further")

    def _compute_duration(self, started_at: str | None, finished_at: str | None) -> float:
        """Compute duration in seconds between two ISO timestamps."""
        if not started_at or not finished_at:
            return 0.0
        try:
            start = datetime.fromisoformat(started_at)
            end = datetime.fromisoformat(finished_at)
            return (end - start).total_seconds()
        except (ValueError, TypeError):
            return 0.0

    def _store_artifacts(self, result: RunResult) -> None:
        """Store durable run and trajectory artifacts.

        Args:
            result: The run result to store.
        """
        artifact_prefix = result.run_id
        result_key = f"{artifact_prefix}/result.json"
        artifact_uris = {"result": self.artifact_store.artifact_uri(result_key)}

        if result.trajectory:
            trajectory_key = f"{artifact_prefix}/trajectory.jsonl"
            trajectory_data = "".join(
                json.dumps(step.to_dict(), default=str) + "\n" for step in result.trajectory.steps
            )
            artifact_uris["trajectory"] = self.artifact_store.artifact_uri(trajectory_key)
            self.artifact_store.write_bytes(trajectory_key, trajectory_data.encode("utf-8"))

        result.metadata["artifact_uris"] = artifact_uris
        self.artifact_store.write_bytes(result_key, json.dumps(result.to_dict(), indent=2, default=str).encode("utf-8"))

    def _cleanup_workspace(self, workspace_dir: Path) -> None:
        """Clean up the workspace directory.

        Args:
            workspace_dir: Path to the workspace.
        """
        if workspace_dir.exists():
            try:
                shutil.rmtree(workspace_dir, ignore_errors=True)
            except Exception as e:
                logger.warning(f"Failed to cleanup workspace {workspace_dir}: {e}")


def _ignore_agent_private_files(directory: str, names: list[str]) -> list[str]:
    """Keep hidden tests and symlinks out of the agent's workspace."""
    return [name for name in names if name == ".hidden_tests" or (Path(directory) / name).is_symlink()]
