"""Tests for verifier status accuracy and hidden-test confidentiality."""

from forge.core.schemas import WorldSpec
from forge.evaluation.verifier import Verifier
from forge.sandbox.manager import ExecutionResult


def test_verifier_reports_runs_and_hides_hidden_test_names(tmp_path):
    workspace = tmp_path / "agent-workspace"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "tests" / "test_public.py").write_text("def test_public(): pass\n")
    hidden_tests = tmp_path / "hidden-tests"
    hidden_tests.mkdir()
    (hidden_tests / "test_hidden.py").write_text("def test_secret_case(): pass\n")
    executed_paths = []

    def sandbox_runner(_workspace, command, timeout, read_only_mounts=None):
        test_path = command[3]
        executed_paths.append(test_path)
        output = (
            "test_public::test_public PASSED\n" if test_path == "tests/test_public.py" else "test_secret_case PASSED\n"
        )
        return ExecutionResult(exit_code=0, stdout=output, stderr="", command="pytest")

    result = Verifier(sandbox_runner=sandbox_runner).verify(
        workspace,
        WorldSpec(world_type="python_repository", template_name="test", mutation_id="bug"),
        hidden_tests_dir=hidden_tests,
        run_id="run-verify-1",
    )

    assert result.passed is True
    assert result.run_id == "run-verify-1"
    assert result.public_tests_ran is True
    assert result.public_tests_passed is True
    assert result.hidden_tests_ran is True
    assert result.hidden_tests_error is None
    assert result.test_results == {"test_public::test_public": True}
    assert executed_paths == ["tests/test_public.py", ".hidden_tests/test_hidden.py"]


def test_verifier_fails_closed_when_hidden_tests_are_missing(tmp_path):
    workspace = tmp_path / "agent-workspace"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "tests" / "test_public.py").write_text("def test_public(): pass\n")

    def sandbox_runner(_workspace, _command, timeout, read_only_mounts=None):
        return ExecutionResult(exit_code=0, stdout="test_public PASSED\n", stderr="", command="pytest")

    result = Verifier(sandbox_runner=sandbox_runner).verify(
        workspace,
        WorldSpec(world_type="python_repository", template_name="test", mutation_id="bug"),
    )

    assert result.passed is False
    assert result.public_tests_ran is True
    assert result.hidden_tests_ran is False
    assert result.hidden_tests_error == "Hidden tests unavailable"
    assert "test_hidden" not in repr(result.to_dict())
