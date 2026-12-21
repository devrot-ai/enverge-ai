"""Shared runtime for executing untrusted code in disposable Docker sandboxes."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from forge.core.config import get_config
from forge.sandbox.manager import ExecutionResult, SandboxError, SandboxExecutor
from forge.sandbox.policies import SandboxPolicy


def sandbox_policy_from_config() -> SandboxPolicy:
    """Build the sandbox policy from the active ForgeLab configuration."""
    settings = get_config().get_section("sandbox")
    return SandboxPolicy(
        image=str(settings.get("image", "forgelab/sandbox:python3.11")),
        memory_limit=str(settings.get("memory_limit", "512m")),
        cpu_limit=float(settings.get("cpu_limit", 1.0)),
        timeout_seconds=int(settings.get("timeout_seconds", 300)),
        network_disabled=_as_bool(settings.get("network_disabled", True)),
        read_only_rootfs=_as_bool(settings.get("read_only_rootfs", True)),
        non_root_user=_as_bool(settings.get("non_root_user", True)),
        user_id=int(settings.get("user_id", 1000)),
        group_id=int(settings.get("group_id", 1000)),
        no_new_privileges=_as_bool(settings.get("no_new_privileges", True)),
        dropped_capabilities=list(settings.get("dropped_capabilities", ["ALL"])),
        process_limit=int(settings.get("process_limit", 100)),
        tmpfs_size=str(settings.get("tmpfs_size", "128m")),
        workspace_path=str(settings.get("workspace_path", "/workspace")),
    )


def run_in_sandbox(
    workspace_dir: str | Path,
    command: Sequence[str],
    timeout: int | None = None,
    read_only_mounts: dict[str, str] | None = None,
    environment: dict[str, str] | None = None,
    policy: SandboxPolicy | None = None,
) -> ExecutionResult:
    """Run an argv command in a disposable, fail-closed Docker container.

    The workspace is the only writable host mount. Additional mounts are
    read-only, which is used by verification to expose hidden tests only to
    the verifier container.
    """
    workspace = Path(workspace_dir).resolve()
    if not workspace.is_dir():
        raise SandboxError(f"Workspace directory does not exist: {workspace}")

    sandbox_policy = policy or sandbox_policy_from_config()
    effective_timeout = (
        sandbox_policy.timeout_seconds if timeout is None else min(timeout, sandbox_policy.timeout_seconds)
    )
    executor = SandboxExecutor(policy=sandbox_policy)
    try:
        executor.create(
            str(workspace),
            read_only_mounts=read_only_mounts,
            environment=environment,
        )
        return executor.execute(list(command), timeout=effective_timeout)
    finally:
        executor.cleanup()


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}
