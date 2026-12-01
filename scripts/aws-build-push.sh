#!/usr/bin/env bash
# Build the three images and push them to the ECR repos Terraform created. Usage: scripts/aws-build-push.sh [tag]
# Needs: the ECR repos applied (runbook step 3), Docker, AWS CLI with credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
TF="terraform -chdir=infra/terraform"
TAG="${1:-$(date +%Y%m%d%H%M)}"
API=$($TF output -raw ecr_repository_url); WEB=$($TF output -raw web_ecr_repository_url); DRV=$($TF output -raw driver_ecr_repository_url)
REGION=$($TF output -raw region 2>/dev/null || true); REGION="${REGION:-${AWS_REGION:-${AWS_DEFAULT_REGION:-}}}"
[ -n "$REGION" ] || { echo "No region: terraform output region or AWS_REGION"; exit 2; }
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${API%%/*}"
# --platform: the ECS task definitions are X86_64 (matters on Apple silicon / ARM)
docker build --platform linux/amd64 -t "$API:$TAG" -t "$API:latest" .
docker build --platform linux/amd64 -f docker/web.Dockerfile -t "$WEB:$TAG" -t "$WEB:latest" .
docker build --platform linux/amd64 -f docker/driver.Dockerfile -t "$DRV:$TAG" -t "$DRV:latest" .
for r in "$API" "$WEB" "$DRV"; do docker push "$r:$TAG"; docker push "$r:latest"; done
echo
echo "Pushed tag $TAG (and latest)."
echo "Next: cd infra/terraform && terraform apply -var image_tag=$TAG   (first time: runbook step 4), then scripts/aws-task.sh migrate"
