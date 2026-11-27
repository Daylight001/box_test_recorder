@echo off
setlocal
set "shell=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
where pwsh >nul 2>nul
if not errorlevel 1 set "shell=pwsh.exe"
"%shell%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start.ps1" %*
set "status=%errorlevel%"
if not "%status%"=="0" pause
exit /b %status%
