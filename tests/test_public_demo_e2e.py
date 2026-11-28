"""End-to-end public verification: Demo KB seeding, remote write lock, rate limit, sanitized audit, static Web + ZIP, and Online Backup."""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import importlib.util
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from canonbase.compiler.web_builder import compile_static_web_for_role, package_web_zip
from canonbase.core.backup import create_immutable_backup, verify_backup
from canonbase.core.config import (
    GatewayConfig,
    RolePolicy,
    TokenSpec,
    hash_token,
    load_project_config,
)
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository
from canonbase.mcp.server import create_gateway_app

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_seed_module():
    seed_path = REPO_ROOT / "examples" / "demo-kb" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("demo_kb_seed", seed_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.asyncio
async def test_public_demo_e2e_relay_lock_audit_web_and_backup(tmp_path: Path) -> None:
    seed_mod = _load_seed_module()
    db_path = tmp_path / "demo.db"
    web_root = tmp_path / "web"

    seed_res = await seed_mod.seed_demo_kb(db_path=db_path, web_out_dir=web_root)
    assert seed_res["ok"] is True
    assert seed_res["web_compiled_roles"] == ["admin_full", "public", "staff_ops"]

    # 1. Verify offline static Web zero-leakage & UTF-8 ZIP packaging
    pub_html = (web_root / "demo-public" / "docs" / "01-starport-charter.html").read_text(encoding="utf-8")
    adm_html = (web_root / "demo-admin_full" / "docs" / "01-starport-charter.html").read_text(encoding="utf-8")
    assert "标准停靠泊位" in pub_html
    assert "9.5 亿" not in pub_html
    assert "保密底价" not in pub_html
    assert "9.5 亿" in adm_html

    zip_out = tmp_path / "星港示范库_public.zip"
    zip_info = package_web_zip(web_root / "demo-public", zip_out, root_folder_name="星港示范库_public")
    assert zip_out.is_file() and zip_info["file_count"] > 0
    with zipfile.ZipFile(zip_out, "r") as zf:
        for info in zf.infolist():
            assert info.flag_bits & 0x800, f"ZIP 条目缺少 UTF-8 标志位: {info.filename}"

    # 2. Gateway remote-relay write lock + rate limit + sanitized JSONL audit + /web/ isolation
    cfg = load_project_config(REPO_ROOT / "configs" / "projects" / "demo.yaml", base_dir=REPO_ROOT)
    cfg.db_path = str(db_path)
    cfg.asset_roots = {"demo_assets": str((REPO_ROOT / "examples" / "demo-kb" / "assets").resolve())}
    cfg.roles["burst_test"] = RolePolicy(
        role="burst_test",
        allowed_tools=["get_index_brief"],
        writable_zones=[],
        rate_limit_per_min=2,
    )

    tok_admin = "cb_demo_admin_super_secret_value"
    tok_staff = "cb_demo_staff_super_secret_value"
    tok_burst = "cb_demo_burst_super_secret_value"
    audit_log = tmp_path / "gateway.audit.jsonl"

    gw_cfg = GatewayConfig(
        projects={"demo": cfg},
        tokens=[
            TokenSpec(actor_id="demo-admin", project_id="demo", role="admin_full", token_sha256=hash_token(tok_admin)),
            TokenSpec(actor_id="demo-staff", project_id="demo", role="staff_ops", token_sha256=hash_token(tok_staff)),
            TokenSpec(actor_id="demo-burst", project_id="demo", role="burst_test", token_sha256=hash_token(tok_burst)),
        ],
    )
    app = create_gateway_app(
        gw_cfg,
        web_dist_root=web_root,
        audit_log_path=audit_log,
        block_remote_admin=True,
    )

    mcp_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
            # 2a. Admin via remote-relay header -> hard-blocked 403 REMOTE_WRITE_FORBIDDEN
            r_remote_admin = await client.post(
                "/mcp/demo",
                headers={
                    **mcp_headers,
                    "Authorization": f"Bearer {tok_admin}",
                    "X-CanonBase-Ingress": "remote-relay",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert r_remote_admin.status_code == 403
            assert r_remote_admin.json()["error"] == "REMOTE_WRITE_FORBIDDEN"

            # 2b. Read-only staff via remote-relay header -> 200 OK
            r_remote_staff = await client.post(
                "/mcp/demo",
                headers={
                    **mcp_headers,
                    "Authorization": f"Bearer {tok_staff}",
                    "X-CanonBase-Ingress": "remote-relay",
                },
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert r_remote_staff.status_code == 200

            # 2c. Exact rate limit check (2/min -> 2 OK, 3rd returns 429)
            for idx in range(2):
                r_ok = await client.post(
                    "/mcp/demo",
                    headers={**mcp_headers, "Authorization": f"Bearer {tok_burst}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": 10 + idx,
                        "method": "tools/call",
                        "params": {"name": "get_index_brief", "arguments": {}},
                    },
                )
                assert r_ok.status_code == 200
            r_429 = await client.post(
                "/mcp/demo",
                headers={**mcp_headers, "Authorization": f"Bearer {tok_burst}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {"name": "get_index_brief", "arguments": {}},
                },
            )
            assert r_429.status_code == 429

            # 2d. /web/ hosting role isolation
            r_web_ok = await client.get(
                "/web/demo/staff_ops/index.html",
                headers={"Authorization": f"Bearer {tok_staff}"},
            )
            assert r_web_ok.status_code == 200
            r_web_deny = await client.get(
                "/web/demo/admin_full/index.html",
                headers={"Authorization": f"Bearer {tok_staff}"},
            )
            assert r_web_deny.status_code == 403

    # 3. Audit log records tool invocations and contains ZERO raw Bearer token values
    audit_text = audit_log.read_text(encoding="utf-8")
    audit_rows = [json.loads(line) for line in audit_text.strip().splitlines() if line.strip()]
    assert len(audit_rows) >= 2
    assert any(r.get("tool") == "get_index_brief" and r.get("outcome") == "ok" for r in audit_rows)
    for raw_tok in (tok_admin, tok_staff, tok_burst):
        assert raw_tok not in audit_text

    # 4. Online Backup + isolated verification
    repo = SQLiteCanonRepository(db_path)
    try:
        repo.initialize()
        snap = create_immutable_backup(repo, backups_root=tmp_path / "backups", project_id="demo", trigger="test")
        ver = verify_backup(snap)
        assert ver["verified"] is True
        # Also verify compiling directly from runtime works deterministically
        rt = ProjectRuntime(cfg, repo)
        r_comp = compile_static_web_for_role(rt, role="public", output_dir=tmp_path / "recheck_web")
        assert r_comp["doc_count"] == 3
        assert json.loads((snap / "snapshot.json").read_text(encoding="utf-8"))["project_id"] == "demo"
    finally:
        repo.close()
