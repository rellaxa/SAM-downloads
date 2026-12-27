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

set "MPV_DIR=%CD%\libmpv"
set "PATH=%MPV_DIR%;%PATH%"
set "MPV_READY="
if exist "%MPV_DIR%\mpv-2.dll" (
  "%PYTHON%" -c "import os; h=os.add_dll_directory(os.environ['MPV_DIR']); import mpv; from PySide6.QtWebEngineWidgets import QWebEngineView; from PySide6.QtOpenGLWidgets import QOpenGLWidget" >nul 2>nul
  if not errorlevel 1 set "MPV_READY=1"
)

if not defined MPV_READY (
  echo libmpv/Qt dependencies are missing. Starting the setup installer...
  call Install-MPV-Dependencies.bat
  if errorlevel 1 exit /b 1
  set "PATH=%MPV_DIR%;%PATH%"
)

set "QSG_RHI_BACKEND=opengl"
set "QT_OPENGL=desktop"
echo Starting Stream Archive Manager 1.9.8 with libmpv...
"%PYTHON%" app.py --mpv
if errorlevel 1 (
  echo.
  echo Stream Archive Manager stopped with an error.
  pause
)
endlocal
