# 局域网常驻化、灾备与跨公网零暴露中继部署指南

本指南覆盖两种生产形态：**局域网内自用/团队使用**，以及**无公网固定 IP 宿主机经 VPS WireGuard + `frp` 加密中继提供跨公网只读访问**。

---

## 一、Windows 宿主机常驻守护与每日热备

### 1. 本机常驻守护（零黑窗 `pythonw.exe`）

在管理员 PowerShell 7 中运行一键安装脚本（默认仅监听 `127.0.0.1:18765` 并开启远端写熔断）：

```powershell
pwsh -File configs/deploy/install-local-elevated.ps1 -WorkDir "C:\Dev\CanonBase" -BindHost "127.0.0.1" -Port 18765
```

若需向局域网同事开放直连，请将 `-BindHost` 设为 `0.0.0.0` 并配套执行防火墙白名单收敛（严禁向公网暴露）：

```powershell
pwsh -File configs/deploy/configure-firewall.ps1 -AllowedCidrs "192.168.1.0/24" -VpnCidrs "10.8.0.0/24"
```

### 2. 每日 SQLite Online Backup 热备与隔离复核

`install-local-elevated.ps1` 已自动注册每日定时任务 `CanonBaseDailyBackup`（默认每日 `11:30`，带错时补跑）：
- 通过 SQLite Online Backup API 热导出一致性快照，不阻塞 WAL 并发读写；
- 立即在隔离临时目录复核 `manifest.sha256`、`PRAGMA integrity_check` 与外键；
- 按 `-RetainDailyCount`（默认 14）滚动清理过期 `daily` 快照，**绝不触碰 `manual` / `baseline` 手动快照**。

手动立即演练：

```powershell
pwsh -File configs/deploy/daily-backup.ps1 -NoPrune
```

---

## 二、跨公网零暴露中继架构（WireGuard `/32` + `frp` TLS + Nginx）

```text
  [Remote Client (WireGuard AllowedIPs = 10.66.0.1/32)]
                 │ UDP 51820 (Encrypted WireGuard)
                 ▼
  [Cloud VPS]
     wg0 (10.66.0.1/24) ──► Nginx (listens ONLY on 10.66.0.1:18765)
                              ├─ Allow: /health, /mcp/<allowed>, /web/<allowed>/, /assets/<allowed>/
                              ├─ Inject: X-CanonBase-Ingress: remote-relay
                              └─ Block all other routes: 403 RELAY_ROUTE_BLOCKED
                                         │
                                         ▼ 127.0.0.1:18766 (frps proxyBindAddr=127.0.0.1)
                                   frps (TCP 7000, TLS forced)
                                         ▲
                                         │ Outbound TLS reverse tunnel (no home port forwarding)
  [Home / Office Host]             frpc (hidden task CanonBaseHomeTunnel)
                                         │
                                         ▼
                             CanonBase Gateway (127.0.0.1:18765, block_remote_admin=true)
```

### 核心安全设计

1. **零公网 HTTP 端口**：VPS 仅需放行 `UDP 51820`（WireGuard）与 `TCP 7000`（`frps` 强制 TLS + 36 位随机 Token）；Nginx 仅监听 `10.66.0.1:18765`。
2. **`proxyBindAddr = "127.0.0.1"`**：强制 `frps` 回源端口仅绑定 VPS 本地回环，杜绝绕过 Nginx 路由白名单直接访问其他项目。
3. **双保险写隔离**：即便有人意外在远端使用了管理员 Token，Nginx 注入的 `X-CanonBase-Ingress: remote-relay` 会触发宿主机网关 `block_remote_admin=true` 熔断返回 `403 REMOTE_WRITE_FORBIDDEN`。
4. **不抢网、不冲突本地代理**：成员端 WireGuard 仅配置 `AllowedIPs = 10.66.0.1/32` 且不写 DNS，普通上网、本地代理工具与知识库隧道完全和平并存。

### 部署步骤

#### 1. 在 Ubuntu / Debian VPS 上初始化中继

```bash
# 指定允许经中继暴露的项目 ID（多个以英文逗号分隔）
sudo ALLOWED_PROJECTS="demo" bash configs/deploy/vps-relay/setup-vps-relay.sh
```

在云安全组放行入站 `UDP 51820` 与 `TCP 7000`。

#### 2. 在宿主机配置并启动无窗 `frpc` 回源隧道

复制 `configs/deploy/home-tunnel/frpc.toml.example` 为 `configs/deploy/home-tunnel/frpc.local.toml`，填入 VPS 公网 IP 与 `/etc/canonbase-relay/frps.token` 中的密钥，再在管理员 PowerShell 7 中运行：

```powershell
pwsh -File configs/deploy/home-tunnel/install-frpc-tunnel.ps1 -StartNow
```

#### 3. 为远程成员签发独立 WireGuard 隧道配置

```bash
sudo bash configs/deploy/vps-relay/add-staff-peer.sh alice
```

将生成的 `/etc/canonbase-relay/peers/alice.conf` 交付给成员导入 WireGuard 客户端即可通过 `http://10.66.0.1:18765/mcp/demo` 与 `http://10.66.0.1:18765/web/demo/staff_ops/index.html` 安全访问。
