# SetuHaul deploy runbook (AWS, Terraform, Bedrock)

Everything below is run by you with your own AWS credentials; nothing in the repo applies infrastructure for you.
Run commands from the repo root. Each step shows PowerShell first, then bash.


## 0. Try it locally first
```
cp .env.example .env            # LLM_PROVIDER=fake needs no keys
scripts/local-up.sh             # or scripts\local-up.ps1; add --down / -Down to stop afterwards
```
Starts postgres, a one-off `migrate` (alembic + idempotent seed), `api` (Python, host port `API_PORT`, default 8001), `web` (Caddy, the one public origin, host port `WEB_PORT`, default 8000), `driver-chat` (Gradio, behind Caddy at `/driver/`) and `sweeper`. It then waits for `/readyz` and checks `/app/healthz`, `/readyz`, `/api/v1/config`, `/login`, `/app/` (must carry a CSP header) and that the web container has no Python.
The outbox relay is behind `--profile relay` and an OTLP collector behind `--profile otel`.
Routing at `http://localhost:8000`: `/api/*`, `/healthz`, `/readyz` -> api; `/app/*` -> static `frontend/`; `/driver/*` -> Gradio; every other path -> api legacy pages until they are retired.
Fixed addresses: compose network `172.28.0.0/16`, Caddy `172.28.0.10`, driver-chat `172.28.0.11`. The api trusts `X-Forwarded-For` only from those two (`FORWARDED_ALLOW_IPS`), and Caddy overwrites any browser-sent value.
A second stack next to the dev one: set `COMPOSE_PROJECT_NAME`, `POSTGRES_CONTAINER_NAME`, `POSTGRES_PORT`, `WEB_PORT`, `API_PORT` to unused values (the dev Postgres container keeps its fixed name `setuhaul-postgres` and port 5433 by default).
Browser tests: `pip install -e .[browser]` then `python -m playwright install chromium` (about 150 MB, one time); run `pytest tests/frontend -m browser`, or against compose with `B16_BASE_URL=http://localhost:8000`. Without Playwright they skip.

## 1. Prerequisites
- AWS account and CLI v2 with credentials (`aws sts get-caller-identity` must work), permissions for VPC, ECS, ECR, RDS, ELB, IAM, Secrets Manager, CloudWatch, Cloud Map.
- Terraform >= 1.6 (`versions.tf`), Docker, and the Session Manager plugin (for ECS Exec). Windows: PowerShell 5.1+.
- **Bedrock model access** enabled in the console (Bedrock, Model access) in `bedrock_region` (defaults to `region`, e.g. `ap-south-1`). If your models exist only in another region (e.g. Sydney), set `bedrock_region` in tfvars.
- HTTPS: production session cookies are `Secure`, so the browser only keeps them over HTTPS. Use an ACM certificate in the same region (a public one for your domain, or for a trial a self-signed cert imported with `aws acm import-certificate`; the browser will warn).
- Model ids differ per account and region and are never guessed: run `scripts\bedrock-models.ps1` (or `scripts/bedrock-models.sh`). It queries `list-foundation-models` and `list-inference-profiles` for the stack region (terraform output `region`, else `ap-south-1`; override with `-Region`) and prints lines for tfvars. Regional ids often carry the `apac.` cross-region prefix. The list API does not show tool-use support: pick a model that supports tool use with the Converse API.

Cost (rough, per month, trial sizing): NAT about 45 USD, ALB about 20, RDS db.t4g.micro about 15, Fargate (api, web, driver, sweeper) about 45, logs/ECR a few; about 120 to 130 USD plus Bedrock tokens. `enable_bedrock_vpc_endpoint` adds about 16 USD (2 AZs).

## 2. Configure
```
cd infra\terraform            # bash: cd infra/terraform
cp terraform.tfvars.example terraform.tfvars    # PowerShell: Copy-Item terraform.tfvars.example terraform.tfvars
```
Edit `terraform.tfvars`: `region`, `llm_model_id`, `bedrock_model_ids`, `certificate_arn` (and `domain_name`). The file has a trial profile (defaults) and a production variant in comments. Any other app setting goes in `extra_env`.

