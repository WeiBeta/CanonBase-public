"""M1 验收测试：章节局部 Patch、唯一锚点断言、乐观锁、关键帧 + Diff 一键回滚与提案审批。"""

from __future__ import annotations

from pathlib import Path

import pytest

from canonbase.core.config import LinterPolicy, ProjectConfig, RolePolicy
from canonbase.core.models import (
    ActorContext,
    CanonBaseError,
    DocumentRecord,
    PatchRequest,
    SectionRecord,
)
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository


def _setup(tmp_path: Path) -> tuple[ProjectRuntime, ActorContext]:
    db_file = tmp_path / "patch.db"
    cfg = ProjectConfig(
        project_id="patchproj",
        display_name="Patch 测试库",
        db_path=str(db_file),
        keyframe_interval=3,  # 故意设小以在单测中完整验证“关键帧 + 多步 Unified Diff 重放”
        roles={
            "admin": RolePolicy(role="admin", allowed_tools=["*"], writable_zones=["*"]),
        },
        linter=LinterPolicy(forbid_meta_annotations=True),
    )
    rt = ProjectRuntime(cfg, SQLiteCanonRepository(db_file))
    rt.seed_document(DocumentRecord(doc_id="d1", slug="d1", title="设定卷", zone="A"))
    rt.seed_section(
        SectionRecord(
            section_id="d1#s1",
            doc_id="d1",
            section_key="1",
            heading="储能规范",
            body_md="第一行：基础容量 100 GWh。\n第二行：充放电效率 90%。\n第三行：重复词 重复词。\n",
        )
    )
    admin = ActorContext(
        project_id="patchproj",
        actor_id="gemini-lore",
        role="admin",
        allowed_tools={"*"},
        writable_zones={"*"},
    )
    return rt, admin


async def test_patch_anchor_optimistic_lock_keyframe_and_rollback(tmp_path: Path) -> None:
    rt, admin = _setup(tmp_path)
    try:
        # 1. 歧义锚点（匹配 2 次）必须硬拒绝
        with pytest.raises(CanonBaseError) as e_amb:
            await rt.patch_section(
                admin,
                PatchRequest(
                    section_id="d1#s1",
                    expected_revision=1,
                    idempotency_key="k-amb",
                    mode="replace_exact",
                    target="重复词",
                    replacement="唯一词",
                    reason="测试歧义",
                ),
            )
        assert e_amb.value.code == "ANCHOR_AMBIGUOUS"

        # 2. 写前 Linter 必须硬拦截 {{ }} 批注残留
        with pytest.raises(CanonBaseError) as e_lint:
            await rt.patch_section(
                admin,
                PatchRequest(
                    section_id="d1#s1",
                    expected_revision=1,
                    idempotency_key="k-lint",
                    mode="replace_exact",
                    target="100 GWh",
                    replacement="120 GWh {{ 这里待会儿改 }}",
                    reason="测试批注阻断",
                ),
            )
        assert e_lint.value.code == "LINTER_BLOCKED"

        # 3. 连续执行 4 次局部 Patch（触发 keyframe -> diff -> keyframe -> diff 完整链）
        r1 = await rt.patch_section(
            admin,
            PatchRequest(
                section_id="d1#s1",
                expected_revision=1,
                idempotency_key="k-1",
                target="100 GWh",
                replacement="120 GWh",
                reason="升容至 120",
            ),
        )
        assert r1.new_revision == 2

        # 过期 expected_revision=1 必须报 409 REVISION_CONFLICT
        with pytest.raises(CanonBaseError) as e_rev:
            await rt.patch_section(
                admin,
                PatchRequest(
                    section_id="d1#s1",
                    expected_revision=1,
                    idempotency_key="k-stale",
                    target="90%",
                    replacement="92%",
                    reason="旧版本冲突",
                ),
            )
        assert e_rev.value.code == "REVISION_CONFLICT"
        assert e_rev.value.status_code == 409

        r2 = await rt.patch_section(
            admin,
            PatchRequest(
                section_id="d1#s1",
                expected_revision=2,
                idempotency_key="k-2",
                target="90%",
                replacement="92%",
                reason="效率调至 92%",
            ),
        )
        assert r2.new_revision == 3

        r3 = await rt.patch_section(
            admin,
            PatchRequest(
                section_id="d1#s1",
                expected_revision=3,
                idempotency_key="k-3",
                target="120 GWh",
                replacement="150 GWh",
                reason="升容至 150",
            ),
        )
        assert r3.new_revision == 4

        r4 = await rt.patch_section(
            admin,
            PatchRequest(
                section_id="d1#s1",
                expected_revision=4,
                idempotency_key="k-4",
                target="92%",
                replacement="95%",
                reason="效率调至 95%",
            ),
        )
        assert r4.new_revision == 5
        # 验证 r4 非关键帧（rev 5 % 3 != 0）
        rev4_rec = rt.repo.get_revision(r4.rev_id)
        assert rev4_rec is not None and rev4_rec.snapshot_text is None and rev4_rec.unified_diff != ""

        # 4. 一键回滚至非关键帧 r2（验证关键帧 + Diff 精确重建 + SHA-256 验签 + Append-Only）
        rb = await rt.rollback_section(
            admin,
            section_id="d1#s1",
            to_rev_id=r2.rev_id,
            expected_revision=5,
            idempotency_key="k-rb-1",
            reason="回退至 120 GWh / 92%",
        )
        assert rb.new_revision == 6
        sec_now = rt.repo.get_section("d1#s1")
        assert sec_now is not None
        assert "120 GWh" in sec_now.body_md and "92%" in sec_now.body_md
        # 原 4 条历史审计记录仍完整留存 + 1 条 rollback = 5 条
        assert len(rt.repo.list_revisions(target_kind="section", target_id="d1#s1")) == 5

        # 5. 测试 change_proposal 显式审批流（继承库 A 待回写清单模式）
        prop = await rt.submit_handoff(
            admin,
            kind="change_proposal",
            to_role="admin",
            title="专项会话提交调参提案",
            payload={
                "patches": [
                    {
                        "section_id": "d1#s1",
                        "expected_revision": 6,
                        "target": "92%",
                        "replacement": "93%",
                        "reason": "提案微调效率",
                    }
                ]
            },
        )
        assert prop.status == "pending_review"
        approved = await rt.approve_proposal(
            admin,
            item_id=prop.item_id,
            decision="approve_and_apply",
            idempotency_key="prop-apply-1",
            note="业主批准回写",
        )
        assert approved["status"] == "applied"
        assert "93%" in (rt.repo.get_section("d1#s1").body_md)  # type: ignore[union-attr]
    finally:
        rt.close()
