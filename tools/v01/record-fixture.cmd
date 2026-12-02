@echo off
setlocal
if not exist "%~dp0out\capture.exe" (
    echo Build capture.exe with build.cmd first.
    pause
    exit /b 1
)
:choose_output
set "sample=%~dp0out\fixture-%RANDOM%-%RANDOM%"
if exist "%sample%" goto choose_output
"%~dp0out\capture.exe" --fixture "%sample%"
set "capture_status=%errorlevel%"
if "%capture_status%"=="0" echo Sample: "%sample%"
pause
exit /b %capture_status%
