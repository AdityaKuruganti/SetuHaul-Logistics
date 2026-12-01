output "region" {
  description = "Region of the stack; scripts/aws-*.ps1/.sh read it."
  value       = var.region
}

output "bedrock_region" {
  description = "Effective Bedrock region (bedrock_region, or region when empty)."
  value       = local.bedrock_region
}

output "alb_url" {
  value = "${var.certificate_arn == "" ? "http" : "https"}://${aws_lb.main.dns_name}"
}

output "cloudfront_url" {
  value = var.enable_cloudfront ? "https://${aws_cloudfront_distribution.main[0].domain_name}" : ""
}

output "alb_dns_name" {
  value = aws_lb.main.dns_name
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "web_ecr_repository_url" {
  value = aws_ecr_repository.web.repository_url
}

output "driver_ecr_repository_url" {
  value = aws_ecr_repository.driver.repository_url
}

output "rds_endpoint" {
  value = aws_db_instance.main.address
}

output "ecs_cluster" {
  value = aws_ecs_cluster.main.name
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "app_security_group_id" {
  value = aws_security_group.app.id
}

output "migrate_task_definition" {
  value = aws_ecs_task_definition.app["migrate"].family
}

# ---- Where to click ----
output "app_urls" {
  description = "Public URLs (use https once certificate_arn is set; domain_name wins when you point DNS at the ALB)."
  value = {
    ops_login = "${local.public_url}/app/login"
    driver    = "${local.public_url}/driver/"
    tracking  = "${local.public_url}/app/track/"
    api_docs  = "${local.public_url}/api/docs"
    readyz    = "${local.public_url}/readyz"
  }
}

output "ecr_login_command" {
  value = "aws ecr get-login-password --region ${var.region} | docker login --username AWS --password-stdin ${split("/", aws_ecr_repository.app.repository_url)[0]}"
}

# ---- One-off jobs (bash). PowerShell users: scripts/aws-task.ps1 does the same (quoting JSON overrides in PowerShell is painful). ----
locals {
  net_cfg  = "awsvpcConfiguration={subnets=[${join(",", aws_subnet.private[*].id)}],securityGroups=[${aws_security_group.app.id}],assignPublicIp=DISABLED}"
  run_task = "aws ecs run-task --region ${var.region} --cluster ${aws_ecs_cluster.main.name} --launch-type FARGATE --task-definition ${aws_ecs_task_definition.app["migrate"].family} --network-configuration '${local.net_cfg}'"
}

output "run_task_commands" {
  description = "Run in order after the images are pushed: migrate (alembic + seed + 7 days of slots), then price-book. Each prints a task ARN; logs are in /setuhaul/<env>/migrate."
  value = {
    migrate    = "${local.run_task} --overrides '${jsonencode({ containerOverrides = [{ name = "app", command = ["sh", "-c", "entrypoint.sh migrate && entrypoint.sh seed && entrypoint.sh slots"] }] })}'"
    slots      = "${local.run_task} --overrides '${jsonencode({ containerOverrides = [{ name = "app", command = ["slots"] }] })}'"
    price_book = "${local.run_task} --overrides '${jsonencode({ containerOverrides = [{ name = "app", command = ["python", "-m", "setuhaul.cli", "price-book", "load", "config/price_book.example.csv"] }] })}'"
  }
}

output "ops_user_command" {
  description = "Create the first OPS_LEAD user interactively (password prompt, never in a file or log). Needs the Session Manager plugin."
  value       = "aws ecs execute-command --region ${var.region} --cluster ${aws_ecs_cluster.main.name} --task $(aws ecs list-tasks --region ${var.region} --cluster ${aws_ecs_cluster.main.name} --service-name api --query 'taskArns[0]' --output text) --container app --interactive --command \"python -m setuhaul.cli create-user --username ops1 --role OPS_LEAD --display-name 'Ops Lead'\""
}

output "log_groups" {
  value = [for k, g in aws_cloudwatch_log_group.logs : g.name]
}
