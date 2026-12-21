@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 请先双击 安装依赖.bat
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 -m gateway.control open
if errorlevel 1 pause
