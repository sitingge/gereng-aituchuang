#Requires -Version 5.1
<#
.SYNOPSIS
    aistudio-api PowerShell 控制台与浏览器扩展引导器（Web 控制台仍在 http://localhost:8080/pool）。
.DESCRIPTION
    1. 首次启动：弹出风险告知，征得用户同意后引导选择 Google Chrome 或 Microsoft Edge 并安装
       「AI Studio PG · Cookie 同步」扩展；若不同意则跳过扩展安装，进入 Web 控制台手动导入模式。
    2. 后续启动：自动拉起本机网关服务，若已启用扩展则自动在您自己的真实浏览器打开 Google PG
       完成无感知 Cookie 同步（只更新号池已有账号），并打开 Web 控制台。
#>
[CmdletBinding()]
param(
    [int]$Port = 0,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Continue"
try {
    [Console]::InputEncoding = [System.Text.Encoding]::UTF8
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

if ($Port -le 0) {
    if ($env:AISTUDIO_PORT -match '^\d+$') {
        $Port = [int]$env:AISTUDIO_PORT
    } else {
        $Port = 8080
    }
}
if (-not $NoBrowser -and $env:AISTUDIO_NO_BROWSER -eq "1") {
    $NoBrowser = $true
}

$ScriptDir = if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) { $PSScriptRoot } else { (Get-Location).Path }
$Root = [System.IO.Path]::GetFullPath("$ScriptDir\..")
Set-Location $Root

$PyExe = Join-Path $Root ".venv\Scripts\python.exe"
$SetupPs1 = Join-Path $Root "scripts\setup-portable.ps1"
$ExtensionDir = Join-Path $Root "extension"
$DataDir = if ($env:AISTUDIO_DATA_DIR) { $env:AISTUDIO_DATA_DIR } else { Join-Path $Root "data" }
$PrefsPath = Join-Path $DataDir "launcher_prefs.json"
$ExtensionId = "pofkahaefknkpngnlamncaghpekkdola"
$PgUrl = "https://aistudio.google.com/prompts/new_chat"
$PanelUrl = "http://localhost:$Port/"
$AccountsUrl = "http://localhost:$Port/accounts"
$HealthUrl = "http://127.0.0.1:$Port/health"
$ExtStatusUrl = "http://127.0.0.1:$Port/pool/extension/status"
$ExtTriggerUrl = "http://127.0.0.1:$Port/pool/extension/trigger"
$ExtBrowsersLaunchUrl = "http://127.0.0.1:$Port/pool/extension/browsers/launch"

$script:ServerProc = $null

function Write-Banner {
    param([string]$Subtitle = "Google PG 号池网关 · PowerShell 引导控制台")
    Write-Host ""
    Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor Cyan
    Write-Host ("│  {0,-62}  │" -f "aistudio-api  /  $Subtitle") -ForegroundColor Cyan
    Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor Cyan
}

function Write-Tag {
    param(
        [string]$Tag,
        [string]$Message,
        [ConsoleColor]$Color = [ConsoleColor]::Gray
    )
    Write-Host ("[{0}] " -f $Tag) -ForegroundColor $Color -NoNewline
    Write-Host $Message
}

function Ensure-PythonEnv {
    if (-not (Test-Path $PyExe)) {
        Write-Tag ".." "首次运行，正在创建 .venv 并安装 Python 依赖..." Yellow
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $SetupPs1
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $PyExe)) {
            Write-Tag "!!" "Python 依赖安装失败，请按提示处理后重试。" Red
            return $false
        }
    }
    $signerExe = Join-Path $Root "waa-signer\bin\waa-signer.exe"
    if (-not (Test-Path $signerExe)) {
        Write-Tag "!!" "未找到 waa-signer.exe，服务能启动但调用上游模型会失败。" Yellow
    }
    return $true
}

function Load-Prefs {
    if (-not (Test-Path $PrefsPath)) { return $null }
    try {
        $raw = Get-Content $PrefsPath -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return $raw | ConvertFrom-Json
    } catch {
        return $null
    }
}

