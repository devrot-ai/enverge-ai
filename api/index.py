"""Vercel serverless handler for ForgeLab.

This is a lightweight FastAPI app that runs on Vercel's serverless Python runtime.
It imports forge modules lazily to avoid cold-start failures.
"""

import hashlib
import logging
import os
import secrets
import tempfile
import time
from collections import OrderedDict, deque
from pathlib import Path
from threading import Lock

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from forge import __version__

logger = logging.getLogger(__name__)

# Vercel environment setup
os.environ.setdefault("FORGELAB_DATABASE_URL", "sqlite:///tmp/forgelab.db")
os.environ.setdefault("FORGELAB_ENV", "vercel")

app = FastAPI(
    title="ForgeLab",
    description="Adaptive environment factory for autonomous software engineering agents.",
    version=__version__,
)


def _positive_int_from_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


_configured_origins = [
    origin.strip().rstrip("/")
    for origin in os.environ.get(
        "FORGELAB_ALLOWED_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if origin.strip()
]
if "*" in _configured_origins:
    raise ValueError("FORGELAB_ALLOWED_ORIGINS must list explicit origins, not '*'")
ALLOWED_ORIGINS = _configured_origins or ["http://localhost:3000", "http://127.0.0.1:3000"]

GENERATION_RATE_LIMIT = _positive_int_from_env("FORGELAB_DEMO_GENERATION_LIMIT", 10)
GENERATION_RATE_WINDOW_SECONDS = _positive_int_from_env("FORGELAB_DEMO_RATE_WINDOW_SECONDS", 60)
_MAX_RATE_LIMIT_CLIENTS = 2048
_generation_buckets: OrderedDict[str, deque[float]] = OrderedDict()
_generation_rate_lock = Lock()
_generation_redis_client = None
_generation_redis_url = None

_GENERATION_RATE_LIMIT_SCRIPT = """
local now_parts = redis.call("TIME")
local now = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
redis.call("ZREMRANGEBYSCORE", KEYS[1], "-inf", now - window)
local count = redis.call("ZCARD", KEYS[1])
if count >= limit then
    local first = redis.call("ZRANGE", KEYS[1], 0, 0, "WITHSCORES")
    local retry = window - (now - tonumber(first[2]))
    return {0, math.max(1, math.ceil(retry / 1000))}
end
redis.call("ZADD", KEYS[1], now, ARGV[3])
redis.call("PEXPIRE", KEYS[1], window)
return {1, 0}
"""


# Only allow the configured frontend origins; same-origin requests need no CORS entry.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)


class WorldGenerateRequest(BaseModel):
    template_name: str = Field(default="task_manager_api", min_length=1, max_length=64)
    mutation_id: str | None = Field(default=None, min_length=1, max_length=64)


class TaskGenerateRequest(BaseModel):
    world_id: str = Field(min_length=1, max_length=160)


def _get_generation_redis_client():
    """Create a Redis client only when a shared demo quota store is configured."""
    global _generation_redis_client, _generation_redis_url

    redis_url = os.environ.get("FORGELAB_DEMO_REDIS_URL", "").strip()
    if not redis_url:
        return None
    if redis_url != _generation_redis_url:
        from redis import Redis

        _generation_redis_client = Redis.from_url(
            redis_url,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        _generation_redis_url = redis_url
    return _generation_redis_client


def enforce_generation_rate_limit(request: Request) -> None:
    """Apply a shared quota when configured, otherwise use a per-process quota."""
    client_key = request.client.host if request.client else "unknown"
    try:
        redis_client = _get_generation_redis_client()
        if redis_client is not None:
            hashed_client = hashlib.sha256(client_key.encode("utf-8")).hexdigest()
            quota_key = f"forgelab:demo:generation:{hashed_client}"
            result = redis_client.eval(
                _GENERATION_RATE_LIMIT_SCRIPT,
                1,
                quota_key,
                GENERATION_RATE_WINDOW_SECONDS * 1000,
                GENERATION_RATE_LIMIT,
                secrets.token_hex(16),
            )
            allowed, retry_after = int(result[0]), int(result[1])
            if allowed not in (0, 1):
                raise ValueError("Invalid shared quota response")
            if not allowed:
                raise HTTPException(
                    status_code=429,
                    detail="World generation quota exceeded; retry later.",
                    headers={"Retry-After": str(max(1, retry_after))},
                )
            return
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Shared demo rate limiter is unavailable (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Generation quota service unavailable",
            headers={"Retry-After": "5"},
        ) from exc

    now = time.monotonic()
    with _generation_rate_lock:
        bucket = _generation_buckets.get(client_key)
        if bucket is None:
            bucket = deque()
            _generation_buckets[client_key] = bucket
        while bucket and now - bucket[0] >= GENERATION_RATE_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= GENERATION_RATE_LIMIT:
            retry_after = max(1, int(GENERATION_RATE_WINDOW_SECONDS - (now - bucket[0])))
            _generation_buckets.move_to_end(client_key)
            raise HTTPException(
                status_code=429,
                detail="World generation quota exceeded; retry later.",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)
        _generation_buckets.move_to_end(client_key)
        while len(_generation_buckets) > _MAX_RATE_LIMIT_CLIENTS:
            _generation_buckets.popitem(last=False)


@app.get("/api/health")
async def health():
    """Health check endpoint."""
    return {
        "status": "ok",
        "version": __version__,
        "environment": os.environ.get("FORGELAB_ENV", "unknown"),
    }


@app.get("/", response_class=HTMLResponse)
async def root():
    """Serve the landing page."""
    public_index = Path(__file__).parent.parent / "public" / "index.html"
    if public_index.exists():
        try:
            content = public_index.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            content = public_index.read_text(encoding="latin-1")
        return HTMLResponse(content=content)
    return HTMLResponse(
        content="""
        <html><head><title>ForgeLab</title></head>
        <body><h1>ForgeLab</h1>
        <p>API is running. Visit <a href="/api/health">/api/health</a>.</p>
        </body></html>
        """
    )



@app.get("/api/v1/root")
async def root_info():
    """Root API info endpoint."""
    return {
        "name": "ForgeLab",
        "version": __version__,
        "description": "Adaptive environment factory for autonomous software engineering agents.",
        "docs": "/docs",
        "health": "/api/health",
    }


@app.get("/api/v1/templates")
async def list_templates_endpoint():
    """List all available environment templates."""
    try:
        from forge.world_factory.templates import list_templates
        templates = list_templates()
        return {"templates": templates}
    except Exception:
        logger.exception("Could not list templates")
        raise HTTPException(status_code=500, detail="Could not list templates")


@app.get("/api/v1/mutations")
async def list_mutations_endpoint(template_name: str | None = None):
    """List available bug mutations (optionally filtered by template)."""
    try:
        from forge.world_factory.seeder import get_mutation, list_mutations

        mutation_ids = list_mutations()
        if template_name and template_name in TEMPLATE_MUTATIONS:
            allowed = set(TEMPLATE_MUTATIONS[template_name])
            mutation_ids = [m for m in mutation_ids if m in allowed]
        mutations = []
        for mid in mutation_ids:
            m = get_mutation(mid)
            if m:
                mutations.append({
                    "mutation_id": m.get("id", mid),
                    "name": m.get("name", ""),
                    "description": m.get("description", ""),
                    "capabilities": m.get("capabilities", []),
                    "difficulty": m.get("difficulty", 1),
                })
        return {"mutations": mutations}
    except Exception:
        logger.exception("Could not list mutations")
        raise HTTPException(status_code=500, detail="Could not list mutations")


# Mapping of templates to their compatible mutations for auto-selection
TEMPLATE_MUTATIONS = {
    "task_manager_api": ["pagination_boundary", "empty_search", "duplicate_records"],
    "data_pipeline": ["null_handling", "date_parsing", "duplicate_detection"],
    "flask_app": ["session_timeout", "password_hash", "csrf_token"],
    "express_api": ["cors_bypass", "rate_limit_off", "input_injection"],
    "django_app": ["sql_injection", "csrf_missing", "open_redirect"],
    "typescript_api": ["error_leak", "input_validation"],
    "go_service": ["nil_pointer", "resource_leak"],
    "react_app": ["xss_injection"],
    "spring_service": ["transaction_leak", "n_plus_one", "validation_bypass"],
    "config_manager": ["env_override", "secret_exposure", "merge_conflict"],
    "browser_automation": ["xss_reflected", "clickjacking", "auth_bypass"],
    "database_query": ["sql_injection", "n_plus_one_query", "missing_index"],
    "api_integration": ["rate_limit_bypass", "auth_token_leak", "schema_mismatch"],
    "dsl": ["syntax_error", "type_coercion", "undefined_reference"],
}


@app.post("/api/v1/worlds/generate", dependencies=[Depends(enforce_generation_rate_limit)])
async def generate_world(req: WorldGenerateRequest):
    """Generate a new world from a template with a bug mutation.

    Accepts JSON body:
    {
        "template_name": "task_manager_api",
        "mutation_id": "pagination_boundary"  # optional, auto-selects if null
    }
    """
    try:
        from forge.world_factory.generator import WorldGenerator
        from forge.world_factory.seeder import get_mutation

        template_name = req.template_name
        mutation_id = req.mutation_id
        compatible_mutations = TEMPLATE_MUTATIONS.get(template_name)
        if compatible_mutations is None:
            raise HTTPException(status_code=400, detail=f"Unknown template: {template_name}")

        # Auto-select a mutation if not provided
        if not mutation_id:
            if compatible_mutations:
                mutation_id = compatible_mutations[0]
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"No mutation available for template: {template_name}",
                )

        if mutation_id not in compatible_mutations:
            raise HTTPException(
                status_code=400,
                detail=f"Mutation '{mutation_id}' is not supported for template '{template_name}'",
            )

        # Verify mutation exists
        mutation = get_mutation(mutation_id)
        if not mutation:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown mutation: {mutation_id}",
            )

        seed = secrets.randbelow(2**32)
        with tempfile.TemporaryDirectory(prefix="forgelab-demo-world-") as output_dir:
            world_gen = WorldGenerator(output_dir=output_dir)
            spec = world_gen.generate(
                template_name=template_name,
                mutation_id=mutation_id,
                seed=seed,
            )

        return {
            "world_id": spec.world_id,
            "template": spec.template_name,
            "mutation": spec.mutation_id,
            "seed": spec.seed,
            "capabilities": spec.metadata.get("capabilities", []),
            "description": spec.metadata.get("description", ""),
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("World generation failed")
        raise HTTPException(status_code=500, detail="World generation failed")


@app.post("/api/v1/tasks/generate")
async def generate_task(req: TaskGenerateRequest):
    """Generate a task from a world.

    Accepts JSON body:
    {
        "world_id": "world-42-task_manager_api-pagination_boundary"
    }
    """
    try:
        from forge.core.schemas import WorldSpec
        from forge.task_factory.generator import TaskGenerator

        # Reconstruct from the canonical ID; serverless instances do not share memory.
        parts = req.world_id.split("-", 3)
        if len(parts) != 4 or parts[0] != "world" or not parts[1].isdigit():
            raise HTTPException(status_code=404, detail="World not found")
        template_name, mutation_id = parts[2], parts[3]
        if mutation_id not in TEMPLATE_MUTATIONS.get(template_name, []):
            raise HTTPException(status_code=404, detail="World not found")
        world_spec = WorldSpec(
            world_id=req.world_id,
            world_type="python_repo",
            template_name=template_name,
            template_version="1.0.0",
            mutation_id=mutation_id,
            seed=int(parts[1]),
        )

        task_gen = TaskGenerator()
        task_spec = task_gen.generate_from_world(world_spec)

        return {
            "task_id": task_spec.task_id,
            "world_id": task_spec.world_id,
            "description": task_spec.description,
            "difficulty": task_spec.difficulty_level,
            "category": task_spec.category.value if hasattr(task_spec.category, "value") else str(task_spec.category),
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Task generation failed")
        raise HTTPException(status_code=500, detail="Task generation failed")


@app.get("/api/v1/experiments")
async def list_experiments():
    """List all preset experiments."""
    return {
        "experiments": [
            {"id": "A", "name": "Static vs Adaptive Curriculum", "description": "Compare static task selection vs adaptive curriculum."},
            {"id": "B", "name": "Random vs Validated Environments", "description": "Compare randomly generated vs validated environments."},
            {"id": "C", "name": "Generic vs Targeted Challenges", "description": "Compare generic tasks vs targeted skill-building tasks."},
            {"id": "D", "name": "Single-agent vs Independent Verification", "description": "Compare single-agent verification vs independent test execution."},
            {"id": "ablation_tools", "name": "Tool Ablation Study", "description": "Measure impact of removing tools one by one."},
            {"id": "difficulty_scaling", "name": "Difficulty Scaling", "description": "Measure agent performance across difficulty levels."},
            {"id": "cross_template", "name": "Cross-Template Generalization", "description": "Run same agent across all templates."},
        ]
    }


@app.get("/api/v1/benchmark")
async def benchmark_info():
    """Get benchmark information."""
    return {
        "templates": 14,
        "mutations": 37,
        "agents": 6,
        "tests": 657,
        "description": "ForgeLab benchmark suite with 14 templates and 37 mutations.",
    }


@app.get("/api/v1/docs")
async def api_docs():
    """Get API documentation."""
    return {
        "endpoints": [
            {"path": "/health", "method": "GET", "description": "Health check"},
            {"path": "/", "method": "GET", "description": "Landing page"},
            {"path": "/api/v1/templates", "method": "GET", "description": "List templates"},
            {"path": "/api/v1/mutations", "method": "GET", "description": "List mutations"},
            {"path": "/api/v1/worlds/generate", "method": "POST", "description": "Generate world"},
            {"path": "/api/v1/experiments", "method": "GET", "description": "List experiments"},
            {"path": "/api/v1/benchmark", "method": "GET", "description": "Benchmark info"},
        ]
    }


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """Catch-all for unhandled exceptions."""
    logger.exception("Unhandled Vercel API exception", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error"},
    )
