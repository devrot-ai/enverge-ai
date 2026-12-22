# AWS regional deployment template

This Terraform configuration is a reviewable **reference template**, not a claim that ForgeLab has been deployed or production-certified on AWS. It creates one independent regional stack. The agreed examples are Mumbai (`ap-south-1`) and Northern Virginia (`us-east-1`); apply the template twice with separate Terraform workspaces, ACM certificates, Cognito domains, and API DNS names. Data, user pools, queues, and artifacts are not replicated between regions, and there is no automatic regional failover.

## Architecture

- Public Application Load Balancer with HTTPS, Cognito sign-in, and AWS WAF managed common rules and per-IP rate limiting.
- API tasks pin the ALB signer, Cognito issuer/client, require an explicit `allowed_oidc_subjects` allowlist, and use exact API `FORGELAB_TRUSTED_ORIGINS`; state-changing browser requests from other origins are rejected.
- Private ECS API, agent, and CPU-only training services use distinct task-execution roles and a restricted PostgreSQL login. API, migration, and training containers run as UID 10001; the Docker-socket agent worker remains a separate UID 1000 task. Only agent and training roles can fetch configured model-provider secrets; the API role cannot, and only the API receives the demo-quota Redis secret. A one-shot migration task uses the RDS master credential to create the runtime login and apply migrations. Its separate execution role can fetch only the master and application database secrets, and its application task role is unset.
- Dedicated ECS EC2 capacity for agent workers with ECS-managed termination protection, so scale-in avoids instances running tasks. IMDSv2 is required with a hop limit of one so bridged tasks cannot use the host instance profile; host bootstrap retains direct metadata access to pull the sandbox image. Each worker mounts the host Docker socket and host-visible `/app/runs`, `/app/worlds`, and `/app/sandbox-temp` directories so the existing no-network sandbox can launch with Docker bind mounts.
- Private, encrypted, Multi-AZ RDS PostgreSQL with a Secrets Manager-managed password; TLS- and AUTH-enabled, Multi-AZ ElastiCache Redis with generated URLs injected from Secrets Manager; and a private, encrypted, versioned S3 artifact bucket with bucket-owner-enforced access and cleanup for abandoned multipart uploads. Runtime IAM cannot delete artifact objects; artifact versions have no automatic expiration policy.
- Immutable, scan-on-push ECR repositories for the API, agent worker, CPU training worker, and sandbox image. CloudWatch log groups retain logs for 90 days.
- CloudWatch alarms for ALB errors/unhealthy targets, ECS service CPU and memory, RDS CPU/storage, and per-node Redis CPU/memory; optionally route alarm and recovery notifications to an SNS email subscription.

The Docker socket is root-equivalent access to its EC2 host. Those instances must remain a dedicated, private worker pool; do not schedule unrelated tenants or public-facing workloads on them. ForgeLab's sandbox still disables container networking, but a worker-host compromise can control that host.

## Prerequisites

- Terraform `>= 1.10`, AWS CLI, Docker Buildx, and an AWS identity configured locally with permission to create the listed infrastructure.
- A DNS name and an issued ACM certificate **in each target region**. Optionally provide a Route 53 hosted-zone ID to create an alias record.
- A Cognito hosted-domain prefix unique within each target region. The template creates admin-managed user pools with optional TOTP MFA; self-registration is disabled.
- A separate Terraform state bucket that is private, encrypted, and versioned. The S3 backend uses native state locking; keep state access restricted because it contains infrastructure metadata and Cognito client secrets.
- A cost review before applying: two NAT gateways, a Multi-AZ database, a two-node Redis replication group, ALB, WAF, CloudWatch alarms, and log storage incur charges even while ECS desired counts are zero.

Do not commit credentials, `terraform.tfvars`, state files, or secret values. Put model-provider credentials in Secrets Manager and pass only their secret ARNs using `provider_secret_arns`. For provider secrets encrypted with customer-managed KMS keys, also set `provider_secret_kms_key_arns` and allow the agent/training execution roles to decrypt those keys through Secrets Manager in the regional key policies; the template limits IAM decryption to those keys and the Secrets Manager service. Leave this setting empty for the AWS-managed Secrets Manager key. RDS manages the generated master password, while Terraform generates the restricted application password; Terraform state contains sensitive Redis and application database credentials, so keep the remote state bucket encrypted, versioned, and tightly access-controlled. The API and workers receive only the application login, while the master credential is available only to the one-shot migration task. The migration bootstrap revokes `CREATE` on the `public` schema from `PUBLIC`; use this template with a dedicated ForgeLab database.

## Bootstrap and deploy one region

1. Copy `india.tfvars.example` or `usa.tfvars.example` to a local `terraform.tfvars`, then set the real DNS name, regional ACM certificate ARN, Cognito prefix, optional Route 53 zone, and required secret ARNs. Keep the desired service counts at zero.
2. Initialize the remote backend. Use the same state bucket for both workspaces if desired, but use the same backend key and distinct workspace names:

   ```text
   terraform init \
     -backend-config="bucket=YOUR_VERSIONED_STATE_BUCKET" \
     -backend-config="key=forgelab/regional.tfstate" \
     -backend-config="region=us-east-1" \
     -backend-config="encrypt=true" \
     -backend-config="use_lockfile=true"
   ```

   For an India deployment, create or select the `india` workspace and apply `terraform.tfvars`; for the US deployment, create or select the `usa` workspace and use its own local variables. The state bucket's region may differ from the workload region.
