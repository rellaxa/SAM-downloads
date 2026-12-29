@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "SAM_STORYBOARD_BENCHMARK_ALL=1"

echo ============================================================
echo Stream Archive Manager - FFmpeg storyboard benchmark
echo ============================================================
echo.
echo FFmpeg per-call decoder and encoder timings are enabled.
echo This diagnostic mode adds logging overhead and should be used
echo only for a test generation.
echo.

call "%~dp0Start-Stream-Archive-Manager.bat"
endlocal
