#!/usr/bin/env bash
# Run a one-off job as an ECS task and wait for it. Usage: scripts/aws-task.sh migrate|slots|price-book|price-book-reset [days]
#   migrate     alembic upgrade head + seed from the baked SQLite snapshot + 7 days of slots (idempotent; run on every deploy)
#   slots       15-min slots for the next [days] (default 7) days for all facilities (re-run before they run out)
#   price-book  load config/price_book.example.csv (edit it and rebuild the image first if your prices differ)
#   price-book-reset  DELETE all prices and load config/price_book.usd.csv (USD)
# First ops user: use the `ops_user_command` terraform output (interactive ECS Exec; the password is never logged).
set -euo pipefail
cd "$(dirname "$0")/.."
TF="terraform -chdir=infra/terraform"
what="${1:?usage: aws-task.sh migrate|slots|price-book|price-book-reset}"
CL=$($TF output -raw ecs_cluster); TD=$($TF output -raw migrate_task_definition); SG=$($TF output -raw app_security_group_id)
SN=$($TF output -json private_subnet_ids | tr -d '[]" ')
REGION=$($TF output -raw region 2>/dev/null || true); REGION="${REGION:-${AWS_REGION:-${AWS_DEFAULT_REGION:-}}}"
[ -n "$REGION" ] || { echo "No region: terraform output region, AWS_REGION or AWS_DEFAULT_REGION"; exit 2; }
ENVJ=""
case "$what" in
  migrate)    CMD='["sh","-c","entrypoint.sh migrate && entrypoint.sh seed && entrypoint.sh slots"]' ;;
  slots)      CMD='["slots"]'; [ -n "${2:-}" ] && ENVJ=",\"environment\":[{\"name\":\"SLOT_DAYS\",\"value\":\"$2\"}]" ;;
  price-book) CMD='["python","-m","setuhaul.cli","price-book","load","config/price_book.example.csv"]' ;;
  price-book-reset) CMD='["python","-m","setuhaul.cli","price-book","reset","config/price_book.usd.csv","--yes"]' ;;
  *) echo "unknown job $what"; exit 2 ;;
esac
ARN=$(aws ecs run-task --region "$REGION" --cluster "$CL" --launch-type FARGATE --task-definition "$TD" \
  --network-configuration "awsvpcConfiguration={subnets=[$SN],securityGroups=[$SG],assignPublicIp=DISABLED}" \
  --overrides "{\"containerOverrides\":[{\"name\":\"app\",\"command\":$CMD$ENVJ}]}" --query 'tasks[0].taskArn' --output text)
echo "started $ARN; waiting ..."
aws ecs wait tasks-stopped --region "$REGION" --cluster "$CL" --tasks "$ARN"
CODE=$(aws ecs describe-tasks --region "$REGION" --cluster "$CL" --tasks "$ARN" --query 'tasks[0].containers[0].exitCode' --output text)
echo "exit code: $CODE (logs: CloudWatch group /setuhaul/<environment>/migrate)"
[ "$CODE" = 0 ]
