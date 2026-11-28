# CanonBase Contributor & Agent Guide (`AGENTS.md`)

This repository is the public open-source release of **大罗洞观 / CanonBase** (`AGPL-3.0-only`).

## Engineering Guardrails

1. **Python & `uv` Toolchain**: Targets Python `>=3.13` managed via `uv`. Keep `.venv` local and never commit runtime state (`data/`, `dist/`, `backups/*`, `configs/**/*.local.*`).
2. **Storage & Concurrency**:
   - Every project uses an isolated SQLite database in WAL mode (`PRAGMA foreign_keys=ON`, `busy_timeout=5000`).
   - All mutations must flow through `ProjectRuntime` with per-project `asyncio.Lock`, `expected_revision` optimistic checks, `idempotency_key` deduplication, and `cb_revisions` audit logging.
   - Preserve the `CanonRepository` Protocol boundary in `src/canonbase/core/repository.py`.
3. **Security & Redaction Invariants**:
   - Never log raw Bearer tokens or secret config values in JSONL audit logs or error payloads.
   - Keep `block_remote_admin=True` as the secure default in `create_gateway_app`.
   - External controlled asset directories (`asset_roots`) must remain strictly read-only.
4. **Verification Before PR**:
   ```bash
   uv run ruff check .
   uv run pytest -v
   ```
