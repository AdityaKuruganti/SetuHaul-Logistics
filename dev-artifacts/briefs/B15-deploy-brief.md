# B15 — Packaging and AWS deployment: build brief

The user decided on 2026-11-26:
- Deploy to **AWS** using **Terraform**.
- Use **Amazon Bedrock** as the production LLM.
- The user creates **Bedrock evals and Guardrails** after deployment.
- **Docker** is needed for local testing.

**Done when:**
1. `docker compose up` starts the full stack on a laptop and passes a smoke check:
   - PostgreSQL
   - migrations + seed (one-off job)
   - the web app (ops console, driver chat, customer portal, APIs)
   - the sweeper
   - the outbox relay
2. `terraform validate` and `terraform plan` succeed with example variables. No apply: the user runs apply with their own credentials.
3. A deploy runbook exists.

## 1. Container image
- One multi-stage `Dockerfile` (Python 3.14 slim, non-root user, `pip install .`, no dev deps, healthcheck on `/healthz`).
- Entrypoints:
  - `web`: uvicorn, with workers from env
  - `sweeper`
  - `relay`: the outbox relay (B11)
  - `migrate`: alembic upgrade head
  - `seed`: optional demo seed
- `/healthz` (process up) and `/readyz` (DB reachable, migrations at head).

## 2. Local: `docker-compose.yml` (extend the existing one)
- Services: `postgres`, `migrate` (runs once; the others wait on it), `web`, `sweeper`, `relay`.
- An optional `otel-collector` profile.
- `.env` drives config. `.env.example` documents every variable, including `LLM_PROVIDER=openrouter|bedrock|fake`, the Bedrock region / model ids / guardrail id + version, and the session secret.
- Default `LLM_PROVIDER=fake`, so it runs without keys.
- A `make`-free PowerShell + bash script `scripts/local-up` that brings it up and smoke-tests it.

## 3. Terraform (`infra/terraform/`)
**Modules / resources:**
- **Network:** VPC with 2 AZs, public and private subnets, and NAT. One NAT gateway by default, as a cost note.
- **Database:** RDS PostgreSQL 16 in private subnets. Encrypted, automated backups, `max_connections` sized via a parameter group, and the password in Secrets Manager.
- **Compute:** an ECS Fargate cluster with three services (web behind an ALB with HTTPS; sweeper with desired count 1; relay with desired count 1) and a migrate task definition run as a one-off task.
- **Images:** an ECR repository.
- **Secrets:** Secrets Manager for the DB URL, session secret and any OpenRouter key.
- **IAM:**
  - The task role has least-privilege `bedrock:InvokeModel` / `bedrock:Converse`, plus `bedrock:ApplyGuardrail` on the configured model and guardrail ARNs.
  - The task execution role can read the secrets.
- **Observability:** CloudWatch log groups with retention, and an ADOT sidecar (optional variable) exporting OTLP traces to X-Ray.
- **Inputs:** variables for region, environment name, Bedrock model ids, guardrail id / version (empty until the user creates them), desired counts, instance sizes and domain / certificate ARN (optional).
- **State:** remote state is documented (S3 + DynamoDB lock) but not created automatically.
- **Outputs:** ALB URL, ECR repo URL, RDS endpoint (no secrets).
- **Defaults:** sized for a demo (small instances) and tagged.

## 4. Bedrock hooks in the app
- The LLM adapter (B9) Bedrock implementation:
  - passes `guardrailConfig` (id + version + trace) when configured;
  - records guardrail interventions as span attributes and a `guard_block` metric source `BEDROCK_GUARDRAIL`.
- The app's own code guardrails stay. Bedrock Guardrails are an extra layer, not a replacement.
- Usage events carry provider `bedrock` and the model id, so B14 prices them from `price_book`.
- **Eval export:** a CLI `evals export-bedrock` writes the B9 scenario set as a JSONL dataset in a format the user can load into Bedrock evaluations. Each record holds the prompt, expected tool calls and expected end-state facts. Document the format.

## 5. Runbook (`docs/dev/deploy-runbook.md`)
Steps:
1. Prerequisites:
   - AWS account and CLI profile
   - Bedrock model access enabled for the chosen models in the chosen region
   - Terraform ≥ 1.6
   - Docker
2. `terraform init / plan / apply`.
3. Build and push the image to ECR.
4. Run the migrate task, then the seed task.
5. Create the first ops user (`create-user` via an ECS exec / one-off task).
6. Load the price book.
7. Set the guardrail id after creating it, then redeploy.
8. Rollback.
9. Costs to expect.
10. How to tear down.

## Tests
- Container smoke test in CI-style script: build, compose up, wait for `/readyz`, hit the main pages, compose down.
- `terraform fmt -check`, `terraform validate`, and `tflint` if available.
- A unit test that the Bedrock adapter builds a correct Converse request, including `guardrailConfig` and the tool spec. Use botocore Stubber, no network.