State, option A (quick start): nothing to do. State is a local `terraform.tfstate` in this folder (git-ignored). It contains the generated secrets: keep it private and back it up; losing it orphans the stack.
State, option B (recommended): create a private S3 bucket (block public access, versioning, default encryption), then
```
cp backend.tf.example backend.tf ; cp backend.hcl.example backend.hcl     # edit bucket/key/region in backend.hcl
terraform init -backend-config=backend.hcl
```
(`use_lockfile = true` needs Terraform >= 1.10; otherwise use a DynamoDB table with key `LockID`.) Option A: `terraform init`.

## 3. Create the ECR repos, build and push images
```
terraform apply "-target=aws_ecr_repository.app" "-target=aws_ecr_repository.web" "-target=aws_ecr_repository.driver"
cd ..\..                      # repo root
scripts\aws-build-push.ps1    # bash: scripts/aws-build-push.sh   (optional tag argument)
```
PowerShell needs the quotes around each `-target=...`: unquoted, it splits `-target=aws_ecr_repository.app` at the dot and Terraform fails with "Too many command line arguments". In bash the quotes are harmless.
It logs in to ECR, builds api (`Dockerfile`, also sweeper/migrate), web (`docker/web.Dockerfile`) and driver (`docker/driver.Dockerfile`) as `linux/amd64`, and pushes `<tag>` and `latest`.

## 4. Apply everything
```
cd infra\terraform
terraform plan -out tfplan ; terraform apply tfplan      # about 10 to 15 minutes (RDS)
cd ....                      # back to the repo root for the next steps
```
Services start with `image_tag = latest`. The api stays unhealthy (`/readyz` is 503) until step 5. Later deploys: `scripts\aws-build-push.ps1`, then `terraform apply -var image_tag=<tag>`.

## 5. Migrate, seed, slots, price book, first user
```
scripts\aws-task.ps1 migrate        # bash: scripts/aws-task.sh migrate   (alembic + seed + 7 days of slots; exit code must be 0)
scripts\aws-task.ps1 price-book     # loads config/price_book.example.csv (edit and rebuild the image to change prices)
terraform -chdir=infra/terraform output -raw ops_user_command      # copy the printed command and run it: prompts for the password
```
The ops-user command uses ECS Exec on the api task (`python -m setuhaul.cli create-user --username ops1 --role OPS_LEAD ...`); the password is typed at the prompt, never logged. The same jobs as raw `aws ecs run-task` commands (bash) are in `terraform output run_task_commands`.
- Set or reset a password (existing user; revokes their open sessions, prompts twice): same ECS Exec command as `ops_user_command`, ending `--command "python -m setuhaul.cli set-password --username ops1"`, i.e. `aws ecs execute-command --region <region> --cluster <cluster> --task <api task arn> --container app --interactive --command "python -m setuhaul.cli set-password --username ops1"`.

Slots exist only for the days generated: run `scripts\aws-task.ps1 slots -Days 7` (bash `scripts/aws-task.sh slots 7`) before they run out, or generate them from the ops console. Run `migrate` again after every deploy that adds a migration.

## 6. Verify
`terraform output app_urls` prints: `/app/login` (ops console), `/driver/` (driver chat), `/app/track/` (customer tracking), `/api/docs` (Swagger, `api_docs_enabled`), `/readyz` (must be 200). Log in as `ops1`; ask the chatbot something to prove Bedrock works (if it fails: CloudWatch `/setuhaul/<env>/api`, usually model access not enabled or a model id not in `bedrock_model_ids`).

