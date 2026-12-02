#Requires -Version 5.1
<#
.SYNOPSIS
    在桌面创建「Google 号池网关」快捷方式，指向项目根目录的 start.bat。
.DESCRIPTION
    由 创建桌面快捷方式.bat 调用。独立成 .ps1 是为了避免中文经由
    cmd -> powershell -Command 命令行传参时被 GBK/UTF-8 转换弄乱。
#>
[CmdletBinding()]
param(
    [string]$ShortcutName = "Google 号池网关",
    [switch]$AutoStart
)

$ErrorActionPreference = "Stop"
$ScriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
$Root = [System.IO.Path]::GetFullPath("$ScriptDir\..")
$StartBat = Join-Path $Root "start.bat"
$ExePath = Join-Path $Root "waa-signer\bin\waa-signer.exe"

if (-not (Test-Path $StartBat)) {
    Write-Host "错误: 未找到 $StartBat" -ForegroundColor Red
    exit 1
}

$desktop = [Environment]::GetFolderPath("Desktop")
$targetDir = if ($AutoStart) {
    Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
} else {
    $desktop
}
if (-not (Test-Path $targetDir)) {
    New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
}

$linkPath = Join-Path $targetDir "$ShortcutName.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($linkPath)
$shortcut.TargetPath = $StartBat
$shortcut.WorkingDirectory = $Root
$shortcut.Description = "aistudio-api 号池网关（Google / OpenAI 双协议）"
if (Test-Path $ExePath) { $shortcut.IconLocation = "$ExePath,0" }
$shortcut.Save()

if (Test-Path $linkPath) {
    Write-Host "已创建快捷方式: $linkPath" -ForegroundColor Green
    if ($AutoStart) {
        Write-Host "已放入启动文件夹: 下次登录 Windows 会自动启动号池网关。" -ForegroundColor Green
    }
    exit 0
}
Write-Host "错误: 快捷方式创建失败: $linkPath" -ForegroundColor Red
exit 1
