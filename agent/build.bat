@echo off
REM PrintQ Agent — PyInstaller build script
REM Run this from the agent\ directory with your venv active.
REM Output: dist\agent.exe  (single file, no installer needed)

echo Building PrintQ Agent...

pip install pyinstaller requests pywin32 --quiet

pyinstaller ^
  --onefile ^
  --name "PrintQAgent" ^
  --icon NONE ^
  --add-data "config.ini;." ^
  --hidden-import "win32api" ^
  --hidden-import "win32print" ^
  agent.py

pyinstaller ^
  --onefile ^
  --noconsole ^
  --name "PrintQAgentBackground" ^
  --icon NONE ^
  --add-data "config.ini;." ^
  --hidden-import "win32api" ^
  --hidden-import "win32print" ^
  agent.py

echo.
echo Done!
echo  - Interactive setup: dist\PrintQAgent.exe --setup
echo  - Windowless service: dist\PrintQAgentBackground.exe
