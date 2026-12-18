# ForgeLab

A benchmark platform for coding agents.

ForgeLab creates buggy repositories, asks agents to fix them, and checks their work in a sandbox. It records results to help compare agents and shape future tasks.

## The Problem

Static benchmarks can be memorized, and a failed run may point to a bad task rather than a weak agent. ForgeLab generates tasks, validates them independently, and uses results to guide task selection.

It focuses on three things:

1. Generate tasks from reusable templates.
2. Separate agent failures from task and environment issues.
3. Adjust task difficulty based on results.

## How It Compares

| Project | What They Do | What ForgeLab Adds |
|---|---|---|
| [Echoverse](https://github.com/microsoft/Echoverse) | Stateful computer-use environments | Terminal-based code repair environments |
| [Orchard-Agentic](https://microsoft.github.io/Orchard-Agentic/) | Auto-scaling from agent rollouts | Validation-first generation with failure attribution |
| [Agent Lightning](https://github.com/microsoft/agent-lightning) | RL training for coding agents | Portable eval layer that works with any agent |

## Quick Start

```bash
# Install
cd forgelab
pip install -e .

# Check system
python -m forge.cli doctor

# Run end-to-end demo (no API keys required)
python examples/demo_pipeline.py

# Start API server
python -m uvicorn forge.api.app:app --reload --port 8000

# Start dashboard
streamlit run dashboard/app.py
```

## Sandboxed execution

ForgeLab runs agent-provided scripts and repository tests in Docker; it fails closed rather than executing them on the host. Install the package (which includes the Docker SDK), start the Docker daemon, then build the sandbox image:

```bash
pip install -e .
docker build -f Dockerfile.sandbox -t forgelab/sandbox:python3.11 .
```

Set `FORGELAB_SANDBOX_IMAGE` if you use a different image tag. CPU, memory, process, network, and timeout limits are configurable in `configs/default.yaml` or through the corresponding `FORGELAB_SANDBOX_*` environment variables.

## Public demo API

The world-generation endpoint accepts only supported template/mutation pairs, limits each client to 10 generations per 60 seconds by default, and removes generated repository files after returning the world metadata. Configure `FORGELAB_DEMO_GENERATION_LIMIT` and `FORGELAB_DEMO_RATE_WINDOW_SECONDS` to adjust the per-process quota, and set `FORGELAB_ALLOWED_ORIGINS` to a comma-separated list of exact frontend origins (wildcards are rejected). The default origins are local development addresses; same-origin production deployments do not need a CORS entry. Because serverless instances do not share in-memory rate-limit state, configure a platform-level quota as well when you need an aggregate deployment-wide limit.

## Architecture

![ForgeLab Architecture](docs/images/architecture.svg)

```
forge/
├── core/           # Schemas, config, errors, events
├── world_factory/  # Template-based broken repo generation
├── task_factory/   # Task spec creation and seed loading
├── validators/     # Independent validation
├── agents/         # Pluggable agents (4 built-in types)
├── runner/         # Run orchestration and trajectory recording
├── evaluation/     # Test verification and analysis
├── diagnosis/      # Failure attribution (6 categories)
├── curriculum/     # Adaptive task selection
├── experiments/    # Experiment management and stats
├── sandbox/        # Isolated execution (Docker; fails closed when unavailable)
├── training/       # Trajectory export, rewards, data curation
├── api/            # FastAPI REST backend
├── db/             # SQLAlchemy models (SQLite)
└── cli.py          # Command-line interface
```

## The Pipeline

![ForgeLab Pipeline](docs/images/pipeline.svg)

Worlds are validated before agents see them. Fixes are checked independently, and failures are attributed to the agent, task, or environment.

## In Action

### Overview Dashboard

Shows world, task, and run totals, pass rate, failure categories, and recent runs.

### Worlds Page

Lists generated repositories with their template, mutation, seed, and creation time.

### Tasks Page

Lists tasks with their world, category, difficulty, validation status, and description. Filter to show validated tasks only.

### Runs Page

Filter runs by agent, status, or result, then search by task or run ID. Expand a run to inspect its steps, verification, diagnosis, and code changes. Export results as JSON or CSV.

### Failure Analysis Page

Groups diagnoses by category and shows confidence scores and supporting evidence.

### Curriculum Page

Shows capability scores, selected tasks, and history. Task difficulty adjusts based on agent results.

### Experiments Page

Lists preset and custom experiments with status, agents, tasks, and results. Compare agents with statistical tests.

## What's Included

- **Worlds:** 14 templates and 37 bug mutations, from null handling to SQL injection.
- **Agents:** Mock, rule-based, script, OpenAI-compatible, Claude, and local Ollama/vLLM agents.
- **Evaluation:** Public and hidden tests, static checks, fuzzing, and code diffs.
- **Diagnosis:** Attributes failures to the agent, task, verifier, environment, or infrastructure.
- **Curriculum:** Tracks agent performance and adjusts task difficulty.
- **Experiments:** Presets, custom YAML runs, agent comparisons, and MLflow integration.
- **Interfaces:** FastAPI, a Streamlit dashboard, and the `forgelab` CLI.
- **Training data:** Export trajectories, curate examples, and version datasets.
- **Security:** Docker-based isolation with network and resource limits.

## CLI

```bash
forgelab init                       # Create a workspace
forgelab doctor                     # Check dependencies
forgelab world generate             # Create a world
forgelab run --task-id X            # Run an agent
forgelab benchmark run --agent mock # Run a benchmark
forgelab experiment run --preset A  # Run an experiment
forgelab export --format json       # Export results
forgelab serve                      # Start the API
forgelab --help                     # List commands
```

## Vercel demo

Deploy the serverless API and frontend with the Vercel CLI:

```bash
# Install Vercel CLI
npm i -g vercel

# Login and deploy
vercel login
vercel --prod
```

Live demo: [envergeai.vercel.app](https://envergeai.vercel.app/)

The demo includes an API browser and a world generator. Available endpoints:

| Endpoint | Purpose |
|---|---|
| `/api/health` | Service status |
| `/` | Landing page |
| `/api/v1/templates` | List templates |
| `/api/v1/mutations` | List mutations |
| `/api/v1/worlds/generate` | Generate a world |
| `/api/v1/experiments` | List experiment presets |
| `/api/v1/benchmark` | View benchmark stats |
| `/api/v1/docs` | API documentation |

Run `python -m pytest tests/test_vercel.py -v` to check the endpoints locally.

### Requires local setup

- Streamlit dashboard (`streamlit run dashboard/app.py`)
- Long-running agent executions (`forgelab run --task-id X`)
- Database persistence (Vercel uses ephemeral `/tmp` storage)

## Configuration

Environment variables:

| Variable | Default | Description |
|---|---|---|
| `FORGELAB_DATABASE_URL` | `sqlite:///./forgelab.db` | Database connection URL |
| `FORGELAB_PROVIDER` | `mock` | Agent provider (mock/openai) |
| `FORGELAB_API_KEY` | | API key for LLM agents |
| `FORGELAB_BASE_URL` | | Custom API base URL for compatible providers |
| `FORGELAB_MODEL` | | Model identifier |
| `FORGELAB_MAX_STEPS` | `50` | Max tool-call steps per run |
| `FORGELAB_SANDBOX_IMAGE` | `forgelab/sandbox:python3.11` | Docker image used for isolated runs |
| `FORGELAB_SANDBOX_MEMORY_LIMIT` | `512m` | Sandbox memory limit |
| `FORGELAB_SANDBOX_CPU_LIMIT` | `1.0` | Sandbox CPU limit |
| `FORGELAB_SANDBOX_TIMEOUT_SECONDS` | `300` | Sandbox execution timeout |
| `FORGELAB_SANDBOX_NETWORK_DISABLED` | `true` | Disable sandbox network access |
| `FORGELAB_SANDBOX_PROCESS_LIMIT` | `100` | Maximum sandbox processes |
| `FORGELAB_LOG_LEVEL` | `INFO` | Application log level |
| `FORGELAB_ALLOWED_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` | Comma-separated CORS origins for the demo API |
| `FORGELAB_DEMO_GENERATION_LIMIT` | `10` | World generations allowed per client per rate window |
| `FORGELAB_DEMO_RATE_WINDOW_SECONDS` | `60` | Demo generation quota window in seconds |
| `FORGELAB_DEMO_REDIS_URL` | | Optional Redis URL for a quota shared across serverless instances |

Without Redis, demo quotas remain process-local. Configure a shared Redis service for a global quota; requests fail closed with `503` if that configured service is unavailable. Keep its URL in deployment secrets.

## Testing

```bash
pytest tests/ -v
```

The suite covers the API, world generation, agents, evaluation, sandbox, training, migrations, and integration tests.

## Limitations

- **Docker required for hidden tests.** Without a Docker daemon, the verifier can't run hidden test suites in isolation. Runs are marked as `environment_failure` — the safe default.
- **OpenAI agent needs an API key.** Install `openai` and set `FORGELAB_API_KEY`. Without it, use MockAgent or RuleBasedAgent.
- **No model training yet.** The training adapter exports data and computes rewards, but actual RL training (GRPO/PPO) isn't implemented. The interface is ready for it.

## What's Next

- Docker-based verifier for production hidden test execution
- GRPO/PPO training adapter integration
- MLflow/W&B experiment tracking

For the full roadmap see [ROADMAP.md](docs/ROADMAP.md).

## Research References

1. [Microsoft Echoverse](https://github.com/microsoft/Echoverse) — Environment construction and grounded evaluation
2. [Orchard-Agentic](https://microsoft.github.io/Orchard-Agentic/) — AutoEnvScaling and Self-HPO
3. [Agent Lightning](https://github.com/microsoft/agent-lightning) — RL for coding agents
4. [Hugging Face TRL](https://github.com/huggingface/trl) — RL training library

## License

MIT
