# VPS 加密中继部署脚本（WireGuard `/32` + `frps` TLS + Nginx 路由白名单）

本目录提供跨公网零暴露中继节点（Ubuntu / Debian Linux VPS）一键部署与客户端发证脚本：

- `setup-vps-relay.sh`：
  1. 初始化 WireGuard Hub（`wg0 = 10.66.0.1/24`，`UDP 51820`），零公网 HTTP 端口；
  2. 安装 `frps`（`TCP 7000`，强制 TLS，`proxyBindAddr = "127.0.0.1"` 确保隧道端口绝不绕过 Nginx 暴露至公网）；
  3. 配置 Nginx 仅监听 `10.66.0.1:18765`，按 `ALLOWED_PROJECTS`（默认 `demo`）精确放行 `/mcp/<project>`、`/web/<project>/`、`/assets/<project>/` 与 `/health`，注入 `X-CanonBase-Ingress: remote-relay` 触发宿主机网关远端写权限熔断，其他路径统一返回 `403 RELAY_ROUTE_BLOCKED`。
- `add-staff-peer.sh <peer_name> [ip_last_octet]`：
  - 为每位远程成员签发独立 WireGuard 密钥与预共享密钥（PSK），`AllowedIPs = 10.66.0.1/32` 且不劫持 DNS，与日常上网及本地代理工具完全和平并存。

完整拓扑与排错指南见 [docs/DEPLOY-RELAY.md](../../../docs/DEPLOY-RELAY.md)。
