"""
PUENTE AUTOMATICO DE ACTUALIZACION (PC Corporativo -> VM Google Cloud)
- Consulta cada 20s a la VM (tráfico HTTP saliente normal, sin abrir puertos).
- Si alguien en la web presionó "Actualizar Datos" (con PIN), ejecuta SQL Server
  y sube los datos frescos automáticamente en ~15-20 segundos.
- Además ejecuta actualizaciones automáticas diarias a las horas programadas (08:00, 11:00, 15:00).
"""
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime

from extraer_y_subir import BRIDGE_TOKEN, VM_BASE_URL, run_sync

POLL_INTERVAL_SEC = 20
AUTO_SCHEDULE_HOURS = ["08:00", "11:00", "15:00"]
_ran_today = set()


def poll_vm() -> dict:
    qs = urllib.parse.urlencode({"token": BRIDGE_TOKEN})
    url = f"{VM_BASE_URL}/api/bridge/poll?{qs}"
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    print("=" * 72, flush=True)
    print("  PUENTE AUTO-SYNC RANKING FCR & AHT (Kestrel Telecom UNIT_A)", flush=True)
    print(f"  Destino VM : {VM_BASE_URL}", flush=True)
    print(f"  Auto-horas : {', '.join(AUTO_SCHEDULE_HOURS)}", flush=True)
    print("  Escuchando solicitudes del botón 'Actualizar Datos' en la web...", flush=True)
    print("=" * 72, flush=True)

    last_day = datetime.now().strftime("%Y-%m-%d")

    while True:
        try:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            hhmm = now.strftime("%H:%M")

            if today != last_day:
                _ran_today.clear()
                last_day = today

            # 1. Revisar si corresponde actualización automática programada
            for sched in AUTO_SCHEDULE_HOURS:
                if hhmm == sched and sched not in _ran_today:
                    _ran_today.add(sched)
                    print(f"\n[{now.strftime('%H:%M:%S')}] Actualización programada ({sched})...", flush=True)
                    try:
                        run_sync(source=f"Auto-Programado {sched}", upload=True)
                    except Exception as e:
                        print(f"[ERROR] Auto-sync falló: {e}", flush=True)

            # 2. Consultar si alguien presionó el botón en la web
            res = poll_vm()
            if res.get("should_sync"):
                who = res.get("requested_by") or "Operación Web"
                print(f"\n[{now.strftime('%H:%M:%S')}] Solicitud recibida desde la web por: {who}", flush=True)
                try:
                    run_sync(source=f"Web ({who})", upload=True)
                except Exception as e:
                    print(f"[ERROR] Sync web falló: {e}", flush=True)

        except Exception as e:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Esperando conexión con VM ({e})", flush=True)

        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()
