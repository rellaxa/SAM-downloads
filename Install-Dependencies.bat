@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo Stream Archive Manager - HTML5 / Qt WebEngine setup
echo ============================================================

set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not exist "%PYTHON%" (
  set "PYTHON="
  for /f "delims=" %%P in ('where python 2^>nul') do if not defined PYTHON set "PYTHON=%%P"
)
if not defined PYTHON (
  echo [ERROR] Python 3.10+ x64 was not found.
  echo Install Python 3.13 x64 or edit this script to point to python.exe.
  pause
  exit /b 1
)

"%PYTHON%" -c "import sys,struct; print('Python:',sys.version.split()[0], 'x64' if struct.calcsize('P')==8 else 'x86'); assert sys.version_info >= (3,10), 'Python 3.10 or newer is required'; assert struct.calcsize('P') == 8, '64-bit Python is required'"
if errorlevel 1 (
  echo [ERROR] Use 64-bit Python 3.10 or newer.
  pause
  exit /b 1
)

echo.
echo Installing PySide6 and Qt WebEngine...
"%PYTHON%" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Could not install PySide6.
  pause
  exit /b 1
)

echo.
echo Checking Qt WebEngine...
"%PYTHON%" -c "from PySide6.QtCore import qVersion; from PySide6.QtWebEngineWidgets import QWebEngineView; print('Qt:',qVersion()); print('Qt WebEngine: OK')"
if errorlevel 1 (
  echo [ERROR] PySide6 Qt WebEngine could not be imported.
  pause
  exit /b 1
)

echo.
echo [OK] Dependencies are installed.
echo Run Start-Stream-Archive-Manager.bat to launch SAM.
pause
endlocal
exit /b 0
