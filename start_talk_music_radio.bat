@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

title Haru-4B + ACE Music - Talk ^& Music AI Radio

echo ========================================================
echo   Haru ^& Mina + ACE Music Radio (Talk + Music Mode)
echo ========================================================
echo   - Status  : http://127.0.0.1:8000/status
echo   - Overlay : http://127.0.0.1:8000/overlay
echo   - Stream  : http://127.0.0.1:8000/radio.mp3
echo   Press Ctrl+C to stop.
echo ========================================================
echo.

".\.venv\Scripts\python.exe" -m src.main --serve --mode talk_music %*
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if not "%EXIT_CODE%"=="0" (
    echo [ERROR] Exited abnormally ^(exit code: %EXIT_CODE%^).
)
pause
endlocal