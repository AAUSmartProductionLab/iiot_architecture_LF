@echo off
rem Start menu for the ablation study: double-click this file.
cd /d "%~dp0..\.."
if not exist ".venv\Scripts\python.exe" (
  echo No .venv in %CD%. Create it first: python -m venv .venv ^&^& .venv\Scripts\pip install -r tests\requirements.txt
  pause
  exit /b 1
)
".venv\Scripts\python.exe" tests\ablation\study.py %*
pause
