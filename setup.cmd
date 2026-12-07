@echo off
rem Wrapper so setup.ps1 can be double-clicked even when the machine's
rem execution policy forbids running .ps1 files directly.
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
echo.
pause
