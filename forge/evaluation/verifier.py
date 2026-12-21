"""Independent verifier: evaluates agent output in isolation.

Runs hidden tests and regression checks against the agent's workspace.
Never exposes hidden test content to the agent.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

from forge.core.schemas import VerificationResult, WorldSpec
from forge.sandbox.manager import ExecutionResult
from forge.sandbox.runtime import run_in_sandbox


class Verifier:
    """Independently verifies agent output.

    Runs hidden tests and regression checks in a controlled manner.
    """

    def __init__(self, sandbox_runner: Callable | None = None):
        self.sandbox_runner = sandbox_runner or run_in_sandbox

    def verify(
        self,
        workspace_dir: Path,
        world_spec: WorldSpec,
        hidden_tests_dir: Path | None = None,
        run_id: str = "",
    ) -> VerificationResult:
        """Verify an agent's workspace against hidden tests.

        Args:
            workspace_dir: Path to the agent's modified workspace.
            world_spec: The world specification.

        Returns:
            VerificationResult with pass/fail details.
        """
        test_results: dict[str, bool] = {}

        # Run public tests (regression check)
        public_test_file = workspace_dir.resolve() / "tests" / "test_public.py"
        public_tests_ran = public_test_file.is_file() and not public_test_file.is_symlink()
        existing_passed = self._run_public_tests(workspace_dir, test_results)

        # Run hidden tests
        hidden_candidate = hidden_tests_dir or workspace_dir / ".hidden_tests"
        hidden_test_file = hidden_candidate / "test_hidden.py"
        hidden_tests_ran = (
            not hidden_candidate.is_symlink() and hidden_test_file.is_file() and not hidden_test_file.is_symlink()
        )
        hidden_passed = self._run_hidden_tests(workspace_dir, test_results, hidden_tests_dir)

        # Determine overall pass
        passed = existing_passed and hidden_passed and hidden_tests_ran

        # Compute score
        total = len(test_results)
        passed_count = sum(1 for v in test_results.values() if v)
        score = passed_count / total if total > 0 else 0.0

        details = []
        if not existing_passed:
            details.append("Existing tests failed - regression detected")
        if not hidden_passed:
            details.append("Hidden tests failed or were unavailable - task not verified")
        if passed:
            details.append("All tests passed - task completed successfully")

        return VerificationResult(
            run_id=run_id,
            passed=passed,
            test_results=test_results,
            existing_tests_passed=existing_passed,
            hidden_tests_passed=hidden_passed,
            regression_tests_passed=existing_passed,
            score=score,
            details="; ".join(details) if details else "Verification complete",
            public_tests_ran=public_tests_ran,
            public_tests_passed=existing_passed if public_tests_ran else False,
            public_tests_error="Public tests failed" if public_tests_ran and not existing_passed else None,
            hidden_tests_ran=hidden_tests_ran,
            hidden_tests_error=(
                "Hidden tests unavailable"
                if not hidden_tests_ran
                else "Hidden tests failed" if not hidden_passed else None
            ),
        )

    def _run_public_tests(self, workspace_dir: Path, test_results: dict[str, bool]) -> bool:
        """Run public tests for regression checking.

        Args:
            workspace_dir: Path to the workspace.
            test_results: Dict to populate with results.

        Returns:
            True if all public tests pass.
        """
        workspace_dir = workspace_dir.resolve()
        test_file = workspace_dir / "tests" / "test_public.py"
        if not test_file.exists():
            return True  # No public tests to run

        result = self._run_isolated_tests(workspace_dir, "tests/test_public.py", timeout=30)
        return self._record_test_results(result, test_results)

    def _run_hidden_tests(
        self,
        workspace_dir: Path,
        test_results: dict[str, bool],
        hidden_tests_dir: Path | None = None,
    ) -> bool:
        """Run hidden tests for acceptance checking.

        Args:
            workspace_dir: Path to the workspace.
            test_results: Dict to populate with results.

        Returns:
            True if all hidden tests pass.
        """
        workspace_dir = workspace_dir.resolve()
        hidden_candidate = hidden_tests_dir or workspace_dir / ".hidden_tests"
        if hidden_candidate.is_symlink():
            return False
        hidden_dir = hidden_candidate.resolve()
        try:
            hidden_dir.relative_to(hidden_candidate.parent.resolve())
        except ValueError:
            return False
        if not hidden_dir.is_dir():
            return False  # No hidden tests found

        test_file = hidden_dir / "test_hidden.py"
        if not test_file.is_file() or test_file.is_symlink():
            return False
        try:
            test_file.resolve().relative_to(hidden_dir)
        except ValueError:
            return False

        result = self._run_isolated_tests(
            workspace_dir,
            ".hidden_tests/test_hidden.py",
            timeout=30,
            read_only_mounts={str(hidden_dir): "/workspace/.hidden_tests"},
        )
        return result.exit_code == 0

    def _run_isolated_tests(
        self,
        workspace_dir: Path,
        test_path: str,
        timeout: int,
        read_only_mounts: dict[str, str] | None = None,
    ) -> ExecutionResult:
        """Run tests against a clean copy of the agent workspace in Docker."""
        workspace_dir = workspace_dir.resolve()
        with tempfile.TemporaryDirectory(prefix="forgelab-verify-") as temp_dir:
            isolated_workspace = Path(temp_dir) / "workspace"
            shutil.copytree(workspace_dir, isolated_workspace, ignore=_ignore_private_files, symlinks=True)
            return self.sandbox_runner(
                isolated_workspace,
                ["python", "-m", "pytest", test_path, "-v", "--tb=short"],
                timeout=timeout,
                read_only_mounts=read_only_mounts,
            )

    @staticmethod
    def _record_test_results(result: ExecutionResult, test_results: dict[str, bool]) -> bool:
        output = (result.stdout or "") + (result.stderr or "")
        for line in output.splitlines():
            if "PASSED" in line:
                test_name = line.strip().split()[0] if line.strip() else "unknown"
                test_results[test_name] = True
            elif "FAILED" in line:
                test_name = line.strip().split()[0] if line.strip() else "unknown"
                test_results[test_name] = False
        return result.exit_code == 0


def _ignore_private_files(directory: str, names: list[str]) -> list[str]:
    """Do not copy hidden tests or symlinks into the verifier workspace."""
    return [name for name in names if name == ".hidden_tests" or (Path(directory) / name).is_symlink()]