function Save-Prefs {
    param(
        [string]$Consent,
        [string]$Browser
    )
    if (-not (Test-Path $DataDir)) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    }
    $obj = [ordered]@{
        consent      = $Consent
        browser      = $Browser
        extension_id = $ExtensionId
        updated_at   = (Get-Date).ToString("o")
    }
    $json = $obj | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText($PrefsPath, $json + "`n", [System.Text.UTF8Encoding]::new($false))
    return $obj
}

function Find-BrowserExe {
    param([ValidateSet("edge", "chrome")][string]$Browser)
    if ($Browser -eq "edge") {
        $candidates = @(
            "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
            "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
            "$env:LOCALAPPDATA\Microsoft\Edge\Application\msedge.exe"
        )
        $regPath = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"
    } else {
        $candidates = @(
            "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
            "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
            "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
        )
        $regPath = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    }
    try {
        $reg = Get-ItemProperty $regPath -ErrorAction SilentlyContinue
        if ($reg -and $reg.'(default)' -and (Test-Path $reg.'(default)')) {
            return $reg.'(default)'
        }
    } catch {}
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

function Test-ExtensionInProfile {
    param([ValidateSet("edge", "chrome")][string]$Browser)
    $userRoot = if ($Browser -eq "edge") {
        Join-Path $env:LOCALAPPDATA "Microsoft\Edge\User Data"
    } else {
        Join-Path $env:LOCALAPPDATA "Google\Chrome\User Data"
    }
    if (-not (Test-Path $userRoot)) { return $false }
    $profiles = Get-ChildItem $userRoot -Directory -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -eq "Default" -or $_.Name -like "Profile *"
    }
    foreach ($prof in $profiles) {
        $extPath = Join-Path $prof.FullName "Extensions\$ExtensionId"
        if (Test-Path $extPath) { return $true }
        $localSettingsPath = Join-Path $prof.FullName "Local Extension Settings\$ExtensionId"
        if (Test-Path $localSettingsPath) { return $true }
        foreach ($pfName in @("Secure Preferences", "Preferences")) {
            $prefFile = Join-Path $prof.FullName $pfName
            if (Test-Path $prefFile) {
                try {
                    $content = Get-Content $prefFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
                    if ($content -and $content.Contains($ExtensionId)) { return $true }
                } catch {}
            }
        }
    }
    return $false
}

function Select-BrowserInteractive {
    $edgeExe = Find-BrowserExe -Browser "edge"
    $chromeExe = Find-BrowserExe -Browser "chrome"
    Write-Host ""
    Write-Host "请选择要使用的您自己的浏览器（用于加载扩展与自动获取 Google PG Cookie）：" -ForegroundColor White
    Write-Host ("  1  Microsoft Edge   {0}" -f $(if ($edgeExe) { "[已检测到]" } else { "[未在默认路径找到]" })) -ForegroundColor $(if ($edgeExe) { "Green" } else { "DarkGray" })
    Write-Host ("  2  Google Chrome    {0}" -f $(if ($chromeExe) { "[已检测到]" } else { "[未在默认路径找到]" })) -ForegroundColor $(if ($chromeExe) { "Green" } else { "DarkGray" })
    while ($true) {
        $pick = (Read-Host "请选择浏览器 [1=Edge / 2=Chrome]").Trim()
        if ($pick -eq "1") { return "edge" }
        if ($pick -eq "2") { return "chrome" }
        Write-Tag "!!" "请输入 1 或 2。" Yellow
    }
}

