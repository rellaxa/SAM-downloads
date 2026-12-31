@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "SAM_STORYBOARD_BENCHMARK_ALL=1"

echo ============================================================
echo Stream Archive Manager - FFmpeg storyboard benchmark
echo ============================================================
echo.
echo Choose the SOFTWARE VIDEO DECODER thread count for this test.
echo Filter pipeline and WebP encoder remain fixed at 8 threads.
echo This setting applies only if SAM falls back to software decoding; NVDEC uses the GPU hardware decoder.
echo.
set /p "SAM_STORYBOARD_DECODER_THREADS=Software decoder threads [1 or 8]: "
if not defined SAM_STORYBOARD_DECODER_THREADS set "SAM_STORYBOARD_DECODER_THREADS=1"
if "%SAM_STORYBOARD_DECODER_THREADS%"=="1" goto decoder_threads_valid
if "%SAM_STORYBOARD_DECODER_THREADS%"=="8" goto decoder_threads_valid
echo.
echo [ERROR] Enter exactly 1 or 8.
pause
exit /b 1

:decoder_threads_valid
echo.
echo Selected software decoder threads: %SAM_STORYBOARD_DECODER_THREADS%
echo Filter threads: 8
echo Encoder threads: 8
echo.
echo FFmpeg decoder, encoder, and per-filter timings are enabled.
echo NVDEC tests report CUDA scale submission separately from hwdownload wait/transfer.
echo This diagnostic mode adds logging overhead and should be used only for a test generation.
echo.

call "%~dp0Start-Stream-Archive-Manager.bat"
endlocal
