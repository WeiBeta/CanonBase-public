# 多端 Agent Harness 接入模板说明

CanonBase 采用「**单常驻 FastMCP Streamable HTTP 网关 + 路径级项目隔离（`/mcp/{project_id}`）+ Bearer Token 哈希鉴权**」架构，一套网关同时服务多种 Agent 客户端：

| 模板文件 | 目标客户端 | 接入协议 | 推荐角色 |
|---|---|---|---|
| `antigravity.mcp_config.example.json` | Antigravity Desktop / IDE | `canonbase stdio-bridge`（自动冷启动本机网关） | `admin_full` |
| `codex.config.example.toml` | OpenAI Codex CLI | Streamable HTTP 直连或 `stdio-bridge` | `admin_full` / `staff_ops` |
| `gemini-cli.settings.example.json` | Gemini CLI | `stdio-bridge` | `admin_full` |
| `workbuddy.mcp_config.example.json` | 远程办公 / 只读写作客户端 | WireGuard 内网 HTTP（`http://10.66.0.1:18765/mcp/demo`） | `staff_ops` / `public` |
| `skills/kb-copywriting/SKILL.md` | 任意写作 Agent | 五步查库写作 + `lint_outgoing_draft` 机械硬检 | `staff_ops` / `admin_full` |

## 接入前准备

1. 生成专属随机 Token 与 64 位 SHA-256 哈希：
   ```bash
   uv run canonbase token-gen --prefix cb_demo
   ```
2. 复制 `configs/policies/tokens.example.yaml` 为 `configs/policies/tokens.local.yaml`，登记返回的 `token_sha256`（勿登记明文）并将 `disabled` 设为 `false`。
3. 将对应模板复制到客户端配置路径，将 `REPLACE_WITH_RAW_TOKEN` 替换为一次性明文 Token。
