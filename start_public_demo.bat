@echo off
title PrintQ - Public Internet Demo (Cloudflare Tunnel)
cd /d "%~dp0"

echo ============================================================
echo   PrintQ - Public HTTPS Shop Demo (Works on any 4G/5G phone)
echo ============================================================
echo.
echo  Starting PrintQ server in background window...
start "PrintQ API Server" cmd /k "cd /d "%~dp0\backend" && .venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000"

timeout /t 3 /nobreak >nul

echo  Starting Cloudflare Quick Tunnel (copy the https://*.trycloudflare.com URL below)...
echo  Then open: https://YOUR-TUNNEL-URL/dashboard  (QR poster automatically uses your HTTPS URL!)
echo.
"C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel --url http://localhost:8000
pause
