@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>nul || (echo Python 3.10 or newer is needed: https://www.python.org/downloads/ & pause & exit /b 1)
python -m fxpilot serve
if errorlevel 1 pause
