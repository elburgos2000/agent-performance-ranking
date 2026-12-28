import io
import json
import os
import sys
import time
import urllib.request
import urllib.error
import uuid
import warnings

import pandas as pd
import pyodbc

warnings.filterwarnings("ignore")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SQL_PATH = os.path.join(BASE_DIR, "sql", "query_ranking_fcr_aht.sql")
DATA_DIR = os.path.join(BASE_DIR, "data")
CSV_PATH = os.path.join(DATA_DIR, "ranking_diario.csv")

VM_BASE_URL = os.environ.get("RANKING_VM_URL", "http://127.0.0.1/ranking").rstrip("/")
BRIDGE_TOKEN = os.environ.get("RANKING_BRIDGE_TOKEN", "NC_RANKING_VDF_NLM_2026")

CONN_STRINGS = [
    "Driver={SQL Server};Server=127.0.0.1,5081;Database=Kestrel Telecom;Trusted_Connection=yes;",
    "Driver={ODBC Driver 17 for SQL Server};Server=127.0.0.1,5081;Database=Kestrel Telecom;Trusted_Connection=yes;TrustServerCertificate=yes;",
    "Driver={SQL Server};Server=TPCCP-DB08\\SCDOM;Database=Kestrel Telecom;Trusted_Connection=yes;",
]


def _post_json(url: str, payload: dict, timeout: int = 15):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _upload_multipart(url: str, fields: dict, file_field: str, filename: str, file_bytes: bytes, timeout: int = 60):
    boundary = f"----RankingBoundary{uuid.uuid4().hex}"
    parts = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))

    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: text/csv\r\n\r\n".encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def report_status(status: str, message: str, duration_sec: float = 0.0):
    try:
        _post_json(
            f"{VM_BASE_URL}/api/bridge/status",
            {
                "token": BRIDGE_TOKEN,
                "status": status,
                "message": message,
                "duration_sec": round(duration_sec, 1),
            },
        )
    except Exception as e:
        print(f"[WARN] No se pudo reportar estado a la VM: {e}", flush=True)


def extract_from_sql() -> pd.DataFrame:
    with open(SQL_PATH, "r", encoding="utf-8") as f:
        sql = f.read()

    last_err = None
    conn = None
    for cs in CONN_STRINGS:
        try:
            conn = pyodbc.connect(cs, timeout=30)
            break
        except Exception as e:
            last_err = e

    if conn is None:
        raise RuntimeError(f"No se pudo conectar a SQL Server: {last_err}")

    cursor = conn.cursor()
    try:
        cursor.execute(sql)
        data = None
        columns = None
        while True:
            if cursor.description is not None:
                columns = [c[0] for c in cursor.description]
                data = [list(r) for r in cursor.fetchall()]
                break
            if not cursor.nextset():
                break
        if data is None:
            raise RuntimeError("La consulta SQL no devolvió filas.")
        return pd.DataFrame(data, columns=columns)
    finally:
        cursor.close()
        conn.close()


def run_sync(source: str = "Ejecución Manual", upload: bool = True) -> dict:
    t0 = time.time()
    os.makedirs(DATA_DIR, exist_ok=True)
    print(f"[SYNC] Iniciando extracción SQL ({source})...", flush=True)
    if upload:
        report_status("running", f"Extrayendo datos desde SQL Server ({source})...")

    try:
        df = extract_from_sql()
        df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
        elapsed = time.time() - t0
        print(f"[SYNC] Extraídas {len(df):,} filas en {elapsed:.1f}s -> {CSV_PATH}", flush=True)

        if upload:
            with open(CSV_PATH, "rb") as f:
                csv_bytes = f.read()
            print(f"[SYNC] Subiendo CSV ({len(csv_bytes)/1024:.1f} KB) a {VM_BASE_URL}...", flush=True)
            resp = _upload_multipart(
                f"{VM_BASE_URL}/api/bridge/upload",
                fields={
                    "token": BRIDGE_TOKEN,
                    "duration_sec": f"{elapsed:.1f}",
                    "source": source,
                },
                file_field="file",
                filename="ranking_diario.csv",
                file_bytes=csv_bytes,
            )
            print(f"[SYNC] OK -> {resp}", flush=True)
            return resp
        return {"ok": True, "rows": len(df)}

    except Exception as e:
        elapsed = time.time() - t0
        print(f"[ERROR] Fallo en sincronización: {e}", flush=True)
        if upload:
            report_status("error", f"Error en extracción SQL: {str(e)[:220]}", duration_sec=elapsed)
        raise


if __name__ == "__main__":
    no_upload = "--local-only" in sys.argv
    src = "Ejecución Manual"
    for arg in sys.argv[1:]:
        if arg.startswith("--source="):
            src = arg.split("=", 1)[1]
    run_sync(source=src, upload=not no_upload)
