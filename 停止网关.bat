@echo off
setlocal
cd /d "%~dp0"
if exist ".\DeskPier.exe" start "" /wait ".\DeskPier.exe" -stop
