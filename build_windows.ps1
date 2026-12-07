#Requires -Version 5.1
<#
.SYNOPSIS
    Build portable Windows --onedir --windowed distribution and SHA256SUMS.txt for AI Net & Token Monitor.
#>
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$Py = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    throw "未找到 .venv\Scripts\python.exe，请先运行 .\install_cn.ps1 创建环境。"
}

$Version = & $Py -c "import sys; sys.path.insert(0, 'src'); import monitor; print(monitor.__version__)"
$Version = $Version.Trim()
Write-Host "==> Building AI Net & Token Monitor v$Version (onedir, windowed, no UPX)..." -ForegroundColor Cyan

# 1. Generate multi-res .ico
& $Py (Join-Path $Root "scripts\make_icon.py")

# 2. Run PyInstaller
$DistApp = Join-Path $Root "dist\AI-Monitor"
if (Test-Path $DistApp) { Remove-Item -Recurse -Force $DistApp }
& $Py -m PyInstaller --noconfirm --clean (Join-Path $Root "ai_monitor.spec")

# 3. Copy README into distribution folder
Copy-Item (Join-Path $Root "README.md") (Join-Path $DistApp "README.md") -Force

# 4. Create portable ZIP
$ZipName = "AI-Net-Token-Monitor-v$Version-win64.zip"
$ZipPath = Join-Path $Root "dist\$ZipName"
if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
Compress-Archive -Path $DistApp -DestinationPath $ZipPath -CompressionLevel Optimal

# 5. Write SHA256SUMS.txt
$ExePath = Join-Path $DistApp "AI-Monitor.exe"
$ZipHash = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
$ExeHash = (Get-FileHash -Path $ExePath -Algorithm SHA256).Hash.ToLowerInvariant()

$SumsPath = Join-Path $Root "dist\SHA256SUMS.txt"
@(
    "$ZipHash  $ZipName"
    "$ExeHash  AI-Monitor/AI-Monitor.exe"
) | Set-Content -Path $SumsPath -Encoding UTF8

Write-Host ""
Write-Host "==> Build succeeded!" -ForegroundColor Green
Write-Host "  EXE : $ExePath"
Write-Host "  ZIP : $ZipPath"
Write-Host "  SHA : $SumsPath"
Get-Content $SumsPath
