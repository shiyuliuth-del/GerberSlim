@echo off
setlocal
cd /d "%~dp0"
if not exist VERSION (
  echo VERSION file not found.
  pause
  exit /b 1
)
set /p VERSION=<VERSION
set "VERSION=%VERSION: =%"
if not "%VERSION:~0,1%"=="V" (
  echo VERSION must be in Vxx format, for example V18.
  pause
  exit /b 1
)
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
set "EXE=dist\GerberSlim_%VERSION%.exe"
if exist "%EXE%" (
  echo.
  echo Build complete: %EXE%
  echo Single-file, windowed executable; double-click directly to launch.
  echo No companion files or launcher bat are required.
  pause
  exit /b 0
)
:err
echo Build failed.
pause
exit /b 1
