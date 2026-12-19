@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Whisper-Server fuer Home Assistant
echo.
echo  STT-Korrektur - Whisper-Server fuer Home Assistant
echo  =================================================
echo.
if not exist ".venv\Scripts\python.exe" (
  echo  Erster Start: Python-Umgebung wird eingerichtet ^(einmalig, ca. 3 GB Download^) ...
  py -3.11 -m venv .venv 2>nul || python -m venv .venv
)
call ".venv\Scripts\activate.bat"
if not exist ".venv\installiert.txt" (
  python -m pip install --upgrade pip
  pip install torch --index-url https://download.pytorch.org/whl/cu121 || goto fehler
  pip install -r requirements.txt || goto fehler
  echo ok> ".venv\installiert.txt"
)
pip install -q -r requirements.txt || goto fehler
python whisper_server.py %*
echo.
pause
exit /b
:fehler
echo.
echo  Installation fehlgeschlagen - siehe Meldungen oben.
pause
