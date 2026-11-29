# SetuHaul deploy runbook (AWS, Terraform, Bedrock)

Everything below is run by you with your own AWS credentials. Nothing in the repo applies infrastructure for you.
Terraform lives in `infra/terraform/`. Commands use bash; PowerShell users replace `\` line breaks with a backtick.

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
- AWS account, CLI profile (`export AWS_PROFILE=...`), permissions for VPC, ECS, ECR, RDS, ALB, IAM, Secrets Manager, CloudWatch.
- **Bedrock model access** enabled (console, Bedrock, Model access) for your chosen models in the chosen region. Note the exact model or inference-profile ids.
- Terraform >= 1.6, Docker, AWS CLI v2, and the Session Manager plugin (for ECS Exec).

## 2. Terraform init, plan, apply
Optional remote state (not created by this repo): make an S3 bucket (versioned, encrypted) and a DynamoDB table with key `LockID` (string). Then:
```
cd infra/terraform
cp backend.hcl.example backend.hcl        # fill bucket, key, region, table
cp terraform.tfvars.example terraform.tfvars   # fill region, model ids
terraform init -backend-config=backend.hcl
terraform plan -out tfplan
terraform apply tfplan
```
For a throwaway local state, run `terraform init -backend=false`... but the config declares an S3 backend, so for local state delete the `backend "s3" {}` block in `versions.tf` first.
Variables you must set: `region`, `llm_model_id`, `bedrock_model_ids` (include any eval models). Edge variables: `api_docs_enabled` (default true: Swagger at `/api/docs`; set false to hide it), `default_route` (`api` until the legacy pages are retired, then `web`), `cors_allowed_origins` (empty: same origin), `ui_*` and `driver_*` (port, health path, prefix, sizing). Optional: `certificate_arn` (HTTPS; strongly advised, session cookies are Secure in production), `domain_name`, `bedrock_guardrail_id` / `_version`, `enable_adot`, `enable_relay`, sizing and desired counts.
Outputs: `alb_url`, `ecr_repository_url` (api image), `web_ecr_repository_url`, `driver_ecr_repository_url`, `rds_endpoint`, `ecs_cluster`, `private_subnet_ids`, `app_security_group_id`, `migrate_task_definition`.
The first apply creates ECS services before an image exists; they retry until step 3 completes.

## 3. Build and push the three images
```
API=$(terraform output -raw ecr_repository_url); WEB=$(terraform output -raw web_ecr_repository_url); DRV=$(terraform output -raw driver_ecr_repository_url); REGION=<region>
TAG=$(date +%Y%m%d%H%M)
aws ecr get-login-password --region $REGION | docker login --username AWS --password-stdin ${API%%/*}
docker build -t $API:$TAG ../..                                     # api, sweeper, relay, migrate (Python image)
docker build -f ../../docker/web.Dockerfile -t $WEB:$TAG ../..      # Caddy + frontend/, no Python, no secrets
docker build -f ../../docker/driver.Dockerfile -t $DRV:$TAG ../..   # Gradio driver chat, no DB, no secrets
docker push $API:$TAG; docker push $WEB:$TAG; docker push $DRV:$TAG
terraform apply -var image_tag=$TAG                                 # task definitions point at the new tag
```
All three share `image_tag`. The first apply creates the services before images exist; they retry until the push completes (or force a rollout: `aws ecs update-service --cluster $(terraform output -raw ecs_cluster) --service api|web|driver|sweeper --force-new-deployment`).
Run from `infra/terraform`; the context is the repo root. The web and driver images hold no database setting and no secret: only the api, sweeper, relay and migrate tasks get `DATABASE_URL`, `SESSION_SECRET` and the LLM secrets.

## 4. Migrate, then seed (one-off tasks)
```
CL=$(terraform output -raw ecs_cluster); TD=$(terraform output -raw migrate_task_definition)
SN=$(terraform output -json private_subnet_ids | jq -r 'join(",")'); SG=$(terraform output -raw app_security_group_id)
run() { aws ecs run-task --region $REGION --cluster $CL --launch-type FARGATE --task-definition $TD \
  --network-configuration "awsvpcConfiguration={subnets=[$SN],securityGroups=[$SG],assignPublicIp=DISABLED}" \
  --overrides "{\"containerOverrides\":[{\"name\":\"app\",\"command\":$1}]}"; }
run '["migrate"]'      # wait for it to stop with exit code 0 (CloudWatch log group /setuhaul/<env>/migrate)
run '["seed"]'         # demo data from the supplied snapshot; safe to re-run
```
Check exit code: `aws ecs describe-tasks --cluster $CL --tasks <arn> --query 'tasks[0].containers[0].exitCode'`. `/readyz` stays 503 until migrations are at head, so check `/readyz` through the ALB after step 4 (the ALB target health also uses `/readyz`, so api tasks stay out of service until the schema is at head; run the migrate task before or right after the first deploy; `/healthz` is liveness only).

## 5. First ops user
Without printing the password in logs, use ECS Exec on the running api task (the `web` and `driver` tasks have no Exec and no Python):
```
aws ecs execute-command --region $REGION --cluster $CL --task <api-task-arn> --container app --interactive \
  --command "python -m setuhaul.cli create-user --username ops1 --role OPS --display-name 'Ops One'"
```
It prompts for the password. (Or run the migrate task definition with a command override and `SETUHAUL_USER_PASSWORD` set from your own secret, never in a file.)

## 6. Load the price book
Copy `config/price_book.example.csv` (it is in the image) and edit prices for your Bedrock models, then:
`python -m setuhaul.cli price-book load config/price_book.example.csv` via ECS Exec, or bake your own CSV into the image. Model ids in the price book must match the Bedrock ids in use.

## 7. Guardrail id, then redeploy
Create the Guardrail (and evals) in the Bedrock console. Then set `bedrock_guardrail_id` and `bedrock_guardrail_version` in `terraform.tfvars`, `terraform apply`. This updates the task role (`bedrock:ApplyGuardrail`) and the task definitions; ECS rolls the services. The app's own code guardrails stay on.
Bedrock eval dataset export (`evals export-bedrock`) is not built yet; it waits on the B9 scenario set.

## 8. Rollback
- App: `terraform apply -var image_tag=<previous tag>` (or `aws ecs update-service --task-definition <previous revision>`).
- Schema: migrations are forward-only in the deploy path. Take an RDS snapshot before a risky migration (`aws rds create-db-snapshot`); roll back by restoring it to a new instance and pointing the `database-url` secret at it.

## 9. Costs to expect (demo sizing, rough monthly, region dependent)
NAT gateway about 32 USD plus data; ALB about 18 USD; RDS db.t4g.micro about 13 USD plus storage; Fargate api (0.5 vCPU / 1 GB), web (0.25 / 0.5), driver (0.25 / 0.5) and sweeper (0.25 / 0.5) together about 40 USD; CloudWatch logs and ECR a few USD; Bedrock is pay per token. Total about 90 to 110 USD per month. Set `single_nat_gateway = true` (default) to keep NAT at one; stop costs when idle by tearing down.

## 10. Tear down
```
aws ecr batch-delete-image ...   # not needed: the repository is force_delete
terraform destroy
```
RDS has `skip_final_snapshot` unless `db_deletion_protection = true` (then set it false, apply, then destroy). The state bucket and lock table you created yourself are not removed.

## Notes
- Secrets: the DB URL and session secret are generated by Terraform into Secrets Manager (they are in the state file; protect it). `OPENROUTER_API_KEY` is only injected if you pass `openrouter_api_key_secret_arn` of a secret you created.
- Relay: `enable_relay = false` by default. The `relay` CLI command is built (`python -m setuhaul.cli relay [--once] [--interval]`); set `enable_relay = true` to run it as an ECS service.
- Tracing: spans always go to the database; `enable_adot = true` also exports OTLP to X-Ray through an ADOT sidecar on the api task.
- Client IP: the api container trusts `X-Forwarded-For` only from `FORWARDED_ALLOW_IPS` (default `127.0.0.1`; Terraform sets it to `vpc_cidr`, which contains the ALB). Never `*`: the driver sign-in lockout is keyed on the client address. If you add a CDN or proxy in front of the ALB, add its range and check that the ALB still appends the real client.
- Edge (ALB path rules, same table as `docker/Caddyfile`): `/api/*` (includes `/api/docs` and `/api/openapi.json`), `/healthz`, `/readyz` -> api; `/driver`, `/driver/*` -> driver (Gradio, sticky sessions on); `/app`, `/app/*` -> web; everything else -> `default_route`. Security groups: api, web and driver tasks accept port traffic from the ALB only; only the api/worker group may reach the database. The driver chat reaches the api directly via Cloud Map DNS (`api.<name>.internal:8000`), and the api security group admits only the ALB and the driver SG.
- Swagger: `api_docs_enabled = true` is the demo default; flip it to false and apply to hide `/api/docs`.
- Retiring the legacy pages: when all screens are redirected, set `default_route = "web"` and redeploy the web image with the Caddy catch-all changed to `redir * /app/ 302`.
