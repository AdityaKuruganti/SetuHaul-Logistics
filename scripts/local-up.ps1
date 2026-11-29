# Build, start the stack, wait for /readyz, smoke-test the edge. Usage: scripts\local-up.ps1 [-Down]
# Another stack at the same time: set COMPOSE_PROJECT_NAME, POSTGRES_CONTAINER_NAME, POSTGRES_PORT, WEB_PORT, API_PORT first.
param([switch]$Down)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$port = if ($env:WEB_PORT) { $env:WEB_PORT } else { '8000' }
$apiPort = if ($env:API_PORT) { $env:API_PORT } else { '8001' }
$base = "http://localhost:$port"
docker compose up -d --build
if ($LASTEXITCODE -ne 0) { throw 'compose up failed' }
$ready = $false
foreach ($i in 1..60) {
  try { Invoke-WebRequest "$base/readyz" -UseBasicParsing | Out-Null; $ready = $true; break } catch { Start-Sleep 3 }
}
if (-not $ready) { docker compose logs --tail=50 api web migrate; throw 'FAIL: not ready' }
function Get-Code($p) {
  try { return (Invoke-WebRequest "$base$p" -UseBasicParsing -MaximumRedirection 0 -ErrorAction Stop).StatusCode }
  catch { if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode } else { return 0 } }
}
foreach ($c in @(@('/app/healthz', 200), @('/readyz', 200), @('/api/v1/config', 200), @('/app/', 200))) {
  $code = Get-Code $c[0]; Write-Host "GET $($c[0]) -> $code"
  if ($code -ne $c[1]) { throw "FAIL $($c[0])" }
}
$code = Get-Code '/login'; Write-Host "GET /login -> $code"
if ($code -ge 400 -or $code -eq 0) { throw 'FAIL /login' }
$csp = (Invoke-WebRequest "$base/app/" -UseBasicParsing).Headers['Content-Security-Policy']
if (-not $csp) { throw 'FAIL: no CSP header on /app/' }
Write-Host 'CSP present'
$py = (docker compose exec -T web sh -c 'command -v python || true') -join ''
if ($py.Trim()) { throw "FAIL: web image has python at $py" }
Write-Host 'web has no python'
Write-Host "OK: stack is up at $base (api direct: http://localhost:$apiPort)"
if ($Down) { docker compose down }
