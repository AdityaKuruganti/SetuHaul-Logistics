# Run a one-off job as an ECS task and wait for it. Usage: scripts\aws-task.ps1 migrate|slots|price-book [-Days 7]
#   migrate     alembic upgrade head + seed + 7 days of slots (idempotent; run on every deploy)
#   slots       15-min slots for the next -Days days (default 7) for all facilities
#   price-book  load config/price_book.example.csv
#   price-book-reset  DELETE all prices and load config/price_book.usd.csv (USD)
# First ops user: use the `ops_user_command` terraform output (interactive ECS Exec).
param(
  [Parameter(Mandatory)][ValidateSet('migrate','slots','price-book','price-book-reset')][string]$Job,
  [int]$Days = 7,
  [string]$Region = ''   # default: terraform output region, else AWS_REGION / AWS_DEFAULT_REGION
)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
function Get-TfOutput($n) { (terraform -chdir=infra/terraform output -raw $n).Trim() }
if (-not $Region) { $Region = (terraform -chdir=infra/terraform output -raw region 2>$null); if ($LASTEXITCODE -ne 0 -or -not $Region) { $Region = if ($env:AWS_REGION) { $env:AWS_REGION } else { $env:AWS_DEFAULT_REGION } }; $Region = "$Region".Trim() }
if (-not $Region) { throw 'No region: run terraform apply (output region), set AWS_REGION, or pass -Region' }
$cl = Get-TfOutput ecs_cluster; $td = Get-TfOutput migrate_task_definition; $sg = Get-TfOutput app_security_group_id
$sn = ((terraform -chdir=infra/terraform output -json private_subnet_ids | ConvertFrom-Json) -join ',')
$cmd = switch ($Job) {
  'migrate'    { @('sh','-c','entrypoint.sh migrate && entrypoint.sh seed && entrypoint.sh slots') }
  'slots'      { @('slots') }
  'price-book' { @('python','-m','setuhaul.cli','price-book','load','config/price_book.example.csv') }
  'price-book-reset' { @('python','-m','setuhaul.cli','price-book','reset','config/price_book.usd.csv','--yes') }
}
$co = @{ name = 'app'; command = $cmd }
if ($Job -eq 'slots') { $co.environment = @(@{ name = 'SLOT_DAYS'; value = "$Days" }) }
$overrides = @{ containerOverrides = @($co) } | ConvertTo-Json -Depth 6 -Compress
$tmp = Join-Path ([IO.Path]::GetTempPath()) 'setuhaul-overrides.json'
[IO.File]::WriteAllText($tmp, $overrides, (New-Object Text.UTF8Encoding $false))   # file:// avoids PowerShell quote mangling
$arn = aws ecs run-task --region $Region --cluster $cl --launch-type FARGATE --task-definition $td `
  --network-configuration "awsvpcConfiguration={subnets=[$sn],securityGroups=[$sg],assignPublicIp=DISABLED}" `
  --overrides "file://$tmp" --query 'tasks[0].taskArn' --output text
if ($LASTEXITCODE -ne 0) { throw 'run-task failed' }
Write-Host "started $arn; waiting ..."
aws ecs wait tasks-stopped --region $Region --cluster $cl --tasks $arn
$code = aws ecs describe-tasks --region $Region --cluster $cl --tasks $arn --query 'tasks[0].containers[0].exitCode' --output text
Write-Host "exit code: $code (logs: CloudWatch group /setuhaul/<environment>/migrate)"
if ($code -ne '0') { exit 1 }
