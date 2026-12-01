variable "region" {
  type        = string
  description = "AWS region for everything (e.g. ap-south-1 Mumbai). Bedrock is called in bedrock_region, which defaults to this."
}

variable "bedrock_region" {
  type        = string
  description = "Region where Bedrock model access / inference profiles exist. Empty = same as region. Set it (e.g. ap-southeast-2) only when your models are enabled in a different region than the stack."
  default     = ""
}

variable "environment" {
  type        = string
  description = "Environment name, used in resource names and tags."
  default     = "demo"
}

variable "image_tag" {
  type        = string
  description = "Image tag in ECR to run."
  default     = "latest"
}

# Network
variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "single_nat_gateway" {
  type        = bool
  description = "One NAT gateway (cheap, demo) or one per AZ (resilient)."
  default     = true
}

# Database
variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_allocated_storage_gb" {
  type    = number
  default = 20
}

variable "db_max_connections" {
  type        = number
  description = "Postgres max_connections (parameter group). Size for api workers x pool + sweeper + relay."
  default     = 200
}

variable "db_backup_retention_days" {
  type    = number
  default = 7
}

variable "db_multi_az" {
  type    = bool
  default = false
}

variable "db_deletion_protection" {
  type    = bool
  default = false
}

# Compute
variable "api_desired_count" {
  type    = number
  default = 1
}

variable "web_desired_count" {
  type        = number
  description = "Static web task (Caddy)."
  default     = 1
}

variable "sweeper_desired_count" {
  type        = number
  description = "Keep at 1: the sweeper is a single worker."
  default     = 1
}

variable "enable_relay" {
  type        = bool
  description = "Run the outbox relay service (the `relay` CLI command, built in B11)."
  default     = false
}

variable "relay_desired_count" {
  type    = number
  default = 1
}

variable "api_cpu" {
  type    = number
  default = 512
}

variable "api_memory" {
  type    = number
  default = 1024
}

variable "web_cpu" {
  type    = number
  default = 256
}

variable "web_memory" {
  type    = number
  default = 512
}

variable "worker_cpu" {
  type    = number
  default = 256
}

variable "worker_memory" {
  type    = number
  default = 512
}

variable "api_workers" {
  type    = number
  default = 2
}

variable "log_retention_days" {
  type    = number
  default = 30
}

# HTTPS / domain (optional)
variable "certificate_arn" {
  type        = string
  description = "ACM certificate ARN for the ALB HTTPS listener. Empty: HTTP only (demo only)."
  default     = ""
}

variable "domain_name" {
  type        = string
  description = "Informational: the DNS name you will point at the ALB (create the record yourself)."
  default     = ""
}

variable "alb_ingress_cidrs" {
  type    = list(string)
  default = ["0.0.0.0/0"]
}

# LLM
variable "llm_provider" {
  type        = string
  description = "bedrock | openrouter | fake"
  default     = "bedrock"
  validation {
    condition     = contains(["bedrock", "openrouter", "fake"], var.llm_provider)
    error_message = "llm_provider must be bedrock, openrouter or fake."
  }
}

variable "llm_model_id" {
  type        = string
  description = "Bedrock model or inference-profile id the chatbot runs on."
  default     = ""
}

variable "bedrock_model_ids" {
  type        = list(string)
  description = "Model / inference-profile ids the task role may invoke (also add any eval models)."
  default     = []
}

variable "bedrock_guardrail_id" {
  type        = string
  description = "Guardrail id (empty until you create one, then re-apply)."
  default     = ""
}

variable "bedrock_guardrail_version" {
  type    = string
  default = "DRAFT"
}

variable "openrouter_api_key_secret_arn" {
  type        = string
  description = "Optional ARN of an existing Secrets Manager secret holding the OpenRouter key (plain string)."
  default     = ""
}

# Observability
variable "enable_adot" {
  type        = bool
  description = "Add an ADOT collector sidecar to the api task exporting OTLP traces to X-Ray."
  default     = false
}

variable "extra_env" {
  type        = map(string)
  description = "Extra non-secret environment variables for the api, sweeper, relay and migrate tasks (any setting in src/setuhaul/config.py, upper-cased: HOLD_TTL_MIN, DRIVER_DAILY_SLOT_CAP, RANK_W_WAIT, SLOT_MINUTES_DEFAULT, MAX_RUN_SLOTS ...). Lists/maps are JSON strings. They all have defaults; set only what you change."
  default     = {}
}

# Edge (B16)
variable "api_docs_enabled" {
  type        = bool
  description = "Serve Swagger at /api/docs and /api/openapi.json (the ALB already routes /api/* to api). User decision: on for the demo; set false to hide it."
  default     = true
}

variable "default_route" {
  type        = string
  description = "Where the ALB sends paths no rule matches: api (legacy pages, until retirement) or web (Caddy redirects to /app/)."
  default     = "api"
  validation {
    condition     = contains(["api", "web"], var.default_route)
    error_message = "default_route must be api or web."
  }
}

variable "cors_allowed_origins" {
  type        = list(string)
  description = "Exact origins allowed for cross-origin browser calls. Empty (same origin through the ALB) is the normal case."
  default     = []
}

# UI service (web). Parameterised: today it is the static Caddy site; it could be a Gradio container instead.
variable "ui_container_port" {
  type    = number
  default = 8000
}

variable "ui_health_path" {
  type    = string
  default = "/app/healthz"
}

variable "ui_path_prefix" {
  type        = string
  description = "Path prefix the ALB sends to the UI service (no trailing slash)."
  default     = "/app"
}

variable "ui_image" {
  type        = string
  description = "Full image URI for the UI service. Empty: the web ECR repository (Caddy + frontend/) at image_tag."
  default     = ""
}

# Driver chat (Gradio, path /driver/*)
variable "driver_container_port" {
  type    = number
  default = 7860
}

variable "driver_health_path" {
  type    = string
  default = "/driver/healthz"
}

variable "driver_desired_count" {
  type    = number
  default = 1
}

variable "driver_cpu" {
  type    = number
  default = 256
}

variable "driver_memory" {
  type    = number
  default = 512
}

variable "app_env" {
  type        = string
  description = "APP_ENV for the app. production (default) enforces a real SESSION_SECRET and Secure cookies, so it needs HTTPS (certificate_arn). Use development ONLY for a throwaway HTTP-only trial: cookies are then not Secure."
  default     = "production"
  validation {
    condition     = contains(["production", "staging", "development"], var.app_env)
    error_message = "app_env must be production, staging or development."
  }
}

variable "alb_idle_timeout_s" {
  type        = number
  description = "ALB idle timeout. Gradio streams over SSE / websockets, so keep it well above the 60 s default."
  default     = 300
}

variable "enable_bedrock_vpc_endpoint" {
  type        = bool
  description = "Create a bedrock-runtime interface endpoint so Bedrock calls stay inside the VPC (about 8 USD/month per AZ). Off: calls go through the NAT gateway."
  default     = false
}

variable "cookie_cross_site" {
  type        = bool
  description = "COOKIE_CROSS_SITE: SameSite=None cookies, only if the UI is served from another site than the api. Normally false (one origin through the ALB)."
  default     = false
}

variable "enable_cloudfront" {
  type        = bool
  description = "Put CloudFront in front of the ALB: free HTTPS on the default *.cloudfront.net domain (no own domain needed). The ALB then only serves requests carrying a secret origin header."
  default     = false
}
