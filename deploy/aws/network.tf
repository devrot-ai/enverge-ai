locals {
  availability_zones = slice(data.aws_availability_zones.available.names, 0, 2)
  public_cidrs       = [for index in range(2) : cidrsubnet(var.vpc_cidr, 8, index)]
  private_cidrs      = [for index in range(2) : cidrsubnet(var.vpc_cidr, 8, index + 10)]
  common_environment = [
    { name = "FORGELAB_ENVIRONMENT", value = "production" },
    { name = "FORGELAB_AUTH_MODE", value = "aws_alb_oidc" },
    { name = "FORGELAB_TRUSTED_ORIGINS", value = "https://${var.api_domain}" },
    { name = "FORGELAB_ALB_REGION", value = var.aws_region },
    { name = "FORGELAB_ALB_EXPECTED_SIGNER_ARN", value = aws_lb.api.arn },
    { name = "FORGELAB_ALB_EXPECTED_ISSUER", value = "https://cognito-idp.${var.aws_region}.amazonaws.com/${aws_cognito_user_pool.main.id}" },
    { name = "FORGELAB_ALB_EXPECTED_CLIENT_ID", value = aws_cognito_user_pool_client.main.id },
    { name = "FORGELAB_DATABASE_HOST", value = aws_db_instance.main.address },
    { name = "FORGELAB_DATABASE_PORT", value = tostring(aws_db_instance.main.port) },
    { name = "FORGELAB_DATABASE_USERNAME", value = var.database_application_username },
    { name = "FORGELAB_DATABASE_NAME", value = var.database_name },
    { name = "FORGELAB_ARTIFACT_STORE", value = "s3" },
    { name = "FORGELAB_S3_BUCKET", value = aws_s3_bucket.artifacts.id },
    { name = "FORGELAB_S3_REGION", value = var.aws_region },
    { name = "FORGELAB_JOB_QUEUE", value = "forgelab" },
    { name = "FORGELAB_TRAINING_QUEUE", value = "forgelab-training" },
  ]
  database_environment = [
    for entry in local.common_environment : entry if startswith(entry.name, "FORGELAB_DATABASE_")
  ]
  database_password_secret = [
    {
      name      = "FORGELAB_DATABASE_PASSWORD"
      valueFrom = aws_secretsmanager_secret_version.application_database_password.secret_arn
    }
  ]
  migration_database_password_secret = [
    {
      name      = "FORGELAB_DATABASE_PASSWORD"
      valueFrom = "${aws_db_instance.main.master_user_secret[0].secret_arn}:password::"
    }
  ]
  application_database_password_secret = [
    {
      name      = "FORGELAB_DATABASE_APP_PASSWORD"
      valueFrom = aws_secretsmanager_secret_version.application_database_password.secret_arn
    }
  ]
  migration_database_environment = concat(
    [for entry in local.database_environment : entry if entry.name != "FORGELAB_DATABASE_USERNAME"],
    [
      { name = "FORGELAB_DATABASE_USERNAME", value = var.database_username },
      { name = "FORGELAB_DATABASE_APP_USERNAME", value = var.database_application_username }
    ]
  )
  redis_connection_secrets = [
    {
      name      = "FORGELAB_REDIS_URL"
      valueFrom = aws_secretsmanager_secret.redis_job_url.arn
    },
    {
      name      = "FORGELAB_DEMO_REDIS_URL"
      valueFrom = aws_secretsmanager_secret.redis_demo_url.arn
    }
  ]
}

resource "aws_vpc" "main" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = { Name = "${var.stack_name}-${var.aws_region}" }
}

resource "aws_internet_gateway" "main" {
  vpc_id = aws_vpc.main.id
}

resource "aws_subnet" "public" {
  count                   = 2
  vpc_id                  = aws_vpc.main.id
  availability_zone       = local.availability_zones[count.index]
  cidr_block              = local.public_cidrs[count.index]
  map_public_ip_on_launch = true

  tags = { Name = "${var.stack_name}-public-${count.index + 1}" }
}

resource "aws_subnet" "private" {
  count                   = 2
  vpc_id                  = aws_vpc.main.id
  availability_zone       = local.availability_zones[count.index]
  cidr_block              = local.private_cidrs[count.index]
  map_public_ip_on_launch = false

  tags = { Name = "${var.stack_name}-private-${count.index + 1}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.main.id
  }
}

resource "aws_route_table_association" "public" {
  count          = 2
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_eip" "nat" {
  count  = 2
  domain = "vpc"
}

resource "aws_nat_gateway" "main" {
  count         = 2
  allocation_id = aws_eip.nat[count.index].id
  subnet_id     = aws_subnet.public[count.index].id

  depends_on = [aws_internet_gateway.main]
}

resource "aws_route_table" "private" {
  count  = 2
  vpc_id = aws_vpc.main.id

  route {
    cidr_block     = "0.0.0.0/0"
    nat_gateway_id = aws_nat_gateway.main[count.index].id
  }
}

resource "aws_route_table_association" "private" {
  count          = 2
  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private[count.index].id
}

resource "aws_security_group" "alb" {
  name        = "${var.stack_name}-alb"
  description = "Public HTTPS ingress for the authenticated ForgeLab API."
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "app" {
  name        = "${var.stack_name}-app"
  description = "Private API and training-worker network access."
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 8000
    to_port         = 8000
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "agent" {
  name        = "${var.stack_name}-agent-worker"
  description = "Dedicated sandbox worker hosts with no inbound network access."
  vpc_id      = aws_vpc.main.id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "database" {
  name        = "${var.stack_name}-database"
  description = "PostgreSQL accepts traffic only from application and worker services."
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.app.id, aws_security_group.agent.id]
  }
}

resource "aws_security_group" "cache" {
  name        = "${var.stack_name}-cache"
  description = "TLS Redis accepts traffic only from application and worker services."
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 6379
    to_port         = 6379
    protocol        = "tcp"
    security_groups = [aws_security_group.app.id, aws_security_group.agent.id]
  }
}

resource "aws_s3_bucket" "artifacts" {
  bucket        = "${var.stack_name}-${var.aws_region}-${data.aws_caller_identity.current.account_id}-artifacts"
  force_destroy = false
}

resource "aws_s3_bucket_ownership_controls" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id

  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

resource "aws_s3_bucket_policy" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.artifacts.arn, "${aws_s3_bucket.artifacts.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.main.id
  service_name      = "com.amazonaws.${var.aws_region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = aws_route_table.private[*].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = "*"
      Action = [
        "s3:AbortMultipartUpload",
        "s3:GetObject",
        "s3:ListBucket",
        "s3:ListBucketMultipartUploads",
        "s3:ListMultipartUploadParts",
        "s3:PutObject"
      ]
      Resource = [aws_s3_bucket.artifacts.arn, "${aws_s3_bucket.artifacts.arn}/*"]
    }]
  })
}