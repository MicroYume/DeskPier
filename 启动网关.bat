@echo off
setlocal
cd /d "%~dp0"
if exist ".\DeskPier.exe" (
  start "" ".\DeskPier.exe"
  exit /b
)
powershell.exe -NoLogo -NoProfile -NonInteractive -File "%~dp0tools\start-native.ps1" -BuildOnly
if errorlevel 1 (
  pause
  exit /b 1
)
start "" ".\DeskPier.exe"