## HTTPS without a domain (CloudFront)
No domain or ACM certificate? Set `enable_cloudfront = true` and `app_env = "production"` in tfvars, then plan and apply (the distribution takes 5 to 15 minutes). CloudFront terminates TLS on its free `https://<id>.cloudfront.net` name, http redirects to https, and it reaches the ALB over http on port 80 with a secret `X-Origin-Verify` header (random, in state). The ALB listener rules only forward requests that carry that header and answer 403 otherwise, so the ALB DNS name no longer works directly. Caching is off (CachingDisabled) and all viewer headers incl. Host are forwarded (AllViewer).
- The app sees http from the ALB, so the own-origin check can never match in production; Terraform therefore adds `https://<cloudfront domain>` to `CORS_ALLOWED_ORIGINS` automatically (`local.allowed_origins`).
- `terraform output app_urls` and `cloudfront_url` show the https URLs. If a later apply recreates the distribution the domain changes; re-apply updates the env and rolls the api.
- With your own domain later: use `certificate_arn` + `domain_name` and set `enable_cloudfront = false`.

## 7. Guardrail (optional)
Create the Guardrail in the Bedrock console, set `bedrock_guardrail_id` and `bedrock_guardrail_version` in tfvars, `terraform apply`. The task role then also gets `bedrock:ApplyGuardrail` on that guardrail.

## 8. Roll back, tear down
- App: `terraform apply -var image_tag=<previous tag>`.
- Schema is forward-only: take `aws rds create-db-snapshot` before a risky migration; restore to a new instance and update the `database-url` secret.
- Tear down: set `db_deletion_protection = false`, apply, then `terraform destroy`. Trial profile skips the final snapshot (data is lost). ECR repos are force-deleted. Your own state bucket is not removed. Secrets Manager secrets are removed with a recovery window (7 to 30 days default), so re-applying the same name later may need `aws secretsmanager delete-secret --force-delete-without-recovery`; names carry a random suffix so a fresh apply is unaffected.

## 9. How it is wired
- Services: api (`/api/*`, `/healthz`, `/readyz`, default route), web (Caddy, `/app/*`), driver chat (Gradio, `/driver/*`, sticky sessions, ALB idle timeout `alb_idle_timeout_s` = 300), sweeper (health = heartbeat file, same check as compose), optional relay (`enable_relay`, off). ALB rule priorities: api 10, driver 15, web 20.
- Secrets (Secrets Manager, generated by Terraform, in state): `DATABASE_URL` (`sslmode=require`), `SESSION_SECRET`, `SECRET_BOX_KEY` (encrypts the viewable handover codes/tracking ids; rotating it makes stored ones unreadable), `TRACKING_ID_SECRET`. Only api, sweeper, relay and migrate receive them; web and driver have none and no task role. The driver calls the api at `api.<name>.internal:8000` (Cloud Map).
- Bedrock: the app uses the Converse API with the ECS task role (no keys) and `BEDROCK_REGION`. The role may invoke `llm_model_id` plus `bedrock_model_ids`: the account's inference-profile ARN in `region`, and the foundation-model ARN in every region (`arn:aws:bedrock:*::foundation-model/...`), which an `apac.` profile needs for each APAC region it routes to. Private path: NAT, or `enable_bedrock_vpc_endpoint = true`.
- Not set by Terraform (defaults apply): `DRIVER_DAILY_SLOT_CAP`, `RANK_*`, `SLOT_MINUTES_DEFAULT`, `MAX_RUN_SLOTS`, `HOLD_TTL_MIN` and the other timers: put changes in `extra_env`.

## Move the stack to another region
Example: Sydney to Mumbai (`ap-south-1`) to cut round-trip time from India. State is LOCAL in `infra/terraform`.

**Why not just change `region` in tfvars and apply?** The state still lists the Sydney resources. Terraform would build a second full stack in the new region (the AWS provider is configured from `region`, so it can no longer reach or destroy the old one) and the Sydney stack would stay behind, orphaned and still billing (NAT, ALB, RDS, Fargate). Always destroy first, or move to a new state folder and destroy the old one separately.

