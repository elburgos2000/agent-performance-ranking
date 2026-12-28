@echo off
title Instalar Auto-Arranque Puente Ranking FCR ^& AHT
powershell -NoProfile -ExecutionPolicy Bypass -Command "$kit='%~dp0'.TrimEnd('\'); $startup=[Environment]::GetFolderPath('Startup'); $lnk=Join-Path $startup 'Puente_Ranking_FCR_AHT.lnk'; $wsh=New-Object -ComObject WScript.Shell; $sc=$wsh.CreateShortcut($lnk); $sc.TargetPath='powershell.exe'; $sc.Arguments='-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"' + (Join-Path $kit 'sync_delegado.ps1') + '\" -Mode Bridge'; $sc.WorkingDirectory=$kit; $sc.WindowStyle=7; $sc.Save(); Write-Host '[OK] Auto-arranque instalado en:' $lnk -ForegroundColor Green; Write-Host 'El puente se activara automaticamente cada vez que inicies sesion en Windows.' -ForegroundColor Cyan"
echo.
pause
