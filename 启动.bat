@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo [ScreenTranslator] Virtual environment not found. See README.md
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" run.py
exit /b 0
