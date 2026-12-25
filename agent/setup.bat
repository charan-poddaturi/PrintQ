@echo off
REM Varna shop PC - one-time setup. Double-click this file.
cd /d "%~dp0"
if exist VarnaAgent.exe (
  VarnaAgent.exe --setup %*
) else (
  python agent.py --setup %*
)
echo.
echo Setup finished. Now double-click start.bat
pause
