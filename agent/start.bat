@echo off
REM PrintQ shop PC - start the agent (setup.bat also makes it start by itself when Windows starts).
cd /d "%~dp0"
if exist PrintQAgent.exe (
  PrintQAgent.exe
) else (
  python agent.py
)
pause
