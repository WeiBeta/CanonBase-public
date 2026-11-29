#!/usr/bin/env bash
# CanonBase Linux VPS WireGuard + frps TLS + Nginx 路由白名单一键中继部署脚本
# 架构：
#   1. WireGuard Hub (wg0 = 10.66.0.1/24, UDP 51820) —— 零公网 HTTP 端口
#   2. frps TLS 加密回源接收端 (TCP 7000 -> proxyBindAddr = 127.0.0.1:18766)
#   3. Nginx 仅监听 10.66.0.1:18765，仅放行 ALLOWED_PROJECTS 中的只读端点，
#      注入 X-CanonBase-Ingress: remote-relay 触发宿主机远端写权限阻断，其余路径返回 403。
# 用法示例：
#   sudo ALLOWED_PROJECTS="demo" bash setup-vps-relay.sh

set -euo pipefail

WG_IF="wg0"
WG_NET="10.66.0.1/24"
WG_IP="10.66.0.1"
WG_PORT="${WG_PORT:-51820}"
FRPS_PORT="${FRPS_PORT:-7000}"
TUNNEL_LOCAL_PORT="${TUNNEL_LOCAL_PORT:-18766}"
RELAY_HTTP_PORT="${RELAY_HTTP_PORT:-18765}"
FRP_VER="${FRP_VER:-0.61.1}"
ALLOWED_PROJECTS="${ALLOWED_PROJECTS:-demo}"
BASE_DIR="/etc/canonbase-relay"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "[ERROR] 请使用 sudo bash setup-vps-relay.sh 运行" >&2
  exit 1
fi

echo "=== [1/6] 端口冲突预检 ==="
for p in "$FRPS_PORT" "$TUNNEL_LOCAL_PORT"; do
  if ss -tlnp | grep -qE ":${p}\b" && ! systemctl is-active --quiet canonbase-frps 2>/dev/null; then
    echo "[ERROR] TCP 端口 ${p} 已被其他进程占用，中止！" >&2
    exit 2
  fi
done
if ss -ulnp | grep -qE ":${WG_PORT}\b" && ! ip link show "$WG_IF" >/dev/null 2>&1; then
  echo "[ERROR] UDP 端口 ${WG_PORT} 已被其他进程占用！" >&2
  exit 2
fi

echo "=== [2/6] 安装 WireGuard 与 Nginx ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -qq
apt-get install -y -qq wireguard wireguard-tools nginx curl tar ca-certificates

mkdir -p "$BASE_DIR/peers"
chmod 700 "$BASE_DIR"

echo "=== [3/6] 配置 WireGuard Hub (${WG_IF} = ${WG_NET}, UDP ${WG_PORT}) ==="
if [[ ! -f "$BASE_DIR/wg_server.key" ]]; then
  umask 077
  wg genkey | tee "$BASE_DIR/wg_server.key" | wg pubkey > "$BASE_DIR/wg_server.pub"
fi
WG_PRIV="$(cat "$BASE_DIR/wg_server.key")"
WG_PUB="$(cat "$BASE_DIR/wg_server.pub")"

if [[ ! -f "/etc/wireguard/${WG_IF}.conf" ]]; then
  umask 077
  cat > "/etc/wireguard/${WG_IF}.conf" <<EOF
[Interface]
Address = ${WG_NET}
ListenPort = ${WG_PORT}
PrivateKey = ${WG_PRIV}
SaveConfig = false
EOF
fi
chmod 600 "/etc/wireguard/${WG_IF}.conf"
systemctl enable "wg-quick@${WG_IF}" >/dev/null 2>&1 || true
if ! ip link show "$WG_IF" >/dev/null 2>&1; then
  wg-quick up "$WG_IF"
fi

echo "=== [4/6] 安装并启动 frps (${FRP_VER}, TCP ${FRPS_PORT}, 强制 TLS) ==="
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64) FRP_ARCH="amd64" ;;
  aarch64|arm64) FRP_ARCH="arm64" ;;
  *) echo "[ERROR] 不支持的架构: $ARCH" >&2; exit 3 ;;
esac

if [[ ! -x "/usr/local/bin/frps" ]]; then
  TMPD="$(mktemp -d)"
  trap 'rm -rf "$TMPD"' EXIT
  TARBALL="frp_${FRP_VER}_linux_${FRP_ARCH}.tar.gz"
  DOWNLOAD_URL="${FRP_DOWNLOAD_URL:-https://github.com/fatedier/frp/releases/download/v${FRP_VER}/${TARBALL}}"
  echo "正在下载 frp: ${DOWNLOAD_URL}"
  if ! curl -fsSL --connect-timeout 10 --max-time 60 -o "${TMPD}/${TARBALL}" "$DOWNLOAD_URL"; then
    echo "[ERROR] 无法下载 ${TARBALL}，可通过 FRP_DOWNLOAD_URL 指定镜像或手动上传 /usr/local/bin/frps 后重试。" >&2
    exit 4
  fi
  tar -xzf "${TMPD}/${TARBALL}" -C "$TMPD"
  install -m 755 "${TMPD}/frp_${FRP_VER}_linux_${FRP_ARCH}/frps" /usr/local/bin/frps
fi

if [[ ! -f "$BASE_DIR/frps.token" ]]; then
  umask 077
  head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 36 > "$BASE_DIR/frps.token"
