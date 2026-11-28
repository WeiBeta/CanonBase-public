#!/usr/bin/env bash
# 为远程成员一键生成 WireGuard 精准单 IP 分流配置（AllowedIPs = 10.66.0.1/32，不劫持 DNS）
# 确保成员电脑的日常上网、系统代理工具与 CanonBase MCP 隧道完全和平并存。

set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "[ERROR] 请使用 sudo bash add-staff-peer.sh <peer_name> [ip_last_octet] 运行" >&2
  exit 1
fi

PEER_NAME="${1:-}"
CUSTOM_OCTET="${2:-}"
if [[ -z "$PEER_NAME" || ! "$PEER_NAME" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "用法: sudo bash add-staff-peer.sh <成员标识(字母/数字/_/-)> [可选IP末段10..250]" >&2
  exit 1
fi

BASE_DIR="/etc/canonbase-relay"
PEERS_DIR="${BASE_DIR}/peers"
WG_CONF="/etc/wireguard/wg0.conf"
WG_PORT="${WG_PORT:-51820}"
DEFAULT_PROJECT="${PROJECT_ID:-$(cut -d',' -f1 "$BASE_DIR/allowed_projects.txt" 2>/dev/null || echo demo)}"

if [[ ! -f "$BASE_DIR/wg_server.pub" || ! -f "$WG_CONF" ]]; then
  echo "[ERROR] 请先运行 setup-vps-relay.sh 初始化 WireGuard Hub" >&2
  exit 1
fi

SERVER_PUB="$(cat "$BASE_DIR/wg_server.pub")"
PUBLIC_IP="${VPS_PUBLIC_IP:-$(cat "$BASE_DIR/public_ip.txt" 2>/dev/null || curl -fsS --connect-timeout 5 https://api.ipify.org)}"

OUT_CONF="${PEERS_DIR}/${PEER_NAME}.conf"
if [[ -f "$OUT_CONF" ]]; then
  echo "[INFO] 成员 '${PEER_NAME}' 配置已存在: ${OUT_CONF}"
  cat "$OUT_CONF"
  exit 0
fi

if [[ -n "$CUSTOM_OCTET" ]]; then
  OCTET="$CUSTOM_OCTET"
else
  OCTET=10
  while grep -qE "10\.66\.0\.${OCTET}/32" "$WG_CONF"; do
    OCTET=$((OCTET + 1))
    if [[ "$OCTET" -gt 250 ]]; then
      echo "[ERROR] 10.66.0.10..250 已分配完" >&2
      exit 2
    fi
  done
fi

CLIENT_IP="10.66.0.${OCTET}"
umask 077
CLIENT_PRIV="$(wg genkey)"
CLIENT_PUB="$(printf '%s' "$CLIENT_PRIV" | wg pubkey)"
PSK="$(wg genpsk)"

cat >> "$WG_CONF" <<EOF

# Peer: ${PEER_NAME} (${CLIENT_IP})
[Peer]
PublicKey = ${CLIENT_PUB}
PresharedKey = ${PSK}
AllowedIPs = ${CLIENT_IP}/32
EOF

wg syncconf wg0 <(wg-quick strip wg0)

cat > "$OUT_CONF" <<EOF
# CanonBase 专属加密隧道（成员：${PEER_NAME}）
# 安全说明：仅访问 10.66.0.1 时走本隧道，不影响日常上网或代理工具；无 DNS 劫持。
[Interface]
PrivateKey = ${CLIENT_PRIV}
Address = ${CLIENT_IP}/32

[Peer]
PublicKey = ${SERVER_PUB}
PresharedKey = ${PSK}
Endpoint = ${PUBLIC_IP}:${WG_PORT}
AllowedIPs = 10.66.0.1/32
PersistentKeepalive = 25
EOF
chmod 600 "$OUT_CONF"

echo "================================================================"
echo "[已生成成员 WireGuard 配置文件] ${OUT_CONF}"
echo "  分配隧道 IP : ${CLIENT_IP}/32"
echo "  MCP 端点    : http://10.66.0.1:18765/mcp/${DEFAULT_PROJECT}"
echo "  静态网页入口: http://10.66.0.1:18765/web/${DEFAULT_PROJECT}/staff_ops/index.html"
echo "================================================================"
cat "$OUT_CONF"
