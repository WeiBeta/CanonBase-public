# 快速上手指南（Quickstart）

本指南帮助你在 5 分钟内跑通 CanonBase 开源示范库（`demo`），并接入本地或远程 MCP 客户端。

## 1. 环境准备

- Python `3.13+`
- [`uv`](https://docs.astral.sh/uv/) 包管理器

```bash
uv sync --dev
```

## 2. 初始化示范库并验证离线静态 Web

```bash
uv run python examples/demo-kb/seed_demo.py
```

该脚本会：
1. 在 `data/demo.db` 初始化 8 张核心表与 3 张 FTS5 中文索引表；
2. 写入 3 篇不同密级示范文档（含行内密级块与防脑补 `STUB`）、2 条带作用域参数、1 条反纠偏裁定、2 个受控只读资产镜像与因果依赖边；
3. 在 `dist/web/` 下分别为 `public`、`staff_ops`、`admin_full` 三个角色编译零 CDN 纯离线静态站点。

你也可以用 CLI 单独触发编译与 UTF-8 安全打包：

```bash
uv run canonbase compile --project demo --target web --zip
```

## 3. 生成本地 Token 并启动网关

```bash
# 1. 生成管理员与员工两枚随机 Token（明文仅打印一次，请妥善保存）
uv run canonbase token-gen --prefix cb_demo_admin
uv run canonbase token-gen --prefix cb_demo_staff
```

将 `configs/policies/tokens.example.yaml` 复制为 `configs/policies/tokens.local.yaml`（已被 `.gitignore` 忽略），填入上述 `token_sha256` 并将 `disabled: false`，然后启动网关：

```bash
uv run canonbase serve --host 127.0.0.1 --port 18765
```

验证健康检查接口：

```bash
curl http://127.0.0.1:18765/health
```

期望返回包含 `"block_remote_admin": true` 与 `"projects": ["demo"]`。

## 4. 接入多端 Agent Harness

- **Antigravity Desktop / IDE**：参考 [configs/harness/antigravity.mcp_config.example.json](../configs/harness/antigravity.mcp_config.example.json)，利用 `canonbase stdio-bridge --auto-start` 实现本机无感冷启动。
- **Codex CLI**：参考 [configs/harness/codex.config.example.toml](../configs/harness/codex.config.example.toml) 直连 Streamable HTTP。
- **Gemini CLI**：参考 [configs/harness/gemini-cli.settings.example.json](../configs/harness/gemini-cli.settings.example.json)。
- **远程只读办公客户端**：参考 [configs/harness/workbuddy.mcp_config.example.json](../configs/harness/workbuddy.mcp_config.example.json) 及配套写作技能 [configs/harness/skills/kb-copywriting/SKILL.md](../configs/harness/skills/kb-copywriting/SKILL.md)。

## 5. 新建你自己的业务线知识库（零代码）

只需 3 个 YAML 文件即可接入全新业务线，无需改一行 Python 代码：

1. 在 `configs/projects/<your_project>.yaml` 声明 `project_id`、`db_path`、`custom_dict_words`、`asset_roots` 及策略路径；
2. 在 `configs/policies/<your_project>-roles.yaml` 与 `<your_project>-linter.yaml` 配置角色白名单与防泄密正则规则；
3. 运行 `uv run canonbase init-project --config configs/projects/<your_project>.yaml` 初始化数据库并重启网关即可自动挂载 `/mcp/<your_project>`。

## 6. 备份与隔离恢复演练

```bash
# 创建一致性热备快照（不阻塞 WAL 读写）
uv run canonbase backup create --config configs/projects/demo.yaml --trigger manual

# 在隔离临时目录校验 SHA-256、外键与 PRAGMA integrity_check
uv run canonbase backup verify --snapshot backups/<生成的快照目录>
```
