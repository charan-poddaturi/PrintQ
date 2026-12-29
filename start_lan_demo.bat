@echo off
title Varna - Demo server (this laptop)
cd /d "%~dp0backend"

REM Find the Python of the virtual environment: the project folder\.venv  or  backend\.venv
set "PY="
if exist "..\.venv\Scripts\python.exe" set "PY=..\.venv\Scripts\python.exe"
if not defined PY if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
  echo Could not find the virtual environment .venv
  echo Open PowerShell in the project folder and run these 4 lines, then double-click this file again:
  echo   python -m venv .venv
  echo   .venv\Scripts\Activate.ps1
  echo   pip install -r backend\requirements.txt -r agent\requirements_agent.txt
  echo   deactivate
  pause
  exit /b 1
)

echo Preparing the database ...
set ENABLE_SEED=true
%PY% seed.py
if errorlevel 1 (
  echo.
  echo Database setup failed - read the message above, then send it to Claude.
  pause
  exit /b 1
)

set "LAN_IP=localhost"
for /f "delims=" %%I in ('%PY% -m app.network') do set "LAN_IP=%%I"

echo.
echo ============================================================
echo   Varna demo is starting. Keep this window open.
echo ============================================================
echo   On this laptop, open:   http://localhost:8000/dashboard
echo        Login:             staff@test-shop.local   /   staff123
echo        Admin:             http://localhost:8000/admin   admin@varna.local / admin123
echo.
echo   On a phone joined to the SAME Wi-Fi or hotspot as this laptop:
echo        Customer page:     http://%LAN_IP%:8000/s/test-shop
echo.
netsh advfirewall firewall show rule name="Varna 8000" >nul 2>&1
if errorlevel 1 (
  echo   If the phone cannot open the page, run this ONCE in PowerShell opened as Administrator:
  echo   netsh advfirewall firewall add rule name="Varna 8000" dir=in action=allow protocol=TCP localport=8000
  echo.
)
echo ============================================================
echo.

%PY% -m uvicorn app.main:app --host 0.0.0.0 --port 8000
pause
