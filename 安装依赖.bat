@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".tmp" mkdir ".tmp"
set "TEMP=%CD%\.tmp"
set "TMP=%TEMP%"
if not exist ".venv\Scripts\python.exe" python -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto failed
echo 安装完成，请双击 启动网关.bat
pause
exit /b 0
:failed
echo 安装失败，请检查 Python 3.12 和网络。
pause
exit /b 1
