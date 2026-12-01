#!/usr/bin/env bash
# List Bedrock text models and inference profiles for a region and print ready-to-paste tfvars lines.
# Usage: scripts/bedrock-models.sh [region] [provider-filter, e.g. anthropic|amazon|meta]
# Model access must be enabled first (console > Bedrock > Model access). The list API does not say which models support
# tool use: check the model card / Converse docs; the chatbot needs tool use. Ids differ per account and region: do not guess.
set -euo pipefail
R="${1:-$(terraform -chdir="$(dirname "$0")/../infra/terraform" output -raw region 2>/dev/null || true)}"; R="${R:-ap-south-1}"; P="${2:-}"
filter() { if [ -n "$P" ]; then grep -i "$P" || true; else cat; fi; }
echo "== Foundation models in $R (text in/out, streaming): modelId, provider, inference types =="
aws bedrock list-foundation-models --region "$R" --by-output-modality TEXT \
  --query "modelSummaries[?contains(inputModalities,'TEXT') && responseStreamingSupported==\`true\`].[modelId,providerName,join(',',inferenceTypesSupported)]" \
  --output text | filter | sort
echo
echo "== Inference profiles in $R (cross-region ids such as apac.* are used as the model id) =="
aws bedrock list-inference-profiles --region "$R" --max-results 1000 \
  --query "inferenceProfileSummaries[?status=='ACTIVE'].[inferenceProfileId,inferenceProfileName]" --output text | filter | sort
echo
echo "Paste your choice into infra/terraform/terraform.tfvars (an id from the lists above, exactly):"
echo "  bedrock_region    = \"$R\"   # only if the models live in a different region than the stack"
echo "  llm_model_id      = \"<inferenceProfileId or modelId>\""
echo "  bedrock_model_ids = [\"<same id>\"]"
