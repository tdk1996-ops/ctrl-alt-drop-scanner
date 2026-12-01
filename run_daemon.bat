@echo off
cd /d "%~dp0"
set "PY_EXE=%LOCALAPPDATA%\Python\bin\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"
echo Starting Apple Music Playlist Scanner daemon...
"%PY_EXE%" scanner.py --daemon
pause
