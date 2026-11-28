"""FastMCP Streamable HTTP gateway tests: Bearer cross-project 403, tool whitelist, 10-way optimistic lock, asset isolation."""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx

from canonbase.core.config import GatewayConfig, TokenSpec, hash_token, load_project_config
from canonbase.core.models import AssetRecord, DocumentRecord, SectionRecord
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository
from canonbase.mcp.server import create_gateway_app

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _build_gateway(tmp_path: Path):
    repo_root = Path(__file__).resolve().parent.parent

    mock_asset_root = tmp_path / "mock_demo_assets"
    mock_asset_root.mkdir()
    pub_file = mock_asset_root / "public_guide.txt"
    pub_file.write_text("星港公开指南内容", encoding="utf-8")
    secret_file = mock_asset_root / "board_secret.txt"
    secret_file.write_text("董事会内部备忘录", encoding="utf-8")

    demo_cfg = load_project_config(repo_root / "configs/projects/demo.yaml", base_dir=repo_root)
    demo_cfg.db_path = str(tmp_path / "demo.db")
    demo_cfg.asset_roots = {"demo_assets": str(mock_asset_root)}

    beta_cfg = demo_cfg.model_copy(
        update={
            "project_id": "beta",
            "display_name": "隔离项目 B",
            "db_path": str(tmp_path / "beta.db"),
            "asset_roots": {},
        }
    )

    demo_rt = ProjectRuntime(demo_cfg, SQLiteCanonRepository(demo_cfg.db_path))
    beta_rt = ProjectRuntime(beta_cfg, SQLiteCanonRepository(beta_cfg.db_path))

    demo_rt.seed_document(
        DocumentRecord(
            doc_id="demo:01",
            slug="01-charter",
            title="星港运营总纲",
            allowed_roles=["admin_full", "staff_ops", "public"],
        )
    )
    demo_rt.seed_section(
        SectionRecord(
            section_id="demo:01#s1",
            doc_id="demo:01",
            section_key="1",
            heading="核心条款",
            body_md="初始版本：纯托管边界，服务费 8%。\n<!-- cb:roles=admin_full -->保密底价秘密<!-- /cb -->",
            allowed_roles=["admin_full", "staff_ops", "public"],
        )
    )
    demo_rt.repo.upsert_asset(
        AssetRecord(
            asset_id="asset:pub",
            title="公开指南",
            category="handbook",
            root_alias="demo_assets",
            rel_path="public_guide.txt",
            mime_type="text/plain",
            bytes=pub_file.stat().st_size,
            sha256=hashlib.sha256(pub_file.read_bytes()).hexdigest(),
            allowed_roles=["admin_full", "staff_ops", "public"],
        )
    )
    demo_rt.repo.upsert_asset(
        AssetRecord(
            asset_id="asset:secret",
            title="董事会密件",
            category="board_confidential",
            root_alias="demo_assets",
            rel_path="board_secret.txt",
            mime_type="text/plain",
            bytes=secret_file.stat().st_size,
            sha256=hashlib.sha256(secret_file.read_bytes()).hexdigest(),
            allowed_roles=["admin_full"],
        )
    )

    tokens = {
        "demo_admin": "tok_demo_admin_test",
        "demo_staff": "tok_demo_staff_test",
        "beta_admin": "tok_beta_admin_test",
    }
    gw_cfg = GatewayConfig(
        projects={"demo": demo_cfg, "beta": beta_cfg},
        tokens=[
            TokenSpec(
                actor_id="demo-admin",
                project_id="demo",
                role="admin_full",
                token_sha256=hash_token(tokens["demo_admin"]),
            ),
            TokenSpec(
                actor_id="demo-staff",
                project_id="demo",
                role="staff_ops",
                token_sha256=hash_token(tokens["demo_staff"]),
            ),
            TokenSpec(
                actor_id="beta-admin",
                project_id="beta",
                role="admin_full",
                token_sha256=hash_token(tokens["beta_admin"]),
            ),
        ],
    )
    # Local testserver uses ASGI peer 127.0.0.1; block_remote_admin stays enabled.
    app = create_gateway_app(gw_cfg, runtimes={"demo": demo_rt, "beta": beta_rt})
    return app, tokens


async def _mcp_rpc(
    client: httpx.AsyncClient, path: str, token: str, method: str, params: dict | None = None, req_id: int = 1
) -> httpx.Response:
    body = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    return await client.post(path, headers=headers, json=body)


def _extract_tool_json(resp: httpx.Response) -> dict:
    data = resp.json()
    assert "result" in data, f"MCP 返回非预期响应: {data}"
    res = data["result"]
    if res.get("isError"):
        return {"_is_error": True, "text": res["content"][0]["text"]}
    if "structuredContent" in res and res["structuredContent"] is not None:
        return res["structuredContent"]
    return json.loads(res["content"][0]["text"])