3. Run `terraform fmt -check -recursive`, `terraform validate`, and `terraform plan -out=regional.plan`; review the plan for cost, region, account, DNS, and deletion-protection settings before applying.
4. Apply the infrastructure with ECS service counts still at zero. This creates ECR repositories and the managed regional dependencies without starting application containers.
5. Build and push all four Linux `amd64` images using a unique immutable tag (for example, the Git commit SHA). For each output repository URL, authenticate to ECR and publish the matching image:

   ```text
   aws ecr get-login-password --region REGION | docker login --username AWS --password-stdin ACCOUNT.dkr.ecr.REGION.amazonaws.com
   docker buildx build --platform linux/amd64 --file Dockerfile.api --tag API_REPOSITORY:COMMIT_SHA --push .
   docker buildx build --platform linux/amd64 --file Dockerfile.worker --tag AGENT_REPOSITORY:COMMIT_SHA --push .
   docker buildx build --platform linux/amd64 --file Dockerfile.training --tag TRAINING_REPOSITORY:COMMIT_SHA --push .
   docker buildx build --platform linux/amd64 --file Dockerfile.sandbox --tag SANDBOX_REPOSITORY:COMMIT_SHA --push .
   ```

   Set `image_tag` to that exact tag in the local variables file before enabling services. ECR tags are immutable; publish each release under a new tag.
6. Keep API and worker service counts at zero while registering the release task definitions. Run the migration task once in the private subnets; wait for it to stop and confirm its container exit code is `0`. The task uses the RDS master connection to provision the restricted runtime login and apply migrations, updates schema metadata, and has neither the application S3 task role nor permission to fetch Redis/provider secrets. Its Terraform output values provide the task definition ARN, private subnets, security group, and ECS cluster name needed for `aws ecs run-task`.

   ```text
   aws ecs run-task --region REGION --cluster CLUSTER_NAME --task-definition MIGRATION_TASK_DEFINITION_ARN --launch-type FARGATE --network-configuration "awsvpcConfiguration={subnets=[PRIVATE_SUBNET_1,PRIVATE_SUBNET_2],securityGroups=[APPLICATION_SECURITY_GROUP_ID],assignPublicIp=DISABLED}"
   aws ecs wait tasks-stopped --region REGION --cluster CLUSTER_NAME --tasks TASK_ARN
   aws ecs describe-tasks --region REGION --cluster CLUSTER_NAME --tasks TASK_ARN --query "tasks[0].containers[0].exitCode"
   ```

   Replace the placeholders with the regional Terraform outputs and the `taskArn` returned by `run-task`; continue only when the exit code is `0`.
7. Create Cognito users administratively and add only their exact `sub` claim values to `allowed_oidc_subjects`. Then set the API count to at least two and enable agent/training workers as needed, and apply. Verify `/health`, `/ready`, Cognito sign-in, and rejection of an authenticated user not in the allowlist. For a schema-changing release, stop API and worker services before applying incompatible migrations; start services again only after confirming the migration result.
8. Verify WAF events and CloudWatch logs, submit a small sandboxed run, and perform a queued training smoke test before opening access to approved users.

Set `alarm_email` in the regional variables file to enable email notifications. Confirm the SNS subscription from the recipient inbox after applying; alarms remain visible in CloudWatch if no email is configured. Review each threshold against the selected database/cache sizes and expected workload before opening production traffic.

The first Terraform apply creates billable AWS resources even though services are stopped. Review `terraform destroy` carefully: RDS deletion protection and S3 `force_destroy=false` are intentional; retain database snapshots and artifact versions according to a separately approved data-retention policy.

## Known gaps before production sign-off

- The template has not been applied to an AWS account. Region-specific service quotas, certificate/DNS ownership, Cognito behavior, RDS migration rollout, ALB session handling, WAF false positives, and restore procedures require staging validation. Confirm the application database role grants work with the deployed PostgreSQL major version and migration history.
- The training worker is CPU-only Fargate. GPU capacity, autoscaling by queue depth, realistic training throughput/cost, and GRPO service-level objectives are not provided.
- Cognito authenticates users and the API allowlists approved subject IDs. Worlds, tasks, runs, experiments, jobs, curriculum records, and training inputs are scoped to each verified subject; legacy ownerless rows are not visible in OIDC mode. Roles, administrator access, and shared workspaces are not implemented.
- The two regional stacks use independent databases, Redis instances, S3 buckets, and Cognito pools. They do not replicate data, share user identities, or fail over automatically.
- The AWS template now includes a one-shot migration task and disables API startup migrations in production. Operators must run and gate it manually; there is no automated release pipeline, and schema compatibility/rollback still require release-specific validation.
- CloudWatch alarms and optional SNS email notifications are defined, but the recipient must confirm delivery and alarm thresholds must be tuned against staging traffic. Tested database/artifact restore, image-signing policy, and operational incident procedures still require completion.

This template is not an authorization to provision resources. Apply it only after review and an explicit budget decision in the target AWS account.