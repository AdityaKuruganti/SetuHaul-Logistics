# List Bedrock text models and inference profiles for a region and print ready-to-paste tfvars lines.
# Usage: scripts\bedrock-models.ps1 [-Region ap-southeast-2] [-Provider anthropic]
# Model access must be enabled first (console > Bedrock > Model access). The list API does not say which models support
# tool use: check the model card / Converse docs; the chatbot needs tool use. Ids differ per account and region: do not guess.
param([string]$Region = 'ap-southeast-2', [string]$Provider = '')
$ErrorActionPreference = 'Stop'
$models = aws bedrock list-foundation-models --region $Region --by-output-modality TEXT | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'list-foundation-models failed' }
$profiles = aws bedrock list-inference-profiles --region $Region --max-results 1000 | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'list-inference-profiles failed' }
Write-Host "== Foundation models in $Region (text in/out, streaming): modelId, provider, inference types =="
$models.modelSummaries | Where-Object { $_.inputModalities -contains 'TEXT' -and $_.responseStreamingSupported -and (-not $Provider -or $_.providerName -match $Provider) } |
  Sort-Object modelId | ForEach-Object { '{0,-60} {1,-14} {2}' -f $_.modelId, $_.providerName, ($_.inferenceTypesSupported -join ',') }
Write-Host "`n== Inference profiles in $Region (cross-region ids such as apac.* are used as the model id) =="
$profiles.inferenceProfileSummaries | Where-Object { $_.status -eq 'ACTIVE' -and (-not $Provider -or $_.inferenceProfileId -match $Provider -or $_.inferenceProfileName -match $Provider) } |
  Sort-Object inferenceProfileId | ForEach-Object { '{0,-60} {1}' -f $_.inferenceProfileId, $_.inferenceProfileName }
Write-Host "`nPaste your choice into infra\terraform\terraform.tfvars (an id from the lists above, exactly):"
Write-Host "  region            = `"$Region`""
Write-Host '  llm_model_id      = "<inferenceProfileId or modelId>"'
Write-Host '  bedrock_model_ids = ["<same id>"]'
