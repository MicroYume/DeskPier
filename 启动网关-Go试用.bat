@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
echo 正在构建 Go 引擎并启动 DeskPier，首次构建可能需要下载 Go 模块。
powershell.exe -NoProfile -NonInteractive -File ".\tools\start-go.ps1"
if errorlevel 1 (
  echo 启动未完成。请先退出已运行的网关，并检查开发环境。也可改用 启动网关-Python兼容.bat。
  pause
  exit /b 1
)
