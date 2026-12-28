@echo off
title Actualizar Ranking FCR ^& AHT (Kestrel Telecom UNIT_A)
echo ===============================================================================
echo   ACTUALIZACION MANUAL - RANKING FCR ^& AHT (Kestrel Telecom UNIT_A)
echo ===============================================================================
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_delegado.ps1" -Mode Once
echo.
pause
