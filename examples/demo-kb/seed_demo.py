"""Seed a complete runnable Demo Knowledge Base (`demo`) for CanonBase (大罗洞观).

Usage:
    uv run python examples/demo-kb/seed_demo.py
"""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from canonbase.compiler.web_builder import compile_static_web_for_role
from canonbase.core.assets import AssetScanRule, sync_project_assets
from canonbase.core.config import load_project_config
from canonbase.core.models import (
    ActorContext,
    DecisionRecord,
    DocumentRecord,
    EdgeRecord,
    ParamRecord,
    SectionRecord,
)
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository

REPO_ROOT = Path(__file__).resolve().parents[2]


async def seed_demo_kb(
    *,
    config_path: Path | None = None,
    db_path: Path | None = None,
    web_out_dir: Path | None = None,
) -> dict[str, object]:
    """Populate `demo` SQLite KB with documents, inline redaction, STUB, params, edges, and assets."""
    cfg_path = (config_path or (REPO_ROOT / "configs" / "projects" / "demo.yaml")).resolve()
    cfg = load_project_config(cfg_path)
    if db_path is not None:
        cfg.db_path = str(db_path.resolve())
    else:
        cfg.db_path = str((REPO_ROOT / cfg.db_path).resolve())

    # Resolve asset root relative to repo root
    assets_root = (REPO_ROOT / "examples" / "demo-kb" / "assets").resolve()
    cfg.asset_roots = {"demo_assets": str(assets_root)}

    target_db = Path(cfg.db_path)
    target_db.parent.mkdir(parents=True, exist_ok=True)
    if target_db.exists():
        target_db.unlink()

    repo = SQLiteCanonRepository(target_db)
    rt = ProjectRuntime(cfg, repo)
    admin = ActorContext(
        project_id=cfg.project_id,
        actor_id="seed-script",
        role="admin_full",
        allowed_tools={"*"},
        writable_zones={"*"},
        can_view_superseded=True,
    )

    try:
        # 1. Public + inline-redacted document
        rt.seed_document(
            DocumentRecord(
                doc_id="demo:01",
                slug="01-starport-charter",
                title="01 星港泊位与运营总纲",
                doc_type="policy",
                zone="A",
                allowed_roles=["admin_full", "staff_ops", "public"],
                summary="星港泊位预约、维保费率与对外公开口径总纲。",
            )
        )
        rt.seed_section(
            SectionRecord(
                section_id="demo:01#s1",
                doc_id="demo:01",
                section_key="1.1",
                heading="泊位预约与标准维保费率",
                body_md=(
                    "星港全站共设 24 座标准停靠泊位，对外采用纯托管预约模式，标准维保费率为 8%。\n"
                    "所有异常赔付均依据《星港标准维保协议》及人工复核流程处理。\n"
                    "<!-- cb:roles=admin_full -->\n"
                    "【管理层机密】内部估值 9.5 亿信用点，保密底价可下浮至 4.2%，董事储备金账户仅限总监审批。\n"
                    "<!-- /cb -->\n"
                    "日常运维团队可通过 MCP 查询标准参数与公开手册。"
                ),
                allowed_roles=["admin_full", "staff_ops", "public"],
            )
        )

        # 2. Staff-only SOP document
        rt.seed_document(
            DocumentRecord(
                doc_id="demo:02",
                slug="02-ops-emergency-sop",
                title="02 泊位异常与应急预案 SOP",
                doc_type="sop",
                zone="A",
                allowed_roles=["admin_full", "staff_ops"],
                stub_summary="🔒 本 SOP 仅向内部运维人员开放，对外口径请以《01 星港泊位与运营总纲》为准。",
                summary="泊位断电、燃料管线预警与人工复核升级流程。",
            )
        )
        rt.seed_section(
            SectionRecord(
                section_id="demo:02#s1",
                doc_id="demo:02",
                section_key="2.1",
                heading="三级响应与工单升级",
                body_md=(
                    "触发二级以上泊位预警后，15 分钟内由值班工程师拉起人工复核单（工单号前缀 OPS-INC）。\n"
                    "禁止在对外公告中承诺「绝对零故障」或「百分百包赔」。"
                ),
                allowed_roles=["admin_full", "staff_ops"],
            )
        )

        # 3. Admin-only STUB-protected document (prevents Agent hallucination)
        rt.seed_document(
            DocumentRecord(
                doc_id="demo:03",
                slug="03-vault-protocol",
                title="03 离线密钥金库管理规程",
                doc_type="security",
                zone="A",
                allowed_roles=["admin_full"],
                stub_summary=(
                    "🔒 【防脑补 STUB】本规程仅限 admin_full 查阅；普通岗位与外部 Agent "
                    "严禁猜测离线密钥分割方案或金库口令，请升级至安全值班官处理。"
                ),
                summary="离线金库权限分割与审计留痕细则。",
            )
        )
        rt.seed_section(
            SectionRecord(
                section_id="demo:03#s1",
                doc_id="demo:03",
                section_key="3.1",
                heading="金库代号与分割门限",
                body_md="内部代号 Project-Obsidian 采用 3-of-5 门限分割，离线金库密码每季度轮换。",
                allowed_roles=["admin_full"],
                stub_summary="🔒 离线金库门限细节不可见（STUB）。",
            )
        )

        # 4. Scoped parameters (mandatory scope + public fallback wording)
        await rt.upsert_param(
            admin,
            ParamRecord(
                param_key="demo.berth.maintenance_fee_rate",
                category="pricing",
                name="标准泊位维保费率",
                scope="星港全站/标准商用泊位/2026 年度对外挂牌",
                value_raw="8",
                unit="%",
                status="active",
                allowed_roles=["admin_full", "staff_ops", "public"],
                fallback_wording="标准商用泊位维保费率以当期公开价目表为准（当前为 8%）。",
                source_section_id="demo:01#s1",
            ),
            expected_revision=None,
            idempotency_key="seed-param-fee-rate",
            reason="Initialize demo maintenance fee rate",
        )
        await rt.upsert_param(
            admin,
            ParamRecord(
                param_key="demo.berth.internal_floor_rate",
                category="pricing_internal",
                name="大客户保密底价费率",
                scope="星港全站/战略协议/管理层审批底线",
                value_raw="4.2",
                unit="%",
                status="active",
                allowed_roles=["admin_full"],
                fallback_wording="大客户阶梯费率需提交商务委员会单独评估。",
                source_section_id="demo:01#s1",
            ),
            expected_revision=None,
            idempotency_key="seed-param-floor-rate",
            reason="Initialize admin-only floor rate",
        )

        # 5. Anti-overcorrection decision record
        await rt.record_decision(
            admin,
            DecisionRecord(
                decision_id="DEC-DEMO-001",
                decision_type="ruling",
                target_ref="demo:01#s1",
                status="active",
                title="有意为之：对外严禁使用自动终审措辞",
                summary="所有异常赔付必须经过人工复核，禁止 Agent 将「人工复核」优化改写为「系统自动终审」。",
                rationale="避免对外产生越权法律承诺，保持人工终审底线。",
            ),
            idempotency_key="seed-dec-001",
            reason="Seed anti-overcorrection guardrail",
        )

        # 6. Read-only controlled asset sync (public + admin-only)
        rules = [
            AssetScanRule(
                root_alias="demo_assets",
                rel_dir=".",
                category="handbook",
                allowed_roles=["admin_full", "staff_ops", "public"],
                extensions=(".md",),
                recursive=False,
                version_tag="demo-v1.0",
                exclude_substrings=("board_memo",),
            ),
            AssetScanRule(
                root_alias="demo_assets",
                rel_dir=".",
                category="board_confidential",
                allowed_roles=["admin_full"],
                extensions=(".md",),
                frozen=True,
                recursive=False,
                version_tag="demo-v1.0-frozen",
                exclude_substrings=("public_handbook",),
            ),
        ]
        asset_sync = sync_project_assets(rt, rules)

        # 7. Causal dependency edges: param -> section -> asset
        pub_asset = next(a for a in rt.repo.list_assets() if "public_handbook" in a.rel_path)
        await rt.link_edge(
            admin,
            EdgeRecord(
                from_kind="param",
                from_id="demo.berth.maintenance_fee_rate",
                to_kind="section",
                to_id="demo:01#s1",
                edge_type="depends_on",
            ),
        )
        await rt.link_edge(
            admin,
            EdgeRecord(
                from_kind="section",
                from_id="demo:01#s1",
                to_kind="asset",
                to_id=pub_asset.asset_id,
                edge_type="rendered_in",
            ),
        )

        # 8. Compile role-isolated offline static Web snapshots
        web_root = (web_out_dir or (REPO_ROOT / "dist" / "web")).resolve()
        web_stats: dict[str, object] = {}
        for role in ("public", "staff_ops", "admin_full"):
            web_stats[role] = compile_static_web_for_role(
                rt, role=role, output_dir=web_root / f"demo-{role}"
            )

        return {
            "ok": True,
            "db_path": str(target_db),
            "assets_sync": asset_sync,
            "web_compiled_roles": sorted(web_stats.keys()),
            "web_root": str(web_root),
        }
    finally:
        rt.close()


def main() -> int:
    result = asyncio.run(seed_demo_kb())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
