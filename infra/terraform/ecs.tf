resource "aws_ecs_cluster" "main" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "disabled"
  }
}

resource "aws_cloudwatch_log_group" "logs" {
  for_each          = toset(["api", "web", "driver", "sweeper", "relay", "migrate", "adot"])
  name              = "/setuhaul/${var.environment}/${each.key}"
  retention_in_days = var.log_retention_days
}

locals {
  image        = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
  driver_image = "${aws_ecr_repository.driver.repository_url}:${var.image_tag}"
  web_image    = var.ui_image != "" ? var.ui_image : "${aws_ecr_repository.web.repository_url}:${var.image_tag}"

  base_env = merge({
    APP_ENV                   = var.app_env
    LLM_PROVIDER              = var.llm_provider
    LLM_MODEL_ID              = var.llm_model_id
    BEDROCK_REGION            = local.bedrock_region
    BEDROCK_GUARDRAIL_ID      = var.bedrock_guardrail_id
    BEDROCK_GUARDRAIL_VERSION = var.bedrock_guardrail_version
    AWS_REGION                = var.region
    WEB_WORKERS               = tostring(var.api_workers)
  }, var.extra_env)

  # Only the api task has the ADOT sidecar, so only it exports OTLP.
  # uvicorn trusts X-Forwarded-For only from these peers (the ALB and the driver chat task, both inside the VPC; the api security group admits nobody else); never "*".
  # The browser calls the api on the same origin (ALB path rules), so CORS stays empty unless you list origins.
  api_env = merge(local.base_env, {
    APP_ROLE             = "api"
    FORWARDED_ALLOW_IPS  = var.vpc_cidr
    API_DOCS_ENABLED     = tostring(var.api_docs_enabled)
    COOKIE_CROSS_SITE    = tostring(var.cookie_cross_site)
    CORS_ALLOWED_ORIGINS = jsonencode(local.allowed_origins)
    }, var.enable_adot ? {
    TRACE_EXPORTERS             = "[\"db\",\"otlp\"]"
    OTEL_EXPORTER_OTLP_ENDPOINT = "http://localhost:4318"
  } : { TRACE_EXPORTERS = "[\"db\"]" })
  worker_env = merge(local.base_env, { APP_ROLE = "api", TRACE_EXPORTERS = "[\"db\"]" })
  # web = Caddy serving frontend/: no secrets, no database settings, nothing from the app environment.
  web_env = { CSP_CONNECT_EXTRA = "" }
  # driver = Gradio chat: no database, no secrets. It calls the api directly inside the VPC (Cloud Map private DNS, Authorization: Bearer), not through the ALB, so the api sees the driver task as the peer.
  driver_env = {
    API_BASE_URL = local.internal_api_url
    ROOT_PATH    = "/driver"
    PORT         = tostring(var.driver_container_port)
  }
  sweeper_healthcheck = {
    command     = ["CMD", "python", "-c", "import os,sys,time,tempfile;f=os.path.join(tempfile.gettempdir(),'setuhaul-sweeper.heartbeat');sys.exit(0 if time.time()-os.path.getmtime(f)<180 else 1)"]
    interval    = 15
    timeout     = 5
    startPeriod = 60
    retries     = 3
  }
  internal_api_url = "http://api.${local.name}.internal:8000"
  public_url       = var.enable_cloudfront ? "https://${aws_cloudfront_distribution.main[0].domain_name}" : "${var.certificate_arn == "" ? "http" : "https"}://${var.domain_name != "" ? var.domain_name : aws_lb.main.dns_name}"
  # Behind CloudFront the app sees http from the ALB, so its own origin is never "https": list the public origin explicitly.
  allowed_origins = distinct(concat(var.cors_allowed_origins, var.enable_cloudfront ? ["https://${aws_cloudfront_distribution.main[0].domain_name}"] : []))

  secrets = concat([
    { name = "DATABASE_URL", valueFrom = aws_secretsmanager_secret.database_url.arn },
    { name = "SESSION_SECRET", valueFrom = aws_secretsmanager_secret.session.arn },
    { name = "SECRET_BOX_KEY", valueFrom = aws_secretsmanager_secret.secret_box.arn },
    { name = "TRACKING_ID_SECRET", valueFrom = aws_secretsmanager_secret.tracking.arn },
    ], var.openrouter_api_key_secret_arn == "" ? [] : [
    { name = "OPENROUTER_API_KEY", valueFrom = var.openrouter_api_key_secret_arn },
  ])

  adot_container = var.enable_adot ? [{
    name      = "adot"
    image     = "public.ecr.aws/aws-observability/aws-otel-collector:v0.40.0"
    essential = false
    command   = ["--config=/etc/ecs/ecs-default-config.yaml"]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.logs["adot"].name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = "adot"
      }
    }
  }] : []

  # task name => settings; for the Python image the container command picks the process (see docker/entrypoint.sh).
  # `web` is the Caddy image (docker/web.Dockerfile): its own command, no secrets, no task role.
  tasks = {
    api     = { command = ["api"], cpu = var.api_cpu, memory = var.api_memory, env = local.api_env, image = local.image }
    driver  = { command = null, cpu = var.driver_cpu, memory = var.driver_memory, env = local.driver_env, image = local.driver_image }
    web     = { command = null, cpu = var.web_cpu, memory = var.web_memory, env = local.web_env, image = local.web_image }
    sweeper = { command = ["sweeper"], cpu = var.worker_cpu, memory = var.worker_memory, env = local.worker_env, image = local.image }
    relay   = { command = ["relay"], cpu = var.worker_cpu, memory = var.worker_memory, env = local.worker_env, image = local.image }
    migrate = { command = ["sh", "-c", "entrypoint.sh migrate && entrypoint.sh seed && entrypoint.sh slots"], cpu = var.worker_cpu, memory = var.worker_memory, env = local.worker_env, image = local.image }
  }
}

