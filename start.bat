@echo off
rem JobPilot-Local one-click launcher: starts the web panel and opens the browser.
rem Double-click this file. Close the window (or press Ctrl+C) to stop the panel.
setlocal
cd /d "%~dp0"

set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY where py >nul 2>nul && set "PY=py -3"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY (
    echo [ERROR] Python 3.11+ not found. Install Python first, then re-run.
    pause
    exit /b 1
)

echo Starting panel on http://127.0.0.1:8765 ...
start "" /b cmd /c "timeout /t 2 >nul & start "" http://127.0.0.1:8765"
%PY% main.py --web

echo.
echo Panel stopped.
pause
