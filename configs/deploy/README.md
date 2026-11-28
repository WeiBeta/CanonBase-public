# 私有化部署、局域网守护与跨公网加密中继模板（`configs/deploy/`）

本目录提供 Windows 宿主机常驻化、局域网访问收敛、每日热备与跨公网零暴露 WireGuard + `frp` 中继的开箱模板，遵循以下安全原则：

1. **零公网裸奔 HTTP 端口**：网关默认仅监听回环 `127.0.0.1:18765`；跨公网访问通过 WireGuard `/32` 精准分流 + `frp` 强制 TLS 回源实现。
2. **远端写权限物理熔断**：网关默认开启 `block_remote_admin=true`，任何来自非回环或携带 `X-CanonBase-Ingress: remote-relay` 的写权限角色请求均直接返回 `403 REMOTE_WRITE_FORBIDDEN`。
3. **每日 SQLite Online Backup 热备**：工作时段热备不阻塞 WAL 读写，备后立即在隔离临时目录验签与复核完整性。

| 文件 | 用途 |
|---|---|
| `register-service-task.ps1` | 注册 Windows 任务计划零黑窗守护任务（`pythonw.exe`） |
| `daily-backup.ps1` | 全项目每日 SQLite Online Backup 热备、隔离复核与滚动清理 |
| `install-local-elevated.ps1` | 一次性管理员提权安装本机常驻网关与每日热备任务 |
| `configure-firewall.ps1` | Windows 防火墙入站规则收敛至指定局域网/VPN CIDR |
| `Caddyfile.example` / `docker-compose.caddy.yml` | 内网自签 TLS 反向代理可选模板 |
| `home-tunnel/frpc.toml.example` / `install-frpc-tunnel.ps1` | 宿主机无窗 `frpc` TLS 回源隧道模板 |
| `vps-relay/setup-vps-relay.sh` / `add-staff-peer.sh` | Linux VPS WireGuard Hub + `frps` + Nginx 路由白名单一键脚本 |

详细步骤请参阅 [docs/DEPLOY-RELAY.md](../../docs/DEPLOY-RELAY.md)。
