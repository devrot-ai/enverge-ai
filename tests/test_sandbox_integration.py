"""Regression tests for isolated agent and verifier execution."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import forge.agents.claude as claude_module
import forge.agents.openai_compatible as openai_module
import forge.agents.script_agent as script_agent_module
import forge.agents.tools as agent_tools
import forge.evaluation.verifier as verifier_module
import forge.sandbox.manager as sandbox_manager
import forge.sandbox.runtime as sandbox_runtime
from forge.agents.tools import ToolExecutor
from forge.core.schemas import AgentConfig, RunConfig, TaskSpec
from forge.runner.orchestrator import RunOrchestrator
from forge.sandbox.manager import SandboxError
from forge.sandbox.policies import SandboxPolicy


def _forbid_host_execution(*args, **kwargs):
    pytest.fail("Untrusted code must not execute through host subprocess.run")


def test_agent_public_tests_use_sandbox(monkeypatch, tmp_path: Path):
    workspace = tmp_path / "workspace"
    test_file = workspace / "tests" / "test_public.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_ok(): pass\n")
    calls = []

    def fake_sandbox(workspace_dir, command, **kwargs):
        calls.append((Path(workspace_dir), command, kwargs))
        return SimpleNamespace(exit_code=0, stdout="1 passed", stderr="")

    monkeypatch.setattr(agent_tools, "run_in_sandbox", fake_sandbox, raising=False)
    monkeypatch.setattr(subprocess, "run", _forbid_host_execution)

    output = ToolExecutor(workspace).run_public_tests({})

    assert "1 passed" in output
    assert calls and calls[0][0] == workspace.resolve()


def test_verifier_public_tests_use_sandbox(monkeypatch, tmp_path: Path):
    workspace = tmp_path / "workspace"
    test_file = workspace / "tests" / "test_public.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_ok(): pass\n")
    calls = []

    def fake_sandbox(workspace_dir, command, **kwargs):
        workspace_path = Path(workspace_dir)
        assert workspace_path != workspace.resolve()
        assert (workspace_path / "tests" / "test_public.py").is_file()
        calls.append((workspace_path, command, kwargs))
        return SimpleNamespace(exit_code=0, stdout="test_ok PASSED", stderr="")

    monkeypatch.setattr(verifier_module, "run_in_sandbox", fake_sandbox, raising=False)
    monkeypatch.setattr(subprocess, "run", _forbid_host_execution)

    results = {}
    passed = verifier_module.Verifier()._run_public_tests(workspace, results)

    assert passed
    assert calls and calls[0][1][3] == "tests/test_public.py"


def test_custom_agent_script_uses_sandbox(monkeypatch, tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = tmp_path / "agent.py"
    script.write_text("raise SystemExit(0)\n")
    calls = []

    def fake_sandbox(workspace_dir, command, **kwargs):
        workspace_path = Path(workspace_dir)
        assert Path(workspace_path, command[1]).is_file()
        calls.append((workspace_path, command, kwargs))
        return SimpleNamespace(exit_code=0, stdout="ok", stderr="")

    monkeypatch.setattr(script_agent_module, "run_in_sandbox", fake_sandbox, raising=False)
    monkeypatch.setattr(subprocess, "run", _forbid_host_execution)

    agent = script_agent_module.ScriptAgent(AgentConfig(agent_id="test-agent", agent_type="script"), str(script))
    task = TaskSpec(
        task_id="test-task",
        world_id="test-world",
        category="bug_fix",
        description="test",
        constraints=[],
    )
    agent.execute(
        task,
        workspace,
        RunConfig(run_id="test-run", task_id="test-task", agent_id="test-agent"),
    )

    assert calls and calls[0][0] == workspace.resolve()
    assert calls[0][1][0] == "python"
    assert not list(workspace.glob(".forgelab_agent_*.py"))


def test_agent_workspace_excludes_hidden_tests(tmp_path: Path):
    source = tmp_path / "world"
    source.mkdir()
    (source / "app.py").write_text("pass\n")
    hidden = source / ".hidden_tests"
    hidden.mkdir()
    (hidden / "test_hidden.py").write_text("def test_secret(): pass\n")
    orchestrator = RunOrchestrator(artifacts_dir=str(tmp_path / "runs"))

    workspace = orchestrator._create_workspace(source, "sandbox-run")

    assert (workspace / "app.py").is_file()
    assert not (workspace / ".hidden_tests").exists()


def test_verifier_mounts_hidden_tests_read_only(monkeypatch, tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("pass\n")
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "test_hidden.py").write_text("def test_secret(): pass\n")
    calls = []

    def fake_sandbox(workspace_dir, command, **kwargs):
        workspace_path = Path(workspace_dir)
        assert not (workspace_path / ".hidden_tests").exists()
        calls.append((command, kwargs))
        return SimpleNamespace(exit_code=0, stdout="test_secret PASSED", stderr="")

    verifier = verifier_module.Verifier(sandbox_runner=fake_sandbox)
    results = {}

    assert verifier._run_hidden_tests(workspace, results, hidden)
    assert calls[0][1]["read_only_mounts"] == {str(hidden.resolve()): "/workspace/.hidden_tests"}


def test_sandbox_container_uses_restricted_mount_and_runtime(monkeypatch, tmp_path: Path):
    container_kwargs = {}

    class FakeContainer:
        id = "container-id"

        def stop(self, timeout=5):
            pass

        def remove(self, force=True):
            pass

    class FakeContainers:
        def run(self, **kwargs):
            container_kwargs.update(kwargs)
            return FakeContainer()

        def get(self, container_id):
            assert container_id == "container-id"
            return FakeContainer()

    class FakeClient:
        containers = FakeContainers()

        def ping(self):
            return True

    monkeypatch.setitem(sys.modules, "docker", SimpleNamespace(from_env=lambda: FakeClient()))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    executor = sandbox_manager.SandboxExecutor(SandboxPolicy())
    executor.create(str(workspace))

    assert container_kwargs["read_only"] is True
    assert container_kwargs["network_mode"] == "none"
    assert container_kwargs["user"] == "1000:1000"
    assert container_kwargs["cap_drop"] == ["ALL"]
    assert container_kwargs["security_opt"] == ["no-new-privileges:true"]
    assert container_kwargs["pids_limit"] == 100
    assert container_kwargs["volumes"][str(workspace)] == {"bind": "/workspace", "mode": "rw"}
    executor.cleanup()


def test_sandbox_fails_closed_without_docker(monkeypatch, tmp_path: Path):
    class UnavailableExecutor:
        def __init__(self, policy):
            pass

        def create(self, *args, **kwargs):
            raise SandboxError("Docker is not available")

        def cleanup(self):
            pass

    monkeypatch.setattr(sandbox_runtime, "SandboxExecutor", UnavailableExecutor)
    monkeypatch.setattr(subprocess, "run", _forbid_host_execution)

    with pytest.raises(SandboxError, match="Docker is not available"):
        sandbox_runtime.run_in_sandbox(tmp_path, ["python", "-c", "pass"], policy=SandboxPolicy())


def test_claude_and_openai_execution_tools_use_sandbox(monkeypatch, tmp_path: Path):
    workspace = tmp_path / "workspace"
    tests = workspace / "tests"
    tests.mkdir(parents=True)
    (tests / "test_public.py").write_text("def test_ok(): pass\n")
    calls = []

    def fake_sandbox(workspace_dir, command, **kwargs):
        calls.append((Path(workspace_dir), command, kwargs))
        return SimpleNamespace(exit_code=0, stdout="ok", stderr="")

    monkeypatch.setattr(claude_module, "run_in_sandbox", fake_sandbox)
    monkeypatch.setattr(openai_module, "run_in_sandbox", fake_sandbox)
    monkeypatch.setattr(subprocess, "run", _forbid_host_execution)

    claude_agent = object.__new__(claude_module.ClaudeAgent)
    command_result = claude_agent._execute_tool("execute_command", {"command": "printf ok"}, workspace)
    tests_result = claude_agent._execute_tool("run_tests", {"test_path": "tests/test_public.py"}, workspace)
    openai_agent = object.__new__(openai_module.OpenAICompatibleAgent)
    openai_agent._last_test_output = None
    openai_result = openai_agent._execute_tool_call("run_public_tests", {"test_path": "tests/"}, workspace)
    diff_result = openai_agent._execute_tool_call("inspect_git_diff", {}, workspace)

    assert command_result["success"] and tests_result["success"]
    assert openai_result == "ok" and diff_result == "ok"
    assert calls[0][1] == ["sh", "-lc", "printf ok"]
    assert calls[1][1][0:3] == ["python", "-m", "pytest"]
    assert calls[2][1][0:3] == ["python", "-m", "pytest"]
    assert calls[3][1] == ["git", "diff"]


def test_adapter_file_tools_reject_workspace_prefix_traversal(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "workspace-evil"
    outside.mkdir()
    (outside / "secret.txt").write_text("not for the agent")

    claude_agent = object.__new__(claude_module.ClaudeAgent)
    claude_result = claude_agent._execute_tool(
        "read_file",
        {"path": "../workspace-evil/secret.txt"},
        workspace,
    )
    openai_agent = object.__new__(openai_module.OpenAICompatibleAgent)
    openai_result = openai_agent._execute_tool_call(
        "read_file",
        {"path": "../workspace-evil/secret.txt"},
        workspace,
    )

    assert not claude_result["success"]
    assert "Path traversal detected" in claude_result["output"]
    assert "Path traversal detected" in openai_result


def test_search_tools_do_not_follow_workspace_symlinks(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("HOST_SECRET = 'not for the agent'\n")
    link = workspace / "escape.py"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not available")

    shared_result = ToolExecutor(workspace).search_code({"pattern": "HOST_SECRET"})
    claude_result = object.__new__(claude_module.ClaudeAgent)._execute_tool(
        "search_code", {"pattern": "HOST_SECRET"}, workspace
    )
    openai_result = object.__new__(openai_module.OpenAICompatibleAgent)._execute_tool_call(
        "search_code", {"pattern": "HOST_SECRET"}, workspace
    )

    assert "HOST_SECRET" not in shared_result
    assert "HOST_SECRET" not in claude_result["output"]
    assert "HOST_SECRET" not in openai_result
