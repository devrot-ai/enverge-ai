"""Vercel serverless handler for ForgeLab.

This is a lightweight FastAPI app that runs on Vercel's serverless Python runtime.
It imports forge modules lazily to avoid cold-start failures.
"""

import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

# Vercel environment setup
os.environ.setdefault("FORGELAB_DATABASE_URL", "sqlite:///tmp/forgelab.db")
os.environ.setdefault("FORGELAB_ENV", "vercel")

app = FastAPI(
    title="ForgeLab",
    description="Adaptive environment factory for autonomous software engineering agents.",
    version="0.9.0",
)

# Allow the Next.js frontend to call the API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class WorldGenerateRequest(BaseModel):
    template_name: str = "task_manager_api"
    mutation_id: str | None = None


class TaskGenerateRequest(BaseModel):
    world_id: str


@app.get("/api/health")
async def health():
    """Health check endpoint."""
    return {
        "status": "ok",
        "version": "0.9.0",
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
        "version": "0.9.0",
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
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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


# In-memory cache of recently generated worlds (per warm serverless instance)
_generated_worlds: dict[str, Any] = {}


@app.post("/api/v1/worlds/generate")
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

        # Auto-select a mutation if not provided
        if not mutation_id:
            compatible = TEMPLATE_MUTATIONS.get(template_name, [])
            if compatible:
                mutation_id = compatible[0]
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"No mutation available for template: {template_name}",
                )

        # Verify mutation exists
        mutation = get_mutation(mutation_id)
        if not mutation:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown mutation: {mutation_id}",
            )

        world_gen = WorldGenerator(output_dir=tempfile.mkdtemp())
        spec = world_gen.generate(
            template_name=template_name,
            mutation_id=mutation_id,
            seed=int(uuid.uuid4().node) % 10000,
        )
        _generated_worlds[spec.world_id] = spec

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
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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

        world_spec = _generated_worlds.get(req.world_id)
        if world_spec is None:
            # Reconstruct WorldSpec from canonical world_id: world-{seed}-{template}-{mutation}
            parts = req.world_id.split("-", 3)
            if len(parts) == 4 and parts[0] == "world":
                seed_val = int(parts[1]) if parts[1].isdigit() else 0
                world_spec = WorldSpec(
                    world_id=req.world_id,
                    world_type="python_repo",
                    template_name=parts[2],
                    template_version="1.0.0",
                    mutation_id=parts[3],
                    seed=seed_val,
                )
            else:
                raise HTTPException(status_code=404, detail=f"World not found: {req.world_id}")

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
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error", "detail": str(exc)},
    )
