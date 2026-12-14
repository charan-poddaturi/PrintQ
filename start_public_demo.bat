@echo off
title PrintQ - Public internet demo (Cloudflare tunnel)
cd /d "%~dp0"

set "CF="
where cloudflared >nul 2>&1 && set "CF=cloudflared"
if not defined CF if exist "C:\Program Files (x86)\cloudflared\cloudflared.exe" set "CF=C:\Program Files (x86)\cloudflared\cloudflared.exe"
if not defined CF if exist "C:\Program Files\cloudflared\cloudflared.exe" set "CF=C:\Program Files\cloudflared\cloudflared.exe"
if not defined CF (
  echo cloudflared is not installed. Install it with this line in PowerShell:
  echo   winget install --id Cloudflare.cloudflared
  echo Or double-click start_lan_demo.bat instead and join the phone to the same Wi-Fi.
  pause
  exit /b 1
)

echo Starting the PrintQ server in a new window ...
start "PrintQ server" "%~dp0start_lan_demo.bat"
timeout /t 10 /nobreak >nul

echo.
echo Copy the https://xxxx.trycloudflare.com address shown below.
echo   Customer page:  that address + /s/test-shop
echo   Dashboard:      that address + /dashboard   (open it from this address so the QR poster uses it)
echo.
"%CF%" tunnel --url http://localhost:8000
pause
