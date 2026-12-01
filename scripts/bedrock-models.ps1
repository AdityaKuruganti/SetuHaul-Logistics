# List Bedrock text models and inference profiles for a region and print ready-to-paste tfvars lines.
# Usage: scripts\bedrock-models.ps1 [-Region ap-south-1] [-Provider anthropic]
# Model access must be enabled first (console > Bedrock > Model access). The list API does not say which models support
# tool use: check the model card / Converse docs; the chatbot needs tool use. Ids differ per account and region: do not guess.
param([string]$Region = '', [string]$Provider = '')
$ErrorActionPreference = 'Stop'
if (-not $Region) { $Region = (terraform -chdir="$(Join-Path (Split-Path $PSScriptRoot -Parent) 'infra/terraform')" output -raw region 2>$null); if ($LASTEXITCODE -ne 0 -or -not $Region) { $Region = 'ap-south-1' }; $Region = "$Region".Trim() }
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
Write-Host '  llm_model_id      = "<inferenceProfileId or modelId>"'
Write-Host '  bedrock_model_ids = ["<same id>"]'
Write-Host "  bedrock_region    = `"$Region`"   # set when the models live in a different region than the stack (see runbook: Move the stack to another region); else leave out"
