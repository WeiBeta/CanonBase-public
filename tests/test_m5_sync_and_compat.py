"""M5 端到端验收测试：单主云端只读副本同步、离线提案回流、Phase 2 升主锁、Gemini 协议卫生与 Windows 原生桥接。"""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from canonbase.compiler.web_builder import compile_static_web_for_role
from canonbase.core.config import (
    CapabilityUrlSpec,
    GatewayConfig,
    LinterPolicy,
    ProjectConfig,
    RolePolicy,
    TokenSpec,
    hash_token,
)
from canonbase.core.models import (
    ActorContext,
    AssetRecord,
    DocumentRecord,
    ParamRecord,
    PatchRequest,
    RevisionRecord,
    SectionRecord,
)
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository
from canonbase.core.sync import (
    SyncState,
    build_sync_bundle,
    sync_pull_cloud_backup,
    sync_push_project,
)
from canonbase.mcp.bundle import build_staff_bundle
from canonbase.mcp.server import create_gateway_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LiveUvicornServer:
    """在后台线程启动真实 Uvicorn HTTP 网关，用于端到端实测同步与 Windows 原生桥接。"""

    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(self._config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> _LiveUvicornServer:
        self._thread.start()
        deadline = time.monotonic() + 10.0
        with httpx.Client(timeout=1.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    r = client.get(f"{self.base_url}/health")
                    if r.status_code == 200:
                        return self
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
        raise RuntimeError(f"Live test server failed to start on {self.base_url}")

    def __exit__(self, *exc: Any) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


def _build_demo_project_config(db_path: Path, assets_dir: Path) -> ProjectConfig:
    return ProjectConfig(
        project_id="demo",
        display_name="CanonBase M5 Verification KB",
        db_path=str(db_path),
        asset_roots={"demo_assets": str(assets_dir)},
        roles={
            "admin_full": RolePolicy(
                role="admin_full",
                allowed_tools=["*"],
                writable_zones=["*"],
                can_view_superseded=True,
                rate_limit_per_min=500,
            ),
            "executive_readonly": RolePolicy(
                role="executive_readonly",
                allowed_tools=[
                    "get_index_brief",
                    "search_knowledge",
                    "get_section",
                    "assemble_document",
                    "query_params",
                    "get_decisions",
                    "trace_impact",
                    "list_assets",
                    "get_asset_mirror",
                    "lint_outgoing_draft",
                    "list_handoff",
                    "submit_handoff",
                ],
                writable_zones=[],
                can_view_superseded=True,
                rate_limit_per_min=500,
            ),
            "staff_ops": RolePolicy(
                role="staff_ops",
                allowed_tools=[
                    "get_index_brief",
                    "search_knowledge",
                    "get_section",
                    "assemble_document",
                    "query_params",
                    "list_assets",
                    "get_asset_mirror",
                    "lint_outgoing_draft",
                    "submit_handoff",
                ],
                writable_zones=[],
                can_view_superseded=False,
                rate_limit_per_min=500,
            ),
        },
        linter=LinterPolicy(),
    )


def _seed_primary_runtime(tmp_path: Path) -> tuple[ProjectRuntime, ProjectConfig, Path, Path]:
    assets_dir = tmp_path / "primary_assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    staff_file = assets_dir / "staff_guide.txt"
    staff_file.write_text("公开运营指南正文", encoding="utf-8")
    admin_file = assets_dir / "board_secret.txt"
    admin_file.write_text("董事会高密财务数据", encoding="utf-8")

    db_path = tmp_path / "primary.db"
    cfg = _build_demo_project_config(db_path, assets_dir)
    repo = SQLiteCanonRepository(db_path)
    rt = ProjectRuntime(cfg, repo)

    repo.upsert_document(
        DocumentRecord(
            doc_id="demo-01",
            slug="01-handbook",
            title="运营手册",
            doc_kind="canon_md",
            allowed_roles=["admin_full", "executive_readonly", "staff_ops"],
            sort_order=1,
        )
    )
    body_s1 = (
        "标准对外服务承诺版本 V1。\n\n"
        "<!-- cb:roles=admin_full -->\n"
        "高管内部底线测算：毛利目标 42%。\n"
        "<!-- /cb -->\n"
    )
    repo.upsert_section(
        SectionRecord(
            section_id="demo-01#s1",
            doc_id="demo-01",
            section_key="1.1",
            heading="对外口径与内部备注",
            body_md=body_s1,
            body_segmented=rt.segmenter.segment_for_index(body_s1),
            allowed_roles=["admin_full", "executive_readonly", "staff_ops"],
            revision=1,
        )
    )
    repo.upsert_document(
        DocumentRecord(
            doc_id="demo-02",
            slug="02-board",
            title="高管机密纪要",
            doc_kind="canon_md",
            allowed_roles=["admin_full", "executive_readonly"],
            stub_summary="【内部机密章节，仅管理层可见】",
            sort_order=2,
        )
    )
    body_s2 = "机密条款：仅限管理层阅知。"
    repo.upsert_section(
        SectionRecord(
            section_id="demo-02#s1",
            doc_id="demo-02",
            section_key="2.1",
            heading="战略融资条款",
            body_md=body_s2,
            body_segmented=rt.segmenter.segment_for_index(body_s2),
            allowed_roles=["admin_full", "executive_readonly"],
            stub_summary="【内部机密章节，仅管理层可见】",
            revision=1,
        )
    )
    repo.upsert_param_atomic(
        ParamRecord(
            param_key="ops.sla_hours",
            category="ops",
            name="响应时效",
            scope="工作日标准售后工单",
            value_raw="24",
            unit="小时",
            status="active",
            allowed_roles=["admin_full", "executive_readonly", "staff_ops"],
            zone="shared",
        ),
        expected_revision=None,
        revision_record=RevisionRecord(
            idempotency_key="seed-ops-sla",
            actor_id="seed",
            actor_role="admin_full",
            target_kind="param",
            target_id="ops.sla_hours",
            action="create",
            before_revision=0,
            after_revision=1,
            reason="seed",
        ),
    )
    repo.upsert_asset(
        AssetRecord(
            asset_id="ast-staff",
            title="公开运营指南",
            root_alias="demo_assets",
            rel_path="staff_guide.txt",
            category="sop",
            mime_type="text/plain",
            sha256="a" * 64,
            bytes=staff_file.stat().st_size,
            allowed_roles=["admin_full", "executive_readonly", "staff_ops"],
            mirror_text="公开运营指南正文",
        )
    )
    repo.upsert_asset(
        AssetRecord(
            asset_id="ast-admin",
            title="董事会高密纪要",
            root_alias="demo_assets",
            rel_path="board_secret.txt",
            category="board",
            mime_type="text/plain",
            sha256="b" * 64,
            bytes=admin_file.stat().st_size,
            allowed_roles=["admin_full"],
            mirror_text="董事会高密财务数据",
        )
    )

    web_dir = tmp_path / "primary_web"
    for role in ("staff_ops", "executive_readonly"):
        compile_static_web_for_role(rt, role=role, output_dir=web_dir / f"demo-{role}")

    return rt, cfg, assets_dir, web_dir


def _assert_gemini_clean_schema(node: Any, path: str = "root") -> None:
    if isinstance(node, dict):
        for forbidden in ("$ref", "$defs", "definitions", "anyOf", "oneOf", "additionalProperties", "$schema"):
            assert forbidden not in node, f"Schema 残留非兼容字段 {forbidden} at {path}: {node}"
        if "default" in node:
            assert node["default"] is not None, f"Schema 残留 default:null at {path}: {node}"
        if node.get("type") == "object":
            assert isinstance(node.get("properties"), dict), f"object 节点缺少 properties at {path}: {node}"
        for k, v in node.items():
            _assert_gemini_clean_schema(v, f"{path}.{k}")
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _assert_gemini_clean_schema(item, f"{path}[{idx}]")


def _rpc_post(
    client: httpx.Client,
    path: str,
    *,
    method: str,
    params: dict[str, Any] | None = None,
    token: str | None = None,
    req_id: int = 1,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    hdrs = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if headers:
        hdrs.update(headers)
    return client.post(
        path,
        headers=hdrs,
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
    )


def test_m5_primary_to_replica_sync_swap_proposals_and_phase2_lock(tmp_path: Path) -> None:
    """验证单主→云端只读副本热推零停机切库、executive_readonly 全穿透零写、离线提案回流与 Phase 2 硬锁。"""
    primary_rt, primary_cfg, _, primary_web = _seed_primary_runtime(tmp_path)
    sync_secret = "sync_secret_high_entropy_test_token_001"
    tok_exec_ro = "tok_exec_ro_secret"
    tok_staff = "tok_staff_ops_secret"
    tok_admin = "tok_admin_full_secret"

    replica_root = tmp_path / "cloud_replicas"
    replica_web = tmp_path / "cloud_web"
    primary_state_root = tmp_path / "primary_sync_state"

    # 云端副本以空库冷启动（replica_ro 模式，allow_lease_promotion 默认 False）
    cloud_cfg = primary_cfg.model_copy(update={"db_path": str(tmp_path / "cloud_nonexistent.db"), "asset_roots": {}})
    cloud_gw_cfg = GatewayConfig(
        node_id="cloud-replica-sh",
        node_mode="replica_ro",
        projects={"demo": cloud_cfg},
        tokens=[
            TokenSpec(actor_id="owner-ro", project_id="demo", role="executive_readonly", token_sha256=hash_token(tok_exec_ro)),
            TokenSpec(actor_id="staff-1", project_id="demo", role="staff_ops", token_sha256=hash_token(tok_staff)),
            TokenSpec(actor_id="admin-1", project_id="demo", role="admin_full", token_sha256=hash_token(tok_admin)),
        ],
        sync_token_sha256=hash_token(sync_secret),
        allow_lease_promotion=False,
        enable_offline_proposals=True,
    )
    cloud_app = create_gateway_app(
        cloud_gw_cfg,
        web_dist_root=replica_web,
        replica_root=replica_root,
        block_remote_admin=True,
    )

    try:
        with _LiveUvicornServer(cloud_app) as srv, httpx.Client(base_url=srv.base_url, timeout=15.0, trust_env=False) as client:
            # 1. 健康检查与未鉴权同步接口拦截
            h = client.get("/health").json()
            assert h["node_mode"] == "replica_ro"
            assert h["sync_enabled"] is True
            assert client.get("/internal/sync/demo/status").status_code == 401

            primary_state_file = primary_state_root / "demo" / "primary_sync_state.json"

            # 2. 首次主→从握手与原子热推（全量 DB + 非高密资产 + 静态 Web）
            push1 = sync_push_project(
                primary_rt,
                remote_base_url=srv.base_url,
                sync_token=sync_secret,
                state_file=primary_state_file,
                node_id="home-primary",
                web_dist_root=primary_web,
            )
            assert push1["ok"] is True
            assert push1["skipped"] is False
            assert push1["remote"]["swapped"] is True
            assert push1["remote"]["assets_count"] == 1  # 仅推 staff 可见资产，board_secret 留在主节点

            # 2b. 物理确认高密资产未落盘至云端
            assert (replica_root / "demo" / "assets" / "demo_assets" / "staff_guide.txt").is_file()
            assert not (replica_root / "demo" / "assets" / "demo_assets" / "board_secret.txt").exists()

            # 3. 再次推送应命中同头哈希幂等短路
            push2 = sync_push_project(
                primary_rt,
                remote_base_url=srv.base_url,
                sync_token=sync_secret,
                state_file=primary_state_file,
                node_id="home-primary",
                web_dist_root=primary_web,
            )
            assert push2["ok"] is True
            assert push2["skipped"] is True

            # 4. executive_readonly 角色全量穿透（含高密文档与行内 admin_only 块），且 0 落库写工具
            r_list_exec = _rpc_post(
                client, "/mcp/demo", method="tools/list", token=tok_exec_ro, headers={"X-CanonBase-Ingress": "remote-relay"}
            )
            assert r_list_exec.status_code == 200
            exec_tools = {t["name"] for t in r_list_exec.json()["result"]["tools"]}
            assert "get_section" in exec_tools
            assert "submit_handoff" in exec_tools
            assert "patch_section" not in exec_tools
            assert "approve_proposal" not in exec_tools

            r_sec_exec = _rpc_post(
                client,
                "/mcp/demo",
                method="tools/call",
                params={"name": "get_section", "arguments": {"section_id": "demo-01#s1"}},
                token=tok_exec_ro,
                headers={"X-CanonBase-Ingress": "remote-relay"},
            )
            sec_data = r_sec_exec.json()["result"]["structuredContent"]
            assert "毛利目标 42%" in sec_data["body_md"]

            # 4b. executive_readonly 可穿透查看高管机密章与员工静态 Web 视图
            r_board_exec = _rpc_post(
                client,
                "/mcp/demo",
                method="tools/call",
                params={"name": "get_section", "arguments": {"section_id": "demo-02#s1"}},
                token=tok_exec_ro,
            )
            assert "仅限管理层阅知" in r_board_exec.json()["result"]["structuredContent"]["body_md"]
            assert client.get("/web/demo/staff_ops/index.html", headers={"Authorization": f"Bearer {tok_exec_ro}"}).status_code == 200

            # 4c. staff_ops 仍被脱敏隔离，且高权 admin_full 走 remote-relay 被 403 硬拒，走本机亦被降级为只读
            r_sec_staff = _rpc_post(
                client,
                "/mcp/demo",
                method="tools/call",
                params={"name": "get_section", "arguments": {"section_id": "demo-01#s1"}},
                token=tok_staff,
            )
            assert "毛利目标 42%" not in r_sec_staff.json()["result"]["structuredContent"]["body_md"]
            assert (
                _rpc_post(
                    client, "/mcp/demo", method="tools/list", token=tok_admin, headers={"X-CanonBase-Ingress": "remote-relay"}
                ).status_code
                == 403
            )
            r_admin_local = _rpc_post(client, "/mcp/demo", method="tools/list", token=tok_admin)
            assert "patch_section" not in {t["name"] for t in r_admin_local.json()["result"]["tools"]}

            # 5. 云端只读副本上员工提交 submit_handoff -> 落入独立离线收件箱 -> 主节点下次同步自动回收并入 cb_handoff_inbox + ACK
            r_prop = _rpc_post(
                client,
                "/mcp/demo",
                method="tools/call",
                params={
                    "name": "submit_handoff",
                    "arguments": {
                        "kind": "change_proposal",
                        "to_role": "admin_full",
                        "title": "建议将售后时效由 24h 调整为 12h",
                        "body_md": "一线客服反馈高峰期需压缩 SLA。",
                    },
                },
                token=tok_staff,
            )
            assert r_prop.status_code == 200
            prop_res = r_prop.json()["result"]["structuredContent"]
            assert prop_res["storage"] == "remote_inbox"
            assert prop_res["sync_state"] == "pending_sync"

            # 主节点修改章节推进 rev_id，再推送同步 -> 应同时完成零停机切库 + 离线提案回收
            import asyncio

            admin_actor = ActorContext(
                project_id="demo",
                actor_id="owner-local",
                role="admin_full",
                allowed_tools={"*"},
                writable_zones={"*"},
            )
            asyncio.run(
                primary_rt.patch_section(
                    admin_actor,
                    PatchRequest(
                        section_id="demo-01#s1",
                        expected_revision=1,
                        idempotency_key="m5-patch-v2",
                        mode="replace_exact",
                        target="版本 V1",
                        replacement="版本 V2（热切验真）",
                        reason="升级版本至 V2",
                    ),
                )
            )
            push3 = sync_push_project(
                primary_rt,
                remote_base_url=srv.base_url,
                sync_token=sync_secret,
                state_file=primary_state_file,
                node_id="home-primary",
                web_dist_root=primary_web,
            )
            assert push3["skipped"] is False
            assert push3["pulled_proposals"] == 1

            # 校验主库 cb_handoff_inbox 已收到离线提案且云端待同步队列清零
            primary_handoffs = primary_rt.repo.list_handoffs(limit=20)
            assert any("调整为 12h" in h_item.title for h_item in primary_handoffs)
            st_after = client.get("/internal/sync/demo/status", headers={"X-CanonBase-Sync-Token": sync_secret}).json()
            assert st_after["pending_remote_proposals_count"] == 0

            # 校验云端零停机热切后立即返回 V2 正文
            r_sec_v2 = _rpc_post(
                client,
                "/mcp/demo",
                method="tools/call",
                params={"name": "get_section", "arguments": {"section_id": "demo-01#s1"}},
                token=tok_staff,
            )
            assert "版本 V2（热切验真）" in r_sec_v2.json()["result"]["structuredContent"]["body_md"]

            # 6. 防脑裂护栏：推送更低 write_epoch 必须返回 409 拒绝
            stale_bundle, _ = build_sync_bundle(
                primary_rt,
                state=SyncState(
                    project_id="demo",
                    node_id="stale-node",
                    node_mode="primary",
                    write_epoch=0,
                    lease_holder="stale-node",
                ),
                web_dist_root=None,
                include_non_admin_assets=False,
            )
            r_stale = client.post(
                "/internal/sync/demo/push",
                headers={"X-CanonBase-Sync-Token": sync_secret, "Content-Type": "application/gzip"},
                content=stale_bundle,
            )
            assert r_stale.status_code == 409
            assert r_stale.json()["error"] == "STALE_WRITE_EPOCH"

            # 7. 热备拉取（backup-pull）完整性校验
            pull_res = sync_pull_cloud_backup(
                project_id="demo",
                remote_base_url=srv.base_url,
                sync_token=sync_secret,
                backups_dir=tmp_path / "pulled_backups",
            )
            assert pull_res["ok"] is True
            assert (Path(pull_res["snapshot_dir"]) / "demo.db").is_file()
            assert (Path(pull_res["snapshot_dir"]) / "manifest.sha256").is_file()

            # 8. Phase 2 A1 升主接口默认硬锁闭（403 PROMOTION_DISABLED）
            r_prom_locked = client.post(
                "/internal/sync/demo/lease/promote",
                headers={"X-CanonBase-Sync-Token": sync_secret},
                json={
                    "expected_old_epoch": st_after["write_epoch"],
                    "new_epoch": st_after["write_epoch"] + 1,
                    "expected_head_sha256": st_after["head_sha256"],
                },
            )
            assert r_prom_locked.status_code == 403
            assert r_prom_locked.json()["error"] == "PROMOTION_DISABLED"
    finally:
        primary_rt.close()


@pytest.mark.asyncio
async def test_m5_phase2_promotion_unlocked_path(tmp_path: Path) -> None:
    """验证显式启用 allow_lease_promotion=True 时，Phase 2 升主能连续递增 write_epoch 并切为可写 primary。"""
    primary_rt, primary_cfg, _, _ = _seed_primary_runtime(tmp_path)
    sync_secret = "phase2_sync_token"
    replica_root = tmp_path / "p2_replicas"
    cloud_cfg = primary_cfg.model_copy(update={"db_path": str(primary_cfg.db_path)})
    gw_cfg = GatewayConfig(
        node_id="cloud-node",
        node_mode="replica_ro",
        projects={"demo": cloud_cfg},
        sync_token_sha256=hash_token(sync_secret),
        allow_lease_promotion=True,
    )
    app = create_gateway_app(gw_cfg, replica_root=replica_root)
    primary_rt.close()

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            hdrs = {"X-CanonBase-Sync-Token": sync_secret}
            st = (await client.get("/internal/sync/demo/status", headers=hdrs)).json()
            assert st["node_mode"] == "replica_ro"
            assert st["write_epoch"] == 1

            # 错误纪元必须 409
            bad = await client.post(
                "/internal/sync/demo/lease/promote",
                headers=hdrs,
                json={"expected_old_epoch": 1, "new_epoch": 3, "expected_head_sha256": st["head_sha256"]},
            )
            assert bad.status_code == 409

            # 正确纪元 + 对齐 head_sha256 -> 成功升主
            ok = await client.post(
                "/internal/sync/demo/lease/promote",
                headers=hdrs,
                json={"expected_old_epoch": 1, "new_epoch": 2, "expected_head_sha256": st["head_sha256"]},
            )
            assert ok.status_code == 200
            data = ok.json()
            assert data["promoted"] is True
            assert data["write_epoch"] == 2
            assert data["node_mode"] == "primary"

            h = (await client.get("/health")).json()
            assert h["node_mode"] == "primary"


@pytest.mark.asyncio
async def test_m5_gemini_protocol_hygiene_and_capability_url(tmp_path: Path) -> None:
    """全面验收 Gemini App PC 协议卫生与免 OAuth 只读 Capability URL 硬约束。"""
    primary_rt, primary_cfg, _, _ = _seed_primary_runtime(tmp_path)
    primary_rt.close()

    tok_staff = "bearer_staff_token"
    cap_staff_secret = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"
    cap_exec_ro_secret = "f0e1d2c3b4a5968778695a4b3c2d1e0ff0e1d2c3b4a5968778695a4b3c2d1e0f"
    cap_bad_admin_secret = "9999888877776666555544443333222211110000aaaabbbbccccddddeeeeffff"
    cap_disabled_secret = "1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef"

    gw_cfg = GatewayConfig(
        projects={"demo": primary_cfg},
        tokens=[
            TokenSpec(actor_id="staff-1", project_id="demo", role="staff_ops", token_sha256=hash_token(tok_staff)),
        ],
        capability_urls=[
            CapabilityUrlSpec(
                actor_id="gemini-staff",
                project_id="demo",
                role="staff_ops",
                secret_sha256=hash_token(cap_staff_secret),
            ),
            CapabilityUrlSpec(
                actor_id="gemini-owner-ro",
                project_id="demo",
                role="executive_readonly",
                secret_sha256=hash_token(cap_exec_ro_secret),
            ),
            CapabilityUrlSpec(
                actor_id="misconfigured-admin",
                project_id="demo",
                role="admin_full",  # 带写权限角色：必须被硬拒绝 404
                secret_sha256=hash_token(cap_bad_admin_secret),
            ),
            CapabilityUrlSpec(
                actor_id="revoked-staff",
                project_id="demo",
                role="staff_ops",
                secret_sha256=hash_token(cap_disabled_secret),
                disabled=True,
            ),
        ],
        allowed_origins=["https://gemini.google.com"],
    )
    app = create_gateway_app(gw_cfg)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Gemini App 省略 Accept: text/event-stream 时必须返回 200（绝不返回 406）
            r_no_accept = await client.post(
                f"/mcp/demo/cap/{cap_staff_secret}",
                headers={"Content-Type": "application/json", "Origin": "https://gemini.google.com"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert r_no_accept.status_code == 200
            assert r_no_accept.headers.get("access-control-allow-origin") == "https://gemini.google.com"
            assert "Origin" in r_no_accept.headers.get("vary", "")

            # 2. OPTIONS 预检返回 204 + Allow + 精确 Origin；非法 Origin 返回 403；GET/DELETE 返回 405
            r_opt = await client.options(
                f"/mcp/demo/cap/{cap_staff_secret}",
                headers={"Origin": "https://gemini.google.com"},
            )
            assert r_opt.status_code == 204
            assert r_opt.headers.get("allow") == "POST, OPTIONS"
            assert r_opt.headers.get("access-control-allow-origin") == "https://gemini.google.com"

            r_evil = await client.post(
                f"/mcp/demo/cap/{cap_staff_secret}",
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert r_evil.status_code == 403

            r_get = await client.get(f"/mcp/demo/cap/{cap_staff_secret}")
            assert r_get.status_code == 405
            assert r_get.headers.get("allow") == "POST, OPTIONS"

            r_del = await client.delete(f"/mcp/demo/cap/{cap_staff_secret}")
            assert r_del.status_code == 405

            # 3. tools/list Schema 深度净化验收（0 $ref/$defs/anyOf/additionalProperties/outputSchema/default:null）
            tools = r_no_accept.json()["result"]["tools"]
            tool_names = {t["name"] for t in tools}
            assert "get_index_brief" in tool_names
            assert "search_knowledge" in tool_names
            assert "submit_handoff" not in tool_names  # Capability URL 连 submit_handoff 也剥离，100% 纯只读
            assert "patch_section" not in tool_names
            for tool in tools:
                assert "outputSchema" not in tool, f"存在多余 outputSchema: {tool['name']}"
                assert isinstance(tool.get("annotations"), dict), f"缺少 annotations: {tool['name']}"
                assert tool["annotations"].get("readOnlyHint") is True
                _assert_gemini_clean_schema(tool["inputSchema"], path=tool["name"])

            # 4. 数组结果省略 structuredContent（非空与空数组均合法），对象结果保留 dict structuredContent
            r_search_hit = await client.post(
                f"/mcp/demo/cap/{cap_staff_secret}",
                headers={"Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "search_knowledge", "arguments": {"query": "服务承诺"}},
                },
            )
            res_hit = r_search_hit.json()["result"]
            assert res_hit.get("structuredContent") is None
            parsed_hits = json.loads(res_hit["content"][0]["text"])
            assert isinstance(parsed_hits, list) and len(parsed_hits) >= 1

            r_search_empty = await client.post(
                f"/mcp/demo/cap/{cap_staff_secret}",
                headers={"Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "search_knowledge", "arguments": {"query": "绝对不存在的词XYZ999"}},
                },
            )
            res_empty = r_search_empty.json()["result"]
            assert res_empty.get("structuredContent") is None
            assert json.loads(res_empty["content"][0]["text"]) == []

            r_brief = await client.post(
                f"/mcp/demo/cap/{cap_exec_ro_secret}",
                headers={"Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "get_index_brief", "arguments": {}},
                },
            )
            res_brief = r_brief.json()["result"]
            assert isinstance(res_brief.get("structuredContent"), dict)
            assert res_brief["structuredContent"]["role"] == "executive_readonly"

            # 5. 无效/停用/误配高权角色的 Capability URL 必须统一返回 404 且严禁携带 WWW-Authenticate
            for bad_secret in (
                "0" * 64,
                "short",
                cap_disabled_secret,
                cap_bad_admin_secret,
            ):
                r_bad = await client.post(
                    f"/mcp/demo/cap/{bad_secret}",
                    headers={"Content-Type": "application/json"},
                    json={"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}},
                )
                assert r_bad.status_code == 404, f"期望 404，实得 {r_bad.status_code} (secret={bad_secret[:8]})"
                assert "www-authenticate" not in {k.lower() for k in r_bad.headers.keys()}


def test_m5_staff_bundle_and_windows_native_bridge_live(tmp_path: Path) -> None:
    """验收 UTF-8 员工开箱即用交付包，并在 Windows 上现场编译实测 canonbase-bridge.exe。"""
    csc_path = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
    built_exe: Path | None = None

    if sys.platform == "win32" and csc_path.is_file():
        built_exe = tmp_path / "canonbase-bridge.exe"
        build_script = REPO_ROOT / "tools" / "windows-bridge" / "build-bridge.ps1"
        proc = subprocess.run(
            ["pwsh", "-NoProfile", "-File", str(build_script), "-OutPath", str(built_exe)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"build-bridge.ps1 失败: {proc.stdout}\n{proc.stderr}"
        assert built_exe.is_file()
        assert built_exe.stat().st_size < 100_000  # 轻量原生 .NET exe 远小于 100 KB

    # 1. 验证 bundle-staff 生成 UTF-8 安全 ZIP
    bundle_zip = tmp_path / "demo-mcp-zhangsan.zip"
    binfo = build_staff_bundle(
        project_id="demo",
        role="staff_ops",
        staff_name="zhangsan",
        url="http://127.0.0.1:18765/mcp/demo",
        fallback_url="http://127.0.0.1:18766/mcp/demo",
        token="demo_staff_secret_token",
        output_zip=bundle_zip,
        bridge_exe=built_exe,
        capability_url="https://example.invalid/mcp/demo/cap/" + ("a" * 64),
        allow_missing_exe=built_exe is None,
    )
    assert binfo["ok"] is True
    assert bundle_zip.is_file()
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        names = zf.namelist()
        assert any(n.endswith("canonbase-bridge.json") for n in names)
        assert any(n.endswith("一键自检.bat") for n in names)
        assert any(n.endswith("接入说明-README.md") for n in names)
        if built_exe is not None:
            assert any(n.endswith("canonbase-bridge.exe") for n in names)
        for zi in zf.infolist():
            if not zi.filename.isascii():
                assert zi.flag_bits & 0x800, f"中文文件名缺少 UTF-8 flag_bits: {zi.filename}"

    # 2. Windows 实机端到端实测：--self-test + stdio JSON-RPC 收发 + fallback_url 自动容灾
    if built_exe is None:
        return

    primary_rt, primary_cfg, _, _ = _seed_primary_runtime(tmp_path)
    primary_rt.close()
    tok_staff = "bridge_live_staff_token"
    gw_cfg = GatewayConfig(
        projects={"demo": primary_cfg},
        tokens=[
            TokenSpec(actor_id="staff-bridge", project_id="demo", role="staff_ops", token_sha256=hash_token(tok_staff)),
        ],
    )
    app = create_gateway_app(gw_cfg)

    with _LiveUvicornServer(app) as srv:
        dead_port = _free_port()
        cfg_file = tmp_path / "canonbase-bridge.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "url": f"http://127.0.0.1:{dead_port}/mcp/demo",
                    "fallback_url": f"{srv.base_url}/mcp/demo",
                    "token": tok_staff,
                    "timeout_sec": 15,
                }
            ),
            encoding="utf-8",
        )

        # 2a. --self-test 自动触发主地址失败 → fallback_url 接管成功
        st_proc = subprocess.run(
            [str(built_exe), "--self-test"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert st_proc.returncode == 0, f"--self-test 失败:\n{st_proc.stdout}\n{st_proc.stderr}"
        assert "[PASS]" in st_proc.stdout
        assert "search_knowledge" in st_proc.stdout

        # 2b. 真实 Stdio JSON-RPC 管道：initialize + tools/list + tools/call（中文参数与中文结果不乱码）
        rpc_lines = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "pytest-bridge", "version": "1.0"},
                        },
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "search_knowledge", "arguments": {"query": "服务承诺"}},
                    },
                ),
            ]
        ) + "\n"

        pipe_proc = subprocess.run(
            [str(built_exe), "--url", f"{srv.base_url}/mcp/demo", "--token", tok_staff],
            input=rpc_lines,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert pipe_proc.returncode == 0, f"stdio bridge 退出异常: {pipe_proc.stderr}"
        out_lines = [ln for ln in pipe_proc.stdout.splitlines() if ln.strip()]
        assert len(out_lines) == 3, f"期望 3 条 JSON-RPC 响应（notification 无回包），实得 {len(out_lines)}: {out_lines}"
        r1, r2, r3 = [json.loads(ln) for ln in out_lines]
        assert r1["id"] == 1 and "result" in r1
        assert r2["id"] == 2 and any(t["name"] == "search_knowledge" for t in r2["result"]["tools"])
        assert r3["id"] == 3 and "服务承诺" in r3["result"]["content"][0]["text"]
