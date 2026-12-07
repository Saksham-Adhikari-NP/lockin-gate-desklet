@echo off
cd /d "%~dp0"
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "VBS=%STARTUP%\LOCK-IN-GATE.vbs"

> "%VBS%" echo Set WshShell = CreateObject("WScript.Shell")
>> "%VBS%" echo WshShell.CurrentDirectory = "%~dp0"
>> "%VBS%" echo WshShell.Run "pythonw ""%~dp0lockin_desktop.py""", 0, False

echo.
echo Added LOCK IN to Windows Startup!
echo It will now appear on your desktop automatically when you log in.
echo To remove it later, delete: %VBS%
echo.
pause
