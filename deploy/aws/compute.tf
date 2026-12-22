locals {
  provider_secrets = [
    for name, arn in var.provider_secret_arns : {
      name      = name
      valueFrom = arn
    }
  ]
  training_environment = concat(
    [for entry in local.common_environment : entry if entry.name != "FORGELAB_JOB_QUEUE"],
    [{ name = "FORGELAB_JOB_QUEUE", value = "forgelab-training" }],
    [{ name = "FORGELAB_BASE_DIR", value = "/app" }]
  )
  redis_job_secret = [{
    name      = "FORGELAB_REDIS_URL"
    valueFrom = aws_secretsmanager_secret.redis_job_url.arn
  }]
  redis_demo_secret = [{
    name      = "FORGELAB_DEMO_REDIS_URL"
    valueFrom = aws_secretsmanager_secret.redis_demo_url.arn
  }]
  task_execution_secret_arns = {
    api = [
      aws_secretsmanager_secret.application_database_password.arn,
      aws_secretsmanager_secret.redis_job_url.arn,
      aws_secretsmanager_secret.redis_demo_url.arn
    ]
    agent_worker = concat(
      [
        aws_secretsmanager_secret.application_database_password.arn,
        aws_secretsmanager_secret.redis_job_url.arn
      ],
      values(var.provider_secret_arns)
    )
    training_worker = concat(
      [
        aws_secretsmanager_secret.application_database_password.arn,
        aws_secretsmanager_secret.redis_job_url.arn
      ],
      values(var.provider_secret_arns)
    )
  }
  provider_secret_kms_task_roles = length(var.provider_secret_kms_key_arns) == 0 || length(var.provider_secret_arns) == 0 ? {} : {
    agent_worker    = aws_iam_role.task_execution["agent_worker"].id
    training_worker = aws_iam_role.task_execution["training_worker"].id
  }
}

data "aws_iam_policy_document" "ecs_tasks_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "task_execution" {
  for_each           = local.task_execution_secret_arns
  name               = "${var.stack_name}-${var.aws_region}-${each.key}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume_role.json
}

resource "aws_iam_role_policy_attachment" "task_execution" {
  for_each   = aws_iam_role.task_execution
  role       = each.value.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "task_secrets" {
  for_each = aws_iam_role.task_execution
  name     = "read-task-secrets"
  role     = each.value.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
      Resource = local.task_execution_secret_arns[each.key]
    }]
  })
}

resource "aws_iam_role_policy" "provider_secret_kms" {
  for_each = local.provider_secret_kms_task_roles
  name     = "decrypt-provider-secrets"
  role     = each.value
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["kms:Decrypt"]
      Resource = var.provider_secret_kms_key_arns
      Condition = {
        StringEquals = {
          "kms:ViaService" = "secretsmanager.${var.aws_region}.amazonaws.com"
        }
        ArnEquals = {
          "kms:EncryptionContext:SecretARN" = values(var.provider_secret_arns)
        }
      }
    }]
  })
}

resource "aws_iam_role" "migration_execution" {
  name               = "${var.stack_name}-${var.aws_region}-migration-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume_role.json
}

resource "aws_iam_role_policy_attachment" "migration_execution" {
  role       = aws_iam_role.migration_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "migration_secret" {
  name = "read-database-secret"
  role = aws_iam_role.migration_execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
      Resource = [
        aws_db_instance.main.master_user_secret[0].secret_arn,
        aws_secretsmanager_secret.application_database_password.arn
      ]
    }]
  })
}

resource "aws_iam_role" "runtime" {
  name               = "${var.stack_name}-${var.aws_region}-runtime"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume_role.json
}

resource "aws_iam_role_policy" "runtime_artifacts" {
  name = "access-forgelab-artifacts"
  role = aws_iam_role.runtime.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:ListBucketMultipartUploads"]
        Resource = [aws_s3_bucket.artifacts.arn]
      },
      {
        Effect = "Allow"
        Action = [
          "s3:AbortMultipartUpload",
          "s3:GetObject",
          "s3:ListMultipartUploadParts",
          "s3:PutObject"
        ]
        Resource = ["${aws_s3_bucket.artifacts.arn}/*"]
      }
    ]
  })
}

