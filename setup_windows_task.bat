@echo off
setlocal
cd /d "%~dp0"

echo ===================================================
echo Setting up Windows Task Scheduler for Apple Music Scanner
echo ===================================================

set "VBS_RUNNER=%~dp0run_bot_silent.vbs"

echo Registering task to run AppleBOT listener silently...
schtasks /create /tn "AppleMusicPlaylistScanner" /tr "wscript.exe \"%VBS_RUNNER%\"" /sc MINUTE /mo 30 /f

if %ERRORLEVEL% equ 0 (
    echo.
    echo [SUCCESS] Scheduled task 'AppleMusicPlaylistScanner' created successfully!
    echo Starting listener now...
    wscript.exe "%VBS_RUNNER%"
    echo.
    echo To delete the task anytime, run:
    echo   schtasks /delete /tn "AppleMusicPlaylistScanner" /f
) else (
    echo.
    echo [ERROR] Failed to register task. Try running this script as Administrator.
)

pause
