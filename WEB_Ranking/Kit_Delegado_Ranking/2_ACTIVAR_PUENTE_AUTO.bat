@echo off
title Puente Automatico - Ranking FCR ^& AHT (Kestrel Telecom UNIT_A)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_delegado.ps1" -Mode Bridge
pause