fi
FRPS_TOKEN="$(cat "$BASE_DIR/frps.token")"

cat > "$BASE_DIR/frps.toml" <<EOF
bindAddr = "0.0.0.0"
bindPort = ${FRPS_PORT}
# 强制隧道映射端口仅监听 VPS 回环 127.0.0.1，绝不绕过 Nginx 暴露至公网
proxyBindAddr = "127.0.0.1"
auth.method = "token"
auth.token = "${FRPS_TOKEN}"
transport.tls.force = true
allowPorts = [
  { single = ${TUNNEL_LOCAL_PORT} }
]
EOF
chmod 600 "$BASE_DIR/frps.toml"

cat > /etc/systemd/system/canonbase-frps.service <<EOF
[Unit]
Description=CanonBase FRP TLS Reverse Tunnel Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/frps -c ${BASE_DIR}/frps.toml
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now canonbase-frps.service
systemctl restart canonbase-frps.service

echo "=== [5/6] 配置 Nginx（仅监听 ${WG_IP}:${RELAY_HTTP_PORT}，白名单项目: ${ALLOWED_PROJECTS}） ==="
LOC_BLOCKS=""
IFS=',' read -ra PROJ_ARR <<< "$ALLOWED_PROJECTS"
for raw_proj in "${PROJ_ARR[@]}"; do
  proj="$(echo "$raw_proj" | tr -d '[:space:]')"
  if [[ -z "$proj" || ! "$proj" =~ ^[A-Za-z0-9_-]+$ ]]; then
    echo "[ERROR] 非法项目名: ${raw_proj}" >&2
    exit 5
  fi
  LOC_BLOCKS="${LOC_BLOCKS}
    location ^~ /mcp/${proj} {
        proxy_pass http://127.0.0.1:${TUNNEL_LOCAL_PORT};
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 120s;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-CanonBase-Ingress \"remote-relay\";
    }

    location ^~ /web/${proj}/ {
        proxy_pass http://127.0.0.1:${TUNNEL_LOCAL_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-CanonBase-Ingress \"remote-relay\";
    }

    location ^~ /assets/${proj}/ {
        proxy_pass http://127.0.0.1:${TUNNEL_LOCAL_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-CanonBase-Ingress \"remote-relay\";
    }
"
done

cat > /etc/nginx/sites-available/canonbase-wg-relay <<EOF
server {
    listen ${WG_IP}:${RELAY_HTTP_PORT};
    server_name _;

    client_max_body_size 16m;

    location = /health {
        proxy_pass http://127.0.0.1:${TUNNEL_LOCAL_PORT}/health;
        proxy_set_header Host \$host;
    }
${LOC_BLOCKS}
    # 物理拦截一切未在白名单中的项目与路径
    location / {
        default_type application/json;
        return 403 '{"error":"RELAY_ROUTE_BLOCKED","message":"远端中继仅开放白名单项目只读端点"}';
    }
}
EOF

ln -sf /etc/nginx/sites-available/canonbase-wg-relay /etc/nginx/sites-enabled/canonbase-wg-relay
mkdir -p /etc/systemd/system/nginx.service.d
cat > /etc/systemd/system/nginx.service.d/after-wg0.conf <<EOF
[Unit]
After=wg-quick@${WG_IF}.service
Wants=wg-quick@${WG_IF}.service
EOF
systemctl daemon-reload
nginx -t
systemctl enable --now nginx
systemctl reload nginx

echo "=== [6/6] 若本机启用 ufw 则仅放行 WireGuard/FRP 端口 ==="
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw allow "${WG_PORT}/udp" comment "CanonBase WireGuard" >/dev/null
  ufw allow "${FRPS_PORT}/tcp" comment "CanonBase FRPS TLS" >/dev/null
  ufw allow in on "${WG_IF}" to "${WG_IP}" port "${RELAY_HTTP_PORT}" proto tcp comment "CanonBase WG Relay HTTP" >/dev/null
fi

PUBLIC_IP="${VPS_PUBLIC_IP:-$(
  curl -fsS --connect-timeout 5 https://4.ipw.cn 2>/dev/null \
  || curl -fsS --connect-timeout 5 https://api.ipify.org 2>/dev/null \
  || hostname -I | awk '{print $1}'
)}"
echo "${PUBLIC_IP}" > "$BASE_DIR/public_ip.txt"
echo "${ALLOWED_PROJECTS}" > "$BASE_DIR/allowed_projects.txt"

echo ""
echo "================================================================"
echo "[CanonBase VPS Relay 部署完成]"
echo "  VPS Public IP    : ${PUBLIC_IP}"
echo "  WireGuard Hub    : ${WG_IP}/24  (UDP ${WG_PORT})"
echo "  WG Server PubKey : ${WG_PUB}"
echo "  FRPS TLS Port    : TCP ${FRPS_PORT} (Token 位于 ${BASE_DIR}/frps.token)"
echo "  Allowed Projects : ${ALLOWED_PROJECTS}"
echo "----------------------------------------------------------------"
echo "请在云安全组放行入站：UDP ${WG_PORT} 与 TCP ${FRPS_PORT}"
echo "新增成员配置命令：sudo bash add-staff-peer.sh <peer_name>"
echo "================================================================"
