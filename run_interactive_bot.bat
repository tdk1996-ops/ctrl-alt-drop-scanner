@echo off
cd /d "%~dp0"
set "PY_EXE=%LOCALAPPDATA%\Python\bin\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"
echo ========================================================
echo Starting Apple Music Telegram Bot Interactive Listener
echo • Type 'scan' in your Telegram channel to trigger a scan
echo • Automatic scans continue in background every 30 mins
echo ========================================================
"%PY_EXE%" -u scanner.py --listen
pause
