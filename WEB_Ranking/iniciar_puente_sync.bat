@echo off
title Puente Auto-Sync - Ranking FCR & AHT (Kestrel Telecom UNIT_A)
set PY_EXE=C:\Users\YOUR_USER\.gemini\antigravity\scratch\.venv\Scripts\python.exe
"%PY_EXE%" -u "%~dp0sync\puente_auto_sync.py"
pause
