@echo off
title LOCK IN - Update
cd /d "%~dp0"
if exist ".git" (
    echo Pulling latest update from GitHub (your local data/ folder is safe)...
    git pull --ff-only
    echo.
    echo Updated! Double-click START-WINDOWS.bat to relaunch.
) else (
    echo This folder was downloaded as a ZIP (not git cloned).
    echo To update while keeping your study history:
    echo   1. Download the new ZIP from https://github.com/Saksham-Adhikari-NP/lockin-gate-desklet
    echo   2. Unzip and copy the new .py files into this folder (KEEP your existing "data" folder!)
)
pause
