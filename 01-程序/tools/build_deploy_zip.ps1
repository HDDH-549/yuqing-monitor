# Build the deployment zip: dist/yuqing-v2-deploy-<date>.zip
# Usage: powershell -File tools\build_deploy_zip.ps1
# Includes code + config + state data; excludes logs / screenshots / browser profiles
# (those are regenerated on the server). Script kept ASCII-only on purpose:
# Windows PowerShell 5.1 mis-decodes BOM-less UTF-8 script files.
$ErrorActionPreference = "Stop"

$root  = Split-Path -Parent $PSScriptRoot          # yuqing-v2
$dist  = Join-Path $root "dist"
$stamp = Get-Date -Format "yyyyMMdd"
$stage = Join-Path $env:TEMP ("yuqing-deploy-" + $stamp)
$zip   = Join-Path $dist ("yuqing-v2-deploy-" + $stamp + ".zip")

$dirs  = @("src", "tools", "panel", "config", "docs", "deploy")
$state = @("store.db", "xhs_seen.json", "yuqing_cookies.json")

if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Path $stage -Force | Out-Null

foreach ($d in $dirs) {
    $src = Join-Path $root $d
    if (Test-Path $src) {
        robocopy $src (Join-Path $stage $d) /E /XD "__pycache__" /XF "*.pyc" "*.png" /NFL /NDL /NJH /NJS /NP | Out-Null
    } else {
        Write-Warning ("missing dir: " + $d)
    }
}

foreach ($f in @("README.md", "requirements.txt")) {
    $p = Join-Path $root $f
    if (Test-Path $p) { Copy-Item $p $stage -Force } else { Write-Warning ("missing file: " + $f) }
}
# root-level launcher bat(s), whatever their (non-ASCII) name is
Get-ChildItem -Path $root -Filter "*.bat" -File | ForEach-Object { Copy-Item $_.FullName $stage -Force }

# state data: lets the server continue this machine's dedup / push counters
New-Item -ItemType Directory -Path (Join-Path $stage "data") -Force | Out-Null
foreach ($s in $state) {
    $p = Join-Path $root ("data\" + $s)
    if (Test-Path $p) { Copy-Item $p (Join-Path $stage "data") -Force } else { Write-Warning ("missing state: " + $s) }
}
foreach ($d in @("data", "logs", "out", "profiles")) {
    $keep = Join-Path $stage $d
    if (-not (Test-Path $keep)) { New-Item -ItemType Directory -Path $keep -Force | Out-Null }
    New-Item -ItemType File -Path (Join-Path $keep ".gitkeep") -Force | Out-Null
}

New-Item -ItemType Directory -Path $dist -Force | Out-Null
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $zip -Force
Remove-Item $stage -Recurse -Force

$mb = [math]::Round((Get-Item $zip).Length / 1MB, 2)
Write-Host ("zip: " + $zip + "  (" + $mb + " MB)")
