#Requires -Version 5.1
<#
.SYNOPSIS
    China-mirror friendly source bootstrap script for AI Net & Token Monitor.
#>
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$PyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PyCmd) {
    throw "未检测到 Python 3.11+，请先安装 Python 或直接下载免安装便携版 ZIP。"
}

Write-Host "==> 检测到 Python: $($PyCmd.Source)" -ForegroundColor Cyan
$VenvDir = Join-Path $Root ".venv"
if (-not (Test-Path $VenvDir)) {
    Write-Host "==> 创建独立虚拟环境 .venv ..." -ForegroundColor Cyan
    & python -m venv $VenvDir
}

$PipPy = Join-Path $VenvDir "Scripts\python.exe"
$Mirrors = @(
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple/"
)

$Installed = $false
foreach ($Mirror in $Mirrors) {
    Write-Host "==> 使用国内镜像安装依赖: $Mirror" -ForegroundColor Cyan
    try {
        & $PipPy -m pip install --upgrade pip -i $Mirror
        & $PipPy -m pip install -r (Join-Path $Root "requirements.txt") -i $Mirror
        $Installed = $true
        break
    } catch {
        Write-Warning "镜像 $Mirror 安装失败，尝试下一个镜像..."
    }
}

if (-not $Installed) {
    throw "所有国内 PyPI 镜像均安装失败，请检查网络连接。"
}

Write-Host ""
Write-Host "==> 安装完成！" -ForegroundColor Green
Write-Host "启动方式（无黑框托盘并自动打开面板）："
Write-Host "  Start-Process '.\.venv\Scripts\pythonw.exe' -ArgumentList '.\launch.pyw'"
Write-Host "或命令行调试启动："
Write-Host "  .\.venv\Scripts\python.exe .\launch.pyw --headless --open-browser"
