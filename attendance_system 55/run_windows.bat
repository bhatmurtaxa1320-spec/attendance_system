@echo off
cd /d "%~dp0"
python -m pip install -r requirements.txt || goto end
start "" http://127.0.0.1:5000
python app.py
:end
pause
