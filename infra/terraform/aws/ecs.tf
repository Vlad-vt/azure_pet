# ECS Fargate service behind an ALB; rolling deployment with min 100 % healthy and the deployment
# circuit breaker (automatic rollback) = zero-downtime releases gated by /readyz.
resource "aws_ecs_cluster" "this" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

locals {
  image     = "${aws_ecr_repository.api.repository_url}:${var.image_tag}"
  db_secret = aws_db_instance.this.master_user_secret[0].secret_arn
  common_env = [
    { name = "SKUMATCH_ENV", value = "aws" },
    { name = "SKUMATCH_LOG_LEVEL", value = "INFO" },
    { name = "SKUMATCH_DB_HOST", value = aws_db_instance.this.address },
    { name = "SKUMATCH_DB_PORT", value = tostring(aws_db_instance.this.port) },
    { name = "SKUMATCH_DB_NAME", value = "skumatch" },
    { name = "SKUMATCH_DB_SSL", value = "true" },
    { name = "SKUMATCH_DB_POOL_SIZE", value = "5" },
    { name = "SKUMATCH_DB_MAX_OVERFLOW", value = "5" },
  ]
  db_secrets = [
    { name = "SKUMATCH_DB_USER", valueFrom = "${local.db_secret}:username::" },
    { name = "SKUMATCH_DB_PASSWORD", valueFrom = "${local.db_secret}:password::" },
  ]
  log_config = {
    logDriver = "awslogs"
    options = {
      "awslogs-group"         = aws_cloudwatch_log_group.api.name
      "awslogs-region"        = var.region
      "awslogs-stream-prefix" = "api"
    }
  }
}

resource "aws_ecs_task_definition" "api" {
  family                   = "${var.name}-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  volume {
    name = "tmp" # ephemeral task storage, the only writable path
  }
  container_definitions = jsonencode([{
    name                   = "api"
    image                  = local.image
    essential              = true
    readonlyRootFilesystem = true
    mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }]
    portMappings           = [{ containerPort = 8000, protocol = "tcp" }]
    environment            = local.common_env
    secrets                = local.db_secrets
    logConfiguration       = local.log_config
    healthCheck = {
      command     = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]
      interval    = 30
      timeout     = 5
      retries     = 3
      startPeriod = 30
    }
  }])
}

# One-off migration gate: `aws ecs run-task --task-definition <name>-migrate ...` before updating
# the service (see infra/terraform/aws/README.md).
resource "aws_ecs_task_definition" "migrate" {
  family                   = "${var.name}-migrate"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  volume {
    name = "tmp"
  }
  container_definitions = jsonencode([{
    name                   = "migrate"
    readonlyRootFilesystem = true
    mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }]
    image                  = local.image
    essential              = true
    command                = ["alembic", "upgrade", "head"]
    environment            = local.common_env
    secrets                = local.db_secrets
    logConfiguration       = merge(local.log_config, { options = merge(local.log_config.options, { "awslogs-stream-prefix" = "migrate" }) })
  }])
}

resource "aws_ecs_service" "api" {
  #checkov:skip=CKV_AWS_333:Public IPs instead of a NAT gateway (~$32/month); tasks accept traffic only from the ALB security group
  name                               = "${var.name}-api"
  cluster                            = aws_ecs_cluster.this.id
  task_definition                    = aws_ecs_task_definition.api.arn
  desired_count                      = var.desired_count
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  health_check_grace_period_seconds  = 60
  propagate_tags                     = "SERVICE"
  enable_execute_command             = false

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = true
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }
  lifecycle {
    ignore_changes = [desired_count] # owned by autoscaling / schedules
  }
  depends_on = [aws_lb_listener.http]
}

resource "aws_appautoscaling_target" "api" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.this.name}/${aws_ecs_service.api.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = var.desired_count
  max_capacity       = var.max_count
}

resource "aws_appautoscaling_policy" "requests" {
  name               = "${var.name}-requests-per-target"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  resource_id        = aws_appautoscaling_target.api.resource_id
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension
  target_tracking_scaling_policy_configuration {
    target_value = 300
    predefined_metric_specification {
      predefined_metric_type = "ALBRequestCountPerTarget"
      resource_label         = "${aws_lb.this.arn_suffix}/${aws_lb_target_group.api.arn_suffix}"
    }
  }
}

resource "aws_appautoscaling_scheduled_action" "night_off" {
  count              = var.night_scale_to_zero ? 1 : 0
  name               = "${var.name}-night-off"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  resource_id        = aws_appautoscaling_target.api.resource_id
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension
  schedule           = "cron(0 20 * * ? *)"
  timezone           = "Europe/Berlin"
  scalable_target_action {
    min_capacity = 0
    max_capacity = 0
  }
}

resource "aws_appautoscaling_scheduled_action" "morning_on" {
  count              = var.night_scale_to_zero ? 1 : 0
  name               = "${var.name}-morning-on"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  resource_id        = aws_appautoscaling_target.api.resource_id
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension
  schedule           = "cron(0 7 ? * MON-FRI *)"
  timezone           = "Europe/Berlin"
  scalable_target_action {
    min_capacity = var.desired_count
    max_capacity = var.max_count
  }
}
