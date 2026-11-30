@echo off
rem Unit tests (no KiCad needed) and the static import check.
setlocal
chcp 65001 >nul
set "TOOL=%~dp0"
set "PYHOME=%TOOL%..\runtime\kicad_nightly_R\python"
set "PYTHONHOME=%PYHOME%"
set "PYTHONPATH=%TOOL%src;%TOOL%..\runtime\kicad_nightly_R\vendor"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONNOUSERSITE=1"
if /I "%~1"=="3d" goto step
if not "%~1"=="" exit /b 2
"%PYHOME%\python.exe" -X utf8 "%TOOL%tools\check_imports.py" || exit /b 1
pushd "%TOOL%tests\engine"
"%PYHOME%\python.exe" -X utf8 -m unittest discover -s . || (popd & exit /b 1)
popd
"%PYHOME%\python.exe" -X utf8 -m unittest discover -s "%TOOL%tests\pipeline" || exit /b 1
"%PYHOME%\python.exe" -X utf8 -m unittest discover -s "%TOOL%tests\enhancements" || exit /b 1
echo All core tests passed.
exit /b 0

:step
"%PYHOME%\python.exe" -X utf8 "%TOOL%tools\check_imports.py" --with-step || exit /b 1
"%PYHOME%\python.exe" -X utf8 -m unittest discover -s "%TOOL%tests\models3d"
exit /b %ERRORLEVEL%
