"""SQLite 3.50+ 通用内核仓储实现（严格遵循 CanonRepository 协议）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections import deque
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

from canonbase.core.models import (
    AssetRecord,
    CanonBaseError,
    DecisionRecord,
    DocumentRecord,
    EdgeRecord,
    HandoffRecord,
    ImpactReport,
    ParamRecord,
    RevisionRecord,
    SearchHit,
    SectionRecord,
)


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SQLiteCanonRepository:
    """基于单文件 SQLite WAL 的 CanonRepository 实现。"""

    def __init__(self, db_path: str | Path, *, read_only: bool = False) -> None:
        self.db_path = Path(db_path)
        self.read_only = read_only
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if self.read_only and str(self.db_path) != ":memory:":
            uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(
                uri,
                uri=True,
                timeout=5.0,
                check_same_thread=False,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            self._conn = conn
            return conn

        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            check_same_thread=False,
            isolation_level=None,  # 显式事务控制
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        self._conn = conn
        return conn

    @property
    def connection(self) -> sqlite3.Connection:
        """仅供同库项目插件执行受控 DDL/查询使用。"""
        with self._lock:
            return self._connect()

    def initialize(self) -> None:
        if self.read_only:
            with self._lock:
                self._connect()
            return
        with self._lock:
            conn = self._connect()
            ddl = resources.files("canonbase.core.storage").joinpath("schema_core.sql").read_text(
                encoding="utf-8"
            )
            conn.executescript(ddl)
            now = utc_now_iso()
            conn.execute(
                """INSERT INTO cb_meta(key, value, updated_at) VALUES ('schema_version', '1', ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (now,),
            )

    def execute_plugin_schema(self, ddl_sql: str) -> None:
        """执行项目扩展领域表 DDL（同库双层 Schema）。"""
        if self.read_only:
            return
        with self._lock:
            conn = self._connect()
            conn.executescript(ddl_sql)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                if not self.read_only:
                    try:
                        self._conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                    except sqlite3.Error:
                        pass
                self._conn.close()
                self._conn = None

    # ---------- 辅助行转换 ----------
    @staticmethod
    def _row_to_doc(r: sqlite3.Row) -> DocumentRecord:
        return DocumentRecord(
            doc_id=r["doc_id"],
            slug=r["slug"],
            title=r["title"],
            doc_kind=r["doc_kind"],
            zone=r["zone"],
            dev_stage=r["dev_stage"],
            disclosure_level=r["disclosure_level"],
            confidence=r["confidence"],
            allowed_roles=json.loads(r["allowed_roles_json"]),
            stub_summary=r["stub_summary"],
            status=r["status"],
            sort_order=r["sort_order"],
            revision=r["revision"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_section(r: sqlite3.Row) -> SectionRecord:
        return SectionRecord(
            section_id=r["section_id"],
            doc_id=r["doc_id"],
            parent_section_id=r["parent_section_id"],
            section_key=r["section_key"],
            heading=r["heading"],
            level=r["level"],
            sort_order=r["sort_order"],
            body_md=r["body_md"],
            body_segmented=r["body_segmented"],
            allowed_roles=json.loads(r["allowed_roles_json"]),
            stub_summary=r["stub_summary"],
            dev_stage=r["dev_stage"],
            disclosure_level=r["disclosure_level"],
            status=r["status"],
            content_sha256=r["content_sha256"],
            revision=r["revision"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_param(r: sqlite3.Row) -> ParamRecord:
        return ParamRecord(
            param_key=r["param_key"],
            category=r["category"],
            name=r["name"],
            scope=r["scope"],
            value_raw=r["value_raw"],
            value_scale=r["value_scale"],
            unit=r["unit"],
            status=r["status"],
            fallback_wording=r["fallback_wording"],
            allowed_roles=json.loads(r["allowed_roles_json"]),
            zone=r["zone"],
            source_section_id=r["source_section_id"],
            notes=r["notes"],
            revision=r["revision"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_decision(r: sqlite3.Row) -> DecisionRecord:
        return DecisionRecord(
            decision_id=r["decision_id"],
            decision_type=r["decision_type"],
            target_ref=r["target_ref"],
            zone=r["zone"],
            status=r["status"],
            title=r["title"],
            summary=r["summary"],
            old_claim=r["old_claim"],
            new_claim=r["new_claim"],
            close_mode=r["close_mode"],
            needs_live_verify=bool(r["needs_live_verify"]),
            confirmed_by=r["confirmed_by"],
            allowed_roles=json.loads(r["allowed_roles_json"]),
            effective_date=r["effective_date"],
            revision=r["revision"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_edge(r: sqlite3.Row) -> EdgeRecord:
        return EdgeRecord(
            edge_id=r["edge_id"],
            from_kind=r["from_kind"],
            from_id=r["from_id"],
            to_kind=r["to_kind"],
            to_id=r["to_id"],
            edge_type=r["edge_type"],
            metadata=json.loads(r["metadata_json"]),
            created_at=r["created_at"],
        )

    @staticmethod
    def _row_to_asset(r: sqlite3.Row) -> AssetRecord:
        return AssetRecord(
            asset_id=r["asset_id"],
            title=r["title"],
            category=r["category"],
            root_alias=r["root_alias"],
            rel_path=r["rel_path"],
            mime_type=r["mime_type"],
            bytes=r["bytes"],
            sha256=r["sha256"],
            version_tag=r["version_tag"],
            frozen=bool(r["frozen"]),
            allowed_roles=json.loads(r["allowed_roles_json"]),
            mirror_text=r["mirror_text"],
            mirror_segmented=r["mirror_segmented"],
            mirror_source_sha256=r["mirror_source_sha256"],
            mirror_status=r["mirror_status"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_revision(r: sqlite3.Row) -> RevisionRecord:
        return RevisionRecord(
            rev_id=r["rev_id"],
            idempotency_key=r["idempotency_key"],
            actor_id=r["actor_id"],
            actor_role=r["actor_role"],
            target_kind=r["target_kind"],
            target_id=r["target_id"],
            action=r["action"],
            before_revision=r["before_revision"],
            after_revision=r["after_revision"],
            before_sha256=r["before_sha256"],
            after_sha256=r["after_sha256"],
            unified_diff=r["unified_diff"],
            snapshot_text=r["snapshot_text"],
            reason=r["reason"],
            created_at=r["created_at"],
        )

    @staticmethod
    def _row_to_handoff(r: sqlite3.Row) -> HandoffRecord:
        return HandoffRecord(
            item_id=r["item_id"],
            kind=r["kind"],
            zone=r["zone"],
            from_actor=r["from_actor"],
            to_role=r["to_role"],
            title=r["title"],
            body_md=r["body_md"],
            payload=json.loads(r["payload_json"]),
            status=r["status"],
            resolution_note=r["resolution_note"],
            linked_rev_id=r["linked_rev_id"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    # ---------- Documents & Sections ----------
    def upsert_document(self, doc: DocumentRecord) -> DocumentRecord:
        now = utc_now_iso()
        created = doc.created_at or now
        updated = doc.updated_at or now
        with self._lock:
            conn = self._connect()
            conn.execute(
                """INSERT INTO cb_documents(
                       doc_id, slug, title, doc_kind, zone, dev_stage, disclosure_level,
                       confidence, allowed_roles_json, stub_summary, status, sort_order,
                       revision, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(doc_id) DO UPDATE SET
                       slug=excluded.slug, title=excluded.title, doc_kind=excluded.doc_kind,
                       zone=excluded.zone, dev_stage=excluded.dev_stage,
                       disclosure_level=excluded.disclosure_level, confidence=excluded.confidence,
                       allowed_roles_json=excluded.allowed_roles_json, stub_summary=excluded.stub_summary,
                       status=excluded.status, sort_order=excluded.sort_order,
                       revision=excluded.revision, updated_at=excluded.updated_at""",
                (
                    doc.doc_id,
                    doc.slug,
                    doc.title,
                    doc.doc_kind,
                    doc.zone,
                    doc.dev_stage,
                    doc.disclosure_level,
                    doc.confidence,
                    json.dumps(doc.allowed_roles, ensure_ascii=False),
                    doc.stub_summary,
                    doc.status,
                    doc.sort_order,
                    doc.revision,
                    created,
                    updated,
                ),
            )
            res = self.get_document(doc.doc_id)
            assert res is not None
            return res

    def get_document(self, doc_id: str) -> DocumentRecord | None:
        with self._lock:
            row = self._connect().execute(
                "SELECT * FROM cb_documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            return self._row_to_doc(row) if row else None

    def list_documents(self, *, status: str | None = "active") -> list[DocumentRecord]:
        with self._lock:
            conn = self._connect()
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM cb_documents ORDER BY sort_order, doc_id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM cb_documents WHERE status = ? ORDER BY sort_order, doc_id",
                    (status,),
                ).fetchall()
            return [self._row_to_doc(r) for r in rows]

    def upsert_section(self, section: SectionRecord) -> SectionRecord:
        now = section.updated_at or utc_now_iso()
        digest = section.content_sha256 or sha256_text(section.body_md)
        with self._lock:
            conn = self._connect()
            conn.execute(
                """INSERT INTO cb_sections(
                       section_id, doc_id, parent_section_id, section_key, heading, level,
                       sort_order, body_md, body_segmented, allowed_roles_json, stub_summary,
                       dev_stage, disclosure_level, status, content_sha256, revision, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(section_id) DO UPDATE SET
                       doc_id=excluded.doc_id, parent_section_id=excluded.parent_section_id,
                       section_key=excluded.section_key, heading=excluded.heading,
                       level=excluded.level, sort_order=excluded.sort_order,
                       body_md=excluded.body_md, body_segmented=excluded.body_segmented,
                       allowed_roles_json=excluded.allowed_roles_json, stub_summary=excluded.stub_summary,
                       dev_stage=excluded.dev_stage, disclosure_level=excluded.disclosure_level,
                       status=excluded.status, content_sha256=excluded.content_sha256,
                       revision=excluded.revision, updated_at=excluded.updated_at""",
                (
                    section.section_id,
                    section.doc_id,
                    section.parent_section_id,
                    section.section_key,
                    section.heading,
                    section.level,
                    section.sort_order,
                    section.body_md,
                    section.body_segmented,
                    json.dumps(section.allowed_roles, ensure_ascii=False),
                    section.stub_summary,
                    section.dev_stage,
                    section.disclosure_level,
                    section.status,
                    digest,
                    section.revision,
                    now,
                ),
            )
            res = self.get_section(section.section_id)
            assert res is not None
            return res

    def get_section(self, section_id: str) -> SectionRecord | None:
        with self._lock:
            row = self._connect().execute(
                "SELECT * FROM cb_sections WHERE section_id = ?", (section_id,)
            ).fetchone()
            return self._row_to_section(row) if row else None

    def list_sections(
        self, doc_id: str, *, status: str | None = "active"
    ) -> list[SectionRecord]:
        with self._lock:
            conn = self._connect()
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM cb_sections WHERE doc_id = ? ORDER BY sort_order, section_id",
                    (doc_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM cb_sections WHERE doc_id = ? AND status = ? ORDER BY sort_order, section_id",
                    (doc_id, status),
                ).fetchall()
            return [self._row_to_section(r) for r in rows]

    def update_section_atomic(
        self,
        *,
        section_id: str,
        expected_revision: int,
        new_body_md: str,
        new_body_segmented: str,
        new_sha256: str,
        revision_record: RevisionRecord,
    ) -> tuple[SectionRecord, RevisionRecord]:
        now = utc_now_iso()
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """UPDATE cb_sections
                       SET body_md = ?, body_segmented = ?, content_sha256 = ?,
                           revision = revision + 1, updated_at = ?
                       WHERE section_id = ? AND revision = ?""",
                    (new_body_md, new_body_segmented, new_sha256, now, section_id, expected_revision),
                )
                if cur.rowcount != 1:
                    existing = conn.execute(
                        "SELECT revision FROM cb_sections WHERE section_id = ?", (section_id,)
                    ).fetchone()
                    conn.execute("ROLLBACK;")
                    if existing is None:
                        raise CanonBaseError("NOT_FOUND", f"章节不存在: {section_id}", status_code=404)
                    raise CanonBaseError(
                        "REVISION_CONFLICT",
                        f"乐观锁冲突：期望版本 {expected_revision}，当前版本 {existing['revision']}",
                        status_code=409,
                        details={
                            "section_id": section_id,
                            "expected_revision": expected_revision,
                            "current_revision": existing["revision"],
                        },
                    )

                rev_cur = conn.execute(
                    """INSERT INTO cb_revisions(
                           idempotency_key, actor_id, actor_role, target_kind, target_id,
                           action, before_revision, after_revision, before_sha256, after_sha256,
                           unified_diff, snapshot_text, reason, created_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        revision_record.idempotency_key,
                        revision_record.actor_id,
                        revision_record.actor_role,
                        revision_record.target_kind,
                        revision_record.target_id,
                        revision_record.action,
                        revision_record.before_revision,
                        revision_record.after_revision,
                        revision_record.before_sha256,
                        revision_record.after_sha256,
                        revision_record.unified_diff,
                        revision_record.snapshot_text,
                        revision_record.reason,
                        revision_record.created_at or now,
                    ),
                )
                rev_id = int(rev_cur.lastrowid)
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

            updated_sec = self.get_section(section_id)
            saved_rev = self.get_revision(rev_id)
            assert updated_sec is not None and saved_rev is not None
            return updated_sec, saved_rev

    # ---------- Params ----------
    def upsert_param_atomic(
        self,
        param: ParamRecord,
        *,
        expected_revision: int | None,
        revision_record: RevisionRecord,
    ) -> tuple[ParamRecord, RevisionRecord]:
        now = utc_now_iso()
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT revision FROM cb_params WHERE param_key = ?", (param.param_key,)
                ).fetchone()
                if existing is not None:
                    cur_rev = int(existing["revision"])
                    if expected_revision is not None and cur_rev != expected_revision:
                        conn.execute("ROLLBACK;")
                        raise CanonBaseError(
                            "REVISION_CONFLICT",
                            f"参数乐观锁冲突：期望版本 {expected_revision}，当前版本 {cur_rev}",
                            status_code=409,
                            details={
                                "param_key": param.param_key,
                                "expected_revision": expected_revision,
                                "current_revision": cur_rev,
                            },
                        )
                    new_rev = cur_rev + 1
                    conn.execute(
                        """UPDATE cb_params SET
                               category=?, name=?, scope=?, value_raw=?, value_scale=?,
                               unit=?, status=?, fallback_wording=?, allowed_roles_json=?,
                               zone=?, source_section_id=?, notes=?, revision=?, updated_at=?
                           WHERE param_key=?""",
                        (
                            param.category,
                            param.name,
                            param.scope,
                            param.value_raw,
                            param.value_scale,
                            param.unit,
                            param.status,
                            param.fallback_wording,
                            json.dumps(param.allowed_roles, ensure_ascii=False),
                            param.zone,
                            param.source_section_id,
                            param.notes,
                            new_rev,
                            now,
                            param.param_key,
                        ),
                    )
                    before_rev = cur_rev
                else:
                    if expected_revision not in (None, 0):
                        conn.execute("ROLLBACK;")
                        raise CanonBaseError(
                            "REVISION_CONFLICT",
                            f"参数不存在但传入了非零期望版本: {expected_revision}",
                            status_code=409,
                        )
                    before_rev = 0
                    new_rev = 1
                    conn.execute(
                        """INSERT INTO cb_params(
                               param_key, category, name, scope, value_raw, value_scale,
                               unit, status, fallback_wording, allowed_roles_json,
                               zone, source_section_id, notes, revision, updated_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            param.param_key,
                            param.category,
                            param.name,
                            param.scope,
                            param.value_raw,
                            param.value_scale,
                            param.unit,
                            param.status,
                            param.fallback_wording,
                            json.dumps(param.allowed_roles, ensure_ascii=False),
                            param.zone,
                            param.source_section_id,
                            param.notes,
                            new_rev,
                            now,
                        ),
                    )

                rev_cur = conn.execute(
                    """INSERT INTO cb_revisions(
                           idempotency_key, actor_id, actor_role, target_kind, target_id,
                           action, before_revision, after_revision, before_sha256, after_sha256,
                           unified_diff, snapshot_text, reason, created_at
                       ) VALUES (?, ?, ?, 'param', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        revision_record.idempotency_key,
                        revision_record.actor_id,
                        revision_record.actor_role,
                        param.param_key,
                        "create" if before_rev == 0 else "update",
                        before_rev,
                        new_rev,
                        revision_record.before_sha256,
                        revision_record.after_sha256,
                        revision_record.unified_diff,
                        revision_record.snapshot_text,
                        revision_record.reason,
                        revision_record.created_at or now,
                    ),
                )
                rev_id = int(rev_cur.lastrowid)
                conn.execute("COMMIT;")
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise CanonBaseError(
                    "INTEGRITY_ERROR", f"参数约束校验失败: {exc}", status_code=400
                ) from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

            row = conn.execute(
                "SELECT * FROM cb_params WHERE param_key = ?", (param.param_key,)
            ).fetchone()
            saved_rev = self.get_revision(rev_id)
            assert row is not None and saved_rev is not None
            return self._row_to_param(row), saved_rev

    def query_params(
        self,
        *,
        category: str | None = None,
        key_prefix: str | None = None,
        keyword: str | None = None,
        include_superseded: bool = False,
        include_unbound: bool = True,
    ) -> list[ParamRecord]:
        clauses: list[str] = []
        args: list[object] = []
        if not include_superseded:
            clauses.append("status != 'superseded'")
        if not include_unbound:
            clauses.append("status != 'unbound'")
        if category:
            clauses.append("category = ?")
            args.append(category)
        if key_prefix:
            clauses.append("param_key LIKE ?")
            args.append(f"{key_prefix}%")
        if keyword:
            clauses.append("(param_key LIKE ? OR name LIKE ? OR scope LIKE ? OR notes LIKE ?)")
            like = f"%{keyword}%"
            args.extend([like, like, like, like])
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._connect().execute(
                f"SELECT * FROM cb_params {where_sql} ORDER BY category, param_key", args
            ).fetchall()
            return [self._row_to_param(r) for r in rows]

    # ---------- Decisions ----------
    def upsert_decision_atomic(
        self,
        decision: DecisionRecord,
        *,
        revision_record: RevisionRecord,
    ) -> tuple[DecisionRecord, RevisionRecord]:
        now = utc_now_iso()
        eff_date = decision.effective_date or now[:10]
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT revision FROM cb_decisions WHERE decision_id = ?",
                    (decision.decision_id,),
                ).fetchone()
                before_rev = int(existing["revision"]) if existing else 0
                new_rev = before_rev + 1
                conn.execute(
                    """INSERT INTO cb_decisions(
                           decision_id, decision_type, target_ref, zone, status, title,
                           summary, old_claim, new_claim, close_mode, needs_live_verify,
                           confirmed_by, allowed_roles_json, effective_date, revision, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(decision_id) DO UPDATE SET
                           decision_type=excluded.decision_type, target_ref=excluded.target_ref,
                           zone=excluded.zone, status=excluded.status, title=excluded.title,
                           summary=excluded.summary, old_claim=excluded.old_claim,
                           new_claim=excluded.new_claim, close_mode=excluded.close_mode,
                           needs_live_verify=excluded.needs_live_verify,
                           confirmed_by=excluded.confirmed_by,
                           allowed_roles_json=excluded.allowed_roles_json,
                           effective_date=excluded.effective_date,
                           revision=excluded.revision, updated_at=excluded.updated_at""",
                    (
                        decision.decision_id,
                        decision.decision_type,
                        decision.target_ref,
                        decision.zone,
                        decision.status,
                        decision.title,
                        decision.summary,
                        decision.old_claim,
                        decision.new_claim,
                        decision.close_mode,
                        1 if decision.needs_live_verify else 0,
                        decision.confirmed_by,
                        json.dumps(decision.allowed_roles, ensure_ascii=False),
                        eff_date,
                        new_rev,
                        now,
                    ),
                )
                rev_cur = conn.execute(
                    """INSERT INTO cb_revisions(
                           idempotency_key, actor_id, actor_role, target_kind, target_id,
                           action, before_revision, after_revision, before_sha256, after_sha256,
                           unified_diff, snapshot_text, reason, created_at
                       ) VALUES (?, ?, ?, 'decision', ?, ?, ?, ?, '', ?, '', ?, ?, ?)""",
                    (
                        revision_record.idempotency_key,
                        revision_record.actor_id,
                        revision_record.actor_role,
                        decision.decision_id,
                        "create" if before_rev == 0 else "update",
                        before_rev,
                        new_rev,
                        sha256_text(decision.summary),
                        decision.model_dump_json(),
                        revision_record.reason,
                        revision_record.created_at or now,
                    ),
                )
                rev_id = int(rev_cur.lastrowid)
                conn.execute("COMMIT;")
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise CanonBaseError(
                    "DECISION_CONFLICT", f"裁定唯一性或约束冲突: {exc}", status_code=409
                ) from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

            row = conn.execute(
                "SELECT * FROM cb_decisions WHERE decision_id = ?", (decision.decision_id,)
            ).fetchone()
            saved_rev = self.get_revision(rev_id)
            assert row is not None and saved_rev is not None
            return self._row_to_decision(row), saved_rev

    def query_decisions(
        self,
        *,
        target_ref: str | None = None,
        decision_type: str | None = None,
        status: str | None = "active",
    ) -> list[DecisionRecord]:
        clauses: list[str] = []
        args: list[object] = []
        if target_ref:
            clauses.append("target_ref = ?")
            args.append(target_ref)
        if decision_type:
            clauses.append("decision_type = ?")
            args.append(decision_type)
        if status:
            clauses.append("status = ?")
            args.append(status)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._connect().execute(
                f"SELECT * FROM cb_decisions {where_sql} ORDER BY effective_date DESC, decision_id",
                args,
            ).fetchall()
            return [self._row_to_decision(r) for r in rows]

    # ---------- Edges & Causal Graph ----------
    def add_edge(self, edge: EdgeRecord) -> EdgeRecord:
        now = edge.created_at or utc_now_iso()
        with self._lock:
            conn = self._connect()
            conn.execute(
                """INSERT INTO cb_edges(from_kind, from_id, to_kind, to_id, edge_type, metadata_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(from_kind, from_id, to_kind, to_id, edge_type)
                   DO UPDATE SET metadata_json=excluded.metadata_json""",
                (
                    edge.from_kind,
                    edge.from_id,
                    edge.to_kind,
                    edge.to_id,
                    edge.edge_type,
                    json.dumps(edge.metadata, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                """SELECT * FROM cb_edges
                   WHERE from_kind=? AND from_id=? AND to_kind=? AND to_id=? AND edge_type=?""",
                (edge.from_kind, edge.from_id, edge.to_kind, edge.to_id, edge.edge_type),
            ).fetchone()
            assert row is not None
            return self._row_to_edge(row)

    def remove_edge(
        self,
        *,
        from_kind: str,
        from_id: str,
        to_kind: str,
        to_id: str,
        edge_type: str,
    ) -> bool:
        with self._lock:
            cur = self._connect().execute(
                """DELETE FROM cb_edges
                   WHERE from_kind=? AND from_id=? AND to_kind=? AND to_id=? AND edge_type=?""",
                (from_kind, from_id, to_kind, to_id, edge_type),
            )
            return cur.rowcount > 0

    def trace_impact(
        self,
        *,
        node_kind: str,
        node_id: str,
        direction: str = "both",
        depth: int = 2,
    ) -> ImpactReport:
        max_depth = max(1, min(depth, 6))
        visited: set[tuple[str, str]] = {(node_kind, node_id)}
        queue: deque[tuple[str, str, int]] = deque([(node_kind, node_id, 0)])
        collected_edges: dict[int, EdgeRecord] = {}
        nodes_out: list[dict[str, str]] = []

        with self._lock:
            conn = self._connect()
            while queue:
                ck, cid, d = queue.popleft()
                if d >= max_depth:
                    continue
                neighbors: list[tuple[sqlite3.Row, str, str]] = []
                if direction in ("downstream", "both"):
                    for r in conn.execute(
                        "SELECT * FROM cb_edges WHERE from_kind=? AND from_id=?", (ck, cid)
                    ).fetchall():
                        neighbors.append((r, r["to_kind"], r["to_id"]))
                if direction in ("upstream", "both"):
                    for r in conn.execute(
                        "SELECT * FROM cb_edges WHERE to_kind=? AND to_id=?", (ck, cid)
                    ).fetchall():
                        neighbors.append((r, r["from_kind"], r["from_id"]))
                for r, nk, nid in neighbors:
                    e = self._row_to_edge(r)
                    assert e.edge_id is not None
                    collected_edges[e.edge_id] = e
                    if (nk, nid) not in visited:
                        visited.add((nk, nid))
                        nodes_out.append({"kind": nk, "id": nid, "hop": str(d + 1)})
                        queue.append((nk, nid, d + 1))

        return ImpactReport(
            root_kind=node_kind,
            root_id=node_id,
            direction=direction,  # type: ignore[arg-type]
            depth=max_depth,
            nodes=nodes_out,
            edges=list(collected_edges.values()),
        )

    # ---------- Assets ----------
    def upsert_asset(self, asset: AssetRecord) -> AssetRecord:
        now = asset.updated_at or utc_now_iso()
        with self._lock:
            conn = self._connect()
            existing = conn.execute(
                "SELECT frozen, sha256 FROM cb_assets WHERE asset_id = ?", (asset.asset_id,)
            ).fetchone()
            if existing and existing["frozen"] and existing["sha256"] != asset.sha256:
                raise CanonBaseError(
                    "ASSET_FROZEN",
                    f"资产 {asset.asset_id} 已冻结，禁止变更其源文件内容哈希",
                    status_code=409,
                )
            try:
                conn.execute(
                    """INSERT INTO cb_assets(
                           asset_id, title, category, root_alias, rel_path, mime_type,
                           bytes, sha256, version_tag, frozen, allowed_roles_json,
                           mirror_text, mirror_segmented, mirror_source_sha256,
                           mirror_status, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(asset_id) DO UPDATE SET
                           title=excluded.title, category=excluded.category,
                           root_alias=excluded.root_alias, rel_path=excluded.rel_path,
                           mime_type=excluded.mime_type, bytes=excluded.bytes,
                           sha256=excluded.sha256, version_tag=excluded.version_tag,
                           frozen=excluded.frozen, allowed_roles_json=excluded.allowed_roles_json,
                           mirror_text=excluded.mirror_text, mirror_segmented=excluded.mirror_segmented,
                           mirror_source_sha256=excluded.mirror_source_sha256,
                           mirror_status=excluded.mirror_status, updated_at=excluded.updated_at""",
                    (
                        asset.asset_id,
                        asset.title,
                        asset.category,
                        asset.root_alias,
                        asset.rel_path,
                        asset.mime_type,
                        asset.bytes,
                        asset.sha256,
                        asset.version_tag,
                        1 if asset.frozen else 0,
                        json.dumps(asset.allowed_roles, ensure_ascii=False),
                        asset.mirror_text,
                        asset.mirror_segmented,
                        asset.mirror_source_sha256,
                        asset.mirror_status,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise CanonBaseError(
                    "ASSET_INVALID", f"资产路径或哈希约束校验失败: {exc}", status_code=400
                ) from exc
            res = self.get_asset(asset.asset_id)
            assert res is not None
            return res

    def get_asset(self, asset_id: str) -> AssetRecord | None:
        with self._lock:
            row = self._connect().execute(
                "SELECT * FROM cb_assets WHERE asset_id = ?", (asset_id,)
            ).fetchone()
            return self._row_to_asset(row) if row else None

    def list_assets(self, *, category: str | None = None) -> list[AssetRecord]:
        with self._lock:
            conn = self._connect()
            if category:
                rows = conn.execute(
                    "SELECT * FROM cb_assets WHERE category = ? ORDER BY asset_id", (category,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM cb_assets ORDER BY category, asset_id").fetchall()
            return [self._row_to_asset(r) for r in rows]

    # ---------- Revisions ----------
    def get_revision_by_idempotency(self, idempotency_key: str) -> RevisionRecord | None:
        with self._lock:
            row = self._connect().execute(
                "SELECT * FROM cb_revisions WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return self._row_to_revision(row) if row else None

    def get_revision(self, rev_id: int) -> RevisionRecord | None:
        with self._lock:
            row = self._connect().execute(
                "SELECT * FROM cb_revisions WHERE rev_id = ?", (rev_id,)
            ).fetchone()
            return self._row_to_revision(row) if row else None

    def list_revisions(
        self, *, target_kind: str | None = None, target_id: str | None = None, limit: int = 50
    ) -> list[RevisionRecord]:
        clauses: list[str] = []
        args: list[object] = []
        if target_kind:
            clauses.append("target_kind = ?")
            args.append(target_kind)
        if target_id:
            clauses.append("target_id = ?")
            args.append(target_id)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(max(1, min(limit, 500)))
        with self._lock:
            rows = self._connect().execute(
                f"SELECT * FROM cb_revisions {where_sql} ORDER BY rev_id DESC LIMIT ?", args
            ).fetchall()
            return [self._row_to_revision(r) for r in rows]

    # ---------- Handoff & Proposals ----------
    def upsert_handoff(self, item: HandoffRecord) -> HandoffRecord:
        now = utc_now_iso()
        created = item.created_at or now
        updated = item.updated_at or now
        with self._lock:
            conn = self._connect()
            conn.execute(
                """INSERT INTO cb_handoff_inbox(
                       item_id, kind, zone, from_actor, to_role, title, body_md,
                       payload_json, status, resolution_note, linked_rev_id, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(item_id) DO UPDATE SET
                       kind=excluded.kind, zone=excluded.zone, to_role=excluded.to_role,
                       title=excluded.title, body_md=excluded.body_md,
                       payload_json=excluded.payload_json, status=excluded.status,
                       resolution_note=excluded.resolution_note,
                       linked_rev_id=excluded.linked_rev_id, updated_at=excluded.updated_at""",
                (
                    item.item_id,
                    item.kind,
                    item.zone,
                    item.from_actor,
                    item.to_role,
                    item.title,
                    item.body_md,
                    json.dumps(item.payload, ensure_ascii=False),
                    item.status,
                    item.resolution_note,
                    item.linked_rev_id,
                    created,
                    updated,
                ),
            )
            res = self.get_handoff(item.item_id)
            assert res is not None
            return res

    def get_handoff(self, item_id: str) -> HandoffRecord | None:
        with self._lock:
            row = self._connect().execute(
                "SELECT * FROM cb_handoff_inbox WHERE item_id = ?", (item_id,)
            ).fetchone()
            return self._row_to_handoff(row) if row else None

    def list_handoffs(
        self,
        *,
        to_role: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[HandoffRecord]:
        clauses: list[str] = []
        args: list[object] = []
        if to_role:
            clauses.append("to_role = ?")
            args.append(to_role)
        if kind:
            clauses.append("kind = ?")
            args.append(kind)
        if status:
            clauses.append("status = ?")
            args.append(status)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(max(1, min(limit, 200)))
        with self._lock:
            rows = self._connect().execute(
                f"SELECT * FROM cb_handoff_inbox {where_sql} ORDER BY updated_at DESC LIMIT ?",
                args,
            ).fetchall()
            return [self._row_to_handoff(r) for r in rows]

    # ---------- FTS5 Search ----------
    def search_fts(
        self,
        *,
        segmented_query: str,
        raw_query: str,
        scope: str = "all",
        limit: int = 10,
        include_superseded: bool = False,
    ) -> list[SearchHit]:
        hits: list[SearchHit] = []
        cap = max(1, min(limit, 50))
        status_filter = "" if include_superseded else "AND s.status = 'active' AND d.status = 'active'"
        param_status_filter = "" if include_superseded else "AND p.status != 'superseded'"

        with self._lock:
            conn = self._connect()
            if scope in ("all", "sections") and segmented_query:
                rows = conn.execute(
                    f"""SELECT s.section_id, s.doc_id, s.heading, s.body_md, s.disclosure_level,
                               s.status, bm25(cb_sections_fts) AS rank
                        FROM cb_sections_fts
                        JOIN cb_sections s ON s.rowid = cb_sections_fts.rowid
                        JOIN cb_documents d ON d.doc_id = s.doc_id
                        WHERE cb_sections_fts MATCH ? {status_filter}
                        ORDER BY rank LIMIT ?""",
                    (segmented_query, cap),
                ).fetchall()
                for r in rows:
                    hits.append(
                        SearchHit(
                            kind="section",
                            id=r["section_id"],
                            doc_id=r["doc_id"],
                            title=r["heading"],
                            snippet=r["body_md"][:240],
                            score=round(-float(r["rank"]), 4),
                            disclosure_level=r["disclosure_level"],
                            status=r["status"],
                        )
                    )

            if scope in ("all", "params"):
                # 优先精确 ID / 名称匹配，再走 FTS5
                seen_params: set[str] = set()
                if raw_query.strip():
                    like = f"%{raw_query.strip()}%"
                    exact_rows = conn.execute(
                        f"""SELECT p.* FROM cb_params p
                            WHERE (p.param_key LIKE ? OR p.name LIKE ? OR p.scope LIKE ?)
                            {param_status_filter}
                            LIMIT ?""",
                        (like, like, like, cap),
                    ).fetchall()
                    for r in exact_rows:
                        seen_params.add(r["param_key"])
                        hits.append(
                            SearchHit(
                                kind="param",
                                id=r["param_key"],
                                title=f"{r['name']} [{r['scope']}]",
                                snippet=f"{r['value_raw']}{r['unit']} ({r['status']})",
                                score=100.0,
                                status=r["status"],
                            )
                        )
                if segmented_query:
                    fts_rows = conn.execute(
                        f"""SELECT p.*, bm25(cb_params_fts) AS rank
                            FROM cb_params_fts
                            JOIN cb_params p ON p.rowid = cb_params_fts.rowid
                            WHERE cb_params_fts MATCH ? {param_status_filter}
                            ORDER BY rank LIMIT ?""",
                        (segmented_query, cap),
                    ).fetchall()
                    for r in fts_rows:
                        if r["param_key"] in seen_params:
                            continue
                        hits.append(
                            SearchHit(
                                kind="param",
                                id=r["param_key"],
                                title=f"{r['name']} [{r['scope']}]",
                                snippet=f"{r['value_raw']}{r['unit']} ({r['status']})",
                                score=round(-float(r["rank"]), 4),
                                status=r["status"],
                            )
                        )

            if scope in ("all", "assets") and segmented_query:
                rows = conn.execute(
                    """SELECT a.asset_id, a.title, a.rel_path, a.mirror_text,
                              bm25(cb_assets_fts) AS rank
                       FROM cb_assets_fts
                       JOIN cb_assets a ON a.rowid = cb_assets_fts.rowid
                       WHERE cb_assets_fts MATCH ?
                       ORDER BY rank LIMIT ?""",
                    (segmented_query, cap),
                ).fetchall()
                for r in rows:
                    hits.append(
                        SearchHit(
                            kind="asset",
                            id=r["asset_id"],
                            title=r["title"],
                            snippet=(r["mirror_text"] or r["rel_path"])[:240],
                            score=round(-float(r["rank"]), 4),
                            status="active",
                        )
                    )

        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:cap]

    # ---------- Maintenance & Backup ----------
    def checkpoint(self) -> dict[str, int]:
        with self._lock:
            row = self._connect().execute("PRAGMA wal_checkpoint(PASSIVE);").fetchone()
            return {"busy": int(row[0]), "log": int(row[1]), "checkpointed": int(row[2])}

    def online_backup(self, dest_db_path: Path) -> dict[str, int | str]:
        """使用 SQLite Online Backup API 导出事务一致性快照（严禁裸拷贝 WAL）。"""
        dest_db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            src_conn = self._connect()
            dst_conn = sqlite3.connect(str(dest_db_path))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
            # 统计快照元数据
            counts: dict[str, int | str] = {"dest_path": str(dest_db_path)}
            for tbl in (
                "cb_documents",
                "cb_sections",
                "cb_params",
                "cb_decisions",
                "cb_edges",
                "cb_assets",
                "cb_revisions",
                "cb_handoff_inbox",
            ):
                counts[tbl] = int(src_conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            last_rev = src_conn.execute("SELECT COALESCE(MAX(rev_id), 0) FROM cb_revisions").fetchone()[0]
            counts["last_rev_id"] = int(last_rev)
            return counts
