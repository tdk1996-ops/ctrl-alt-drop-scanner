@echo off
cd /d "%~dp0"
set "PY_EXE=%LOCALAPPDATA%\Python\bin\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"
echo Running Apple Music Playlist Scanner check...
"%PY_EXE%" scanner.py --check
pause
