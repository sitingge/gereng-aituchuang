#Requires -Version 5.1
<#
.SYNOPSIS
    一键包专用环境安装：只建 .venv + 装 Python 依赖（不碰 Go/Zig/uv）。
.DESCRIPTION
    由 start.bat 在检测不到 .venv 时自动调用；也可手动运行。
    默认走清华 PyPI 镜像，失败自动回退官方源。
#>
[CmdletBinding()]
param(
    [string]$Mirror = "https://pypi.tuna.tsinghua.edu.cn/simple"
)

$ErrorActionPreference = "Continue"
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$ScriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
$Root = [System.IO.Path]::GetFullPath("$ScriptDir\..")
Set-Location $Root

Write-Host "[setup] 项目目录: $Root"

function Find-Python {
    foreach ($cand in @("python", "py")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            if ($cand -eq "py") {
                & py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            } else {
                & python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            }
            if ($LASTEXITCODE -eq 0) { return $cmd.Source }
        } catch {}
    }
    return $null
}

$pythonExe = Find-Python
if (-not $pythonExe) {
    Write-Host ""
    Write-Host "[setup] 未找到 Python 3.11+。" -ForegroundColor Red
    Write-Host "        请先安装 Python 3.11 或更高版本（安装时勾选 Add python.exe to PATH）：" -ForegroundColor Yellow
    Write-Host "        https://www.python.org/downloads/windows/" -ForegroundColor Cyan
    Write-Host "        装好后重新双击 start.bat 即可。" -ForegroundColor Yellow
    exit 1
}
Write-Host "[setup] Python: $pythonExe"

$venvPy = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "[setup] 正在创建虚拟环境 .venv ..."
    & $pythonExe -m venv (Join-Path $Root ".venv")
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) {
        Write-Host "[setup] 创建虚拟环境失败。" -ForegroundColor Red
        exit 1
    }
}

Write-Host "[setup] 正在安装依赖（首次约 1-3 分钟，走清华镜像）..."
& $venvPy -m ensurepip --upgrade 2>$null | Out-Null
& $venvPy -m pip install --upgrade pip --quiet --disable-pip-version-check -i $Mirror
& $venvPy -m pip install -r (Join-Path $Root "requirements.txt") --disable-pip-version-check -i $Mirror
if ($LASTEXITCODE -ne 0) {
    Write-Host "[setup] 镜像安装失败，改用官方 PyPI 重试..." -ForegroundColor Yellow
    & $venvPy -m pip install -r (Join-Path $Root "requirements.txt") --disable-pip-version-check
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "[setup] 依赖安装失败，请检查网络或代理。" -ForegroundColor Red
    exit 1
}

Write-Host "[setup] 校验运行时依赖..."
& $venvPy -c "import fastapi, httpx, pydantic, yaml, uvicorn, tzdata; print('deps ok')"
if ($LASTEXITCODE -ne 0) {
    Write-Host "[setup] 依赖自检失败。" -ForegroundColor Red
    exit 1
}
Write-Host "[setup] 完成!" -ForegroundColor Green
exit 0
