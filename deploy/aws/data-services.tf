resource "aws_db_subnet_group" "main" {
  name       = "${var.stack_name}-${var.aws_region}-database"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier                      = "${var.stack_name}-${var.aws_region}-postgres"
  engine                          = "postgres"
  engine_version                  = var.postgres_engine_version
  instance_class                  = var.database_instance_class
  allocated_storage               = var.database_allocated_storage_gb
  max_allocated_storage           = max(var.database_allocated_storage_gb * 4, 200)
  storage_type                    = "gp3"
  storage_encrypted               = true
  db_name                         = var.database_name
  username                        = var.database_username
  manage_master_user_password     = true
  port                            = 5432
  db_subnet_group_name            = aws_db_subnet_group.main.name
  vpc_security_group_ids          = [aws_security_group.database.id]
  publicly_accessible             = false
  multi_az                        = true
  backup_retention_period         = var.database_backup_retention_days
  copy_tags_to_snapshot           = true
  deletion_protection             = true
  skip_final_snapshot             = false
  final_snapshot_identifier       = "${var.stack_name}-${var.aws_region}-final"
  auto_minor_version_upgrade      = true
  apply_immediately               = false
  enabled_cloudwatch_logs_exports = ["postgresql", "upgrade"]
}

resource "random_password" "application_database" {
  length  = 48
  special = false
}

resource "aws_secretsmanager_secret" "application_database_password" {
  name = "${var.stack_name}/${var.aws_region}/database/application-password"
}

resource "aws_secretsmanager_secret_version" "application_database_password" {
  secret_id     = aws_secretsmanager_secret.application_database_password.id
  secret_string = random_password.application_database.result
}

resource "aws_elasticache_subnet_group" "main" {
  name       = "${var.stack_name}-${var.aws_region}-cache"
  subnet_ids = aws_subnet.private[*].id
}

resource "random_password" "redis_auth_token" {
  length  = 48
  special = false
}

resource "aws_elasticache_replication_group" "main" {
  replication_group_id       = "${var.stack_name}-${var.aws_region}-redis"
  description                = "Private TLS Redis for ForgeLab jobs and shared quotas."
  engine                     = "redis"
  engine_version             = "7.1"
  node_type                  = var.redis_node_type
  port                       = 6379
  parameter_group_name       = "default.redis7"
  num_cache_clusters         = 2
  automatic_failover_enabled = true
  multi_az_enabled           = true
  at_rest_encryption_enabled = true
  transit_encryption_enabled = true
  auth_token                 = random_password.redis_auth_token.result
  auth_token_update_strategy = "ROTATE"
  subnet_group_name          = aws_elasticache_subnet_group.main.name
  security_group_ids         = [aws_security_group.cache.id]
  snapshot_retention_limit   = 7
  auto_minor_version_upgrade = true
  apply_immediately          = false
}

resource "aws_secretsmanager_secret" "redis_job_url" {
  name = "${var.stack_name}/${var.aws_region}/redis/job-url"
}

resource "aws_secretsmanager_secret_version" "redis_job_url" {
  secret_id     = aws_secretsmanager_secret.redis_job_url.id
  secret_string = "rediss://:${random_password.redis_auth_token.result}@${aws_elasticache_replication_group.main.primary_endpoint_address}:${aws_elasticache_replication_group.main.port}/0"
}

resource "aws_secretsmanager_secret" "redis_demo_url" {
  name = "${var.stack_name}/${var.aws_region}/redis/demo-url"
}

resource "aws_secretsmanager_secret_version" "redis_demo_url" {
  secret_id     = aws_secretsmanager_secret.redis_demo_url.id
  secret_string = "rediss://:${random_password.redis_auth_token.result}@${aws_elasticache_replication_group.main.primary_endpoint_address}:${aws_elasticache_replication_group.main.port}/1"
}

resource "aws_ecr_repository" "api" {
  name                 = "${var.stack_name}/api"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_repository" "agent_worker" {
  name                 = "${var.stack_name}/agent-worker"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_repository" "training_worker" {
  name                 = "${var.stack_name}/training-worker"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_repository" "sandbox" {
  name                 = "${var.stack_name}/sandbox"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "repositories" {
  for_each = {
    api             = aws_ecr_repository.api.name
    agent_worker    = aws_ecr_repository.agent_worker.name
    training_worker = aws_ecr_repository.training_worker.name
    sandbox         = aws_ecr_repository.sandbox.name
  }

  repository = each.value
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Retain the 25 most recently pushed immutable image tags."
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 25
      }
      action = { type = "expire" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/forgelab/${var.stack_name}/${var.aws_region}/api"
  retention_in_days = 90
}

resource "aws_cloudwatch_log_group" "migration" {
  name              = "/forgelab/${var.stack_name}/${var.aws_region}/migration"
  retention_in_days = 90
}

resource "aws_cloudwatch_log_group" "agent_worker" {
  name              = "/forgelab/${var.stack_name}/${var.aws_region}/agent-worker"
  retention_in_days = 90
}

resource "aws_cloudwatch_log_group" "training_worker" {
  name              = "/forgelab/${var.stack_name}/${var.aws_region}/training-worker"
  retention_in_days = 90
}