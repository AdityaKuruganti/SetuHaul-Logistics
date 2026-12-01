resource "aws_lb" "main" {
  name_prefix        = "setuh-"
  load_balancer_type = "application"
  subnets            = aws_subnet.public[*].id
  security_groups    = [aws_security_group.alb.id]
  idle_timeout       = var.alb_idle_timeout_s
}

# api: JSON + legacy pages. Health: /readyz (503 until migrations are at head, which keeps tasks out of service); /healthz stays the liveness probe.
resource "aws_lb_target_group" "api" {
  name_prefix = "setuh-"
  port        = 8000
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id
  health_check {
    path                = "/readyz"
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
  deregistration_delay = 30
  lifecycle {
    create_before_destroy = true
  }
}

# web = the UI service: the static Caddy site today, possibly a Gradio container (port, health path and prefix are variables).
resource "aws_lb_target_group" "web" {
  name_prefix = "setuh-"
  port        = var.ui_container_port
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id
  health_check {
    path                = var.ui_health_path
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
  deregistration_delay = 30
  lifecycle {
    create_before_destroy = true
  }
}

# driver = Gradio chat, served under /driver (the app itself is mounted at /driver, the ALB does not strip the prefix).
resource "aws_lb_target_group" "driver" {
  name_prefix = "setuh-"
  port        = var.driver_container_port
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id
  health_check {
    path                = var.driver_health_path
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
  deregistration_delay = 30
  # Gradio streams over SSE / websockets: allow long-lived connections and keep a user on one task.
  stickiness {
    type            = "lb_cookie"
    enabled         = true
    cookie_duration = 86400
  }
  lifecycle {
    create_before_destroy = true
  }
}

locals {
  # Behind CloudFront the ALB answers 403 unless the request carries the secret origin header (see cloudfront.tf).
  http_default_type        = var.enable_cloudfront ? "fixed-response" : (var.certificate_arn == "" ? "forward" : "redirect")
  default_target_group_arn = var.default_route == "web" ? aws_lb_target_group.web.arn : aws_lb_target_group.api.arn
  # The listener that serves traffic: HTTPS when there is a certificate (HTTP only redirects), else HTTP.
  serving_listener_arn = var.certificate_arn == "" ? aws_lb_listener.http.arn : aws_lb_listener.https[0].arn
}

# With a certificate: HTTP redirects to HTTPS. Without: HTTP forwards (demo only).
resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type             = local.http_default_type
    target_group_arn = local.http_default_type == "forward" ? local.default_target_group_arn : null
    dynamic "fixed_response" {
      for_each = local.http_default_type == "fixed-response" ? [1] : []
      content {
        content_type = "text/plain"
        message_body = "Forbidden"
        status_code  = "403"
      }
    }
    dynamic "redirect" {
      for_each = local.http_default_type == "redirect" ? [1] : []
      content {
        port        = "443"
        protocol    = "HTTPS"
        status_code = "HTTP_301"
      }
    }
  }
}

resource "aws_lb_listener" "https" {
  count             = var.certificate_arn == "" ? 0 : 1
  load_balancer_arn = aws_lb.main.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn
  default_action {
    type             = "forward"
    target_group_arn = local.default_target_group_arn
  }
}

# Same-origin routing (same table as docker/Caddyfile): /api/* (includes /api/docs and /api/openapi.json), /healthz, /readyz -> api;
# ui_path_prefix (/app) -> web;
# everything else -> var.default_route.
resource "aws_lb_listener_rule" "api" {
  listener_arn = local.serving_listener_arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
  condition {
    path_pattern {
      values = ["/api/*", "/healthz", "/readyz"]
    }
  }
  dynamic "condition" {
    for_each = var.enable_cloudfront ? [1] : []
    content {
      http_header {
        http_header_name = "X-Origin-Verify"
        values           = [random_password.origin_verify[0].result]
      }
    }
  }
}

resource "aws_lb_listener_rule" "web" {
  listener_arn = local.serving_listener_arn
  priority     = 20
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.web.arn
  }
  condition {
    path_pattern {
      values = [var.ui_path_prefix, "${var.ui_path_prefix}/*"]
    }
  }
  dynamic "condition" {
    for_each = var.enable_cloudfront ? [1] : []
    content {
      http_header {
        http_header_name = "X-Origin-Verify"
        values           = [random_password.origin_verify[0].result]
      }
    }
  }
}

resource "aws_lb_listener_rule" "driver" {
  listener_arn = local.serving_listener_arn
  priority     = 15
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.driver.arn
  }
  condition {
    path_pattern {
      values = ["/driver", "/driver/*"]
    }
  }
  dynamic "condition" {
    for_each = var.enable_cloudfront ? [1] : []
    content {
      http_header {
        http_header_name = "X-Origin-Verify"
        values           = [random_password.origin_verify[0].result]
      }
    }
  }
}

# CloudFront: anything without a matching path rule goes to the default route (only with the secret header).
resource "aws_lb_listener_rule" "default_via_cloudfront" {
  count        = var.enable_cloudfront ? 1 : 0
  listener_arn = local.serving_listener_arn
  priority     = 100
  action {
    type             = "forward"
    target_group_arn = local.default_target_group_arn
  }
  condition {
    path_pattern {
      values = ["/*"]
    }
  }
  condition {
    http_header {
      http_header_name = "X-Origin-Verify"
      values           = [random_password.origin_verify[0].result]
    }
  }
}
