"""Core storage tests: SQLite WAL, FTS5 Chinese 2-char & ID search, scoped params, causal edges, rulings."""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

from pathlib import Path

import pytest

from canonbase.core.config import LinterPolicy, ProjectConfig, RolePolicy
from canonbase.core.models import (
    ActorContext,
    AssetRecord,
    CanonBaseError,
    DecisionRecord,
    DocumentRecord,
    EdgeRecord,
    ParamRecord,
    SectionRecord,
)
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository


def _make_runtime(tmp_path: Path) -> tuple[ProjectRuntime, ActorContext]:
    db_file = tmp_path / "test_core.db"
    cfg = ProjectConfig(
        project_id="testproj",
        display_name="测试知识库",
        db_path=str(db_file),
        custom_dict_words=["托管", "纯托管", "泊位", "维保"],
        roles={
            "admin": RolePolicy(
                role="admin",
                allowed_tools=["*"],
                writable_zones=["*"],
                can_view_superseded=True,
            )
        },
        linter=LinterPolicy(),
    )
    repo = SQLiteCanonRepository(db_file)
    rt = ProjectRuntime(cfg, repo)
    admin = ActorContext(
        project_id="testproj",
        actor_id="tester",
        role="admin",
        allowed_tools={"*"},
        writable_zones={"*"},
        can_view_superseded=True,
    )
    return rt, admin


def test_wal_mode_and_fts5_chinese_two_char_and_id_search(tmp_path: Path) -> None:
    rt, admin = _make_runtime(tmp_path)
    try:
        jm = rt.repo.connection.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = rt.repo.connection.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert jm.lower() == "wal"
        assert fk == 1

        rt.seed_document(
            DocumentRecord(
                doc_id="doc:01",
                slug="01-charter",
                title="星港泊位运营总纲",
                allowed_roles=["admin", "staff_ops"],
            )
        )
        rt.seed_section(
            SectionRecord(
                section_id="doc:01#s1",
                doc_id="doc:01",
                section_key="1.1",
                heading="纯托管与泊位维保红线",
                body_md="本平台采用纯托管预约模式，泊位维保遵循规范 OPS-012 与费率条款 F05。",
                allowed_roles=["admin", "staff_ops"],
            )
        )

        for q in ("托管", "泊位", "OPS-012", "F05"):
            hits = rt.search_knowledge(admin, query=q, scope="sections", limit=5)
            assert len(hits) == 1, f"查询 {q!r} 未命中: {hits}"
            assert hits[0].id == "doc:01#s1"
    finally:
        rt.close()


async def test_param_scope_unbound_constraint_and_causal_graph(tmp_path: Path) -> None:
    rt, admin = _make_runtime(tmp_path)
    try:
        rt.seed_document(DocumentRecord(doc_id="doc:1", slug="1", title="总纲"))
        rt.seed_section(
            SectionRecord(
                section_id="doc:1#s1",
                doc_id="doc:1",
                section_key="1",
                heading="维保费率",
                body_md="标准泊位维保费率 8%。",
            )
        )

        with pytest.raises(CanonBaseError) as e_scope:
            await rt.upsert_param(
                admin,
                ParamRecord(
                    param_key="demo.berth.fee",
                    category="pricing",
                    name="泊位维保费",
                    scope="   ",
                    value_raw="8",
                    unit="%",
                    status="active",
                ),
                expected_revision=None,
                idempotency_key="p-empty-scope",
            )
        assert e_scope.value.code == "INVALID_PARAM"

        with pytest.raises(CanonBaseError) as e_unbound:
            await rt.upsert_param(
                admin,
                ParamRecord(
                    param_key="demo.power.pending",
                    category="ops",
                    name="待定功率",
                    scope="示范测试作用域",
                    value_raw="999",
                    status="unbound",
                ),
                expected_revision=None,
                idempotency_key="p-unbound-val",
            )
        assert e_unbound.value.code == "UNBOUND_CARRIES_VALUE"

        res = await rt.upsert_param(
            admin,
            ParamRecord(
                param_key="demo.berth.fee",
                category="pricing",
                name="泊位维保费",
                scope="星港全站/标准商用泊位/2026 年度",
                value_raw="8",
                unit="%",
                status="active",
                source_section_id="doc:1#s1",
            ),
            expected_revision=None,
            idempotency_key="p-valid-1",
        )
        assert res["new_revision"] == 1

        res_dup = await rt.upsert_param(
            admin,
            ParamRecord(
                param_key="demo.berth.fee",
                category="pricing",
                name="泊位维保费",
                scope="星港全站/标准商用泊位/2026 年度",
                value_raw="8",
                unit="%",
                status="active",
            ),
            expected_revision=1,
            idempotency_key="p-valid-1",
        )
        assert res_dup["idempotent_replay"] is True

        rt.repo.upsert_asset(
            AssetRecord(
                asset_id="asset:contract-01",
                title="标准服务协议",
                category="public_contract",
                root_alias="demo_assets",
                rel_path="public_handbook.md",
                mime_type="text/markdown",
                bytes=1024,
                sha256="a" * 64,
                frozen=True,
            )
        )
        await rt.link_edge(
            admin,
            EdgeRecord(
                from_kind="param",
                from_id="demo.berth.fee",
                to_kind="section",
                to_id="doc:1#s1",
                edge_type="depends_on",
            ),
        )
        await rt.link_edge(
            admin,
            EdgeRecord(
                from_kind="section",
                from_id="doc:1#s1",
                to_kind="asset",
                to_id="asset:contract-01",
                edge_type="rendered_in",
            ),
        )
        impact = rt.trace_impact(
            admin, node_kind="param", node_id="demo.berth.fee", direction="downstream", depth=2
        )
        ids = {n["id"] for n in impact["nodes"]}
        assert {"doc:1#s1", "asset:contract-01"} <= ids

        with pytest.raises(CanonBaseError) as e_frozen:
            rt.repo.upsert_asset(
                AssetRecord(
                    asset_id="asset:contract-01",
                    title="标准服务协议",
                    category="public_contract",
                    root_alias="demo_assets",
                    rel_path="public_handbook.md",
                    mime_type="text/markdown",
                    bytes=2048,
                    sha256="b" * 64,
                    frozen=True,
                )
            )
        assert e_frozen.value.code == "ASSET_FROZEN"

        with pytest.raises(CanonBaseError) as e_path:
            rt.repo.upsert_asset(
                AssetRecord(
                    asset_id="asset:bad",
                    title="越界路径",
                    category="sop",
                    root_alias="demo_assets",
                    rel_path="../outside.md",
                    mime_type="text/plain",
                    bytes=10,
                    sha256="c" * 64,
                )
            )
        assert e_path.value.code == "ASSET_INVALID"

        await rt.record_decision(
            admin,
            DecisionRecord(
                decision_id="DEC-1",
                decision_type="ruling",
                target_ref="OPS-012",
                status="active",
                title="泊位调度裁定 v1",
                summary="按 v1 执行",
            ),
            idempotency_key="dec-1",
        )
        with pytest.raises(CanonBaseError) as e_dup_ruling:
            await rt.record_decision(
                admin,
                DecisionRecord(
                    decision_id="DEC-2",
                    decision_type="ruling",
                    target_ref="OPS-012",
                    status="active",
                    title="泊位调度裁定 v2（未作废 v1）",
                    summary="冲突裁定",
                ),
                idempotency_key="dec-2",
            )
        assert e_dup_ruling.value.code == "DECISION_CONFLICT"
    finally:
        rt.close()
