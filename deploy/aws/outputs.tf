output "api_url" {
  description = "Public API URL. Browser requests to protected routes are redirected through Cognito."
  value       = "https://${var.api_domain}"
}

output "load_balancer_arn" {
  description = "Expected signer ARN configured in the API's AWS ALB OIDC verifier."
  value       = aws_lb.api.arn
}

output "cognito_issuer" {
  description = "OIDC issuer expected by the API in this region."
  value       = "https://cognito-idp.${var.aws_region}.amazonaws.com/${aws_cognito_user_pool.main.id}"
}

output "cognito_client_id" {
  description = "OIDC client ID expected by the API in this region."
  value       = aws_cognito_user_pool_client.main.id
}

output "artifact_bucket" {
  description = "Private, versioned S3 bucket used by ForgeLab's artifact store."
  value       = aws_s3_bucket.artifacts.id
}

output "ecr_repository_urls" {
  description = "Push immutable API, worker, training-worker, and sandbox images to these repositories before enabling services."
  value = {
    api             = aws_ecr_repository.api.repository_url
    agent_worker    = aws_ecr_repository.agent_worker.repository_url
    training_worker = aws_ecr_repository.training_worker.repository_url
    sandbox         = aws_ecr_repository.sandbox.repository_url
  }
}

output "database_endpoint" {
  description = "Private RDS endpoint; application tasks receive credentials through Secrets Manager."
  value       = aws_db_instance.main.address
}

output "redis_endpoint" {
  description = "Private TLS Redis endpoint for RQ and shared demo quotas."
  value       = aws_elasticache_replication_group.main.primary_endpoint_address
}

output "ecs_cluster_name" {
  description = "ECS cluster hosting the API, sandbox workers, and CPU training workers."
  value       = aws_ecs_cluster.main.name
}