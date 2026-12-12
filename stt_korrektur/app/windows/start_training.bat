@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo  STT-Korrektur - Whisper nachtrainieren
echo  =====================================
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
rem neue Pakete aus einer neueren Programmversion nachinstallieren (geht schnell, wenn alles da ist)
pip install -q -r requirements.txt || goto fehler
python stt_training.py %*
echo.
pause
exit /b
:fehler
echo.
echo  Installation fehlgeschlagen - siehe Meldungen oben.
pause
