@echo off
rem JLC2KiCadTool entry point: EasyEDA Pro .epro2 -> stock KiCad 10.
rem   JLC2KiCad.cmd convert <project.epro2> -o <new folder>
rem   JLC2KiCad.cmd batch <root containing one directory per project>
rem   JLC2KiCad.cmd doctor
setlocal
chcp 65001 >nul
set "TOOL=%~dp0"
set "PYHOME=%TOOL%..\runtime\kicad_nightly_R\python"
set "VENDOR=%TOOL%..\runtime\kicad_nightly_R\vendor"
if not exist "%PYHOME%\python.exe" (
  echo Python runtime not found: "%PYHOME%\python.exe"
  exit /b 2
)
set "PYTHONHOME=%PYHOME%"
set "PYTHONPATH=%TOOL%src;%VENDOR%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONNOUSERSITE=1"
"%PYHOME%\python.exe" -X utf8 -m jlc2kicad_tool %*
exit /b %ERRORLEVEL%
