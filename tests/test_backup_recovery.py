"""M1 验收测试：SQLite Online Backup 不可变快照、临时目录恢复演练与外部数据源零污染守卫。"""

from __future__ import annotations

from pathlib import Path

import pytest

from canonbase.core.backup import (
    SourceImmutabilityGuard,
    create_immutable_backup,
    verify_backup,
)
from canonbase.core.models import CanonBaseError, DocumentRecord, SectionRecord
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository


def test_online_backup_and_rehearse_recovery(tmp_path: Path) -> None:
    db_file = tmp_path / "live" / "demo.db"
    backups_root = tmp_path / "backups"
    repo = SQLiteCanonRepository(db_file)
    try:
        repo.initialize()
        repo.upsert_document(DocumentRecord(doc_id="d1", slug="d1", title="主文档"))
        repo.upsert_section(
            SectionRecord(
                section_id="d1#s1",
                doc_id="d1",
                section_key="1",
                heading="章节一",
                body_md="快照内容验证",
            )
        )

        snap_dir = create_immutable_backup(
            repo, backups_root=backups_root, project_id="demo", trigger="unit_test"
        )
        assert (snap_dir / "manifest.sha256").exists()
        assert (snap_dir / "snapshot.json").exists()

        # 隔离临时目录完整校验
        res = verify_backup(snap_dir)
        assert res["verified"] is True
        assert res["integrity_check"] == "ok"
        assert res["foreign_key_issues"] == 0
        assert res["counts"]["cb_sections"] == 1  # type: ignore[index]

        # 篡改快照文件必须立即被 manifest.sha256 检出拦截
        (snap_dir / "snapshot.json").write_text("tampered", encoding="utf-8")
        with pytest.raises(CanonBaseError) as exc:
            verify_backup(snap_dir)
        assert exc.value.code == "BACKUP_HASH_MISMATCH"
    finally:
        repo.close()


def test_source_immutability_guard_detects_any_pollution(tmp_path: Path) -> None:
    src_dir = tmp_path / "readonly_source"
    src_dir.mkdir()
    f1 = src_dir / "canon.md"
    f1.write_text("原始真源不可触碰", encoding="utf-8")

    # 纯只读访问通过
    with SourceImmutabilityGuard(src_dir):
        assert f1.read_text(encoding="utf-8") == "原始真源不可触碰"

    # 任何反向污染（新增/修改）必须立刻抛出 SOURCE_POLLUTION_DETECTED
    with pytest.raises(CanonBaseError) as exc:
        with SourceImmutabilityGuard(src_dir):
            (src_dir / "stray.tmp").write_text("oops", encoding="utf-8")
    assert exc.value.code == "SOURCE_POLLUTION_DETECTED"
