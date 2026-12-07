@echo off
title LOCK IN - GATE CS 2028
cd /d "%~dp0"

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0lockin_desktop.py"
    exit /b 0
)

where py >nul 2>nul
if %errorlevel%==0 (
    start "" pyw "%~dp0lockin_desktop.py"
    exit /b 0
)

where python >nul 2>nul
if %errorlevel%==0 (
    start "" python "%~dp0lockin_desktop.py"
    exit /b 0
)

echo.
echo Python 3 is not installed yet.
echo Installing Python 3.12 via winget (official Microsoft package manager)...
echo.
winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
if %errorlevel% neq 0 (
    echo.
    echo Could not auto-install Python. Please install Python 3 from https://www.python.org/downloads/
    echo (Check "Add Python to PATH" during install) and then double-click START-WINDOWS.bat again.
    pause
    exit /b 1
)
echo.
echo Python installed! Close this window and double-click START-WINDOWS.bat again.
pause