function Show-FirstRunConsent {
    Clear-Host
    Write-Banner -Subtitle "首次启动 · 风险告知与扩展安装确认"
    Write-Host ""
    Write-Host "【为什么改为用您自己的浏览器 + 专用扩展】" -ForegroundColor Yellow
    Write-Host "  · 旧版 Playwright/无头浏览器方式极易被 Google 拦截（报“此浏览器或应用可能不安全”）或拿到无效 Cookie。"
    Write-Host "  · 本方案直接使用您自己常用的 Chrome 或 Edge，并配合项目内置专用扩展："
    Write-Host "    「AI Studio PG · Cookie 同步」（ID: $ExtensionId）" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "【权限边界与安全风险告知（请仔细阅读）】" -ForegroundColor Yellow
    Write-Host "  1. 采集范围收敛：扩展仿照 Cookie-Editor 方式实现，但权限仅限 https://aistudio.google.com/*（谷歌 PG），"
    Write-Host "     不会读取其他网站的数据，也不会上传到任何第三方服务器。"
    Write-Host "  2. 仅更新号池：扩展把解密后的 PG Cookie 仅发送到本机 http://127.0.0.1:$Port，"
    Write-Host "     且服务端严格只更新「号池中已有的账号」，不会擅自把浏览器其他账号建进号池。"
    Write-Host "  3. 凭据风险提示：Cookie 等同于 Google 登录态，保存在本机 data\accounts\ 中。"
    Write-Host "     请勿将 data\ 目录外传，若需让他人访问控制台，请务必先设置 AISTUDIO_WEB_PASSWORD。"
    Write-Host "  4. 拒绝安装后果：若不同意安装扩展，将不会安装任何浏览器插件，您仍可进入 Web 控制台手动导出导入。"
    Write-Host ""
    Write-Host "  [1] 同意上述风险告知，安装 Google PG 专用同步扩展并自动获取 Cookie（推荐）" -ForegroundColor Green
    Write-Host "  [2] 不同意安装扩展，进入手动导入模式（不修改浏览器）" -ForegroundColor Gray
    Write-Host ""
    while ($true) {
        $ans = (Read-Host "请输入选择 [1/2]").Trim()
        if ($ans -eq "1") {
            $browser = Select-BrowserInteractive
            return (Save-Prefs -Consent "accepted" -Browser $browser)
        }
        if ($ans -eq "2") {
            return (Save-Prefs -Consent "declined" -Browser "edge")
        }
        Write-Tag "!!" "请输入 1 或 2。" Yellow
    }
}

function Test-GatewayHealth {
    try {
        $resp = Invoke-RestMethod -Uri $HealthUrl -Method Get -TimeoutSec 2 -ErrorAction Stop
        return ($resp.status -eq "ok")
    } catch {
        return $false
    }
}

function Get-ExtensionLiveStatus {
    try {
        return Invoke-RestMethod -Uri $ExtStatusUrl -Method Get -TimeoutSec 2 -ErrorAction Stop
    } catch {
        return $null
    }
}

function Get-LatestCodeTimestamp {
    $srcDir = Join-Path $Root "src\aistudio_api"
    if (-not (Test-Path $srcDir)) { return [datetime]::MinValue }
    $latest = Get-ChildItem -Path $srcDir -Recurse -File -Include *.py,*.html,*.js,*.css -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if ($latest) { return $latest.LastWriteTime }
    return [datetime]::MinValue
}