Safest path (trial data is lost; users must be re-created):
```
# (a) Destroy Sydney while tfvars still says region = "ap-southeast-2"
terraform -chdir=infra/terraform destroy
```
Secrets enter a recovery window, but their names are regional, so Mumbai is unaffected. Then edit `infra\terraform\terraform.tfvars`: `region = "ap-south-1"`. If your Bedrock models are enabled only in Sydney, also set `bedrock_region = "ap-southeast-2"` and keep `enable_bedrock_vpc_endpoint = false` (an interface endpoint only serves its own region; Terraform refuses the combination). Re-run `scripts\bedrock-models.ps1 -Region <bedrock region>` for the model ids, and request a certificate in the new region if you use HTTPS.
```
terraform -chdir=infra/terraform init
terraform -chdir=infra/terraform apply "-target=aws_ecr_repository.app" "-target=aws_ecr_repository.web" "-target=aws_ecr_repository.driver"
scripts\aws-build-push.ps1
terraform -chdir=infra/terraform apply
scripts\aws-task.ps1 migrate
scripts\aws-task.ps1 price-book
```
Scripts read the region from `terraform output -raw region` (override with `-Region`). Create the first user with ECS Exec (prompts for the password):
```
$region  = terraform -chdir=infra/terraform output -raw region
$cluster = terraform -chdir=infra/terraform output -raw ecs_cluster
$task    = aws ecs list-tasks --region $region --cluster $cluster --service-name api --query 'taskArns[0]' --output text
aws ecs execute-command --region $region --cluster $cluster --task $task --container app --interactive --command "python -m setuhaul.cli create-user --username ops1 --role OPS_LEAD --display-name 'Ops Lead'"
```
Notes: in PowerShell every `-target=...` must be quoted (see step 3). CloudWatch Logs filter patterns cannot contain `/`, so filter on a plain word or use the log group name with `--log-group-name` and no pattern. IAM role names carry `setuhaul-<environment>` plus a random suffix; IAM is global, so a second stack in the same account needs a different `environment` value.

## 10. Known limits
Not verified against a live AWS account in this repo (plan/apply were never run here). Slots are not auto-generated beyond the days you create. HTTP-only (`app_env = "development"`) is for a throwaway trial. Legacy pages are served by the api (`default_route = "api"`); Caddy's redirect file is not in that path. The Bedrock eval export is not built.

## Notes
- Secrets: the DB URL, session, secret-box and tracking secrets are generated by Terraform into Secrets Manager (they are in the state file; protect it). `OPENROUTER_API_KEY` is only injected if you pass `openrouter_api_key_secret_arn` of a secret you created.
- Relay: `enable_relay = false` by default. The `relay` CLI command is built (`python -m setuhaul.cli relay [--once] [--interval]`); set `enable_relay = true` to run it as an ECS service.
- Tracing: spans always go to the database; `enable_adot = true` also exports OTLP to X-Ray through an ADOT sidecar on the api task.
- Client IP: the api container trusts `X-Forwarded-For` only from `FORWARDED_ALLOW_IPS` (default `127.0.0.1`; Terraform sets it to `vpc_cidr`, which contains the ALB). Never `*`: the driver sign-in lockout is keyed on the client address. If you add a CDN or proxy in front of the ALB, add its range and check that the ALB still appends the real client.
- Edge (ALB path rules, same table as `docker/Caddyfile`): `/api/*` (includes `/api/docs` and `/api/openapi.json`), `/healthz`, `/readyz` -> api; `/driver`, `/driver/*` -> driver (Gradio, sticky sessions on); `/app`, `/app/*` -> web; everything else -> `default_route`. Security groups: api, web and driver tasks accept port traffic from the ALB only; only the api/worker group may reach the database. The driver chat reaches the api directly via Cloud Map DNS (`api.<name>.internal:8000`), and the api security group admits only the ALB and the driver SG.
- Swagger: `api_docs_enabled = true` is the demo default; flip it to false and apply to hide `/api/docs`.
- Retiring the legacy pages: when all screens are redirected, set `default_route = "web"` and redeploy the web image with the Caddy catch-all changed to `redir * /app/ 302`.