async def test_mcp_auth_isolation_rbac_and_10_concurrent_writes(tmp_path: Path) -> None:
    app, tokens = _build_gateway(tmp_path)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            h = await client.get("/health")
            assert h.status_code == 200
            assert set(h.json()["projects"]) == {"demo", "beta"}
            assert h.json()["block_remote_admin"] is True

            # 1. Missing token -> 401; Cross-project access -> 403 PROJECT_MISMATCH
            r_unauth = await client.post(
                "/mcp/demo/", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            assert r_unauth.status_code == 401

            r_cross = await _mcp_rpc(client, "/mcp/beta/", tokens["demo_admin"], "tools/list")
            assert r_cross.status_code == 403
            assert r_cross.json()["error"] == "PROJECT_MISMATCH"

            # 2. Trailing-slash-free path compatibility (no 307 redirect)
            r_noslash = await _mcp_rpc(client, "/mcp/demo", tokens["demo_staff"], "tools/list")
            assert r_noslash.status_code == 200

            # 3. Protocol-level tool whitelist hides write tools from staff_ops
            r_list_staff = await _mcp_rpc(client, "/mcp/demo/", tokens["demo_staff"], "tools/list")
            staff_tool_names = {t["name"] for t in r_list_staff.json()["result"]["tools"]}
            assert {"get_section", "lint_outgoing_draft"} <= staff_tool_names
            assert "patch_section" not in staff_tool_names
            assert "rollback_revision" not in staff_tool_names

            # 4. Direct call to write tool is hard-blocked
            r_forbid = await _mcp_rpc(
                client,
                "/mcp/demo/",
                tokens["demo_staff"],
                "tools/call",
                {
                    "name": "patch_section",
                    "arguments": {
                        "section_id": "demo:01#s1",
                        "expected_revision": 1,
                        "idempotency_key": "evil-write",
                        "target": "8%",
                        "replacement": "1%",
                    },
                },
            )
            forbid_body = r_forbid.json()
            assert forbid_body.get("error") is not None or forbid_body["result"].get("isError") is True

            # 5. Inline redaction & outgoing linter via MCP
            r_sec = await _mcp_rpc(
                client,
                "/mcp/demo/",
                tokens["demo_staff"],
                "tools/call",
                {"name": "get_section", "arguments": {"section_id": "demo:01#s1"}},
            )
            sec_payload = _extract_tool_json(r_sec)
            assert "保密底价秘密" not in sec_payload["body_md"]
            assert "纯托管边界" in sec_payload["body_md"]

            r_lint = await _mcp_rpc(
                client,
                "/mcp/demo/",
                tokens["demo_staff"],
                "tools/call",
                {
                    "name": "lint_outgoing_draft",
                    "arguments": {"text": "百分百包赔且内部估值公开", "audience": "public"},
                },
            )
            lint_payload = _extract_tool_json(r_lint)
            assert lint_payload["passed"] is False
            assert lint_payload["blocker_count"] >= 2

            # 6. Asset download isolation
            d_pub = await client.get(
                "/assets/demo/asset:pub/download",
                headers={"Authorization": f"Bearer {tokens['demo_staff']}"},
            )
            assert d_pub.status_code == 200
            assert "星港公开指南内容" in d_pub.text

            d_sec = await client.get(
                "/assets/demo/asset:secret/download",
                headers={"Authorization": f"Bearer {tokens['demo_staff']}"},
            )
            assert d_sec.status_code == 403

            # 7. 10-way concurrent optimistic lock stress test
            async def _try_patch(i: int) -> dict:
                resp = await _mcp_rpc(
                    client,
                    "/mcp/demo/",
                    tokens["demo_admin"],
                    "tools/call",
                    {
                        "name": "patch_section",
                        "arguments": {
                            "section_id": "demo:01#s1",
                            "expected_revision": 1,
                            "idempotency_key": f"concurrent-req-{i}",
                            "target": "服务费 8%",
                            "replacement": f"服务费 {9 + i}%",
                            "reason": f"并发请求 #{i}",
                        },
                    },
                    req_id=100 + i,
                )
                assert resp.status_code == 200
                return _extract_tool_json(resp)

            results = await asyncio.gather(*(_try_patch(i) for i in range(10)))
            successes = [r for r in results if not r.get("_is_error")]
            conflicts = [
                r for r in results if r.get("_is_error") and "REVISION_CONFLICT" in r.get("text", "")
            ]
            assert len(successes) == 1
            assert len(conflicts) == 9
            assert successes[0]["new_revision"] == 2
