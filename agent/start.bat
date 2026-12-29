@echo off
REM Varna shop PC - start the agent (setup.bat also makes it start by itself when Windows starts).
cd /d "%~dp0"
if exist VarnaAgent.exe (
  VarnaAgent.exe
) else (
  python agent.py
)
pause
