locals {
  alarm_actions = var.alarm_email == "" ? [] : [aws_sns_topic.alerts.arn]

  ecs_alarm_metrics = {
    api_cpu = {
      service   = aws_ecs_service.api.name
      metric    = "CPUUtilization"
      threshold = 80
      statistic = "Average"
    }
    api_memory = {
      service   = aws_ecs_service.api.name
      metric    = "MemoryUtilization"
      threshold = 80
      statistic = "Average"
    }
    agent_worker_cpu = {
      service   = aws_ecs_service.agent_worker.name
      metric    = "CPUUtilization"
      threshold = 80
      statistic = "Average"
    }
    agent_worker_memory = {
      service   = aws_ecs_service.agent_worker.name
      metric    = "MemoryUtilization"
      threshold = 80
      statistic = "Average"
    }
    training_worker_cpu = {
      service   = aws_ecs_service.training_worker.name
      metric    = "CPUUtilization"
      threshold = 80
      statistic = "Average"
    }
    training_worker_memory = {
      service   = aws_ecs_service.training_worker.name
      metric    = "MemoryUtilization"
      threshold = 80
      statistic = "Average"
    }
  }

  database_alarm_metrics = {
    cpu = {
      metric     = "CPUUtilization"
      threshold  = 80
      comparison = "GreaterThanOrEqualToThreshold"
      statistic  = "Average"
    }
    free_storage = {
      metric     = "FreeStorageSpace"
      threshold  = 10737418240
      comparison = "LessThanOrEqualToThreshold"
      statistic  = "Minimum"
    }
  }
}

resource "aws_sns_topic" "alerts" {
  name = "${var.stack_name}-${var.aws_region}-alerts"
}

resource "aws_sns_topic_subscription" "alerts_email" {
  count     = var.alarm_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

data "aws_iam_policy_document" "cloudwatch_alarm_publish" {
  statement {
    sid     = "AllowCloudWatchAlarmsToPublish"
    effect  = "Allow"
    actions = ["SNS:Publish"]

    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }

    resources = [aws_sns_topic.alerts.arn]

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:cloudwatch:${var.aws_region}:${data.aws_caller_identity.current.account_id}:alarm:*"]
    }
  }
}

resource "aws_sns_topic_policy" "alerts" {
  arn    = aws_sns_topic.alerts.arn
  policy = data.aws_iam_policy_document.cloudwatch_alarm_publish.json
}

resource "aws_cloudwatch_metric_alarm" "alb_5xx" {
  alarm_name          = "${var.stack_name}-${var.aws_region}-alb-5xx"
  alarm_description   = "ALB returned at least 10 errors in each of two consecutive five-minute periods."
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_ELB_5XX_Count"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 10
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions

  dimensions = {
    LoadBalancer = aws_lb.api.arn_suffix
  }

  depends_on = [aws_sns_topic_policy.alerts]
}

resource "aws_cloudwatch_metric_alarm" "alb_unhealthy_targets" {
  alarm_name          = "${var.stack_name}-${var.aws_region}-alb-unhealthy-targets"
  alarm_description   = "At least one API target was unhealthy for two consecutive minutes."
  namespace           = "AWS/ApplicationELB"
  metric_name         = "UnHealthyHostCount"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions

  dimensions = {
    LoadBalancer = aws_lb.api.arn_suffix
    TargetGroup  = aws_lb_target_group.api.arn_suffix
  }

  depends_on = [aws_sns_topic_policy.alerts]
}

resource "aws_cloudwatch_metric_alarm" "ecs_high_utilization" {
  for_each = local.ecs_alarm_metrics

  alarm_name          = "${var.stack_name}-${var.aws_region}-ecs-${each.key}"
  alarm_description   = "ECS ${each.value.service} ${each.value.metric} remained at or above 80% for two consecutive five-minute periods."
  namespace           = "AWS/ECS"
  metric_name         = each.value.metric
  statistic           = each.value.statistic
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = each.value.threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions

  dimensions = {
    ClusterName = aws_ecs_cluster.main.name
    ServiceName = each.value.service
  }

  depends_on = [aws_sns_topic_policy.alerts]
}

resource "aws_cloudwatch_metric_alarm" "database_capacity" {
  for_each = local.database_alarm_metrics

  alarm_name          = "${var.stack_name}-${var.aws_region}-database-${each.key}"
  alarm_description   = each.key == "free_storage" ? "RDS free storage is at or below 10 GiB." : "RDS CPU remained at or above 80% for two consecutive five-minute periods."
  namespace           = "AWS/RDS"
  metric_name         = each.value.metric
  statistic           = each.value.statistic
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = each.value.threshold
  comparison_operator = each.value.comparison
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.main.id
  }

  depends_on = [aws_sns_topic_policy.alerts]
}

resource "aws_cloudwatch_metric_alarm" "cache_cpu" {
  for_each = { node_0 = 0, node_1 = 1 }

  alarm_name          = "${var.stack_name}-${var.aws_region}-cache-${each.key}-cpu"
  alarm_description   = "Redis ${each.key} node CPU remained at or above 80% for two consecutive five-minute periods."
  namespace           = "AWS/ElastiCache"
  metric_name         = "CPUUtilization"
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 80
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions

  dimensions = {
    CacheClusterId = aws_elasticache_replication_group.main.member_clusters[each.value]
  }

  depends_on = [aws_sns_topic_policy.alerts]
}

resource "aws_cloudwatch_metric_alarm" "cache_memory" {
  for_each = { node_0 = 0, node_1 = 1 }

  alarm_name          = "${var.stack_name}-${var.aws_region}-cache-${each.key}-memory"
  alarm_description   = "Redis ${each.key} node memory use remained at or above 80% for two consecutive five-minute periods."
  namespace           = "AWS/ElastiCache"
  metric_name         = "DatabaseMemoryUsagePercentage"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 80
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions

  dimensions = {
    CacheClusterId = aws_elasticache_replication_group.main.member_clusters[each.value]
  }

  depends_on = [aws_sns_topic_policy.alerts]
}