"""成品资产受控扫描、纯 Python 增量纯文本镜像抽取（python-docx / openpyxl / pymupdf）与冻结锁引擎。

核心红线：
1. 对受控外部资产根目录（`asset_roots`）全程严格物理只读，绝不回写或创建任何临时文件。
2. 基于 `sha256` vs `mirror_source_sha256` 增量比对：未变化的文件直接跳过抽取，实现近零维护开销。
3. 政府已报出申报件与签字封板交付件标记 `frozen=True`，底层仓储硬阻止其哈希被静默篡改。
"""

from __future__ import annotations

import hashlib
import mimetypes
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from canonbase.core.backup import sha256_file
from canonbase.core.models import AssetRecord, CanonBaseError
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import utc_now_iso

_MIME_OVERRIDES: dict[str, str] = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".pdf": "application/pdf",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


@dataclass(frozen=True)
class AssetScanRule:
    """单组受控成品目录扫描规则。"""

    root_alias: str
    rel_dir: str
    category: str
    allowed_roles: list[str]
    extensions: tuple[str, ...] = (".docx", ".xlsx", ".pdf")
    frozen: bool = False
    recursive: bool = True
    version_tag: str = ""
    exclude_substrings: tuple[str, ...] = ("~$", "_archive", "_superseded", "__pycache__")
    freeze_filename_markers: tuple[str, ...] = ()
    role_resolver: Callable[[Path], list[str]] | None = field(default=None, repr=False, compare=False)


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _make_asset_id(root_alias: str, rel_path: str) -> str:
    digest = hashlib.sha256(f"{root_alias}:{rel_path}".encode()).hexdigest()[:12]
    return f"ast-{digest}"


def extract_text_mirror(file_path: Path, *, max_chars: int = 300_000) -> tuple[str, str]:
    """纯 Python 无副作用抽取 .docx / .xlsx / .pdf / .md / .txt 纯文本镜像，返回 (mirror_text, mirror_status)。"""
    ext = file_path.suffix.lower()
    try:
        if ext == ".docx":
            import docx  # python-docx

            doc = docx.Document(str(file_path))
            parts: list[str] = []
            for para in doc.paragraphs:
                t = para.text.strip()
                if t:
                    parts.append(t)
            for tbl in doc.tables:
                for row in tbl.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    if any(cells):
                        parts.append(" | ".join(cells))
            text = "\n".join(parts)
        elif ext == ".xlsx":
            import openpyxl

            wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
            parts = []
            try:
                for sname in wb.sheetnames:
                    ws = wb[sname]
                    parts.append(f"## 工作表：{sname}")
                    for row in ws.iter_rows(values_only=True):
                        vals = [str(v).strip() for v in row if v is not None and str(v).strip() != ""]
                        if vals:
                            parts.append(" | ".join(vals))
            finally:
                wb.close()
            text = "\n".join(parts)
        elif ext == ".pdf":
            import pymupdf

            doc_pdf = pymupdf.open(str(file_path))
            parts = []
            total_len = 0
            try:
                for idx, page in enumerate(doc_pdf):
                    chunk = page.get_text("text").strip()
                    if chunk:
                        parts.append(f"[第 {idx + 1} 页]\n{chunk}")
                        total_len += len(chunk)
                        if total_len >= max_chars:
                            break
            finally:
                doc_pdf.close()
            text = "\n\n".join(parts)
        elif ext in (".md", ".txt", ".csv", ".json", ".yaml", ".yml"):
            text = file_path.read_text(encoding="utf-8", errors="replace")
        else:
            return "", "unindexed"
    except Exception as exc:
        return f"[抽取失败: {type(exc).__name__}: {exc}]", "error"

    if len(text) > max_chars:
        text = text[:max_chars] + "\n...[镜像已按上限截断]"
    return text, "fresh"


