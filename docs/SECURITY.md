# Security

ForgeLab executes untrusted, agent-generated code. Security is not optional — it is the foundation of the system.

## Core Principle: Fail-Closed

If Docker is unavailable, ForgeLab displays a clear setup error. **It never falls back to executing generated code on the host.** This is non-negotiable.

## Docker Sandbox Security

### Container Policies

| Policy | Setting | Rationale |
|--------|---------|-----------|
| User | Non-root user (UID 1000) | Prevents privilege escalation |
| Network | Disabled (`--network none`) | Prevents data exfiltration and external calls |
| Memory | Configurable limit (default: 512MB) | Prevents resource exhaustion |
| CPU | Configurable limit (default: 1.0) | Prevents resource exhaustion |
| Timeouts | Configurable per-run (default: 300s) | Prevents infinite loops |
| Filesystem | Read-only base, writable workspace only | Limits write access |
| Capabilities | All Linux capabilities dropped | Principle of least privilege |
| Privilege escalation | Prevented (`--security-opt no-new-privileges`) | Blocks setuid/setgid |
| Docker socket | Never mounted | Prevents container escape |

### Container Configuration

```python
# forge/sandbox/policies.py
SandboxPolicy(
    image="forgelab/sandbox:python3.11",
    memory_limit="512m",
    cpu_limit=1.0,
    network_disabled=True,
    non_root_user=True,
    user_id=1000,
    group_id=1000,
    read_only_rootfs=True,
    no_new_privileges=True,
    dropped_capabilities=["ALL"],
    process_limit=100,
    tmpfs_size="128m",
)
```

Build the image with `docker build -f Dockerfile.sandbox -t forgelab/sandbox:python3.11 .`. ForgeLab requires a reachable Docker daemon and this image before running repository tests or custom agent scripts; it does not fall back to host execution.

### Workspace Isolation

- Each run gets a fresh, isolated workspace directory.
- Only the assigned repository is mounted into the container.
- Hidden tests are mounted into a **separate** verification container.
- The agent container **never** has access to hidden test files.
- Reference solutions run in their own isolated workspace.

## Agent Tool Security

### Path Traversal Prevention

All filesystem operations validate that paths remain within the assigned workspace:

```python
def validate_path(workspace: Path, requested_path: str) -> Path:
    resolved = (workspace / requested_path).resolve()
    if not str(resolved).startswith(str(workspace.resolve())):
        raise PathTraversalError(f"Path escapes workspace: {requested_path}")
    return resolved
```

### Tool Allowlist

Agents have access to a controlled set of tools:

| Tool | Purpose | Restrictions |
|------|---------|-------------|
| `list_files` | List directory contents | Workspace-only paths |
| `read_file` | Read file contents | Workspace-only paths |
| `search_code` | Search for patterns | Workspace-only paths |
| `write_file` | Write file contents | Workspace-only paths |
| `run_public_tests` | Execute public tests | Command allowlist |
| `inspect_test_output` | View test results | Read-only |
| `inspect_git_diff` | View code changes | Read-only |
| `finish_task` | Signal completion | No side effects |

Agent tools do not execute commands on the host. Test tools use fixed pytest commands, and adapters that expose a shell run it only inside the restricted, no-network container.

### Input Validation

All tool arguments are validated against strict Pydantic schemas before execution.

## Credential Security

- API keys are stored in environment variables, never in code or configuration files.
- API keys are **never** logged.
- Host API keys are **never** inherited by agent containers; only explicitly supplied `ScriptAgent.extra_env` values are forwarded, and callers must not pass credentials there.
- API keys are **never** stored in the database.
- `.env.example` provides templates without real credentials.

## Data Security

### Trajectory Storage

Trajectories record all agent interactions but exclude:

- API credentials
- Host secrets
- Hidden test contents
- Reference solutions

### Database

- SQLite database stores metadata and serialized JSON.
- No raw API keys in any table.
- Foreign key constraints enforce referential integrity.

## Infrastructure Security

### Main API Authentication

- `FORGELAB_AUTH_MODE=token` uses `FORGELAB_API_TOKEN`; when configured, protected routes require an exact `Authorization: Bearer <token>` match. Outside development/test, a token of at least 32 ASCII characters is required.
- `FORGELAB_AUTH_MODE=aws_alb_oidc` validates the signed `x-amzn-oidc-data` JWT using the regional ALB key and checks the configured ALB signer ARN, OIDC issuer, client ID, and expiration. Never identify callers from the unsigned `x-amzn-oidc-identity` header.
- AWS OIDC mode requires `FORGELAB_ALB_REGION`, `FORGELAB_ALB_EXPECTED_SIGNER_ARN`, `FORGELAB_ALB_EXPECTED_ISSUER`, `FORGELAB_ALB_EXPECTED_CLIENT_ID`, and an exact `FORGELAB_TRUSTED_ORIGINS` HTTPS allowlist; the API fails closed when configuration or key verification is unavailable.
- State-changing AWS OIDC requests must carry an allowed `Origin`, reducing CSRF risk from Cognito's ALB session cookie. Keep the API same-origin unless additional origins are explicitly reviewed.
- `/health` and `/ready` are public for service probes. Verified identity is available as `request.state.user_id`, but the API does not yet enforce per-user roles or tenant ownership; keep the service private until those policies exist.
- The separate Vercel demo API is not covered by this token middleware and relies on its own public-demo controls.

### Public Demo Quotas

- Set `FORGELAB_DEMO_REDIS_URL` to a shared Redis service when deploying multiple serverless instances.
- Redis quotas use an atomic sliding window and hashed client identifiers; no raw client address is stored in the key.
- When Redis is configured but unavailable, world generation is rejected with `503` rather than bypassing the quota.
- Without Redis, the demo limiter is process-local and does not provide a deployment-wide quota.

### Interrupted Runs

- Cleanup handlers ensure containers are stopped and temporary files are deleted.
- Partial runs are recorded with `error` status for debugging.
- No orphaned containers or leaked resources.

### Resource Limits

- Maximum steps per run (configurable, default: 50).
- Maximum execution time per run (configurable, default: 300s).
- Maximum container count (configurable, default: 10).

## Security Checklist

Before running ForgeLab in production:

- [ ] Docker daemon is running and accessible
- [ ] Sandbox policy settings are appropriate for your environment
- [ ] API keys are set via environment variables
- [ ] A production API authentication mode is explicitly configured, with bearer-token or signed AWS ALB OIDC validation enabled
- [ ] `.env` file is not committed to version control
- [ ] Database file permissions are restricted
- [ ] Network isolation is verified for agent containers
- [ ] Resource limits are set appropriately
- [ ] Cleanup procedures are tested

## Known Limitations

1. **Docker is required.** Without Docker, ForgeLab cannot execute untrusted code safely.
2. **Host-level attacks.** If the Docker daemon is compromised, container isolation is bypassed. Run ForgeLab on a dedicated machine or VM.
3. **Side-channel attacks.** Timing-based side channels are not mitigated.
4. **Resource exhaustion.** While limits are set, a determined agent may still cause resource pressure through rapid container creation.

## Incident Response

If a security issue is discovered:

1. Stop all running containers: `docker rm -f $(docker ps -aq --filter label=forgelab)`
2. Preserve run artifacts for investigation
3. Review trajectory logs for the affected run
4. Report the issue with reproduction steps
5. Apply the fix and re-run validation
