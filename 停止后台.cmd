@echo off
chcp 65001 >nul
cd /d "%~dp0"
python "停止后台.py"
pause
