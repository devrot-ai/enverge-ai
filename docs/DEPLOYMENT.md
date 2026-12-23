# Production deployment guide

This guide describes the production controls ForgeLab deployments need; it is not a cloud deployment template or a certification of any managed provider. The Docker Compose stack is for local development only. It includes development credentials and a privileged Docker-in-Docker service and must not be exposed as a production stack.

For AWS, see the [regional Terraform reference template](../deploy/aws/README.md). It targets independent Mumbai and Northern Virginia stacks and lists the staging checks and remaining production gaps.

## Service layout

- Run the FastAPI service, agent-run worker, and training worker as separate services. Scale each independently and keep the workers off public ingress. Run API, migration, and training containers as non-root; the Docker-socket agent worker is a separate, higher-trust host service.
- Use PostgreSQL for structured records and job status, Redis for RQ dispatch, and private S3-compatible object storage for worlds, run outputs, and trained models.
- Keep PostgreSQL, Redis, and object storage on private networks. Expose the API only through a TLS-terminating ingress or gateway.
- Use a dedicated, isolated host or VM for Docker-based sandbox execution. Do not expose an unauthenticated Docker daemon or copy Compose's privileged Docker-in-Docker setup into production.

## Access and secrets

- For a standalone deployment, set `FORGELAB_ENVIRONMENT=production`, `FORGELAB_AUTH_MODE=token`, and a random `FORGELAB_API_TOKEN` of at least 32 ASCII characters; token mode is a shared single-tenant boundary. For AWS ALB OIDC, set `FORGELAB_AUTH_MODE=aws_alb_oidc`, `FORGELAB_TRUSTED_ORIGINS`, `FORGELAB_ALB_REGION`, `FORGELAB_ALB_EXPECTED_SIGNER_ARN`, `FORGELAB_ALB_EXPECTED_ISSUER`, `FORGELAB_ALB_EXPECTED_CLIENT_ID`, and a non-empty `FORGELAB_ALB_ALLOWED_SUBJECTS` allowlist. The API verifies the signed `x-amzn-oidc-data` JWT, rejects authenticated subjects outside the allowlist, and scopes worlds, tasks, runs, experiments, jobs, curriculum records, and training inputs to the verified subject. Existing records with no owner remain inaccessible in OIDC mode until a controlled migration assigns ownership after review. State-changing OIDC requests must carry an allowed HTTPS `Origin` to reduce CSRF risk. Do not trust the unsigned `x-amzn-oidc-identity` header. Keep the service reachable only through the authenticated ALB; `/health` and `/ready` remain public for probes. Roles, administrator access, and shared workspaces are not implemented. CORS settings do not authenticate callers.
- Put database, Redis, object-store, and model-provider credentials in the deployment platform's secret manager. Do not bake them into images, commit `.env` files, or place credentials in job payloads.
- Use separate least-privilege service identities for API, agent workers, and training workers. Grant object-store access only to the required bucket and rotate credentials using the provider's secret-management process.
- Restrict inbound traffic to the API and outbound traffic to only the dependencies each service needs. Agent code continues to run in the existing no-network sandbox; model downloads belong to the separate training worker.
- Set explicit allowed web origins, request limits, and rate limits at the gateway. Do not rely on process-local quotas for a multi-instance deployment.

## Database rollout

- Set `FORGELAB_DATABASE_URL` to the managed PostgreSQL URL and configure TLS according to the provider. Keep `FORGELAB_DATABASE_CONNECT_TIMEOUT_SECONDS` bounded.
- Take a recoverable database backup before schema upgrades and test the upgrade against a staging copy first. ForgeLab uses Alembic and refuses to reset unrecognized or partial schemas.
- Automatic migrations default on only in development/test; production startup refuses an opt-in and expects a serialized Alembic release task. Run that task against the target database and require exit code zero before starting or updating API and worker services. The AWS reference stack supplies a one-shot Fargate task definition; it is an operator-run gate, not an automated release pipeline.
- Keep database credentials and connection capacity sized for the combined API and worker replicas; monitor connection saturation and migration failures.

## Data durability and recovery

- Enable managed PostgreSQL backups and point-in-time recovery where available. Define recovery-point and recovery-time objectives, retain backups according to policy, and run periodic restore drills into an isolated database.
- Enable object-store encryption, versioning or equivalent recovery protection, and lifecycle rules that match research-retention requirements. The AWS reference bucket keeps object versions indefinitely and only aborts incomplete multipart uploads after seven days; review storage cost and retention policy before deployment. Keep the bucket private and ensure referenced artifacts are not expired while database records still point to them.
- Configure Redis for the availability and persistence required by the queue workload. PostgreSQL stores ForgeLab job status, but RQ dispatch and queue metadata also depend on Redis; test worker recovery after Redis and worker restarts.
- In the AWS reference template, only the one-shot migration task receives the RDS master credential. It provisions the restricted runtime login before applying Alembic migrations, revokes inherited `CREATE` access to the `public` schema, and grants the API and worker login only required table/sequence access. API and worker tasks receive only that login's generated secret. Use the template with a dedicated database and validate this bootstrap against the target RDS PostgreSQL version before enabling services.
- Document the restore order: restore database and artifact objects, verify references and bucket access, restore Redis/queue service as needed, then start workers and API instances. Do not test a recovery procedure against the only production copy.

## Health, monitoring, and training

- Use `GET /health` for process liveness and `GET /ready` for configured database, Redis, and artifact-store connectivity. Readiness does not prove that a worker is consuming jobs or that training hardware is usable.
- Poll the authenticated `GET /api/v1/jobs/summary` endpoint for durable counts by status and job type, failures in the last hour, and oldest queued/running age. In OIDC mode, the summary is scoped to the signed-in subject; there is no cross-user admin view. Alert on queue age, recent failures, worker restarts, database capacity, artifact-store errors, and training-worker GPU memory/utilization.
- Centralize service logs and preserve job IDs for diagnosis; redact credentials and avoid logging secret-bearing environment values. The repository does not ship provider-specific dashboards or alert rules.
- Run training jobs on a separately sized worker pool. Pin model revisions, set job timeouts and resource limits, and validate model access, GPU compatibility, memory, throughput, and cost with representative workloads before promising production capacity. Current CI uses tiny offline models and is not a substitute for that validation.

## Pre-release checklist

- [ ] Select a cloud/provider and create private PostgreSQL, Redis, object storage, secret, and compute resources.
- [ ] Configure either production bearer-token mode or AWS ALB OIDC mode; verify bad signatures, wrong signer/client, missing identities, and non-owned resource access are rejected. Treat token mode as single-tenant; configure approved subject IDs for OIDC and do not assume roles or shared workspaces exist.
- [ ] Build and scan immutable API, worker, training, and sandbox images; keep the sandbox image and policies pinned.
- [ ] Run the serialized migration task once and require exit code zero before deploying API and workers; verify `/health`, `/ready`, a queued agent run, retry/failure behavior, and artifact retrieval.
- [ ] Complete a database and artifact restore drill; confirm retention and alert delivery.
- [ ] Configure `alarm_email`, confirm its SNS subscription, and tune CloudWatch thresholds from staging metrics.
- [ ] Run a representative GPU training workload and record hardware, model revision, throughput, and cost.
- [ ] Review the [security checklist](SECURITY.md) and confirm no development credentials or Docker daemon endpoints are publicly reachable.