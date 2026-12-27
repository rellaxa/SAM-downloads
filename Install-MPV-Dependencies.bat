@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo Stream Archive Manager - libmpv setup
echo ============================================================

set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not exist "%PYTHON%" (
  for /f "delims=" %%P in ('where python 2^>nul') do if not defined PYTHON_FOUND set "PYTHON_FOUND=%%P"
  if defined PYTHON_FOUND set "PYTHON=%PYTHON_FOUND%"
)
if not exist "%PYTHON%" (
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
echo [1/3] Installing Python dependencies...
"%PYTHON%" -m pip install -r requirements-mpv.txt
if errorlevel 1 (
  echo [ERROR] Could not install PySide6 and mpv Python bindings.
  pause
  exit /b 1
)

echo.
echo [2/3] Downloading and verifying the 64-bit libmpv runtime...
if not exist "libmpv" mkdir "libmpv"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='Stop';" ^
  "$url='https://github.com/ben-ic/libmpv-win64/releases/download/v0.41.0-da4789c-static/mpv-2.dll';" ^
  "$dest=Join-Path (Get-Location) 'libmpv\mpv-2.dll';" ^
  "$expected='3f0d7693fc9689d733b507d264d1acfaf3be0863b92b5043d6ce210f73b5363e';" ^
  "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;" ^
  "if ((Test-Path $dest) -and ((Get-FileHash -Algorithm SHA256 $dest).Hash.ToLowerInvariant() -ne $expected)) { Remove-Item -Force $dest };" ^
  "if (!(Test-Path $dest)) { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $dest };" ^
  "$actual=(Get-FileHash -Algorithm SHA256 $dest).Hash.ToLowerInvariant();" ^
  "if ($actual -ne $expected) { Remove-Item -Force $dest; throw ('SHA256 mismatch: '+$actual) };" ^
  "Write-Host ('Verified libmpv SHA256: '+$actual)"
if errorlevel 1 (
  echo [ERROR] libmpv download or SHA256 verification failed.
  echo Check your connection/VPN and run this installer again.
  pause
  exit /b 1
)

set "MPV_DIR=%CD%\libmpv"
set "PATH=%MPV_DIR%;%PATH%"
echo.
echo [3/3] Checking Qt Quick/OpenGL, Qt WebEngine and libmpv initialization...
"%PYTHON%" -c "import os; os.environ['QSG_RHI_BACKEND']='opengl'; os.environ['QT_OPENGL']='desktop'; handle=os.add_dll_directory(os.environ['MPV_DIR']); import mpv; from PySide6.QtQuick import QQuickWindow,QSGRendererInterface; from PySide6.QtOpenGLWidgets import QOpenGLWidget; from PySide6.QtWebEngineWidgets import QWebEngineView; api=QSGRendererInterface.GraphicsApi.OpenGL; QQuickWindow.setGraphicsApi(api); assert QQuickWindow.graphicsApi()==api, 'Qt Quick did not select OpenGL'; p=mpv.MPV(vo='libmpv',hwdec='auto-safe',keep_open='yes',gpu_api='opengl',idle=True,pause=True,input_default_bindings=False,input_vo_keyboard=False,terminal=False,audio_display='no',cache='yes',msg_level='all=warn',loglevel='info'); print('libmpv:',p.mpv_version); p.terminate(); print('Qt Quick RHI: OpenGL'); print('PySide6 Qt WebEngine/OpenGL: OK'); print('libmpv production-option initialization: OK')"
if errorlevel 1 (
  echo [ERROR] libmpv or Qt initialization failed. See the error above.
  pause
  exit /b 1
)

echo.
echo [OK] Dependencies are installed and verified.
echo Run Start-Stream-Archive-Manager.bat to launch SAM.
pause
endlocal
exit /b 0
