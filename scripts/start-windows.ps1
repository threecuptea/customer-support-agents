# Build and start the Customer Support Agent and Slack Webhook stacks on Windows.
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location (Join-Path $ScriptDir "..")

docker compose up --build -d
Write-Host "Customer Support Agent is starting at http://localhost:8000 and Slack Webhook is starting at http://localhost:8080"
