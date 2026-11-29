# Build the three images and push them to the ECR repos Terraform created. Usage: scripts\aws-build-push.ps1 [-Tag 202611291200]
# Needs: the ECR repos applied (runbook step 3), Docker, AWS CLI with credentials.
param([string]$Tag = (Get-Date -Format 'yyyyMMddHHmm'))
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
function Get-TfOutput($name) { $v = (terraform -chdir=infra/terraform output -raw $name); if ($LASTEXITCODE -ne 0) { throw "terraform output $name failed" }; return $v.Trim() }
function Invoke-Checked($cmd) { & $cmd[0] $cmd[1..($cmd.Length - 1)]; if ($LASTEXITCODE -ne 0) { throw "failed: $($cmd -join ' ')" } }
$api = Get-TfOutput ecr_repository_url; $web = Get-TfOutput web_ecr_repository_url; $drv = Get-TfOutput driver_ecr_repository_url
$region = ($api -replace '.*\.ecr\.([a-z0-9-]+)\.amazonaws\.com.*', '$1')
$registry = $api.Split('/')[0]
$pw = aws ecr get-login-password --region $region
if ($LASTEXITCODE -ne 0) { throw 'ecr get-login-password failed' }
$pw | docker login --username AWS --password-stdin $registry
if ($LASTEXITCODE -ne 0) { throw 'docker login failed' }
# --platform: the ECS task definitions are X86_64
Invoke-Checked @('docker','build','--platform','linux/amd64','-t',"${api}:$Tag",'-t',"${api}:latest",'.')
Invoke-Checked @('docker','build','--platform','linux/amd64','-f','docker/web.Dockerfile','-t',"${web}:$Tag",'-t',"${web}:latest",'.')
Invoke-Checked @('docker','build','--platform','linux/amd64','-f','docker/driver.Dockerfile','-t',"${drv}:$Tag",'-t',"${drv}:latest",'.')
foreach ($r in @($api, $web, $drv)) { Invoke-Checked @('docker','push',"${r}:$Tag"); Invoke-Checked @('docker','push',"${r}:latest") }
Write-Host "`nPushed tag $Tag (and latest)."
Write-Host "Next: cd infra\terraform; terraform apply -var image_tag=$Tag   (first time: runbook step 4), then scripts\aws-task.ps1 migrate"
