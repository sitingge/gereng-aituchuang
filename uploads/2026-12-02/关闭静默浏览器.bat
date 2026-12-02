@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"
title 关闭静默浏览器刷新（服务继续跑）

echo ==================================================================
echo   只关闭「静默浏览器刷新」，不清号、不停服务
echo ==================================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "try { $r = Invoke-RestMethod -Method PUT 'http://127.0.0.1:8080/pool/cookies' -ContentType 'application/json' -Body '{\"browser_mode\":\"off\"}' -TimeoutSec 15; Write-Host ('[完成] browser_mode = ' + $r.config.browser_mode) -ForegroundColor Green } catch { Write-Host '[失败] 服务没在运行，或 8080 端口不通' -ForegroundColor Red }"

echo.
echo 说明：
echo   - 服务仍在运行，客户端照常调用，定时续期（RotateCookies）也还在跑
echo   - 只是不再启动后台浏览器；想恢复请把 browser_mode 改回 hidden
echo.
pause
