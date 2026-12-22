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

# Add TRL, Transformers, and PyTorch for GRPO training
pip install -e ".[training]"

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
├── storage/        # Local and S3-compatible artifacts
├── jobs/           # Redis/RQ job dispatch and worker handlers
├── training/       # Trajectory export, rewards, data curation
├── api/            # FastAPI REST backend
├── db/             # SQLAlchemy models and Alembic migrations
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
forgelab worker                     # Start a Redis/RQ worker
forgelab jobs list                  # Inspect background jobs
forgelab jobs status JOB_ID         # Show a job result
forgelab --help                     # List commands
```

## Local services

The Compose stack starts the API, sandbox worker, and CPU-only GRPO worker with PostgreSQL, Redis, and RustFS S3-compatible artifact storage:

```bash
docker compose up --build
```

The API is available at `http://localhost:8000` and RustFS's console at `http://localhost:9001`. Host tools can reach PostgreSQL at `127.0.0.1:15432` and Redis at `127.0.0.1:16379`; both ports are bound to loopback, while containers use the standard internal ports. This local-only stack runs a privileged Docker-in-Docker service so the worker can launch sandbox containers; do not expose or deploy that configuration as-is. RustFS's disk-check bypass is enabled only because the local named volumes share one physical Docker disk; production must use distinct storage devices. Compose uses development-only database and object-store credentials; replace them and provision production credentials and buckets through your deployment platform.

Use `GET /health` for API liveness and `GET /ready` for readiness. Readiness checks PostgreSQL, the configured artifact store, and Redis when a queue URL is set; it returns `503` if any configured dependency is unavailable. The Compose API health check uses `/ready`.

When `FORGELAB_REDIS_URL` is configured, `POST /api/v1/jobs` accepts `task_id`, optional `agent_id` and `experiment_id`, plus `max_attempts` (1–5). It returns durable `job_id` and `run_id` values; use `GET /api/v1/jobs`, `GET /api/v1/jobs/{job_id}`, or `POST /api/v1/jobs/{job_id}/retry` to inspect or retry a failed job. The existing `POST /api/v1/runs` route also uses the queue when Redis is configured; without it, it retains its local background-task behavior.

## Fine-tuning and RL training

The optional `training` extra provides TRL-backed GRPO, SFT, and DPO jobs. `POST /api/v1/training/jobs` accepts `algorithm` (`grpo`, `sft`, or `dpo`), `run_ids` (empty selects eligible runs), `held_out_task_ids`, `model_name`, optional `model_revision`, learning rate, step count, token limits, and a reproducibility seed. GRPO also accepts `num_generations` (2–8); DPO requires explicit `preferences` that pair distinct runs from the same task. Only passed runs with a successful persisted verifier result and trajectory actions are used; failed, unverified, and held-out/validation/test tasks are excluded. The trainers record algorithm/model/TRL/Transformers versions, resolved model revision, seed, selected run/task IDs, and a dataset digest, then store model artifacts in the configured artifact store. Remote model loads require safe-tensor weights; legacy pickle checkpoints are rejected rather than loaded unsafely.

Training jobs require the Compose `training-worker` image or a worker installed with `pip install -e ".[all,training]"`; model download access and enough CPU/GPU memory are deployment responsibilities. GRPO uses a reference-action similarity signal, not a substitute for held-out task evaluation. PPO is unsupported.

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
| `FORGELAB_ENVIRONMENT` | `development` | Runtime environment; non-development environments require API authentication |
| `FORGELAB_AUTH_MODE` | `token` | API authentication (`token` or `aws_alb_oidc`) |
| `FORGELAB_API_TOKEN` | | Shared bearer token for single-tenant `token` mode; at least 32 ASCII characters and required outside development/test |
| `FORGELAB_TRUSTED_ORIGINS` | | Comma-separated HTTPS origins allowed to make state-changing AWS OIDC requests |
| `FORGELAB_ALB_REGION` | | AWS region used to retrieve the ALB signing key in `aws_alb_oidc` mode |
| `FORGELAB_ALB_EXPECTED_SIGNER_ARN` | | Exact Application Load Balancer ARN expected to sign OIDC claims |
| `FORGELAB_ALB_EXPECTED_ISSUER` | | HTTPS issuer configured in the ALB OIDC action |
| `FORGELAB_ALB_EXPECTED_CLIENT_ID` | | OIDC client ID expected in the signed ALB claim header |
| `FORGELAB_ALB_ALLOWED_SUBJECTS` | | Comma-separated OIDC `sub` allowlist; resources are scoped to each subject |
| `FORGELAB_DATABASE_URL` | `sqlite:///./forgelab.db` | Database connection URL |
| `FORGELAB_DATABASE_HOST` | | Managed PostgreSQL host; enables component-based URL construction when no full URL is set |
| `FORGELAB_DATABASE_USERNAME` | | PostgreSQL username for component-based connection configuration |
| `FORGELAB_DATABASE_PASSWORD` | | PostgreSQL password; inject from a secret manager, not a committed environment file |
| `FORGELAB_DATABASE_NAME` | | PostgreSQL database name for component-based connection configuration |
| `FORGELAB_DATABASE_PORT` | `5432` | PostgreSQL port for component-based connection configuration |
| `FORGELAB_DATABASE_CONNECT_TIMEOUT_SECONDS` | `3` | PostgreSQL connection timeout in seconds |
| `FORGELAB_ARTIFACT_STORE` | `local` | Artifact backend (`local` or `s3`) |
| `FORGELAB_ARTIFACT_DIR` | `./artifacts` | Local artifact-store root |
| `FORGELAB_S3_BUCKET` | | Bucket for S3-compatible artifacts |
| `FORGELAB_S3_ENDPOINT_URL` | | Optional endpoint for S3-compatible services such as RustFS or MinIO |
| `FORGELAB_S3_REGION` | `us-east-1` | S3 region |
| `FORGELAB_S3_ACCESS_KEY_ID` | | Optional explicit S3 access key; otherwise use the AWS credential chain |
| `FORGELAB_S3_SECRET_ACCESS_KEY` | | Optional explicit S3 secret key; otherwise use the AWS credential chain |
| `FORGELAB_S3_CONNECT_TIMEOUT_SECONDS` | `2` | Readiness-only S3 connection timeout in seconds |
| `FORGELAB_S3_READ_TIMEOUT_SECONDS` | `3` | Readiness-only S3 response timeout in seconds |
| `FORGELAB_REDIS_URL` | | Redis URL for durable background jobs; absent means `/runs` uses its local fallback |
| `FORGELAB_JOB_QUEUE` | `forgelab` | RQ agent-run queue name |
| `FORGELAB_TRAINING_QUEUE` | `forgelab-training` | RQ queue for model-training jobs |
| `FORGELAB_JOB_TIMEOUT_SECONDS` | `14400` | Maximum RQ job runtime |
| `FORGELAB_JOB_STALE_AFTER_SECONDS` | `FORGELAB_JOB_TIMEOUT_SECONDS + 60` | Age before a running job is recovered after worker restart |
| `FORGELAB_TRAINING_MODEL` | `HuggingFaceTB/SmolLM2-135M-Instruct` | Default training model |
| `FORGELAB_TRAINING_MODEL_REVISION` | | Optional pinned model revision |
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

