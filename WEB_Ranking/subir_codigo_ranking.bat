@echo off
setlocal enabledelayedexpansion

echo ===============================================================================
echo   RANKING FCR ^& AHT (Kestrel Telecom UNIT_A) - DESPLIEGUE A GOOGLE CLOUD VM
echo ===============================================================================
echo.

set SSH_KEY=%USERPROFILE%\.ssh\google_compute_engine
set VM_IP=127.0.0.1
set VM_USER=ops_user
set REMOTE_DIR=/home/YOUR_USER/web_ranking
set PY_EXE=C:\Users\YOUR_USER\.gemini\antigravity\scratch\.venv\Scripts\python.exe

echo [1/4] Preparando carpetas en la VM (%VM_IP%)...
ssh -o StrictHostKeyChecking=no -o BatchMode=yes -i "%SSH_KEY%" %VM_USER%@%VM_IP% "sudo mkdir -p %REMOTE_DIR%/app/static %REMOTE_DIR%/data %REMOTE_DIR%/sql && sudo chown -R %VM_USER%:%VM_USER% %REMOTE_DIR%"
if errorlevel 1 (
    echo [ERROR] No se pudo conectar por SSH a la VM.
    goto error
)

echo [2/4] Subiendo codigo y servicio...
scp -o StrictHostKeyChecking=no -o BatchMode=yes -i "%SSH_KEY%" "%~dp0app\main.py" %VM_USER%@%VM_IP%:%REMOTE_DIR%/app/main.py
scp -o StrictHostKeyChecking=no -o BatchMode=yes -i "%SSH_KEY%" "%~dp0app\static\index.html" %VM_USER%@%VM_IP%:%REMOTE_DIR%/app/static/index.html
scp -o StrictHostKeyChecking=no -o BatchMode=yes -i "%SSH_KEY%" "%~dp0sql\query_ranking_fcr_aht.sql" %VM_USER%@%VM_IP%:%REMOTE_DIR%/sql/query_ranking_fcr_aht.sql
scp -o StrictHostKeyChecking=no -o BatchMode=yes -i "%SSH_KEY%" "%~dp0deploy\ranking-fcr-aht.service" %VM_USER%@%VM_IP%:/tmp/ranking-fcr-aht.service
if errorlevel 1 (
    echo [ERROR] Fallo la copia de archivos via SCP.
    goto error
)

echo [3/4] Reiniciando servicio ranking-fcr-aht en puerto interno 8505...
ssh -o StrictHostKeyChecking=no -o BatchMode=yes -i "%SSH_KEY%" %VM_USER%@%VM_IP% "sed -i 's/\r$//' /tmp/ranking-fcr-aht.service && sudo mv /tmp/ranking-fcr-aht.service /etc/systemd/system/ranking-fcr-aht.service && sudo systemctl daemon-reload && sudo systemctl enable ranking-fcr-aht && sudo systemctl restart ranking-fcr-aht && for i in $(seq 1 25); do curl -sf http://127.0.0.1:8505/api/health >/dev/null && echo '[OK] Servicio activo y listo.' && exit 0; sleep 1; done; echo '[WARN] El servicio tardo mas de 25s en responder.'"
if errorlevel 1 (
    echo [ERROR] Fallo al reiniciar ranking-fcr-aht.
    goto error
)

echo [4/4] Extrayendo datos frescos de SQL Server y subiendo a la web...
"%PY_EXE%" "%~dp0sync\extraer_y_subir.py" --source="Despliegue Manual"
if errorlevel 1 (
    echo [AVISO] Codigo desplegado, pero fallo la carga inicial de datos SQL.
    goto fin
)

echo.
echo ===============================================================================
echo   [EXITO] WEB RANKING ACTUALIZADA Y PUBLICADA EN:
echo   http://127.0.0.1/ranking/
echo ===============================================================================
goto fin

:error
echo.
echo [FALLO] Revisa los mensajes de error arriba.

:fin
pause
