variable "aws_region" {
  description = "AWS region for this independent ForgeLab deployment. Use ap-south-1 or us-east-1 for the agreed regional targets."
  type        = string
}

variable "stack_name" {
  description = "Short, unique name for this regional deployment."
  type        = string
  default     = "forgelab"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,19}$", var.stack_name))
    error_message = "stack_name must be 3-20 lowercase letters, digits, or hyphens and start with a letter."
  }
}

variable "environment" {
  description = "Deployment environment label used for resource tags."
  type        = string
  default     = "production"
}

variable "api_domain" {
  description = "DNS name for the public API; the ACM certificate must cover this name."
  type        = string
}

variable "acm_certificate_arn" {
  description = "ARN of an issued ACM certificate in this same AWS region."
  type        = string
}

variable "route53_zone_id" {
  description = "Optional Route 53 hosted-zone ID in which to create the API alias record."
  type        = string
  default     = ""
}

variable "cognito_domain_prefix" {
  description = "Cognito hosted-domain prefix unique within the selected AWS region."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9-]{1,63}$", var.cognito_domain_prefix))
    error_message = "cognito_domain_prefix must contain only lowercase letters, digits, and hyphens."
  }
}

variable "vpc_cidr" {
  description = "IPv4 CIDR for the regional VPC."
  type        = string
  default     = "10.80.0.0/16"
}

variable "postgres_engine_version" {
  description = "PostgreSQL engine version supported by RDS in the selected region."
  type        = string
  default     = "16.6"
}

variable "database_instance_class" {
  description = "RDS instance size; increase after measuring connection and workload demand."
  type        = string
  default     = "db.t4g.medium"
}

variable "database_username" {
  description = "RDS master username used only by the one-shot migration task."
  type        = string
  default     = "forgelab"
}

variable "database_application_username" {
  description = "Restricted PostgreSQL login used by API and worker runtime tasks."
  type        = string
  default     = "forgelab_app"

  validation {
    condition     = can(regex("^[A-Za-z_][A-Za-z0-9_]{0,62}$", var.database_application_username)) && var.database_application_username != var.database_username
    error_message = "database_application_username must be a PostgreSQL identifier of at most 63 alphanumeric or underscore characters."
  }
}

variable "database_name" {
  description = "PostgreSQL database created for ForgeLab."
  type        = string
  default     = "forgelab"
}

variable "database_allocated_storage_gb" {
  description = "Initial encrypted PostgreSQL storage size in GiB."
  type        = number
  default     = 50

  validation {
    condition     = var.database_allocated_storage_gb >= 20 && var.database_allocated_storage_gb <= 16384
    error_message = "database_allocated_storage_gb must be between 20 and 16384."
  }
}

variable "database_backup_retention_days" {
  description = "RDS automated backup retention period."
  type        = number
  default     = 14

  validation {
    condition     = var.database_backup_retention_days >= 7 && var.database_backup_retention_days <= 35
    error_message = "Production database backups must be retained for 7-35 days."
  }
}

variable "redis_node_type" {
  description = "ElastiCache Redis node type for this regional deployment."
  type        = string
  default     = "cache.t4g.small"
}

variable "image_tag" {
  description = "Immutable tag already pushed to the four ECR repositories before worker services are enabled."
  type        = string
  default     = "release"
}

variable "provider_secret_arns" {
  description = "Map of environment variable names to Secrets Manager ARNs for agent/model credentials and optional HF_TOKEN."
  type        = map(string)
  default     = {}
}

variable "provider_secret_kms_key_arns" {
  description = "KMS key ARNs for customer-managed keys encrypting provider secrets; leave empty for the AWS-managed Secrets Manager key."
  type        = set(string)
  default     = []

  validation {
    condition = alltrue([
      for arn in var.provider_secret_kms_key_arns : can(regex("^arn:[^:]+:kms:${var.aws_region}:[0-9]{12}:key/[A-Za-z0-9-]+$", arn))
    ])
    error_message = "provider_secret_kms_key_arns must contain KMS key ARNs in the deployment region."
  }
}

variable "allowed_oidc_subjects" {
  description = "Cognito/OIDC sub claim values allowed to use the API. User-owned resources are scoped by subject; roles and shared workspaces are not supported."
  type        = set(string)
  default     = []

  validation {
    condition     = alltrue([for subject in var.allowed_oidc_subjects : can(regex("^[^[:space:],]{1,256}$", subject))])
    error_message = "allowed_oidc_subjects must contain non-empty subject IDs of at most 256 characters without whitespace or commas."
  }
}

variable "api_desired_count" {
  description = "Desired API task count. Keep at zero for the bootstrap apply, then set to at least two after publishing images."
  type        = number
  default     = 0

  validation {
    condition     = var.api_desired_count >= 0 && var.api_desired_count <= 20
    error_message = "api_desired_count must be between 0 and 20."
  }

  validation {
    condition     = var.api_desired_count == 0 || length(var.allowed_oidc_subjects) > 0
    error_message = "Set allowed_oidc_subjects before enabling API tasks."
  }
}

variable "agent_worker_desired_count" {
  description = "Desired agent worker tasks; each runs only on the dedicated Docker-capable ECS host pool."
  type        = number
  default     = 0

  validation {
    condition     = var.agent_worker_desired_count >= 0 && var.agent_worker_desired_count <= 10
    error_message = "agent_worker_desired_count must be between 0 and 10."
  }
}

variable "training_worker_desired_count" {
  description = "Desired CPU training workers. Set to zero when training is not enabled."
  type        = number
  default     = 0

  validation {
    condition     = var.training_worker_desired_count >= 0 && var.training_worker_desired_count <= 10
    error_message = "training_worker_desired_count must be between 0 and 10."
  }
}

variable "agent_worker_max_instances" {
  description = "Maximum dedicated ECS EC2 hosts for Docker sandbox workers."
  type        = number
  default     = 3
}

variable "agent_instance_type" {
  description = "EC2 instance type for sandbox-capable agent workers."
  type        = string
  default     = "m7i.large"
}

variable "training_task_cpu" {
  description = "CPU units for the Fargate training worker; this image is CPU-only."
  type        = number
  default     = 4096
}

variable "training_task_memory_mib" {
  description = "Memory for the Fargate training worker in MiB."
  type        = number
  default     = 16384
}

variable "waf_rate_limit_per_5_minutes" {
  description = "Maximum requests per source IP per five-minute WAF window."
  type        = number
  default     = 2000

  validation {
    condition     = var.waf_rate_limit_per_5_minutes >= 100 && var.waf_rate_limit_per_5_minutes <= 2000000000
    error_message = "The WAF rate limit must be between 100 and 2000000000 requests per five minutes."
  }
}

variable "alarm_email" {
  description = "Optional email address for CloudWatch alarm notifications. The recipient must confirm the SNS subscription."
  type        = string
  default     = ""

  validation {
    condition     = var.alarm_email == "" || can(regex("^[^@ ]+@[^@ ]+\\.[^@ ]+$", var.alarm_email))
    error_message = "alarm_email must be empty or a valid email address."
  }
}