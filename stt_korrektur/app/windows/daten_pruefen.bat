@echo off
chcp 65001 >nul
cd /d "%~dp0"
call start_training.bat --nur-pruefen %*
