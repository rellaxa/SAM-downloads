@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "SAM_STORYBOARD_BENCHMARK_ALL=1"

echo ============================================================
echo Stream Archive Manager - FFmpeg storyboard benchmark
echo ============================================================
echo.
echo FFmpeg decoder, encoder, and per-filter timings are enabled.
echo Filter timings cover fps, scale, pad and tile. This diagnostic mode
echo adds logging overhead and should be used only for a test generation.
echo.

call "%~dp0Start-Stream-Archive-Manager.bat"
endlocal