def sync_project_assets(
    runtime: ProjectRuntime,
    rules: list[AssetScanRule],
    *,
    force_reextract: bool = False,
    max_mirror_chars: int = 300_000,
) -> dict[str, Any]:
    """按受控只读扫描规则增量同步成品资产至 `cb_assets` 并更新 `cb_assets_fts` 中文索引。"""
    now = utc_now_iso()
    scanned = 0
    extracted = 0
    skipped_unchanged = 0
    errors: list[str] = []
    frozen_count = 0

    for rule in rules:
        root_str = runtime.config.asset_roots.get(rule.root_alias)
        if not root_str:
            raise CanonBaseError(
                "ROOT_UNCONFIGURED", f"项目配置未声明只读资产根别名: {rule.root_alias}", status_code=500
            )
        root_dir = Path(root_str).resolve()
        target_dir = (root_dir / rule.rel_dir).resolve()
        if not target_dir.is_relative_to(root_dir):
            raise CanonBaseError("ASSET_PATH_ESCAPE", f"目录配置越界: {rule.rel_dir}", status_code=400)
        if not target_dir.is_dir():
            continue

        iterator = sorted(target_dir.rglob("*") if rule.recursive else target_dir.iterdir())
        for fp in iterator:
            if not fp.is_file():
                continue
            if fp.suffix.lower() not in rule.extensions:
                continue
            rel_path = fp.relative_to(root_dir).as_posix()
            if any(ex in rel_path for ex in rule.exclude_substrings):
                continue
            # 严格校验相对路径无越界与盘符
            if ".." in rel_path or rel_path.startswith("/") or ":" in rel_path:
                continue

            scanned += 1
            asset_id = _make_asset_id(rule.root_alias, rel_path)
            disk_sha = sha256_file(fp)
            disk_bytes = fp.stat().st_size
            roles = rule.role_resolver(fp) if rule.role_resolver else list(rule.allowed_roles)
            existing = runtime.repo.get_asset(asset_id)

            if (
                existing is not None
                and not force_reextract
                and existing.mirror_source_sha256 == disk_sha
                and existing.mirror_status == "fresh"
            ):
                mirror_text = existing.mirror_text
                mirror_segmented = existing.mirror_segmented
                mirror_source_sha = existing.mirror_source_sha256
                mirror_status = "fresh"
                skipped_unchanged += 1
            else:
                mirror_text, mirror_status = extract_text_mirror(fp, max_chars=max_mirror_chars)
                mirror_segmented = (
                    runtime.segmenter.segment_for_index(mirror_text)
                    if mirror_status == "fresh" and mirror_text
                    else ""
                )
                mirror_source_sha = disk_sha if mirror_status == "fresh" else ""
                if mirror_status == "error":
                    errors.append(f"{rel_path}: {mirror_text}")
                else:
                    extracted += 1

            is_frozen = bool(
                rule.frozen or any(marker in fp.name for marker in rule.freeze_filename_markers)
            )
            if is_frozen:
                frozen_count += 1

            runtime.repo.upsert_asset(
                AssetRecord(
                    asset_id=asset_id,
                    title=fp.stem,
                    category=rule.category,
                    root_alias=rule.root_alias,
                    rel_path=rel_path,
                    mime_type=_guess_mime(fp),
                    bytes=disk_bytes,
                    sha256=disk_sha,
                    version_tag=rule.version_tag,
                    frozen=is_frozen,
                    allowed_roles=roles,
                    mirror_text=mirror_text,
                    mirror_segmented=mirror_segmented,
                    mirror_source_sha256=mirror_source_sha,
                    mirror_status=mirror_status,  # type: ignore[arg-type]
                    updated_at=now,
                )
            )

    return {
        "ok": len(errors) == 0,
        "scanned": scanned,
        "extracted": extracted,
        "skipped_unchanged": skipped_unchanged,
        "frozen_count": frozen_count,
        "error_count": len(errors),
        "errors": errors[:10],
    }


def verify_project_assets(runtime: ProjectRuntime) -> dict[str, Any]:
    """全量验签 `cb_assets`：校验路径无越界、磁盘文件存在、SHA-256 100% 一致与镜像新鲜度。"""
    assets = runtime.repo.list_assets()
    failures: list[str] = []
    frozen_ok = 0
    fresh_mirrors = 0

    for ast in assets:
        root_str = runtime.config.asset_roots.get(ast.root_alias)
        if not root_str:
            failures.append(f"{ast.asset_id}: root_alias '{ast.root_alias}' 未配置")
            continue
        root_dir = Path(root_str).resolve()
        fp = (root_dir / ast.rel_path).resolve()
        if not fp.is_relative_to(root_dir):
            failures.append(f"{ast.asset_id}: 路径越界 {ast.rel_path}")
            continue
        if not fp.is_file():
            failures.append(f"{ast.asset_id}: 磁盘文件缺失 {ast.rel_path}")
            continue
        actual_sha = sha256_file(fp)
        if actual_sha != ast.sha256:
            failures.append(f"{ast.asset_id}: SHA-256 不一致 ({ast.rel_path})")
            continue
        if ast.frozen:
            frozen_ok += 1
        if ast.mirror_status == "fresh" and ast.mirror_source_sha256 == ast.sha256:
            fresh_mirrors += 1

    return {
        "verified": len(failures) == 0 and len(assets) > 0,
        "total_assets": len(assets),
        "frozen_assets": frozen_ok,
        "fresh_mirrors": fresh_mirrors,
        "failure_count": len(failures),
        "failures": failures[:20],
    }