resource "aws_ecs_task_definition" "app" {
  for_each                 = local.tasks
  family                   = "${local.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = contains(["web", "driver"], each.key) ? aws_iam_role.execution_web.arn : aws_iam_role.execution.arn
  task_role_arn            = contains(["web", "driver"], each.key) ? null : aws_iam_role.task.arn
  runtime_platform {
    cpu_architecture        = "X86_64"
    operating_system_family = "LINUX"
  }
  # `migrate` is also used for one-off seed / create-user / price-book runs via a command override.
  container_definitions = jsonencode(concat([merge({
    name        = "app"
    image       = each.value.image
    essential   = true
    environment = [for k, v in each.value.env : { name = k, value = v }]
    secrets     = contains(["web", "driver"], each.key) ? [] : local.secrets
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.logs[each.key].name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = each.key
      }
    }
    },
    each.value.command == null ? {} : { command = each.value.command },
    # The sweeper has no HTTP port: healthy = a sweep finished in the last 3 minutes (heartbeat file written by run_forever; same check as docker-compose.yml).
    each.key == "sweeper" ? { healthCheck = local.sweeper_healthcheck } : {},
    contains(["api", "web", "driver"], each.key) ? { portMappings = [{ containerPort = each.key == "web" ? var.ui_container_port : (each.key == "driver" ? var.driver_container_port : 8000), protocol = "tcp" }] } : {}
    )],
  each.key == "api" ? local.adot_container : []))
}

resource "aws_ecs_service" "api" {
  name                              = "api"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.app["api"].arn
  desired_count                     = var.api_desired_count
  launch_type                       = "FARGATE"
  enable_execute_command            = true
  health_check_grace_period_seconds = 60
  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = false
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "app"
    container_port   = 8000
  }
  service_registries {
    registry_arn = aws_service_discovery_service.api.arn
  }
  depends_on = [aws_lb_listener.http]
}

# Private DNS for the api (api.<name>.internal): the driver chat calls it directly, never through the public ALB.
resource "aws_service_discovery_private_dns_namespace" "internal" {
  name = "${local.name}.internal"
  vpc  = aws_vpc.main.id
}

resource "aws_service_discovery_service" "api" {
  name = "api"
  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.internal.id
    routing_policy = "MULTIVALUE"
    dns_records {
      type = "A"
      ttl  = 10
    }
  }
  health_check_custom_config {
    failure_threshold = 1
  }
}

# Caddy + frontend/. Its own security group: reachable from the ALB only, no route to the database.
resource "aws_ecs_service" "web" {
  name                              = "web"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.app["web"].arn
  desired_count                     = var.web_desired_count
  launch_type                       = "FARGATE"
  enable_execute_command            = false
  health_check_grace_period_seconds = 30
  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.web.id]
    assign_public_ip = false
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.web.arn
    container_name   = "app"
    container_port   = var.ui_container_port
  }
  depends_on = [aws_lb_listener.http]
}

# Gradio driver chat under /driver/*. Own security group, no database access, no secrets.
resource "aws_ecs_service" "driver" {
  name                              = "driver"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.app["driver"].arn
  desired_count                     = var.driver_desired_count
  launch_type                       = "FARGATE"
  enable_execute_command            = false
  health_check_grace_period_seconds = 60
  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.driver.id]
    assign_public_ip = false
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.driver.arn
    container_name   = "app"
    container_port   = var.driver_container_port
  }
  depends_on = [aws_lb_listener.http]
}

resource "aws_ecs_service" "sweeper" {
  name                   = "sweeper"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.app["sweeper"].arn
  desired_count          = var.sweeper_desired_count
  launch_type            = "FARGATE"
  enable_execute_command = true
  network_configuration {
    subnets         = aws_subnet.private[*].id
    security_groups = [aws_security_group.app.id]
  }
}

resource "aws_ecs_service" "relay" {
  count                  = var.enable_relay ? 1 : 0
  name                   = "relay"
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.app["relay"].arn
  desired_count          = var.relay_desired_count
  launch_type            = "FARGATE"
  enable_execute_command = true
  network_configuration {
    subnets         = aws_subnet.private[*].id
    security_groups = [aws_security_group.app.id]
  }
}
