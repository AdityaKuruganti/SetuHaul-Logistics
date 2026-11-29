"""B16 edge in Terraform (text checks, no terraform binary or AWS needed): separate api and web services, the web task has
no secrets and no task role, only the ALB reaches tasks, ALB path rules, and the variables the brief names."""
from __future__ import annotations

import re
from pathlib import Path

TF = Path(__file__).resolve().parents[1] / "infra" / "terraform"


def tf(name: str) -> str:
    return (TF / f"{name}.tf").read_text(encoding="utf-8")


def block(text: str, header: str) -> str:
    start = text.index(header)
    nxt = re.search(r"^resource ", text[start + len(header):], re.M)
    return text[start:start + len(header) + (nxt.start() if nxt else len(text))]


def test_api_and_web_are_separate_task_definitions_and_services():
    ecs = tf("ecs")
    assert re.search(r'api\s+= \{ command = \["api"\]', ecs)
    assert re.search(r"web\s+= \{ command = null", ecs)
    assert 'resource "aws_ecs_service" "api"' in ecs and 'resource "aws_ecs_service" "web"' in ecs
    assert "aws_lb_target_group.api.arn" in block(ecs, 'resource "aws_ecs_service" "api"')
    assert "aws_lb_target_group.web.arn" in block(ecs, 'resource "aws_ecs_service" "web"')


def test_web_task_has_no_secrets_and_no_task_role():
    ecs = tf("ecs")
    assert 'secrets     = contains(["web", "driver"], each.key) ? [] : local.secrets' in ecs
    assert 'task_role_arn            = contains(["web", "driver"], each.key) ? null : aws_iam_role.task.arn' in ecs
    assert 'contains(["web", "driver"], each.key) ? aws_iam_role.execution_web.arn' in ecs
    web_env = re.search(r"web_env = \{[^}]*\}", ecs).group(0)
    for bad in ("DATABASE", "SECRET", "KEY", "LLM", "BEDROCK"):
        assert bad not in web_env
    iam = tf("iam")
    exec_web = block(iam, 'resource "aws_iam_role" "execution_web"')
    assert "secretsmanager" not in exec_web and "local.secret_arns" not in exec_web
    assert "execution_secrets" not in exec_web.replace("aws_iam_role_policy_attachment", "")


def test_only_the_alb_reaches_tasks_and_web_cannot_reach_the_database():
    net = tf("network")
    for sg in ("app", "web"):
        body = block(net, f'resource "aws_security_group" "{sg}"')
        assert "security_groups = [aws_security_group.alb.id]" in body
        assert "cidr_blocks = var.alb_ingress_cidrs" not in body.split("egress")[0]
    db = block(net, 'resource "aws_security_group" "db"')
    assert "aws_security_group.app.id" in db and "aws_security_group.web.id" not in db
    assert "aws_security_group.web.id" in tf("ecs") and "aws_security_group.app.id" in tf("ecs")


def test_alb_path_rules_and_default_route():
    alb = tf("alb")
    api_rule = block(alb, 'resource "aws_lb_listener_rule" "api"')
    assert '"/api/*", "/healthz", "/readyz"' in api_rule and "aws_lb_target_group.api.arn" in api_rule
    web_rule = block(alb, 'resource "aws_lb_listener_rule" "web"')
    assert '"${var.ui_path_prefix}/*"' in web_rule and "aws_lb_target_group.web.arn" in web_rule
    assert 'var.default_route == "web" ? aws_lb_target_group.web.arn : aws_lb_target_group.api.arn' in alb
    assert 'path                = "/readyz"' in block(alb, 'resource "aws_lb_target_group" "api"')
    assert "var.ui_health_path" in block(alb, 'resource "aws_lb_target_group" "web"')


def test_variables_and_api_environment():
    variables = tf("variables")
    docs = block(variables, 'variable "api_docs_enabled"')
    assert "default     = true" in docs  # user decision: Swagger on in the AWS demo, still a variable
    assert 'default     = "api"' in block(variables, 'variable "default_route"')
    assert "default     = []" in block(variables, 'variable "cors_allowed_origins"')
    assert 'default     = "/app"' in block(variables, 'variable "ui_path_prefix"')
    ecs = tf("ecs")
    for env in ('APP_ROLE             = "api"', "FORWARDED_ALLOW_IPS  = var.vpc_cidr", "API_DOCS_ENABLED     = tostring(var.api_docs_enabled)",
                "CORS_ALLOWED_ORIGINS = jsonencode(var.cors_allowed_origins)"):
        assert env in ecs
    assert 'FORWARDED_ALLOW_IPS  = "*"' not in ecs


def test_web_has_its_own_ecr_repository():
    assert 'resource "aws_ecr_repository" "web"' in tf("ecr")
    assert "web_ecr_repository_url" in tf("outputs")


def test_driver_chat_service_has_no_secrets_no_task_role_no_db_access():
    ecs, net, alb = tf("ecs"), tf("network"), tf("alb")
    assert 'contains(["web", "driver"], each.key) ? [] : local.secrets' in ecs
    assert 'task_role_arn            = contains(["web", "driver"], each.key) ? null' in ecs
    env = re.search(r"driver_env = \{[^}]*\}", ecs).group(0)
    assert "API_BASE_URL" in env and "DATABASE" not in env and "SECRET" not in env
    db = block(net, 'resource "aws_security_group" "db"')
    assert "aws_security_group.driver.id" not in db
    assert "security_groups = [aws_security_group.alb.id]" in block(net, 'resource "aws_security_group" "driver"')
    rule = block(alb, 'resource "aws_lb_listener_rule" "driver"')
    assert '"/driver", "/driver/*"' in rule and "aws_lb_target_group.driver.arn" in rule


def test_driver_calls_api_internally_and_sg_allows_it():
    ecs, net = tf("ecs"), tf("network")
    env = re.search(r"driver_env = \{[^}]*\}", ecs).group(0)
    assert "local.internal_api_url" in env and "public_url" not in env
    assert 'internal_api_url = "http://api.${local.name}.internal:8000"' in ecs
    assert "aws_service_discovery_private_dns_namespace" in ecs and "service_registries" in block(ecs, 'resource "aws_ecs_service" "api"')
    app_sg = block(net, 'resource "aws_security_group" "app"')
    assert "aws_security_group.driver.id" in app_sg and "aws_security_group.alb.id" in app_sg
    assert "0.0.0.0/0" not in app_sg.split("egress")[0]  # no other way in


def test_aws_deploy_completeness():
    ecs, iam, sec = tf("ecs"), tf("iam"), tf("secrets")
    assert "setuhaul-sweeper.heartbeat" in ecs and 'each.key == "sweeper"' in ecs  # same health check as compose
    assert "entrypoint.sh migrate && entrypoint.sh seed && entrypoint.sh slots" in ecs
    assert "SECRET_BOX_KEY" in ecs and "TRACKING_ID_SECRET" in ecs and "secret_box" in sec and "sslmode=require" in sec
    assert 'foundation-model/' in iam and "arn:aws:bedrock:*::" in iam and "inference-profile/" in iam
    out = tf("outputs")
    for o in ("app_urls", "run_task_commands", "ops_user_command"):
        assert f'output "{o}"' in out
    assert 'backend "s3"' not in tf("versions")  # local state by default; S3 via backend.tf.example
