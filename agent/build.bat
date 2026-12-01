@echo off
REM PrintQ Agent — PyInstaller build script
REM Run this from the agent\ directory with your venv active.
REM Output: dist\agent.exe  (single file, no installer needed)

echo Building PrintQ Agent...

pip install pyinstaller requests reportlab --quiet

pyinstaller ^
  --onefile ^
  --name "PrintQAgent" ^
  --icon NONE ^
  --add-data "config.ini;." ^
  --hidden-import "win32api" ^
  --hidden-import "win32print" ^
  agent.py

echo.
echo Done! Distribute: dist\PrintQAgent.exe + config.ini
echo Edit config.ini with your server URL and API key before running.
