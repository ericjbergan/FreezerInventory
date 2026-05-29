@echo off
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo Python not found. Please install Python 3 from https://python.org
    pause
    exit /b 1
)

:: If the server is already running, just open the browser
netstat -ano 2>nul | findstr ":5000 " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    start http://localhost:5000
    exit /b 0
)

python -m pip install -r requirements.txt --quiet

:: Open the browser 2 seconds after the server starts
start /b cmd /c "timeout /t 2 /nobreak >nul && start http://localhost:5000"

echo  Freezer Inventory running at http://localhost:5000
echo  Close this window to stop the server.
echo.

python app.py
