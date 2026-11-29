<div align="center">

![大罗洞观（CanonBase）概念插画：暗石与古铜浑天观星仪悬于静谧黑石水池之上，中央晶核向两侧浮空玻璃简牍射出琥珀与青碧因果光丝](assets/hero.jpg)

# 大罗洞观 / CanonBase

**面向纯 Agent 协作的私有 SQLite 知识库、因果影响图与 FastMCP 网关底座——告别上下文爆炸、静默覆写与越权泄密。**

**简体中文** · [English](README.md) · [快速开始](docs/QUICKSTART.md) · [系统架构](docs/ARCHITECTURE.md) · [跨公网中继](docs/DEPLOY-RELAY.md) · [版本发布](https://github.com/WeiBeta/CanonBase-public/releases)

![许可：AGPL v3](https://img.shields.io/badge/License-AGPL_v3-6c63ff)
![Python 3.13+](https://img.shields.io/badge/Python-3.13+-14b8a6)
![FastMCP Streamable HTTP](https://img.shields.io/badge/FastMCP-Streamable_HTTP-d9a441)

</div>

## 为什么要做「大罗洞观」

团队知识库散落在 Markdown 目录、表格与 Word/PDF 成品里时，多 Agent 协作很快会踩进同一批坑：开局盲读全目录烧光上下文；改掉一个费率数字却漏改下游合同与 SOP；对外写稿不小心漏出内部底价，或者因为无权看某篇文档而自行脑补不存在的条款；多个会话并行写文件互相静默覆盖。

**大罗洞观（CanonBase）** 用极其轻量的 **每项目独立 SQLite（WAL + FTS5）+ 单常驻 FastMCP Streamable HTTP 网关** 把这些隐患从根上封死。零外部向量库、零云端绑定，基于 Python 3.13 + `uv` 在 Windows / Linux / macOS 本机直跑，外部成品目录全程物理只读。

## 这套底座给了你什么

| 常见翻车现场 | 大罗洞观的机械防线 |
| --- | --- |
| 开局盲读全库、上下文爆炸或中文搜不到 | 预算受控 `get_index_brief` + SQLite FTS5 搭配 `jieba` 搜索分词与项目自定义词典（中文二字专词与 `OPS-012` 连字符编号精准命中） |
| 改一个核心数字、下游漏改十处 | `cb_params` 强制非空 `scope` 与对外 `fallback_wording`，经 `cb_edges` 有向因果图一键 `trace_impact` 追踪上下游 |
| 机密混排泄密，或藏起文档后 Agent 瞎脑补 | 正文支持 `<!-- cb:roles=... -->...<!-- /cb -->` 行内密级块自动剥离（含搜索摘要零残留）+ 无权整篇返回明确 `🔒 STUB` 防脑补占位 |
| 传统检查只打软告警、违规稿件照样发出去 | 声明式 YAML 硬阻断 Linter，写前校验 + `lint_outgoing_draft` 出稿双轨拦截（命中任一 `blocker` 直接拒放） |
| 多 Agent 并行写冲突、改坏难回退 | 每项目异步写锁 + `expected_revision` 乐观锁 + `idempotency_key` 幂等键 + 唯一锚点 `patch_section` + 关键帧历史与一键 `rollback_revision` |
| 给远程同事开放访问时裸奔公网 HTTP 或泄露写权限 | 网关默认开启 `block_remote_admin=true`（非回环或带 `X-CanonBase-Ingress: remote-relay` 写角色直返 `403 REMOTE_WRITE_FORBIDDEN`）+ WireGuard `/32` & `frp` TLS 中继脚本 |
| 主写入物理机无法 24×7 开机值守 | 双模 `--node-mode replica_ro` 云端 24×7 只读副本：四元组版本握手、零停机原子切库、离线员工 `submit_handoff` 自动回流主库与防脑裂写纪元护栏 |
| 非技术员工装环境门槛高 / Gemini App PC 协议挑剔 | ~18 KB 免 Python 原生 Windows `canonbase-bridge.exe`（抗代理 + `bundle-staff` 一键交付包）+ Gemini 严格 Schema 净化、`ToolAnnotations` 与只读 Capability URL |

## 架构与隔离流转

```mermaid
flowchart LR
    L[本机多端 Agent<br/>Antigravity / Codex / Gemini CLI] -->|stdio-bridge / 回环 HTTP| GW
    R[远程只读办公端<br/>WireGuard /32] -->|VPS Nginx 注入 remote-relay 头| GW
    GW[FastMCP 单常驻网关<br/>127.0.0.1:18765] -->|Bearer SHA-256 + RBAC + 限流| RT[ProjectRuntime<br/>每项目异步写锁]
    RT --> DB[(SQLite WAL + FTS5<br/>8 张 cb_* 内核表 + 可选领域插件)]
    RT --> LINT[YAML 硬阻断 Linter<br/>与行内密级块剥离]
    RT --> WEB[零 CDN 离线静态 Web<br/>与 UTF-8 安全 ZIP 编译器]
```

- **协议层动态裁剪工具**：只读 Token 在 `tools/list` 里连写工具都看不见，强行调用返回 `TOOL_FORBIDDEN`，跨项目串库直接返 `403 PROJECT_MISMATCH`。
- **受控成品只读镜像**：纯 Python（`python-docx`、`openpyxl`、`pymupdf`）按 SHA-256 增量抽取纯文本镜像并支持 `frozen=1` 防篡改冻结锁。
- **不停机热备演练**：通过 SQLite Online Backup API 导出不可变快照并自动在隔离目录复核 `manifest.sha256` 与 `PRAGMA integrity_check`。

## 60 秒跑通开源示范库（`demo`）

```powershell
git clone https://github.com/WeiBeta/CanonBase-public.git
cd CanonBase-public
uv sync --dev

# 1. 一键初始化「星港运营示范库」并编译三级角色离线静态站点
uv run python examples/demo-kb/seed_demo.py

# 2. 运行代码规范与独立自动化测试套件
uv run ruff check .
uv run pytest -v

# 3. 生成本地 Bearer Token 并启动 FastMCP 网关
uv run canonbase token-gen --prefix cb_demo
# 复制 configs/policies/tokens.example.yaml 为 configs/policies/tokens.local.yaml 填入 token_sha256
uv run canonbase serve --host 127.0.0.1 --port 18765
```

跑完第 1 步后，用浏览器并排打开 `dist/web/demo-public/index.html` 与 `dist/web/demo-admin_full/index.html`，即可直观看到行内密级块剥离与防脑补 STUB 效果。多端接入与零代码新建业务线请见 [快速开始](docs/QUICKSTART.md)。

## 内置 18 个核心 MCP 工具

| 类别 | 工具列表 |
| --- | --- |
| **导读与检索** | `get_index_brief` · `search_knowledge` · `get_section` · `assemble_document` · `query_params` · `get_decisions` · `trace_impact` |
| **受控成品镜像** | `list_assets` · `get_asset_mirror`（支持分页通读） |
| **出稿合规门禁** | `lint_outgoing_draft` |
| **受控写入与回滚** | `patch_section` · `upsert_param` · `record_decision` · `link_edge` · `rollback_revision` |
| **异步提案交接** | `submit_handoff` · `list_handoff` · `approve_proposal` |

## 目录导航

| 路径 | 内容 |
| --- | --- |
| [`src/canonbase/`](src/canonbase/__init__.py) | 核心引擎（SQLite WAL/FTS5、局部 Patch、脱敏、热备、成品镜像）、YAML Linter、FastMCP 网关、`stdio-bridge`、离线静态站点编译器与 `CanonBasePlugin` 扩展协议 |
| [`configs/projects/`](configs/projects/demo.yaml) | 项目独立实例配置样例（`demo.yaml`，新业务线零代码接入） |
| [`configs/policies/`](configs/policies/demo-roles.yaml) | RBAC 角色白名单、声明式 YAML Linter 规则与 Token 哈希模板 |
| [`configs/harness/`](configs/harness/README.md) | Antigravity、Codex CLI、Gemini CLI 与远程只读客户端接入模板及五步写作技能 |
| [`configs/deploy/`](configs/deploy/README.md) | Windows 零黑窗常驻、每日热备、防火墙收敛、Caddy 内网 TLS、WireGuard `/32` + `frp` TLS 中继与 24×7 云端只读副本同步脚本 |
| [`tools/windows-bridge/`](tools/windows-bridge/README.md) | 零依赖 C# 源码与编译脚本，产出 ~18 KB 原生 Windows 桥接程序 `canonbase-bridge.exe` |
| [`examples/demo-kb/`](examples/demo-kb/seed_demo.py) | 开箱即用的「星港运营示范库」灌入脚本与只读示范资产 |
| [`docs/`](docs/QUICKSTART.md) | [快速开始](docs/QUICKSTART.md)、[系统架构](docs/ARCHITECTURE.md) 与 [局域网/跨公网中继部署](docs/DEPLOY-RELAY.md) |
| [`tests/`](tests/test_public_demo_e2e.py) | 独立存储、回滚、RBAC/Linter、10 并发乐观锁、热备与示范库端到端验收测试 |

## 公开版边界与贡献方式

`CanonBase-public` 由私有维护源的冻结 Git 提交经确定性流水线单向生成，附带独立内容校验清单（`PUBLIC-MANIFEST.json`）且不含任何私有历史记录；真实业务数据、私有插件、运行态数据库与本机密钥永不进入本仓库。

欢迎提交 Issue 或 Pull Request（请附最小已脱敏复现，并确认 `uv run ruff check . && uv run pytest -v` 全绿）。

## 开源协议

本项目采用 [GNU Affero General Public License v3.0 only（`AGPL-3.0-only`）](LICENSE) 许可协议。

*封面图（`assets/hero.jpg`）是为本项目生成的概念插画，用来呈现「大罗洞观」的因果透视意象，不是产品截图或性能证据。*
