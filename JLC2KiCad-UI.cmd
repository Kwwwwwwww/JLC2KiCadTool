@echo off
setlocal
powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0tools\conversion_ui.ps1"
if errorlevel 1 (
  pause
  exit /b 1
)
