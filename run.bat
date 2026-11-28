@echo off
rem Capstone team1 CS agent launcher (Windows) - double-click this file.
rem All steps live in run.ps1 (tunnel, API key, packages, models, app).
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1"
echo.
pause
