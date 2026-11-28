# 配置目录说明（`configs/`）

本目录仅存放可公开的**配置模板与策略样例**，严禁提交任何真实明文 Token、私钥、生产连接串或真实主机 IP。

- `projects/`：各业务线独立 SQLite 实例与分词/资产根配置模板（示范库：`demo.yaml`）。
- `policies/`：RBAC 角色与工具白名单（`*-roles.yaml`）、声明式违禁词规则（`*-linter.yaml`）与 Token 哈希登记模板（`tokens.example.yaml`）。实际运行请复制为 `tokens.local.yaml`（已被 `.gitignore` 忽略）。
- `harness/`：Antigravity、Codex CLI、Gemini CLI 与远程只读 MCP 客户端的接入配置模板及配套写作技能。
- `deploy/`：本机常驻守护、局域网防火墙收敛、每日 SQLite Online Backup 热备、内网 Caddy TLS 反代与 WireGuard + `frp` 跨公网加密中继模板。
