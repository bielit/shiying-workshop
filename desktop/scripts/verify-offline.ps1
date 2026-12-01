$ErrorActionPreference = 'Stop'
$Desktop = Split-Path -Parent $PSScriptRoot
$Project = Split-Path -Parent $Desktop
$Python = Join-Path $Desktop 'runtime\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    Write-Error '独立运行环境尚未准备。请先执行 bootstrap.ps1 -PrepareOnly。'
    exit 1
}
Push-Location -LiteralPath $Project
try {
    & $Python -E -s -B -m desktop.tests.offline_acceptance
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
