<div align="center">

# 大罗洞观 / CanonBase

**English** · [简体中文](README.zh-CN.md)　|　[Quickstart](docs/QUICKSTART.md) · [Architecture](docs/ARCHITECTURE.md) · [Relay Deploy](docs/DEPLOY-RELAY.md) · [AGPL-3.0-only](LICENSE)

*Agent-native private knowledge base & causal insight MCP engine.*  
*面向纯 Agent 协作的私有知识库与因果洞察底座。*

</div>

---

## Why CanonBase (大罗洞观)?

Most team knowledge bases rot in static Markdown folders, spreadsheets, and PDFs: every AI Agent reads too much context, misses hidden downstream impacts when one number changes, accidentally leaks internal clauses to public drafts, or overwrites another Agent's edits.

**CanonBase** turns a lightweight local **SQLite (WAL + FTS5)** file per project into a strictly governed, Agent-native **FastMCP Streamable HTTP** knowledge engine:

- **One Database per Project, Zero Heavy Infra**: Runs natively on Windows, Linux, or macOS via Python 3.13 + `uv`. No external vector DB or cloud lock-in.
- **Chinese & Identifier-Safe FTS5 Search**: Pairs SQLite FTS5 with a `jieba` search-segmented shadow column and per-project custom dictionaries so 2-character Chinese terms and hyphenated IDs (e.g. `OPS-INC-01`) match accurately.
- **Scoped Parameters & Causal Impact Graph**: Every numeric parameter requires a non-empty `scope` (plus optional public `fallback_wording`) and links to downstream sections/assets via `cb_edges`, letting Agents run `trace_impact` before editing a single figure.
- **Multi-Tier RBAC + Inline Redaction + Anti-Hallucination STUBs**:
  - Wrap sensitive paragraphs inline with `<!-- cb:roles=admin_full -->...<!-- /cb -->` — lower-privilege roles never see them in `get_section`, `assemble_document`, or FTS5 snippets.
  - Restricted documents return explicit `🔒 STUB` notices so Agents know a rule exists *without hallucinating hidden numbers*.
- **Declarative Hard-Block Linter**: YAML regex rules enforce zero-leakage and legal compliance both **before write** and via `lint_outgoing_draft` before any draft leaves the organization.
- **Safe Multi-Agent Concurrency & Auditable Rollback**: Per-project async write locks, `expected_revision` optimistic locking, `idempotency_key` deduplication, unique-anchor `patch_section`, full revision keyframe history, and one-call `rollback_revision`.
- **Read-Only Controlled Asset Mirrors**: Pure-Python (`python-docx`, `openpyxl`, `pymupdf`) incremental SHA-256 text mirrors with `frozen=1` tamper locks — external source folders stay strictly read-only.
- **Deterministic Offline Static Web Compiler**: Compiles role-isolated, zero-CDN HTML portals (with client-side search and UTF-8 ZIP packaging) that pass strict outbound leak checks before writing to disk.
- **Zero-Exposure Cross-Internet Relay**: Gateway defaults to `block_remote_admin=true` (blocking write-capable roles over `X-CanonBase-Ingress: remote-relay` or non-loopback IPs with `403 REMOTE_WRITE_FORBIDDEN`) and ships turnkey WireGuard `/32` + `frp` TLS + Nginx relay scripts.

---

## 60-Second Quickstart

```bash
# 1. Install dependencies (Python 3.13 + uv)
uv sync --dev

# 2. Seed the runnable Demo Knowledge Base (`demo`) & build offline static Web sites
uv run python examples/demo-kb/seed_demo.py

# 3. Run the automated verification suite
uv run ruff check .
uv run pytest -v

# 4. Generate a local Bearer token & start the FastMCP gateway
uv run canonbase token-gen --prefix cb_demo
# Copy configs/policies/tokens.example.yaml -> configs/policies/tokens.local.yaml and paste token_sha256
uv run canonbase serve --host 127.0.0.1 --port 18765
```

Open `dist/web/demo-public/index.html` vs `dist/web/demo-admin_full/index.html` in any browser to see role-isolated inline redaction and STUB rendering side by side.

For full harness setup (Antigravity, Codex CLI, Gemini CLI, remote read-only clients), see [docs/QUICKSTART.md](docs/QUICKSTART.md).

---

## Core MCP Toolset (18 Built-in Tools)

| Category | Tools |
|---|---|
| **Discovery & Read** | `get_index_brief` (char-budgeted), `search_knowledge`, `get_section`, `assemble_document`, `query_params`, `get_decisions`, `trace_impact` |
| **Controlled Assets** | `list_assets`, `get_asset_mirror` (paginated) |
| **Compliance Gate** | `lint_outgoing_draft` (hard-blocks `blocker_count > 0`) |
| **Governed Writes** | `patch_section` (unique anchor + optimistic lock + idempotency), `upsert_param`, `record_decision`, `link_edge`, `rollback_revision` |
| **Async Handoff** | `submit_handoff`, `list_handoff`, `approve_proposal` |

Protocol-level tool filtering ensures read-only tokens never even see write tools in `tools/list`, and attempting direct calls returns `TOOL_FORBIDDEN`.

---

## Repository Layout

```text
CanonBase-public/
├── src/canonbase/
│   ├── core/          # SQLite WAL repo, FTS5 jieba search, patch, redaction, backup, assets
│   ├── linter/        # Declarative YAML hard-block linter engine
│   ├── mcp/           # FastMCP Streamable HTTP gateway, RBAC auth, stdio-bridge
│   ├── compiler/      # Role-isolated offline static Web compiler & UTF-8 ZIP packager
│   ├── plugins/       # CanonBasePlugin extension protocol & plugin loader
│   └── cli.py         # Unified CLI (init-project / serve / backup / compile / token-gen / stdio-bridge)
├── configs/
│   ├── projects/      # Per-project YAML config (demo.yaml)
│   ├── policies/      # RBAC roles, YAML linter rules, token hash template
│   ├── harness/       # Antigravity / Codex / Gemini CLI / remote MCP templates & copywriting skill
│   └── deploy/        # Windows scheduled tasks, daily backup, firewall, Caddy, WireGuard+frp relay
├── examples/demo-kb/  # Turnkey Starport Ops Demo KB & read-only sample assets
├── docs/              # Quickstart, Architecture, and Cross-Internet Relay Deployment guides
├── tests/             # Standalone unit, concurrency, RBAC, backup & E2E tests
├── PUBLIC-MANIFEST.json
└── LICENSE            # GNU AGPLv3 (AGPL-3.0-only)
```

---

## Documentation

- [Quickstart Guide](docs/QUICKSTART.md) — Local setup, Demo KB, and multi-harness MCP connection
- [Architecture Overview](docs/ARCHITECTURE.md) — 8-table `cb_*` schema, FTS5 `jieba`, dual-layer MCP gate, and `CanonBasePlugin`
- [LAN & Cross-Internet Relay Deployment](docs/DEPLOY-RELAY.md) — Windows persistent daemon, daily Online Backup, and WireGuard `/32` + `frp` TLS relay
- [中文说明文档](README.zh-CN.md) — 完整简体中文介绍与快速上手

---

## License

This project is licensed under **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)**. See [LICENSE](LICENSE) for full terms.
