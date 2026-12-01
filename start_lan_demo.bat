@echo off
title PrintQ - Local Network Demo (Wi-Fi / Hotspot)
cd /d "%~dp0\backend"

echo ============================================================
echo   PrintQ - Local Network (Wi-Fi / Mobile Hotspot) Demo
echo ============================================================
echo.
for /f "delims=" %%I in ('.venv\Scripts\python.exe -c "from app.network import get_lan_ip; print(get_lan_ip() or 'localhost')"') do set LAN_IP=%%I

echo  1. Connect your phone / shop PC to the SAME Wi-Fi or hotspot.
echo  2. Open on this laptop:    http://localhost:8000/
echo  3. Open on ANY phone:      http://%LAN_IP%:8000/s/test-shop
echo  4. Printable QR Poster:    http://%LAN_IP%:8000/api/shop/test-shop/qr.png
echo.
echo  NOTE: If phones cannot connect, run this once in Admin PowerShell:
echo  netsh advfirewall firewall add rule name="PrintQ 8000" dir=in action=allow protocol=TCP localport=8000
echo ============================================================
echo.

.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000
pause
