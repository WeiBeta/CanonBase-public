#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# CanonBase 24x7 Cloud Read-Only Replica (replica_ro) Deployment Script for Ubuntu/Debian VPS
# - Runs CanonBase in `--node-mode replica_ro` on 127.0.0.1:18767 (SQLite physical ?mode=ro)
# - Serves remote read-only MCP / static Web / assets over WireGuard private IP (10.66.0.1:18765) 24x7
# - Exposes /internal/sync/<project>/ ONLY on WireGuard private IP for primary handshake & push
# - Disables Nginx access_log on /mcp/<project>/cap/ so Capability URL secrets never hit disk logs

set -euo pipefail

APP_DIR="${APP_DIR:-/opt/canonbase-replica}"
ALLOWED_PROJECT="${ALLOWED_PROJECT:-demo}"
WG_IP="${WG_IP:-10.66.0.1}"
RELAY_HTTP_PORT="${RELAY_HTTP_PORT:-18765}"
REPLICA_PORT="${REPLICA_PORT:-18767}"
BASE_DIR="/etc/canonbase-relay"
SERVICE_USER="${SERVICE_USER:-canonbase}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "[ERROR] Run as root: sudo ALLOWED_PROJECT=demo bash setup-vps-replica.sh" >&2
  exit 1
fi

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
fi

if [[ ! -f "$APP_DIR/pyproject.toml" ]]; then
  echo "[ERROR] ${APP_DIR}/pyproject.toml not found. Clone or copy CanonBase into ${APP_DIR} first." >&2
  exit 2
fi

mkdir -p "$BASE_DIR" "$APP_DIR/configs/projects-replica" "$APP_DIR/data/replicas" "$APP_DIR/dist/web"
if [[ -f "$APP_DIR/configs/projects/${ALLOWED_PROJECT}.yaml" ]]; then
  cp -f "$APP_DIR/configs/projects/${ALLOWED_PROJECT}.yaml" "$APP_DIR/configs/projects-replica/${ALLOWED_PROJECT}.yaml"
fi

if [[ ! -f "$BASE_DIR/sync.env" ]]; then
  umask 077
  SYNC_TOKEN="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  echo "CANONBASE_SYNC_TOKEN=${SYNC_TOKEN}" > "$BASE_DIR/sync.env"
fi
chmod 640 "$BASE_DIR/sync.env"
chown root:"$SERVICE_USER" "$BASE_DIR/sync.env"

cd "$APP_DIR"
export UV_PYTHON_INSTALL_DIR="${APP_DIR}/.uv-python"
mkdir -p "$UV_PYTHON_INSTALL_DIR"
uv sync --no-dev --python "${PYTHON_VER:-3.13}"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "$UV_PYTHON_INSTALL_DIR" "$APP_DIR/.venv" "$APP_DIR/data" "$APP_DIR/dist" "$APP_DIR/configs/projects-replica"

cat > /etc/systemd/system/canonbase-replica.service <<EOF
[Unit]
Description=CanonBase 24x7 Cloud Read-Only Replica Gateway (${ALLOWED_PROJECT})
After=network-online.target wg-quick@wg0.service
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
Group=${SERVICE_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${BASE_DIR}/sync.env
ExecStart=${APP_DIR}/.venv/bin/canonbase serve \\
  --projects-dir ${APP_DIR}/configs/projects-replica \\
  --tokens ${APP_DIR}/configs/policies/tokens.local.yaml \\
  --web-dir ${APP_DIR}/dist/web \\
  --replica-dir ${APP_DIR}/data/replicas \\
  --audit-log ${APP_DIR}/data/replica.audit.jsonl \\
  --host 127.0.0.1 \\
  --port ${REPLICA_PORT} \\
  --node-id cloud-replica \\
  --node-mode replica_ro
Restart=always
RestartSec=3s
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now canonbase-replica.service
systemctl restart canonbase-replica.service

cat > /etc/nginx/sites-available/canonbase-wg-relay <<EOF
server {
    listen ${WG_IP}:${RELAY_HTTP_PORT};
    server_name _;

    client_max_body_size 64m;

    location = /health {
        proxy_pass http://127.0.0.1:${REPLICA_PORT}/health;
        proxy_set_header Host \$host;
    }

    location ^~ /internal/sync/${ALLOWED_PROJECT}/ {
        proxy_pass http://127.0.0.1:${REPLICA_PORT};
        proxy_http_version 1.1;
        proxy_request_buffering off;
        proxy_read_timeout 180s;
        proxy_set_header Host \$host;
    }

    location ^~ /mcp/${ALLOWED_PROJECT}/cap/ {
        access_log off;
        proxy_pass http://127.0.0.1:${REPLICA_PORT};
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 120s;
        proxy_set_header Host \$host;
        proxy_set_header X-CanonBase-Ingress "remote-relay";
    }

    location ^~ /mcp/${ALLOWED_PROJECT} {
        proxy_pass http://127.0.0.1:${REPLICA_PORT};
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 120s;
        proxy_set_header Host \$host;
        proxy_set_header X-CanonBase-Ingress "remote-relay";
    }

    location ^~ /web/${ALLOWED_PROJECT}/ {
        proxy_pass http://127.0.0.1:${REPLICA_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-CanonBase-Ingress "remote-relay";
    }

    location ^~ /assets/${ALLOWED_PROJECT}/ {
        proxy_pass http://127.0.0.1:${REPLICA_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-CanonBase-Ingress "remote-relay";
    }

    location / {
        default_type application/json;
        return 403 '{"error":"RELAY_ROUTE_BLOCKED","message":"Cloud replica exposes only allowlisted read-only routes"}';
    }
}
EOF

ln -sf /etc/nginx/sites-available/canonbase-wg-relay /etc/nginx/sites-enabled/canonbase-wg-relay
nginx -t
systemctl reload nginx

if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw allow in on wg0 to "${WG_IP}" port "${RELAY_HTTP_PORT}" proto tcp comment "CanonBase WG Relay HTTP" >/dev/null
fi

echo "[OK] CanonBase cloud replica (${ALLOWED_PROJECT}) active on http://${WG_IP}:${RELAY_HTTP_PORT}/mcp/${ALLOWED_PROJECT}"
