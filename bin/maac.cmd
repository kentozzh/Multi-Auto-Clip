@echo off
setlocal
set "runner=%~dp0..\runtime\host13\runtime\python311\python.exe"
if not exist "%runner%" (
    echo Missing host13 installation. See README.md. 1>&2
    exit /b 1
)
"%runner%" -IB -X utf8 "%~dp0..\tools\maac.py" %*
exit /b %errorlevel%
