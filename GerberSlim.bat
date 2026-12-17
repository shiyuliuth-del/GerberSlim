@echo off
setlocal
cd /d "%~dp0"

rem Single source launcher. Packaged users should double-click the exe directly.
where pythonw.exe >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw.exe "%~dp0main.py"
  exit /b 0
)

where pyw.exe >nul 2>nul
if %errorlevel%==0 (
  start "" pyw.exe -3 "%~dp0main.py"
  exit /b 0
)

rem No windowed Python found: keep a console visible so missing dependencies
rem can be diagnosed instead of silently failing.
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%~dp0main.py"
) else (
  python "%~dp0main.py"
)
if errorlevel 1 pause
