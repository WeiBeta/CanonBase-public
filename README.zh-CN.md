<div align="center">

# 大罗洞观 / CanonBase

[English](README.md) · **简体中文**　|　[快速上手](docs/QUICKSTART.md) · [系统架构](docs/ARCHITECTURE.md) · [跨公网中继部署](docs/DEPLOY-RELAY.md) · [AGPL-3.0-only](LICENSE)

*面向纯 Agent 运作、私有化部署、可横向复用于多业务线的统一知识库与因果洞察底座。*

</div>

---

## 为什么做「大罗洞观」？

传统团队知识库往往散落在 Markdown 文件夹、Excel 表格与 Word/PDF 成品中。当多个 AI Agent 协作维护和消费这些知识时，很快会撞上五堵墙：

1. **上下文爆炸与盲目通读**：开局通读全库不仅烧 Token，还极易遗漏关键边界。
2. **改一处漏十处**：改掉一个核心费率或规则数字，却找不到下游有哪些章节、合同和静态页面依赖它。
3. **机密混排与 Agent 脑补**：对外或普通岗位 Agent 看到不该看的内部数字会泄密；完全藏起文档不给提示，Agent 又会自行“脑补”不存在的规则。
4. **多端并发覆写**：多个 Agent 或会话同时写文件导致静默覆盖，且缺乏原子回滚。
5. **跨公网暴露风险**：为了给远程同事用而裸奔公网 HTTP 端口，极易被扫库或越权写入。

**大罗洞观（CanonBase）** 用极其轻量的 **每项目独立 SQLite（WAL + FTS5）+ 单常驻 FastMCP Streamable HTTP 网关** 一次解决上述痛点：

- **开局预算受控热启动**：`get_index_brief` 严格按字符上限输出全局导读与最新变更，彻底告别全库盲读。
- **中文二字词 + 编号精准检索**：SQLite FTS5 搭配 `jieba` 搜索分词影子列与项目自定义词典，二字中文专词与带连字符编号 100% 命中，零重型向量库依赖。
- **带作用域参数库 + 因果影响图**：任何参数必须声明非空 `scope`（可选对外安全兜底文案 `fallback_wording`），并通过 `cb_edges` 串联参数 → 章节 → 成品资产，改数前先 `trace_impact` 一眼看穿下游受影响面。
- **多级 RBAC + 行内密级块剥离 + 防脑补 STUB**：
  - 用 `<!-- cb:roles=admin_full -->...<!-- /cb -->` 在正文中精准包裹机密段落，低权角色读取与搜索摘要自动剥离、零残留；
  - 无权访问的整篇文档返回明确 `🔒 STUB` 占位提示，彻底杜绝 Agent 瞎猜。
- **声明式 YAML 硬阻断 Linter**：写前硬校验 + `lint_outgoing_draft` 出稿机械防泄密，命中任一 `blocker` 直接阻断，告别“只打告警照样放行”。
- **多 Agent 并发安全与一键回滚**：每项目异步写锁 + `expected_revision` 乐观锁 + `idempotency_key` 幂等键 + 唯一锚点局部 `patch_section` + 全量关键帧审计与 `rollback_revision`。
- **只读成品纯文本增量镜像**：纯 Python（`python-docx`、`openpyxl`、`pymupdf`）按 SHA-256 增量抽取受控目录成品，支持 `frozen=1` 冻结防篡改，外部源目录全程物理只读。
- **离线零 CDN 静态 Web 编译器**：按角色一键编译纯离线 HTML 知识站点与 UTF-8 安全 ZIP，写盘前强制执行出站防泄密硬检。
- **零公网 HTTP 暴露 + 远端写熔断**：网关默认开启 `block_remote_admin=true`（对非回环或带 `X-CanonBase-Ingress: remote-relay` 的写权限角色硬返 `403 REMOTE_WRITE_FORBIDDEN`），配套开箱即用的 WireGuard `/32` + `frp` 强制 TLS + Nginx 路由白名单脚本。

---

## 60 秒体验开源示范库（`demo`）

```powershell
# 1. 安装依赖（Python 3.13 + uv）
uv sync --dev

# 2. 一键初始化「星港运营示范库」并编译三级角色离线静态站点
uv run python examples/demo-kb/seed_demo.py

# 3. 运行代码规范与全套自动化测试
uv run ruff check .
uv run pytest -v

# 4. 生成本地 Token 并启动 FastMCP 网关
uv run canonbase token-gen --prefix cb_demo
# 复制 configs/policies/tokens.example.yaml 为 configs/policies/tokens.local.yaml 填入 token_sha256
uv run canonbase serve --host 127.0.0.1 --port 18765
```

运行完第 2 步后，可以直接用浏览器分别打开 `dist/web/demo-public/index.html`、`dist/web/demo-staff_ops/index.html` 与 `dist/web/demo-admin_full/index.html`，直观对比行内密级块自动剥离与防脑补 STUB 效果。

---

## 内置 18 个核心 MCP 工具

| 类别 | 工具名 |
|---|---|
| **导读与检索** | `get_index_brief`、`search_knowledge`、`get_section`、`assemble_document`、`query_params`、`get_decisions`、`trace_impact` |
| **受控成品镜像** | `list_assets`、`get_asset_mirror`（支持分段分页读取） |
| **出稿合规门禁** | `lint_outgoing_draft`（命中 `blocker` 硬阻断） |
| **受控写入与回滚** | `patch_section`、`upsert_param`、`record_decision`、`link_edge`、`rollback_revision` |
| **异步提案交接** | `submit_handoff`、`list_handoff`、`approve_proposal` |

协议层按 Token 角色动态裁剪 `tools/list`：只读角色连写工具都看不见，强行直接调用也会在服务端被 `TOOL_FORBIDDEN` 硬拦截。

---

## 延伸文档

- [快速上手与多端 Harness 接入](docs/QUICKSTART.md)
- [核心架构、Schema 与插件扩展协议](docs/ARCHITECTURE.md)
- [Windows 常驻化、每日热备与 WireGuard + frp 跨公网中继](docs/DEPLOY-RELAY.md)

---

## 开源协议

本项目以 **GNU Affero General Public License v3.0 only（`AGPL-3.0-only`）** 开源发布，完整条款见 [LICENSE](LICENSE)。
