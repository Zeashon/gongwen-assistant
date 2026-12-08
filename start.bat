@echo off
cd /d "%~dp0"
echo ================================
echo   GongWen Assistant 1.0
echo ================================
echo.
echo Installing dependencies...
pip install -r requirements.txt -q
echo.
echo Starting server...
start /b python server.py
ping 127.0.0.1 -n 6 >nul
start "" http://127.0.0.1:8000
echo.
echo Server is running. Close this window to stop.
pause