function Start-GatewayProcess {
    param([switch]$ForceRestart)

    if (Test-GatewayHealth) {
        $needRestart = [bool]$ForceRestart
        if (-not $needRestart) {
            try {
                $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($conn) {
                    $proc = Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue
                    $latestTs = Get-LatestCodeTimestamp
                    if ($proc -and $latestTs -gt $proc.StartTime) {
                        Write-Tag ".." "检测到代码或前端已更新，正在重启旧网关 (PID=$($proc.Id))..." Yellow
                        $needRestart = $true
                    }
                }
            } catch {}
        }
        if (-not $needRestart) {
            Write-Tag "OK" "网关服务已在运行: http://localhost:$Port" Green
            return $true
        }
        Stop-GatewayProcess
        Start-Sleep -Seconds 1
    }
    Write-Tag ".." "正在启动 aistudio-api 网关服务（端口 $Port）..." Yellow
    $logFile = Join-Path $DataDir "gateway.log"
    if (-not (Test-Path $DataDir)) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    }
    $env:PYTHONPATH = Join-Path $Root "src"
    # 不重定向 stdout/stderr，保留后端窗口实时运行与报错输出；同时 Python 自身会写入 data/gateway.log
    $script:ServerProc = Start-Process `
        -FilePath $PyExe `
        -ArgumentList @("main.py", "server", "--port", "$Port") `
        -WorkingDirectory $Root `
        -WindowStyle Minimized `
        -PassThru

    for ($i = 0; $i -lt 45; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-GatewayHealth) {
            Write-Tag "OK" "网关服务就绪: http://localhost:$Port (PID=$($script:ServerProc.Id))" Green
            return $true
        }
        if ($script:ServerProc -and $script:ServerProc.HasExited) {
            Write-Tag "!!" "网关进程提前退出 (ExitCode=$($script:ServerProc.ExitCode))，请检查 $logFile" Red
            return $false
        }
    }
    Write-Tag "!!" "等待网关就绪超时，请查看 $logFile" Red
    return $false
}

function Stop-GatewayProcess {
    $stoppedAny = $false
    if ($script:ServerProc -and -not $script:ServerProc.HasExited) {
        try {
            Stop-Process -Id $script:ServerProc.Id -Force -ErrorAction SilentlyContinue
            $stoppedAny = $true
        } catch {}
        $script:ServerProc = $null
    }
    try {
        $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            if ($c.OwningProcess -gt 0) {
                Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
                $stoppedAny = $true
            }
        }
    } catch {}
    if ($stoppedAny) {
        Write-Tag "OK" "已停止端口 $Port 的网关服务。" Green
    } else {
        Write-Tag "提示" "未发现监听端口 $Port 的服务进程。" Gray
    }
}

function Open-UrlInBrowser {
    param(
        [string]$Url,
        [string]$Browser = "edge"
    )
    $exe = Find-BrowserExe -Browser $Browser
    try {
        if ($exe) {
            Start-Process -FilePath $exe -ArgumentList @($Url) | Out-Null
            return $true
        }
        Start-Process $Url | Out-Null
        return $true
    } catch {
        Write-Tag "!!" "打开浏览器失败 ($Url): $_" Yellow
        return $false
    }
}

function Install-ExtensionWizard {
    param(
        [ValidateSet("edge", "chrome")][string]$Browser,
        [switch]$ForceGuide
    )
    $st = Get-ExtensionLiveStatus
    $alreadyProfile = Test-ExtensionInProfile -Browser $Browser
    if (-not $ForceGuide -and (($st -and $st.connected) -or $alreadyProfile)) {
        Write-Tag "OK" "已检测到扩展在 $Browser 中就绪 ($ExtensionId)" Green
        return $true
    }

    $extPage = if ($Browser -eq "edge") { "edge://extensions" } else { "chrome://extensions" }
    $browserLabel = if ($Browser -eq "edge") { "Microsoft Edge" } else { "Google Chrome" }

    Write-Host ""
    Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor Yellow
    Write-Host ("│  正在安装浏览器扩展到: {0,-42} │" -f $browserLabel) -ForegroundColor Yellow
    Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor Yellow
    Write-Tag ".." "扩展目录: $ExtensionDir" Cyan
    try {
        Set-Clipboard -Value $ExtensionDir
        Write-Tag "OK" "已将扩展目录路径自动复制到剪贴板！" Green
    } catch {
        Write-Tag "!!" "未能写入剪贴板，请手动复制上面的扩展目录路径。" Yellow
    }

    Write-Host ""
    Write-Host "  注意：现代 Chrome / Edge (137+) 已禁止命令行强制静默注入本地未上架扩展，" -ForegroundColor Gray
    Write-Host "  正在为您直接打开浏览器扩展页，仅需 3 步（约 5 秒）完成一次性安装：" -ForegroundColor White
    Write-Host "    1. 打开扩展页右上角/左下角的【开发人员模式】开关" -ForegroundColor Cyan
    Write-Host "    2. 点击【加载解压缩的扩展】" -ForegroundColor Cyan
    Write-Host "    3. 地址栏按 Ctrl + V 粘贴路径 → 回车 → 点【选择文件夹】" -ForegroundColor Cyan
    Write-Host ""

    Open-UrlInBrowser -Url $extPage -Browser $Browser | Out-Null
    Write-Tag ".." "正在等待扩展连接本机网关（最多 90 秒，按任意键可跳过等待）..." Yellow

    for ($i = 0; $i -lt 60; $i++) {
        $live = Get-ExtensionLiveStatus
        if ($live -and $live.connected) {
            Write-Tag "OK" "检测到「AI Studio PG · Cookie 同步」扩展已连接成功！" Green
            return $true
        }
        if ([Console]::KeyAvailable) {
            $null = [Console]::ReadKey($true)
            Write-Tag "提示" "已跳过等待；您也可稍后在浏览器加载扩展，扩展启用后会自动连接。" Gray
            break
        }
        Start-Sleep -Milliseconds 1500
    }
    return (Test-ExtensionInProfile -Browser $Browser)
}

function Invoke-OpenPgAndSync {
    param([string]$Browser)
    $didLaunch = $false
    try {
        $launchRes = Invoke-RestMethod -Uri $ExtBrowsersLaunchUrl -Method Post -ContentType "application/json" -Body '{}' -TimeoutSec 10 -ErrorAction Stop
        $launchedCount = if ($launchRes.launched) { @($launchRes.launched).Count } else { 0 }
        $skippedCount = if ($launchRes.skipped) { @($launchRes.skipped).Count } else { 0 }
        if ($launchedCount -gt 0) {
            Write-Tag "OK" ("已自动启动 {0} 个已装扩展的浏览器配置文件打开 Google PG" -f $launchedCount) Green
            $didLaunch = $true
        } elseif ($skippedCount -gt 0) {
            Write-Tag "提示" ("有 {0} 个已装扩展浏览器在 Web 控制台被设为不自动启动，已跳过" -f $skippedCount) Gray
            $didLaunch = $true
        }
    } catch {}

    if (-not $didLaunch) {
        Write-Tag ".." "正在使用您的 $Browser 打开 Google AI Studio (PG)..." Yellow
        Open-UrlInBrowser -Url $PgUrl -Browser $Browser | Out-Null
    }
    Start-Sleep -Seconds 2
    try {
        $res = Invoke-RestMethod -Uri $ExtTriggerUrl -Method Post -ContentType "application/json" -Body '{"open_browser":false,"force_tab":false,"reason":"powershell_startup"}' -TimeoutSec 12 -ErrorAction SilentlyContinue
        if ($res -and $res.ok) {
            Write-Tag "OK" ("PG Cookie 同步响应: {0}" -f $res.message) Green
        }
    } catch {}
}

function Show-StatusSummary {
    $prefs = Load-Prefs
    $gwOk = Test-GatewayHealth
    $st = if ($gwOk) { Get-ExtensionLiveStatus } else { $null }
    Write-Host ""
    if ($gwOk) {
        Write-Tag "OK" "网关运行中: $PanelUrl" Green
    } else {
        Write-Tag "!!" "网关未运行" Red
    }
    if ($prefs) {
        $modeText = if ($prefs.consent -eq "accepted") { "自动扩展同步 ($($prefs.browser))" } else { "手动导入模式（未装扩展）" }
        Write-Tag "提示" "当前模式: $modeText" Cyan
    }
    if ($st) {
        $extText = if ($st.connected) { "已连接 (v$($st.extension_version) / $($st.browser_hint))" } else { "未连接" }
        Write-Tag $(if ($st.connected) { "OK" } else { "!!" }) "扩展桥接: $extText" $(if ($st.connected) { "Green" } else { "Yellow" })
        if ($st.last_sync_result -and $st.last_sync_result.message) {
            Write-Tag "提示" "最近同步: $($st.last_sync_result.message)" Gray
        }
    }
}

# ==================== 主启动流程 ====================
if (-not (Ensure-PythonEnv)) {
    Read-Host "按回车退出"
    exit 1
}

$prefs = Load-Prefs
if (-not $prefs -or ($prefs.consent -notin @("accepted", "declined"))) {
    $prefs = Show-FirstRunConsent
}

Write-Banner
if (-not (Start-GatewayProcess)) {
    Read-Host "按回车退出"
    exit 1
}

if ($prefs.consent -eq "accepted") {
    $chosenBrowser = if ($prefs.browser -in @("edge", "chrome")) { $prefs.browser } else { "edge" }
    Install-ExtensionWizard -Browser $chosenBrowser | Out-Null
    if (-not $NoBrowser) {
        Invoke-OpenPgAndSync -Browser $chosenBrowser
        Write-Tag "OK" "正在打开 Web 控制台: $PanelUrl" Green
        Open-UrlInBrowser -Url $PanelUrl -Browser $chosenBrowser | Out-Null
    }
} else {
    Write-Tag "提示" "您已选择不安装扩展（手动导入模式），请在 Web 控制台手动导入 Cookie。" Yellow
    if (-not $NoBrowser) {
        Open-UrlInBrowser -Url $AccountsUrl -Browser "edge" | Out-Null
    }
}

# ==================== 控制台交互菜单 ====================
while ($true) {
    Write-Host ""
    Write-Host "┌──────────────────────────────────────────────────────────────────┐" -ForegroundColor DarkCyan
    Write-Host "│  aistudio-api 引导菜单（日常管理请在 Web 控制台操作）              │" -ForegroundColor DarkCyan
    Write-Host "└──────────────────────────────────────────────────────────────────┘" -ForegroundColor DarkCyan
    Write-Host "  1  启动/检查网关并打开 Google PG + Web 控制台"
    Write-Host "  2  立即打开 Google PG 同步 Cookie（仅更新号池已有账号）"
    Write-Host "  3  打开 Web 控制台 ($PanelUrl)"
    Write-Host "  4  安装 / 重装 / 切换浏览器扩展 (Chrome / Edge)"
    Write-Host "  5  切换使用模式（自动扩展同步 / 手动导入模式）"
    Write-Host "  6  查看当前网关与扩展状态"
    Write-Host "  7  查看后端最近运行日志 (gateway.log)"
    Write-Host "  8  停止网关服务"
    Write-Host "  9  重启网关服务（更新代码或前端后使生效）"
    Write-Host "  0  退出（停止本窗口拉起的服务）"
    $choice = (Read-Host "选择").Trim()

    switch ($choice) {
        "1" {
            if (Start-GatewayProcess) {
                $p = Load-Prefs
                $b = if ($p -and $p.browser) { $p.browser } else { "edge" }
                if ($p -and $p.consent -eq "accepted") {
                    Invoke-OpenPgAndSync -Browser $b
                    Open-UrlInBrowser -Url $PanelUrl -Browser $b | Out-Null
                } else {
                    Open-UrlInBrowser -Url $AccountsUrl -Browser $b | Out-Null
                }
            }
        }
        "2" {
            $p = Load-Prefs
            $b = if ($p -and $p.browser) { $p.browser } else { "edge" }
            Invoke-OpenPgAndSync -Browser $b
        }
        "3" {
            $p = Load-Prefs
            $b = if ($p -and $p.browser) { $p.browser } else { "edge" }
            Open-UrlInBrowser -Url $PanelUrl -Browser $b | Out-Null
        }
        "4" {
            $b = Select-BrowserInteractive
            $prefs = Save-Prefs -Consent "accepted" -Browser $b
            if (Start-GatewayProcess) {
                Install-ExtensionWizard -Browser $b -ForceGuide | Out-Null
            }
        }
        "5" {
            $prefs = Show-FirstRunConsent
            if ($prefs.consent -eq "accepted" -and (Start-GatewayProcess)) {
                Install-ExtensionWizard -Browser $prefs.browser | Out-Null
            }
        }
        "6" {
            Show-StatusSummary
        }
        "7" {
            $logFile = Join-Path $DataDir "gateway.log"
            if (Test-Path $logFile) {
                Write-Host ""
                Write-Host "─── 最近 40 行后端日志 ($logFile) ───" -ForegroundColor Cyan
                Get-Content $logFile -Tail 40 -Encoding UTF8
                Write-Host "────────────────────────────────────────────────────────────" -ForegroundColor Cyan
            } else {
                Write-Tag "提示" "尚未生成日志文件 $logFile" Yellow
            }
        }
        "8" {
            Stop-GatewayProcess
        }
        "9" {
            Start-GatewayProcess -ForceRestart | Out-Null
        }
        "0" {
            Stop-GatewayProcess
            exit 0
        }
        default {
            Write-Tag "!!" "无效选项: $choice" Yellow
        }
    }
}
