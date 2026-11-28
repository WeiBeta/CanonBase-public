# CanonBase 系统架构（Architecture）

## 1. 总体拓扑

```text
  Antigravity / Codex / Gemini CLI               Remote Read-Only Agents
         (Local stdio-bridge / HTTP)            (WireGuard /32 -> VPS Nginx)
                    │                                       │
                    ▼                                       ▼ X-CanonBase-Ingress: remote-relay
        ┌──────────────────────────────────────────────────────────┐
        │     FastMCP Streamable HTTP Gateway (127.0.0.1:18765)    │
        │  - Path isolation: /mcp/{project_id}                     │
        │  - Bearer SHA-256 auth + per-role token bucket rate limit│
        │  - Remote write circuit breaker (block_remote_admin=True)│
        │  - Sanitized JSONL audit log (zero plaintext tokens)     │
        │  - Authenticated /web/{project}/{role}/ & /assets/       │
        └────────────┬────────────────────────────┬────────────────┘
                     │                            │
                     ▼                            ▼
        ┌─────────────────────────┐  ┌─────────────────────────────┐
        │ ProjectRuntime (demo)   │  │ ProjectRuntime (<project_n>)│
        │ - Per-project AsyncLock │  │ - Optional CanonBasePlugin  │
        │ - RBAC & Inline Redact  │  │   (custom domain tables,    │
        │ - YAML Hard-Block Lint  │  │    validators & MCP tools)  │
        │ - data/demo.db (WAL)    │  │ - data/<project_n>.db (WAL) │
        └─────────────────────────┘  └─────────────────────────────┘
```

## 2. 八张核心表与三张 FTS5 中文索引表

每个项目独立持有 1 个 SQLite 文件（强制开启 `PRAGMA journal_mode=WAL`、`PRAGMA foreign_keys=ON`、`PRAGMA busy_timeout=5000`），底层通过 `CanonRepository` Protocol（`src/canonbase/core/repository.py`）隔离方言以保留未来升维 PostgreSQL 的扩展口：

| 表名 | 职责 |
|---|---|
| `cb_documents` | 文档元数据、分区（`zone`）、角色白名单（`allowed_roles`）与防脑补 `stub_summary` |
| `cb_sections` | 章节正文、版本号 `revision`、`body_segmented`（`jieba` 搜索分词影子列）与内容哈希 |
| `cb_params` | 结构化参数库：强制非空 `scope`、对外 `fallback_wording`、`unbound` 禁带值硬约束 |
| `cb_decisions` | 架构裁定、反纠偏台账与待办记录（同 `target_ref` 至多一条生效 `ruling`） |
| `cb_edges` | 有向因果图（`param` / `section` / `document` / `asset` / `entity` 双向 `trace_impact`） |
| `cb_assets` | 外部物理只读目录成品索引、SHA-256、`frozen` 防篡改锁与纯 Python 文本镜像 |
| `cb_revisions` | 全量审计流水、`idempotency_key` 幂等去重表、关键帧快照与 `rollback_revision` 依据 |
| `cb_handoff_queue` | 跨角色/跨 Agent 异步提案交接队列（`submit_handoff` → `approve_proposal`） |

配套触发器自动维护 `cb_sections_fts`、`cb_params_fts`、`cb_assets_fts` 三张 FTS5 虚表，配合 `jieba.cut_for_search` + 项目自定义词典，保证中文二字专词与编号精确命中。

## 3. 安全与脱敏防线

1. **双层权限门禁**：HTTP 中间件校验 Token 哈希、项目归属（跨项目访问返回 `403 PROJECT_MISMATCH`）与令牌桶限流；MCP 协议层按角色裁剪 `tools/list` 并在调用前做 `TOOL_FORBIDDEN` 二次拦截。
2. **行内密级块剥离（`core/redaction.py`）**：正文支持 `<!-- cb:roles=role_a,role_b -->...<!-- /cb -->`；高权限角色看到剥离注释后的完整原文，低权限角色自动裁去敏感块且搜索摘要绝不泄露。
3. **写前 + 出稿双轨 Linter（`linter/engine.py`）**：自动阻断 `{{ ... }}` 交流批注、公开稿 `【待定】` 占位符以及项目自定义 YAML 违禁正则。
4. **远端写熔断**：只要客户端来自非回环地址或携带中继注入头 `X-CanonBase-Ingress: remote-relay`，任何包含写权限的角色一律拒绝执行（`403 REMOTE_WRITE_FORBIDDEN`）。

## 4. 同库领域扩展插件协议（`CanonBasePlugin`）

普通商业/文档知识库完全零代码开箱即用；若某业务线需要强类型领域子表（如数值模型、生产链、工程契约表）与写前不变量校验，可实现 `src/canonbase/plugins/base.py` 中的 `CanonBasePlugin` 协议并注册至 `src/canonbase/plugins/loader.py`：

- `register_schema(repo)`：在同项目 `.db` 内创建扩展表；
- `get_validator_hooks(repo)`：挂载写前领域不变量钩子；
- `get_custom_dict_words()`：向 `jieba` 注入领域词典；
- `register_mcp_tools(mcp, runtime, require_actor, guard)`：向该项目专属 FastMCP 实例动态追加领域工具；
- 可选 `on_param_upserted(repo, saved_param)`：参数落库后的单源同步钩子。
