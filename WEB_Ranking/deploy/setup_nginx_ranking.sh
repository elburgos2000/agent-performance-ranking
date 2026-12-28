#!/usr/bin/env bash
set -euo pipefail

CONF="/etc/nginx/sites-available/default"
BACKUP="/etc/nginx/sites-available/default.bak.$(date +%Y%m%d_%H%M%S)"

sudo cp "$CONF" "$BACKUP"
echo "[OK] Respaldo creado en $BACKUP"

sudo python3 - <<'PY'
conf_path = "/etc/nginx/sites-available/default"
with open(conf_path, "r", encoding="utf-8") as f:
    text = f.read()

block = """
    location = /ranking {
        return 301 /ranking/;
    }

    location /ranking/ {
        proxy_pass http://127.0.0.1:8505/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 25M;
    }
"""

if "location /ranking/" in text:
    print("[INFO] El bloque /ranking/ ya existe en nginx.")
else:
    target = "    location / {"
    if target not in text:
        raise SystemExit("No se encontro 'location / {' en nginx config.")
    new_text = text.replace(target, block.lstrip("\n") + "\n" + target, 1)
    with open(conf_path, "w", encoding="utf-8") as f:
        f.write(new_text)
    print("[OK] Bloque /ranking/ insertado correctamente.")
PY

sudo nginx -t
sudo systemctl reload nginx
echo "[OK] Nginx validado y recargado sin afectar / ni /Kestrel Telecom/."
