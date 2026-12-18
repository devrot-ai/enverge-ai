"""Test all Vercel API endpoints using FastAPI TestClient.

This proves the API works correctly before deployment.
Run: python -m pytest tests/test_vercel.py -v
"""

import os
import sys
import tempfile
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

# Fix Windows console encoding
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import api.index as api_index
import forge.world_factory.generator as world_generator
from api.index import app
from forge import __version__

client = TestClient(app)


def test_health():
    """Test GET /api/health returns status"""
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["version"] == __version__


def test_root():
    """Test GET /api/v1/root returns JSON info"""
    resp = client.get("/api/v1/root")
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "ForgeLab"
    assert data["version"] == __version__


def test_templates():
    """Test GET /api/v1/templates"""
    resp = client.get("/api/v1/templates")
    assert resp.status_code == 200
    data = resp.json()
    assert "templates" in data
    assert isinstance(data["templates"], list)
    assert "task_manager_api" in data["templates"]


def test_mutations():
    """Test GET /api/v1/mutations"""
    resp = client.get("/api/v1/mutations")
    assert resp.status_code == 200
    data = resp.json()
    assert "mutations" in data
    assert isinstance(data["mutations"], list)
    assert len(data["mutations"]) > 0


def test_generate_world():
    """Test POST /api/v1/worlds/generate with explicit template/mutation"""
    resp = client.post(
        "/api/v1/worlds/generate", json={"template_name": "task_manager_api", "mutation_id": "pagination_boundary"}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "world_id" in data
    assert data["template"] == "task_manager_api"


def test_generate_world_auto_mutation():
    """Test POST /api/v1/worlds/generate with auto-selected mutation"""
    resp = client.post("/api/v1/worlds/generate", json={"template_name": "flask_app", "mutation_id": None})
    assert resp.status_code == 200
    data = resp.json()
    assert "world_id" in data
    assert data["template"] == "flask_app"


def test_experiments():
    """Test GET /api/v1/experiments"""
    resp = client.get("/api/v1/experiments")
    assert resp.status_code == 200
    data = resp.json()
    assert "experiments" in data
    assert isinstance(data["experiments"], list)
    assert len(data["experiments"]) == 7


def test_benchmark():
    """Test GET /api/v1/benchmark"""
    resp = client.get("/api/v1/benchmark")
    assert resp.status_code == 200
    data = resp.json()
    assert data["templates"] == 14
    assert data["mutations"] == 37
    assert "tests" not in data


def test_landing_page_links_to_project_repository():
    """Keep the demo's source link pointed at ForgeLab."""
    resp = client.get("/")
    assert resp.status_code == 200
    assert 'href="https://github.com/forgelab-llm/forgelab"' in resp.text


def test_api_docs():
    """Test GET /api/v1/docs"""
    resp = client.get("/api/v1/docs")
    assert resp.status_code == 200
    data = resp.json()
    assert "endpoints" in data
    assert len(data["endpoints"]) > 0


def test_404():
    """Test 404 for unknown route"""
    resp = client.get("/api/v1/unknown")
    assert resp.status_code == 404


def test_openapi():
    """Test OpenAPI schema is available"""
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    data = resp.json()
    assert "paths" in data
    assert data["info"]["version"] == __version__


def test_cors_preflight():
    """Allow the configured local frontend origin."""
    resp = client.options(
        "/api/health",
        headers={
            "origin": "http://localhost:3000",
            "access-control-request-method": "POST",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_cors_rejects_unconfigured_origin():
    """Do not reflect arbitrary origins in CORS responses."""
    resp = client.options(
        "/api/health",
        headers={
            "origin": "https://attacker.example",
            "access-control-request-method": "POST",
        },
    )
    assert "access-control-allow-origin" not in resp.headers


def _use_fake_world_generator(monkeypatch, output_dir: Path):
    generated_directories = []

    class FakeWorldGenerator:
        def __init__(self, output_dir: str):
            self.output_dir = Path(output_dir)
            self.output_dir.mkdir(parents=True, exist_ok=True)
            generated_directories.append(self.output_dir)

        def generate(self, template_name: str, mutation_id: str, seed: int):
            return SimpleNamespace(
                world_id=f"world-{seed}-{template_name}-{mutation_id}",
                template_name=template_name,
                mutation_id=mutation_id,
                seed=seed,
                metadata={},
            )

    monkeypatch.setattr(world_generator, "WorldGenerator", FakeWorldGenerator)
    real_temp_directory = tempfile.TemporaryDirectory

    def tracked_temp_directory(*args, **kwargs):
        kwargs["dir"] = output_dir.parent
        return real_temp_directory(*args, **kwargs)

    monkeypatch.setattr(api_index.tempfile, "TemporaryDirectory", tracked_temp_directory)
    return generated_directories


def test_generate_world_rejects_unknown_template():
    """Reject unsupported templates before starting world generation."""
    resp = client.post(
        "/api/v1/worlds/generate",
        json={"template_name": "not_a_template", "mutation_id": "pagination_boundary"},
    )
    assert resp.status_code == 400


def test_generate_world_rejects_incompatible_mutation():
    """Only permit mutations listed for the selected template."""
    resp = client.post(
        "/api/v1/worlds/generate",
        json={"template_name": "task_manager_api", "mutation_id": "sql_injection"},
    )
    assert resp.status_code == 400


def test_generate_world_request_fields_are_bounded():
    """Reject oversized selector fields before world generation."""
    resp = client.post(
        "/api/v1/worlds/generate",
        json={"template_name": "x" * 65, "mutation_id": "pagination_boundary"},
    )
    assert resp.status_code == 422


def test_generate_world_is_rate_limited(monkeypatch, tmp_path):
    """Return 429 with Retry-After after the per-client generation quota."""
    monkeypatch.setattr(api_index, "GENERATION_RATE_LIMIT", 1, raising=False)
    monkeypatch.setattr(api_index, "_generation_buckets", OrderedDict(), raising=False)
    _use_fake_world_generator(monkeypatch, tmp_path / "world")

    payload = {"template_name": "task_manager_api", "mutation_id": "pagination_boundary"}
    first = client.post("/api/v1/worlds/generate", json=payload)
    second = client.post("/api/v1/worlds/generate", json=payload)

    assert first.status_code == 200
    assert second.status_code == 429
    assert int(second.headers["retry-after"]) > 0


def test_generate_world_uses_shared_rate_limit_across_instances(monkeypatch, tmp_path):
    """Keep the quota shared even when a serverless instance has no local history."""

    class SharedQuota:
        def __init__(self):
            self.calls = 0
            self.keys = []

        def eval(self, script, key_count, key, window_ms, limit, member):
            self.calls += 1
            self.keys.append(key)
            return [1, 0] if self.calls == 1 else [0, 5]

    shared_quota = SharedQuota()
    monkeypatch.setenv("FORGELAB_DEMO_REDIS_URL", "redis://example.invalid:6379/0")
    monkeypatch.setattr(api_index, "_get_generation_redis_client", lambda: shared_quota, raising=False)
    monkeypatch.setattr(api_index, "GENERATION_RATE_LIMIT", 1, raising=False)
    monkeypatch.setattr(api_index, "_generation_buckets", OrderedDict(), raising=False)
    _use_fake_world_generator(monkeypatch, tmp_path / "world")

    payload = {"template_name": "task_manager_api", "mutation_id": "pagination_boundary"}
    first = client.post("/api/v1/worlds/generate", json=payload)
    monkeypatch.setattr(api_index, "_generation_buckets", OrderedDict(), raising=False)
    second = client.post("/api/v1/worlds/generate", json=payload)

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.headers["retry-after"] == "5"
    assert shared_quota.calls == 2
    assert shared_quota.keys[0] == shared_quota.keys[1]
    assert "testclient" not in shared_quota.keys[0]


def test_generate_world_fails_closed_when_shared_rate_limit_is_unavailable(monkeypatch, tmp_path):
    """Do not run costly generation when a configured shared quota store is unavailable."""

    class UnavailableQuota:
        def eval(self, *args):
            raise ConnectionError("backend unavailable")

    monkeypatch.setenv("FORGELAB_DEMO_REDIS_URL", "redis://example.invalid:6379/0")
    monkeypatch.setattr(api_index, "_get_generation_redis_client", lambda: UnavailableQuota(), raising=False)
    generated = _use_fake_world_generator(monkeypatch, tmp_path / "world")

    response = client.post(
        "/api/v1/worlds/generate",
        json={"template_name": "task_manager_api", "mutation_id": "pagination_boundary"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Generation quota service unavailable"
    assert not generated


def test_generate_world_removes_temporary_repository(monkeypatch, tmp_path):
    """Delete generated repository files once the response is constructed."""
    generated = _use_fake_world_generator(monkeypatch, tmp_path / "legacy-world")

    resp = client.post(
        "/api/v1/worlds/generate",
        json={"template_name": "task_manager_api", "mutation_id": "pagination_boundary"},
    )

    assert resp.status_code == 200
    assert generated
    assert all(not directory.exists() for directory in generated)


def test_mutations_filtered_by_template():
    """Test GET /api/v1/mutations?template_name=... filters to compatible mutations"""
    resp = client.get("/api/v1/mutations", params={"template_name": "task_manager_api"})
    assert resp.status_code == 200
    data = resp.json()
    ids = {m["mutation_id"] for m in data["mutations"]}
    assert ids == {"pagination_boundary", "empty_search", "duplicate_records"}


def test_generate_task():
    """Test POST /api/v1/tasks/generate from a generated world"""
    w_resp = client.post(
        "/api/v1/worlds/generate", json={"template_name": "task_manager_api", "mutation_id": "pagination_boundary"}
    )
    assert w_resp.status_code == 200
    world_id = w_resp.json()["world_id"]

    t_resp = client.post("/api/v1/tasks/generate", json={"world_id": world_id})
    assert t_resp.status_code == 200
    data = t_resp.json()
    assert data["world_id"] == world_id
    assert "task_id" in data
    assert data["description"]


def main():
    print("=" * 60)
    print("ForgeLab Vercel API Test Suite")
    print("=" * 60)
    print()

    tests = [
        ("Health Check", test_health),
        ("Root Page", test_root),
        ("Templates List", test_templates),
        ("Mutations List", test_mutations),
        ("Generate World", test_generate_world),
        ("Experiments", test_experiments),
        ("Benchmark", test_benchmark),
        ("API Docs", test_api_docs),
        ("404 Handling", test_404),
        ("OpenAPI Schema", test_openapi),
        ("CORS Preflight", test_cors_preflight),
    ]

    passed = 0
    failed = 0
    for name, test_fn in tests:
        try:
            test_fn()
            passed += 1
            print(f"  ✓ {name}")
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            failed += 1

    print()
    print("=" * 60)
    print(f"Results: {passed} passed, {failed} failed out of {len(tests)}")
    print("=" * 60)

    if failed > 0:
        sys.exit(1)
    print("\n✅ All Vercel API endpoints verified!")


if __name__ == "__main__":
    main()
