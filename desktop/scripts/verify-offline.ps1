$ErrorActionPreference = 'Stop'
$Desktop = Split-Path -Parent $PSScriptRoot
$Project = Split-Path -Parent $Desktop
$Python = Join-Path $Desktop 'runtime\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    Write-Error '独立运行环境尚未准备。请先执行 bootstrap.ps1 -PrepareOnly。'
    exit 1
}
$prevDataDir = $env:SHIYING_DATA_DIR
$createdTemp = $null
if (-not $prevDataDir) {
    $createdTemp = Join-Path ([IO.Path]::GetTempPath()) ('shiying-offline-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $createdTemp -Force | Out-Null
    $env:SHIYING_DATA_DIR = $createdTemp
}
Push-Location -LiteralPath $Project
try {
    & $Python -E -s -B -m desktop.tests.offline_acceptance
    exit $LASTEXITCODE
} finally {
    Pop-Location
    if ($createdTemp) {
        if ($null -eq $prevDataDir) {
            Remove-Item Env:\SHIYING_DATA_DIR -ErrorAction SilentlyContinue
        } else {
            $env:SHIYING_DATA_DIR = $prevDataDir
        }
        Remove-Item -Recurse -Force -LiteralPath $createdTemp -ErrorAction SilentlyContinue
    }
}
