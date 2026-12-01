data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

locals {
  bedrock_region = var.bedrock_region == "" ? var.region : var.bedrock_region
  secret_arns = compact([
    aws_secretsmanager_secret.database_url.arn,
    aws_secretsmanager_secret.session.arn,
    aws_secretsmanager_secret.secret_box.arn,
    aws_secretsmanager_secret.tracking.arn,
    var.openrouter_api_key_secret_arn,
  ])
  # Foundation models and inference profiles both need to be allowed; ids come from variables (llm_model_id is always included).
  # A cross-region profile id such as "apac.vendor.model-v1:0" is invoked through the profile ARN in bedrock_region, AND needs
  # the underlying foundation model "vendor.model-v1:0" in every region the profile routes to, hence the "*" region on
  # the foundation-model ARN (this is also what "global." profiles need). An id that is already an ARN is used as is.
  bedrock_ids = distinct(compact(concat([var.llm_model_id], var.bedrock_model_ids)))
  bedrock_model_arns = flatten([
    for m in local.bedrock_ids : startswith(m, "arn:") ? [m] : [
      "arn:aws:bedrock:*::foundation-model/${replace(m, "/^(us|eu|apac|us-gov|global)\\./", "")}",
      "arn:aws:bedrock:${local.bedrock_region}:${data.aws_caller_identity.current.account_id}:inference-profile/${m}",
    ]
  ])
  guardrail_arn = var.bedrock_guardrail_id == "" ? [] : [
    "arn:aws:bedrock:${local.bedrock_region}:${data.aws_caller_identity.current.account_id}:guardrail/${var.bedrock_guardrail_id}"
  ]
}

resource "aws_iam_role" "execution" {
  name_prefix        = "${local.name}-exec-"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  name = "read-secrets"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = local.secret_arns }]
  })
}

resource "aws_iam_role" "task" {
  name_prefix        = "${local.name}-task-"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "task_bedrock" {
  count = length(local.bedrock_model_arns) > 0 ? 1 : 0
  name  = "bedrock-invoke"
  role  = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{
        Effect   = "Allow"
        Action   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:Converse", "bedrock:ConverseStream"]
        Resource = local.bedrock_model_arns
      }],
      length(local.guardrail_arn) > 0 ? [{
        Effect   = "Allow"
        Action   = ["bedrock:ApplyGuardrail"]
        Resource = local.guardrail_arn
      }] : []
    )
  })
}

# ECS Exec (runbook: create the first ops user) and X-Ray (ADOT sidecar).
resource "aws_iam_role_policy" "task_exec_xray" {
  name = "ssm-messages-xray"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel", "xray:PutTraceSegments", "xray:PutTelemetryRecords"]
      Resource = "*"
    }]
  })
}

# The web task (Caddy) gets only image pull and log write: no secrets, and it has no task role at all.
resource "aws_iam_role" "execution_web" {
  name_prefix        = "${local.name}-exec-web-"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution_web" {
  role       = aws_iam_role.execution_web.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}
