@echo off
setlocal
cd /d "%~dp0"
set /p VERSION=<VERSION
where py >nul 2>nul
if %errorlevel%==0 (
  set "PY=py -3"
) else (
  set "PY=python"
)
%PY% -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto :err
%PY% -m PyInstaller --noconfirm --clean GerberSlim.spec
if errorlevel 1 goto :err
if exist dist\GerberSlim_%VERSION%.exe (
  echo.
  echo Build complete: dist\GerberSlim_%VERSION%.exe
  echo Single-file, windowed executable; double-click directly to launch.
  echo No companion files or launcher bat are required.
  pause
  exit /b 0
)
:err
echo Build failed.
pause
exit /b 1
