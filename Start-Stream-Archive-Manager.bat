@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not exist "%PYTHON%" (
  set "PYTHON="
  for /f "delims=" %%P in ('where python 2^>nul') do if not defined PYTHON set "PYTHON=%%P"
)
if not defined PYTHON (
  echo [ERROR] Python 3.10+ x64 was not found.
  pause
  exit /b 1
)

"%PYTHON%" -c "import sys,struct; assert sys.version_info >= (3,10), 'Python 3.10+ is required'; assert struct.calcsize('P') == 8, '64-bit Python is required'" >nul 2>nul
if errorlevel 1 (
  echo [ERROR] SAM requires 64-bit Python 3.10 or newer.
  pause
  exit /b 1
)

"%PYTHON%" -c "from PySide6.QtWebEngineWidgets import QWebEngineView" >nul 2>nul
if errorlevel 1 (
  echo Qt WebEngine dependencies are missing. Starting the setup installer...
  call Install-Dependencies.bat
  if errorlevel 1 exit /b 1
)

echo Starting Stream Archive Manager 1.10.0 with HTML5 Video...
"%PYTHON%" app.py --html5
if errorlevel 1 (
  echo.
  echo Stream Archive Manager stopped with an error.
  pause
)
endlocal