resource "aws_iam_role" "ecs_instance" {
  name = "${var.stack_name}-${var.aws_region}-ecs-instance"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "ecs_instance" {
  role       = aws_iam_role.ecs_instance.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonEC2ContainerServiceforEC2Role"
}

resource "aws_iam_role_policy_attachment" "ecs_instance_ecr" {
  role       = aws_iam_role.ecs_instance.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
}

resource "aws_iam_role_policy_attachment" "ecs_instance_ssm" {
  role       = aws_iam_role.ecs_instance.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "ecs_instance" {
  name = "${var.stack_name}-${var.aws_region}-ecs-instance"
  role = aws_iam_role.ecs_instance.name
}

resource "aws_ecs_cluster" "main" {
  name = "${var.stack_name}-${var.aws_region}"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_launch_template" "agent" {
  name_prefix   = "${var.stack_name}-${var.aws_region}-agent-"
  image_id      = data.aws_ssm_parameter.ecs_ami.value
  instance_type = var.agent_instance_type

  iam_instance_profile {
    name = aws_iam_instance_profile.ecs_instance.name
  }

  vpc_security_group_ids = [aws_security_group.agent.id]

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = 100
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  user_data = base64encode(templatefile("${path.module}/agent-host-bootstrap.sh.tftpl", {
    cluster_name  = aws_ecs_cluster.main.name
    region        = var.aws_region
    registry_host = split("/", aws_ecr_repository.sandbox.repository_url)[0]
    sandbox_image = "${aws_ecr_repository.sandbox.repository_url}:${var.image_tag}"
  }))

  tag_specifications {
    resource_type = "instance"
    tags = {
      Name = "${var.stack_name}-${var.aws_region}-sandbox-worker"
    }
  }
}

resource "aws_autoscaling_group" "agent" {
  name                  = "${var.stack_name}-${var.aws_region}-agent"
  min_size              = 0
  max_size              = var.agent_worker_max_instances
  desired_capacity      = 0
  vpc_zone_identifier   = aws_subnet.private[*].id
  health_check_type     = "EC2"
  protect_from_scale_in = true

  launch_template {
    id      = aws_launch_template.agent.id
    version = "$Latest"
  }

  tag {
    key                 = "AmazonECSManaged"
    value               = ""
    propagate_at_launch = true
  }
}

resource "aws_ecs_capacity_provider" "agent" {
  name = "${var.stack_name}-${var.aws_region}-agent"

  auto_scaling_group_provider {
    auto_scaling_group_arn         = aws_autoscaling_group.agent.arn
    managed_termination_protection = "ENABLED"

    managed_scaling {
      maximum_scaling_step_size = 1
      minimum_scaling_step_size = 1
      status                    = "ENABLED"
      target_capacity           = 100
      instance_warmup_period    = 300
    }
  }
}

resource "aws_ecs_cluster_capacity_providers" "main" {
  cluster_name       = aws_ecs_cluster.main.name
  capacity_providers = ["FARGATE", aws_ecs_capacity_provider.agent.name]

  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }
}

resource "aws_ecs_task_definition" "api" {
  family                   = "${var.stack_name}-${var.aws_region}-api"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = "1024"
  memory                   = "2048"
  execution_role_arn       = aws_iam_role.task_execution["api"].arn
  task_role_arn            = aws_iam_role.runtime.arn

  depends_on = [
    aws_iam_role_policy_attachment.task_execution["api"],
    aws_iam_role_policy.task_secrets["api"],
    aws_iam_role_policy.runtime_artifacts
  ]

  container_definitions = jsonencode([{
    name      = "api"
    image     = "${aws_ecr_repository.api.repository_url}:${var.image_tag}"
    essential = true
    user      = "10001:10001"
    environment = concat(local.common_environment, [
      { name = "FORGELAB_BASE_DIR", value = "/app" },
      { name = "FORGELAB_ALB_ALLOWED_SUBJECTS", value = join(",", sort(tolist(var.allowed_oidc_subjects))) },
      { name = "FORGELAB_AUTO_MIGRATE", value = "false" }
    ])
    secrets      = concat(local.database_password_secret, local.redis_connection_secrets)
    portMappings = [{ containerPort = 8000, protocol = "tcp" }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.api.name
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "api"
      }
    }
  }])
}

resource "aws_ecs_task_definition" "migration" {
  family                   = "${var.stack_name}-${var.aws_region}-migration"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = "512"
  memory                   = "1024"
  execution_role_arn       = aws_iam_role.migration_execution.arn

  container_definitions = jsonencode([{
    name      = "migration"
    image     = "${aws_ecr_repository.api.repository_url}:${var.image_tag}"
    essential = true
    user      = "10001:10001"
    command   = ["python", "-m", "forge.db.migrate"]
    environment = concat(local.migration_database_environment, [
      { name = "FORGELAB_ENVIRONMENT", value = "production" }
    ])
    secrets = concat(local.migration_database_password_secret, local.application_database_password_secret)
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.migration.name
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "migration"
      }
    }
  }])

  depends_on = [
    aws_iam_role_policy_attachment.migration_execution,
    aws_iam_role_policy.migration_secret,
    aws_secretsmanager_secret_version.application_database_password
  ]
}

resource "aws_ecs_service" "api" {
  name                               = "${var.stack_name}-${var.aws_region}-api"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.api.arn
  desired_count                      = var.api_desired_count
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 50
  deployment_maximum_percent         = 200
  health_check_grace_period_seconds  = 90
  enable_execute_command             = false

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }

  depends_on = [
    aws_lb_listener.https,
    aws_secretsmanager_secret_version.redis_demo_url,
    aws_secretsmanager_secret_version.redis_job_url,
    aws_wafv2_web_acl_association.api
  ]
}

