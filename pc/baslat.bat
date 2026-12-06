@echo off
cd /d "%~dp0"
python -m pip install -r requirements.txt
python ekran_yansit.py
pause
