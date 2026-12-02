@echo off
chcp 936 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 停止 aistudio-api 服务

echo ==================================================================
echo   停止 aistudio-api 号池网关
echo ==================================================================
echo.

rem 1) 停掉监听 8080 的服务进程
set "FOUND="
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /r /c:"TCP.*:8080 .*LISTENING"') do (
    set "FOUND=1"
    echo [停止] 服务进程 pid=%%P
    taskkill /PID %%P /T /F >nul 2>&1
)

if not defined FOUND (
    echo [提示] 没发现监听 8080 的服务进程，可能已经停了。
)

rem 2) 清掉"屏幕外窗口"的静默刷新浏览器（只杀带本网关 profile 标记的，不动你自己的浏览器）
set "KILLED=0"
for /f "tokens=2 delims=," %%P in ('wmic process where "name='msedge.exe'" get ProcessId^,CommandLine /format:csv ^| findstr /i "browser_profiles"') do (
    taskkill /PID %%P /T /F >nul 2>&1
    set /a KILLED+=1
)
if "%KILLED%"=="0" (
    echo [提示] 没有残留的静默刷新浏览器进程。
) else (
    echo [清理] 已结束 %KILLED% 个静默刷新浏览器进程。
)

echo.
echo 已停止。若你之前是用 start.bat 的窗口启动的，那个窗口也可以直接关掉。
echo.
pause