resource "aws_ecs_task_definition" "agent_worker" {
  family                   = "${var.stack_name}-${var.aws_region}-agent-worker"
  network_mode             = "bridge"
  requires_compatibilities = ["EC2"]
  cpu                      = "2048"
  memory                   = "4096"
  execution_role_arn       = aws_iam_role.task_execution["agent_worker"].arn
  task_role_arn            = aws_iam_role.runtime.arn

  depends_on = [
    aws_iam_role_policy_attachment.task_execution["agent_worker"],
    aws_iam_role_policy.task_secrets["agent_worker"],
    aws_iam_role_policy.provider_secret_kms,
    aws_iam_role_policy.runtime_artifacts
  ]

  volume {
    name      = "docker-socket"
    host_path = "/var/run/docker.sock"
  }
  volume {
    name      = "agent-runs"
    host_path = "/app/runs"
  }
  volume {
    name      = "agent-worlds"
    host_path = "/app/worlds"
  }
  volume {
    name      = "agent-temp"
    host_path = "/app/sandbox-temp"
  }
  volume {
    name      = "sandbox-ready"
    host_path = "/var/lib/forgelab"
  }

  container_definitions = jsonencode([{
    name      = "agent-worker"
    image     = "${aws_ecr_repository.agent_worker.repository_url}:${var.image_tag}"
    essential = true
    user      = "1000:1000"
    command = [
      "sh",
      "-c",
      "count=0; while [ $count -lt 600 ]; do if [ -f /var/lib/forgelab/sandbox-ready ]; then exec forgelab worker --queue forgelab; fi; count=$((count + 1)); sleep 2; done; echo 'Sandbox image bootstrap timed out' >&2; exit 1"
    ]
    environment = concat(local.common_environment, [
      { name = "FORGELAB_BASE_DIR", value = "/app" },
      { name = "TMPDIR", value = "/app/sandbox-temp" },
      { name = "DOCKER_HOST", value = "unix:///var/run/docker.sock" }
    ])
    secrets = concat(local.database_password_secret, local.redis_job_secret, local.provider_secrets)
    mountPoints = [
      { sourceVolume = "docker-socket", containerPath = "/var/run/docker.sock", readOnly = false },
      { sourceVolume = "agent-runs", containerPath = "/app/runs", readOnly = false },
      { sourceVolume = "agent-worlds", containerPath = "/app/worlds", readOnly = false },
      { sourceVolume = "agent-temp", containerPath = "/app/sandbox-temp", readOnly = false },
      { sourceVolume = "sandbox-ready", containerPath = "/var/lib/forgelab", readOnly = true }
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.agent_worker.name
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "worker"
      }
    }
  }])
}

resource "aws_ecs_service" "agent_worker" {
  name                               = "${var.stack_name}-${var.aws_region}-agent-worker"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.agent_worker.arn
  desired_count                      = var.agent_worker_desired_count
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 200
  enable_execute_command             = false

  capacity_provider_strategy {
    capacity_provider = aws_ecs_capacity_provider.agent.name
    weight            = 1
  }

  depends_on = [
    aws_ecs_cluster_capacity_providers.main,
    aws_secretsmanager_secret_version.redis_demo_url,
    aws_secretsmanager_secret_version.redis_job_url
  ]
}

resource "aws_ecs_task_definition" "training_worker" {
  family                   = "${var.stack_name}-${var.aws_region}-training-worker"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = tostring(var.training_task_cpu)
  memory                   = tostring(var.training_task_memory_mib)
  execution_role_arn       = aws_iam_role.task_execution["training_worker"].arn
  task_role_arn            = aws_iam_role.runtime.arn

  depends_on = [
    aws_iam_role_policy_attachment.task_execution["training_worker"],
    aws_iam_role_policy.task_secrets["training_worker"],
    aws_iam_role_policy.provider_secret_kms,
    aws_iam_role_policy.runtime_artifacts
  ]

  container_definitions = jsonencode([{
    name        = "training-worker"
    image       = "${aws_ecr_repository.training_worker.repository_url}:${var.image_tag}"
    essential   = true
    user        = "10001:10001"
    command     = ["forgelab", "worker", "--queue", "forgelab-training"]
    environment = local.training_environment
    secrets     = concat(local.database_password_secret, local.redis_job_secret, local.provider_secrets)
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.training_worker.name
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "training"
      }
    }
  }])
}

resource "aws_ecs_service" "training_worker" {
  name                               = "${var.stack_name}-${var.aws_region}-training-worker"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.training_worker.arn
  desired_count                      = var.training_worker_desired_count
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 200
  enable_execute_command             = false

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = false
  }

  depends_on = [
    aws_secretsmanager_secret_version.redis_demo_url,
    aws_secretsmanager_secret_version.redis_job_url
  ]
}