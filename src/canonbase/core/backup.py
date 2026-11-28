"""不可变快照备份（SQLite Online Backup API）、灾备恢复演练与外部源目录零污染守卫。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from canonbase.core.models import CanonBaseError
from canonbase.core.repository import CanonRepository


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def create_immutable_backup(
    repo: CanonRepository,
    *,
    backups_root: Path,
    project_id: str,
    trigger: str = "manual",
) -> Path:
    """在 backups/ 下新建时间戳目录，通过 Online Backup API 导出一致性快照并生成 manifest.sha256。"""
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    safe_trigger = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in trigger)
    snap_dir = backups_root / f"{ts}-{project_id}-{safe_trigger}"
    # 不可变性铁律：绝不覆盖既有快照目录
    suffix = 1
    while snap_dir.exists():
        snap_dir = backups_root / f"{ts}-{project_id}-{safe_trigger}-{suffix}"
        suffix += 1
    snap_dir.mkdir(parents=True, exist_ok=False)

    db_file = snap_dir / f"{project_id}.db"
    stats = repo.online_backup(db_file)
    db_hash = sha256_file(db_file)
    meta = {
        "project_id": project_id,
        "trigger": trigger,
        "created_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "db_file": db_file.name,
        "db_bytes": db_file.stat().st_size,
        "db_sha256": db_hash,
        "counts": stats,
    }
    meta_file = snap_dir / "snapshot.json"
    meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    manifest_lines = [
        f"{db_hash}  {db_file.name}",
        f"{sha256_file(meta_file)}  {meta_file.name}",
    ]
    (snap_dir / "manifest.sha256").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    return snap_dir


def verify_backup(snap_dir: Path) -> dict[str, object]:
    """继承库 C rehearse-recovery 思路：校验 manifest.sha256 并在临时目录做完整 SQLite 恢复演练。"""
    manifest_path = snap_dir / "manifest.sha256"
    meta_path = snap_dir / "snapshot.json"
    if not manifest_path.exists() or not meta_path.exists():
        raise CanonBaseError("BACKUP_INCOMPLETE", f"快照目录缺少校验清单或元数据: {snap_dir}")

    # 1. 逐文件 SHA-256 校验
    for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        expected_hash, fname = line.split("  ", 1)
        fp = snap_dir / fname
        if not fp.exists():
            raise CanonBaseError("BACKUP_MISSING_FILE", f"清单文件缺失: {fname}")
        actual_hash = sha256_file(fp)
        if actual_hash != expected_hash:
            raise CanonBaseError(
                "BACKUP_HASH_MISMATCH",
                f"文件 {fname} 哈希不匹配（预期 {expected_hash[:12]}，实得 {actual_hash[:12]}）",
            )

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    src_db = snap_dir / meta["db_file"]

    # 2. 复制到隔离临时目录执行 PRAGMA integrity_check 与计数复核
    with tempfile.TemporaryDirectory(prefix="canonbase_rehearse_") as td:
        temp_db = Path(td) / src_db.name
        shutil.copy2(src_db, temp_db)
        conn = sqlite3.connect(f"file:{temp_db.as_posix()}?mode=ro", uri=True)
        try:
            integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            fk_issues = conn.execute("PRAGMA foreign_key_check;").fetchall()
            if integrity != "ok":
                raise CanonBaseError("BACKUP_CORRUPT", f"SQLite integrity_check 失败: {integrity}")
            if fk_issues:
                raise CanonBaseError("BACKUP_FK_BROKEN", f"外键一致性异常: {len(fk_issues)} 条")
            rehearsed_counts = {}
            for tbl, expected_cnt in meta.get("counts", {}).items():
                if not tbl.startswith("cb_"):
                    continue
                actual_cnt = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                if actual_cnt != expected_cnt:
                    raise CanonBaseError(
                        "BACKUP_COUNT_MISMATCH",
                        f"表 {tbl} 行数不匹配（预期 {expected_cnt}，实得 {actual_cnt}）",
                    )
                rehearsed_counts[tbl] = actual_cnt
        finally:
            conn.close()

    return {
        "verified": True,
        "snap_dir": str(snap_dir),
        "integrity_check": "ok",
        "foreign_key_issues": 0,
        "counts": rehearsed_counts,
    }


def fingerprint_directory(root: Path, *, ignore_dirs: set[str] | None = None) -> dict[str, tuple[int, str]]:
    """对外部数据源目录采集只读文件指纹 {rel_path: (size, sha256)}，用于断言迁移零反向污染。"""
    skip = ignore_dirs or {"__pycache__", ".git"}
    fp_map: dict[str, tuple[int, str]] = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in skip]
        for fn in fns:
            p = Path(dp) / fn
            rel = p.relative_to(root).as_posix()
            fp_map[rel] = (p.stat().st_size, sha256_file(p))
    return fp_map


class SourceImmutabilityGuard:
    """外部数据源物理只读上下文守卫（守住“大回滚基座”铁律）。

    进入上下文前采集源目录全量文件哈希，退出时重新扫描并强制断言 0 新增、0 删除、0 字节改动。
    """

    def __init__(self, source_dir: Path) -> None:
        self.source_dir = Path(source_dir)
        self.before: dict[str, tuple[int, str]] = {}
        self.after: dict[str, tuple[int, str]] = {}

    def __enter__(self) -> SourceImmutabilityGuard:
        self.before = fingerprint_directory(self.source_dir)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.after = fingerprint_directory(self.source_dir)
        if self.before != self.after:
            added = sorted(set(self.after) - set(self.before))
            removed = sorted(set(self.before) - set(self.after))
            modified = sorted(
                k for k in (set(self.before) & set(self.after)) if self.before[k] != self.after[k]
            )
            raise CanonBaseError(
                "SOURCE_POLLUTION_DETECTED",
                f"检测到外部只读数据源被意外改动！新增={len(added)}, 删除={len(removed)}, 修改={len(modified)}",
                status_code=500,
                details={"added": added[:10], "removed": removed[:10], "modified": modified[:10]},
            )
