#Requires -Version 5.1
<#
.SYNOPSIS
    国内网络环境下的 WAA 签名器离线编译脚本（绕开 ziglang.org 的限速）。
.DESCRIPTION
    1. 通过 gh-proxy.com 镜像下载 SpiderMonkey 静态库（GitHub Releases 加速）；
    2. 通过同一镜像下载 llvm-mingw 工具链（替代 Zig 作为 cgo 的 C/C++ 编译器）；
    3. 复用仓库自带 waa-signer/build.ps1 完成 CGO 编译。
    产物：waa-signer\bin\waa-signer.exe
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build-signer-offline.ps1
#>
[CmdletBinding()]
param(
    [string]$Mirror = "https://gh-proxy.com/",
    [string]$LLVMVersion = "20261117",
    [string]$SMVersion = "v152.0.4-aistudio2api.1"
)

$ErrorActionPreference = "Continue"
$ScriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
$Root = [System.IO.Path]::GetFullPath("$ScriptDir\..")
$SignerDir = Join-Path $Root "waa-signer"
$DepsRoot = Join-Path $SignerDir ".deps"
$ToolsDir = Join-Path $DepsRoot "tools"
$SmTarball = "spidermonkey-$SMVersion-windows-amd64.tar.gz"
$SmPath = Join-Path $DepsRoot $SmTarball
$LlvmZip = "llvm-mingw-$LLVMVersion-ucrt-x86_64.zip"
$LlvmPath = Join-Path $ToolsDir $LlvmZip
$LlvmDir = Join-Path $ToolsDir "llvm-mingw"
$ExePath = Join-Path $SignerDir "bin\waa-signer.exe"

New-Item -ItemType Directory -Path $ToolsDir -Force | Out-Null

function Get-File([string]$Url, [string]$OutFile, [int]$MinBytes) {
    if ((Test-Path $OutFile) -and (Get-Item $OutFile).Length -ge $MinBytes) {
        Write-Host ">>> 已存在且校验通过，跳过下载: $OutFile" -ForegroundColor Green
        return $true
    }
    foreach ($candidate in @($Url, "https://ghfast.top/$Url", "https://ghproxy.net/$Url")) {
        Write-Host ">>> 下载: $candidate" -ForegroundColor Cyan
        & curl.exe -sS -L --retry 20 --retry-all-errors --retry-delay 2 --connect-timeout 15 --max-time 1800 -o $OutFile $candidate
        if ((Test-Path $OutFile) -and (Get-Item $OutFile).Length -ge $MinBytes) { return $true }
        Remove-Item $OutFile -Force -ErrorAction SilentlyContinue
    }
    return $false
}

$smUrl = "${Mirror}https://github.com/Mag1cFall/firefox/releases/download/$SMVersion/$SmTarball"
if (-not (Get-File $smUrl $SmPath 10000000)) {
    Write-Host "错误: SpiderMonkey 静态库下载失败，请手动下载后放到: $SmPath" -ForegroundColor Red
    exit 1
}

$llvmUrl = "${Mirror}https://github.com/mstorsjo/llvm-mingw/releases/download/$LLVMVersion/$LlvmZip"
if (-not (Test-Path "$LlvmDir\bin\x86_64-w64-mingw32-clang.exe")) {
    if (-not (Get-File $llvmUrl $LlvmPath 100000000)) {
        Write-Host "错误: llvm-mingw 工具链下载失败，请手动下载后放到: $LlvmPath" -ForegroundColor Red
        exit 1
    }
    Write-Host ">>> 解压 llvm-mingw..." -ForegroundColor Cyan
    $tmp = Join-Path $ToolsDir "_llvm_tmp"
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null
    Expand-Archive -Path $LlvmPath -DestinationPath $tmp -Force
    $inner = Get-ChildItem $tmp -Directory | Select-Object -First 1
    if (Test-Path $LlvmDir) { Remove-Item $LlvmDir -Recurse -Force }
    Move-Item $inner.FullName $LlvmDir -Force
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item $LlvmPath -Force -ErrorAction SilentlyContinue
}

if (-not (Test-Path "$LlvmDir\bin\x86_64-w64-mingw32-clang.exe")) {
    Write-Host "错误: llvm-mingw 解压后未找到 x86_64-w64-mingw32-clang.exe" -ForegroundColor Red
    exit 1
}

$env:Path = "$LlvmDir\bin;$env:Path"
Write-Host ">>> 使用编译器: $((Get-Command x86_64-w64-mingw32-clang).Source)" -ForegroundColor Green
Write-Host ">>> 开始编译 waa-signer.exe..." -ForegroundColor Cyan
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $SignerDir "build.ps1") -LocalFile $SmPath
if ($LASTEXITCODE -ne 0 -and -not (Test-Path $ExePath)) {
    Write-Host "错误: waa-signer 编译失败" -ForegroundColor Red
    exit 1
}
if (Test-Path $ExePath) {
    Write-Host ">>> 编译成功: $ExePath ($([math]::Round((Get-Item $ExePath).Length/1MB,1)) MB)" -ForegroundColor Green
}
