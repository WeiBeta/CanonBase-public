"""RBAC isolation, inline redaction block stripping, anti-hallucination STUBs, and declarative YAML linter tests."""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

from pathlib import Path

from canonbase.core.config import load_project_config
from canonbase.core.models import ActorContext, DocumentRecord, SectionRecord
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository


def _build_demo_sandbox(tmp_path: Path) -> ProjectRuntime:
    repo_root = Path(__file__).resolve().parent.parent
    cfg = load_project_config(repo_root / "configs" / "projects" / "demo.yaml", base_dir=repo_root)
    cfg.db_path = str(tmp_path / "demo_rbac.db")
    rt = ProjectRuntime(cfg, SQLiteCanonRepository(cfg.db_path))

    rt.seed_document(
        DocumentRecord(
            doc_id="demo:01",
            slug="01-charter",
            title="星港运营总纲",
            allowed_roles=["admin_full", "staff_ops", "public"],
        )
    )
    rt.seed_section(
        SectionRecord(
            section_id="demo:01#s1",
            doc_id="demo:01",
            section_key="1",
            heading="泊位预约与费率",
            body_md=(
                "星港全站共设 24 座标准停靠泊位，标准维保费率为 8%。\n"
                "<!-- cb:roles=admin_full -->\n"
                "内部机密：控股比例与内部估值 9.5 亿信用点，保密底价 4.2%。\n"
                "<!-- /cb -->\n"
                "异常赔付遵循《星港标准维保协议》与人工复核流程。"
            ),
            allowed_roles=["admin_full", "staff_ops", "public"],
        )
    )

    rt.seed_document(
        DocumentRecord(
            doc_id="demo:03",
            slug="03-vault",
            title="离线密钥金库管理规程",
            allowed_roles=["admin_full"],
            stub_summary="🔒 本规程仅限 admin_full 查阅；普通岗位严禁猜测离线密钥分割细节。",
        )
    )
    rt.seed_section(
        SectionRecord(
            section_id="demo:03#s1",
            doc_id="demo:03",
            section_key="1",
            heading="金库代号",
            body_md="内部代号 Project-Obsidian 采用 3-of-5 门限分割。",
            allowed_roles=["admin_full"],
            stub_summary="🔒 离线金库门限细节不可见（STUB）。",
        )
    )
    return rt


def _actor(role: str, max_chars: int = 25000) -> ActorContext:
    return ActorContext(
        project_id="demo",
        actor_id=f"user-{role}",
        role=role,
        allowed_tools={"get_index_brief", "search_knowledge", "get_section", "assemble_document", "lint_outgoing_draft"},
        writable_zones={"*"} if role == "admin_full" else set(),
        max_assemble_chars=max_chars,
    )


def test_rbac_inline_redaction_stub_and_linter(tmp_path: Path) -> None:
    rt = _build_demo_sandbox(tmp_path)
    try:
        staff = _actor("staff_ops")
        admin = _actor("admin_full")

        # 1. staff_ops reads demo:01#s1 -> inline admin block stripped with zero leakage
        sec_staff = rt.get_section(staff, "demo:01#s1")
        assert sec_staff["stubbed"] is False
        assert "标准停靠泊位" in sec_staff["body_md"]
        assert "9.5 亿" not in sec_staff["body_md"]
        assert "保密底价" not in sec_staff["body_md"]
        assert sec_staff["inline_redacted_blocks"] == 1

        # 2. FTS5 search never leaks restricted documents or inline secret text
        assert rt.search_knowledge(staff, query="Obsidian", scope="sections") == []
        hits = rt.search_knowledge(staff, query="停靠泊位", scope="sections")
        assert len(hits) == 1
        assert "保密底价" not in hits[0].snippet

        # 3. staff_ops reads admin-only doc -> anti-hallucination STUB
        doc3_staff = rt.assemble_document(staff, "demo:03")
        assert doc3_staff["stubbed_document"] is True
        assert "严禁猜测" in doc3_staff["full_markdown"]
        assert "Project-Obsidian" not in doc3_staff["full_markdown"]

        # 4. admin_full reads full text cleanly
        sec_admin = rt.get_section(admin, "demo:01#s1")
        assert "保密底价" in sec_admin["body_md"]
        doc3_admin = rt.assemble_document(admin, "demo:03")
        assert doc3_admin["stubbed_document"] is False
        assert "Project-Obsidian" in doc3_admin["full_markdown"]

        # 5. Outgoing draft linter hard-blocks internal leaks + illegal promises + TBD placeholders
        bad_draft = (
            "我们承诺百分百包赔且系统自动终审通过！\n"
            "公司内部估值与保密底价详见 Project-Obsidian，【待补充条款】。"
        )
        lint = rt.lint_outgoing_draft(staff, text=bad_draft, audience="public")
        assert lint.passed is False
        rule_ids = {v.rule_id for v in lint.violations}
        assert {
            "CORE-PUBLIC-TBD",
            "DEMO-LEAK-FINANCE",
            "DEMO-LEAK-VAULT",
            "DEMO-LEGAL-PROMISE",
        } <= rule_ids

        # 6. Clean public draft passes with 0 blockers
        good_draft = "星港全站共设 24 座标准泊位，依据《星港标准维保协议》及人工复核流程处理异常。"
        ok_lint = rt.lint_outgoing_draft(staff, text=good_draft, audience="public")
        assert ok_lint.passed is True
        assert ok_lint.blocker_count == 0
    finally:
        rt.close()