The main FastAPI service supports a shared bearer token or AWS Application Load Balancer OIDC. In production, set `FORGELAB_ENVIRONMENT=production` and either use `FORGELAB_AUTH_MODE=token` with a random `FORGELAB_API_TOKEN` of at least 32 ASCII characters, or use `FORGELAB_AUTH_MODE=aws_alb_oidc` with the ALB settings, `FORGELAB_ALB_ALLOWED_SUBJECTS`, and `FORGELAB_TRUSTED_ORIGINS`. OIDC mode verifies the ALB's signed `x-amzn-oidc-data` claim against the regional public key and pins its signer ARN, issuer, and client ID; it does not trust the unsigned identity header. Worlds, tasks, runs, experiments, jobs, curriculum records, and training inputs are scoped to the verified subject; legacy ownerless rows remain inaccessible until explicitly assigned. State-changing OIDC requests require an exact trusted HTTPS `Origin`, `/health` and `/ready` remain public, and the separate Vercel demo API uses its own quota controls. Roles, administrator access, and shared workspaces are not implemented. Token mode remains single-tenant.

Use SQLite for local development or a PostgreSQL URL for a shared deployment. ForgeLab applies schema changes through Alembic; a complete existing SQLite schema is adopted without copying records, while partial or unknown schemas stop startup rather than being reset. Older `FORGELAB_DB` and `FORGELAB_DB_PATH` path settings remain supported for SQLite. Set `FORGELAB_ARTIFACT_STORE=s3` for durable multi-instance artifacts; world directories and run results are kept in the configured bucket, while active workspaces remain local and temporary.

## Testing

```bash
pytest tests/ -v
```

The suite covers the API, world generation, agents, evaluation, sandbox, training, migrations, and integration tests.

## Limitations

- **Docker required for hidden tests.** Without a Docker daemon, the verifier can't run hidden test suites in isolation. Runs are marked as `environment_failure` — the safe default.
- **OpenAI agent needs an API key.** Install `openai` and set `FORGELAB_API_KEY`. Without it, use MockAgent or RuleBasedAgent.
- **Training has deployment requirements.** GRPO, SFT, and DPO are implemented with tiny-model parameter-update tests; larger runs need the optional training extra, model access, and suitable CPU/GPU memory. PPO is unsupported.
- **Compose is a local development stack.** Its privileged Docker-in-Docker service and sample credentials are not production defaults; use managed services and deployment-specific secret handling.

## What's Next

- Apply and validate the AWS template in staging in both independent regions, including backup restoration and alert delivery.
- Add role-based administration and shared-workspace policies only if needed; per-subject ownership is enforced, but user roles are not implemented.
- Validate GPU-backed training at realistic scale and document its resource and cost profile.
- Implement PPO only after it has a real trainer and weight-update acceptance tests.

See the [production deployment guide](docs/DEPLOYMENT.md) and [AWS regional template guide](deploy/aws/README.md) for the operator checklist. For the full roadmap see [ROADMAP.md](docs/ROADMAP.md).

## Research References

1. [Microsoft Echoverse](https://github.com/microsoft/Echoverse) — Environment construction and grounded evaluation
2. [Orchard-Agentic](https://microsoft.github.io/Orchard-Agentic/) — AutoEnvScaling and Self-HPO
3. [Agent Lightning](https://github.com/microsoft/agent-lightning) — RL for coding agents
4. [Hugging Face TRL](https://github.com/huggingface/trl) — RL training library

## License

MIT
