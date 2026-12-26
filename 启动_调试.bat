@echo off
cd /d "%~dp0"
echo ==== ScreenTranslator (debug console) ====
".venv\Scripts\python.exe" run.py
echo.
echo exit code %ERRORLEVEL%
pause
