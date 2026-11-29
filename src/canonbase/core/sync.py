"""双态单主同步引擎（Primary -> Replica RO 原子热推、离线提案暂存箱与 Phase 2 Lease 交接预埋）。

核心不变量：
1. 任何时刻全网严格仅允许 1 个节点持有 Write Lease（单主 Single-Leader，绝不做 SQLite 双主行级合并）；
2. 版本握手采用四元组 `(write_epoch, rev_id, head_sha256, lease_holder)`，旧 epoch 物理禁止覆写新 epoch；
3. 主库始终通过 SQLite Online Backup API 导出一致性快照，云端验签 SHA-256 + PRAGMA integrity_check
   + PRAGMA foreign_key_check 后执行零停机原子切库（`runtime.swap_repository`）；
4. 远程只读节点的 `submit_handoff` 落入独立轻量 `remote_proposals.db`（UUID 幂等、不碰只读主库），
   主库上线同步握手时自动拉回合并至 `cb_handoff`。
"""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import hashlib
import hmac
import io
import json
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from canonbase.core.backup import sha256_file
from canonbase.core.models import ActorContext, CanonBaseError, HandoffRecord
from canonbase.core.service import ProjectRuntime
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository, utc_now_iso


class SyncState(BaseModel):
    """单项目同步与租约状态元数据（落盘于 sync_state.json）。"""

    project_id: str
    node_id: str = "local-primary"
    node_mode: Literal["primary", "replica_ro", "backup_pull"] = "primary"
    write_epoch: int = 1
    lease_holder: str = "local-primary"
    rev_id: int = 0
    head_sha256: str = ""
    db_sha256: str = ""
    assets_sha256: str = ""
    web_sha256: str = ""
    updated_at: str = Field(default_factory=utc_now_iso)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_db_head_state(repo: SQLiteCanonRepository) -> tuple[int, str]:
    """计算数据库当前逻辑头状态 `(max_rev_id, head_sha256)`，即使种子数据无 revision 行也能精确感知变动。"""
    conn = repo.connection
    row = conn.execute(
        "SELECT COALESCE(MAX(rev_id), 0) AS mx, COUNT(*) AS cnt FROM cb_revisions"
    ).fetchone()
    max_rev = int(row["mx"]) if row is not None else 0
    rev_cnt = int(row["cnt"]) if row is not None else 0
    last_rev_sha = ""
    if max_rev > 0:
        r2 = conn.execute("SELECT after_sha256, created_at FROM cb_revisions WHERE rev_id=?", (max_rev,)).fetchone()
        if r2 is not None:
            last_rev_sha = f"{r2['after_sha256']}:{r2['created_at']}"

    sec_row = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(revision), 0) AS s FROM cb_sections"
    ).fetchone()
    par_row = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(revision), 0) AS s FROM cb_params"
    ).fetchone()
    dec_row = conn.execute("SELECT COUNT(*) AS c FROM cb_decisions").fetchone()
    ast_row = conn.execute("SELECT COUNT(*) AS c FROM cb_assets").fetchone()
    ho_row = conn.execute("SELECT COUNT(*) AS c FROM cb_handoff_inbox").fetchone()

    fp = "|".join(
        [
            f"rev={max_rev}:{rev_cnt}:{last_rev_sha}",
            f"sec={sec_row['c']}:{sec_row['s']}",
            f"par={par_row['c']}:{par_row['s']}",
            f"dec={dec_row['c']}",
            f"ast={ast_row['c']}",
            f"ho={ho_row['c']}",
        ]
    )
    return max_rev, _sha256_bytes(fp.encode("utf-8"))


def export_hot_backup_to_file(repo: SQLiteCanonRepository, dest_path: Path) -> str:
    """使用 SQLite Online Backup API 导出一致性单文件热快照，返回 SHA-256。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists():
        dest_path.unlink()
    dst_conn = sqlite3.connect(str(dest_path))
    try:
        repo.connection.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
    return sha256_file(dest_path)


def verify_sqlite_integrity(db_path: Path) -> None:
    """对接收到的暂存副本执行 PRAGMA integrity_check 与 foreign_key_check。"""
    conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        integ = conn.execute("PRAGMA integrity_check;").fetchall()
        if len(integ) != 1 or integ[0][0] != "ok":
            raise CanonBaseError("REPLICA_CORRUPT", f"副本完整性校验失败: {integ}", status_code=400)
        fk = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk:
            raise CanonBaseError("REPLICA_FK_ERROR", f"副本外键校验失败: {len(fk)} 处冲突", status_code=400)
    finally:
        conn.close()


class RemoteProposalInbox:
    """云端只读节点专用离线提案暂存箱（独立 SQLite 文件，绝不触碰只读知识库主文件）。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS cb_remote_proposals (
                        item_id TEXT PRIMARY KEY,
                        project_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        from_actor TEXT NOT NULL,
                        from_role TEXT NOT NULL,
                        to_role TEXT NOT NULL,
                        zone TEXT NOT NULL,
                        title TEXT NOT NULL,
                        body_md TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        synced_to_primary INTEGER NOT NULL DEFAULT 0,
                        synced_at TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def enqueue(
        self,
        *,
        project_id: str,
        actor: ActorContext,
        kind: str,
        to_role: str,
        title: str,
        body_md: str = "",
        payload: dict[str, Any] | None = None,
        zone: str = "C",
    ) -> HandoffRecord:
        item_id = f"rho-{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        rec = HandoffRecord(
            item_id=item_id,
            kind=kind,  # type: ignore[arg-type]
            from_actor=actor.actor_id,
            to_role=to_role,
            zone=zone,  # type: ignore[arg-type]
            status="open",
            title=title,
            body_md=body_md,
            payload=payload or {},
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """INSERT INTO cb_remote_proposals(
                        item_id, project_id, kind, from_actor, from_role, to_role, zone,
                        title, body_md, payload_json, created_at, synced_to_primary
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                    (
                        rec.item_id,
                        project_id,
                        rec.kind,
                        rec.from_actor,
                        actor.role,
                        rec.to_role,
                        rec.zone,
                        rec.title,
                        rec.body_md,
                        json.dumps(rec.payload, ensure_ascii=False),
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return rec

    def list_pending(self, project_id: str) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """SELECT * FROM cb_remote_proposals
                       WHERE project_id=? AND synced_to_primary=0
                       ORDER BY created_at ASC""",
                    (project_id,),
                ).fetchall()
                return [
                    {
                        "item_id": r["item_id"],
                        "project_id": r["project_id"],
                        "kind": r["kind"],
                        "from_actor": r["from_actor"],
                        "from_role": r["from_role"],
                        "to_role": r["to_role"],
                        "zone": r["zone"],
                        "title": r["title"],
                        "body_md": r["body_md"],
                        "payload": json.loads(r["payload_json"]),
                        "created_at": r["created_at"],
                    }
                    for r in rows
                ]
            finally:
                conn.close()

    def count_pending(self, project_id: str) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM cb_remote_proposals WHERE project_id=? AND synced_to_primary=0",
                    (project_id,),
                ).fetchone()
                return int(row["c"]) if row is not None else 0
            finally:
                conn.close()

    def ack_synced(self, project_id: str, item_ids: list[str]) -> int:
        if not item_ids:
            return 0
        now = utc_now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.executemany(
                    """UPDATE cb_remote_proposals
                       SET synced_to_primary=1, synced_at=?
                       WHERE project_id=? AND item_id=?""",
                    [(now, project_id, iid) for iid in item_ids],
                )
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()


def _dir_manifest_sha256(root: Path) -> str:
    if not root.is_dir():
        return ""
    lines: list[str] = []
    for fp in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = fp.relative_to(root).as_posix()
        lines.append(f"{sha256_file(fp)}  {rel}")
    return _sha256_bytes("\n".join(lines).encode("utf-8"))


def build_sync_bundle(
    runtime: ProjectRuntime,
    *,
    state: SyncState,
    web_dist_root: Path | None = None,
    include_non_admin_assets: bool = True,
    max_single_asset_bytes: int = 10 * 1024 * 1024,
) -> tuple[bytes, dict[str, Any]]:
    """从主库构造一致性 tar.gz 同步包（Online Backup SQLite + 非高密物理资产 + 离线静态站点）。"""
    pid = runtime.config.project_id
    rev_id, head_sha = compute_db_head_state(runtime.repo)

    with tempfile.TemporaryDirectory(prefix=f"canonbase_sync_{pid}_") as tmp:
        stage = Path(tmp)
        db_file = stage / f"{pid}.db"
        db_sha = export_hot_backup_to_file(runtime.repo, db_file)

        asset_entries: list[tuple[str, Path]] = []
        asset_manifest_lines: list[str] = []
        if include_non_admin_assets:
            for ast in runtime.repo.list_assets():
                # 仅同步非纯管理层专属的受控成品（减少传输体积且保障员工端可下载）
                non_admin_roles = [
                    r
                    for r in ast.allowed_roles
                    if r not in ("admin", "admin_full", "admin_readonly", "executive_full", "executive_readonly")
                ]
                if not non_admin_roles:
                    continue
                root_str = runtime.config.asset_roots.get(ast.root_alias)
                if not root_str:
                    continue
                root_dir = Path(root_str).resolve()
                fp = (root_dir / ast.rel_path).resolve()
                if not fp.is_relative_to(root_dir) or not fp.is_file():
                    continue
                if fp.stat().st_size > max_single_asset_bytes:
                    continue
                arc_rel = f"assets/{ast.root_alias}/{ast.rel_path}"
                asset_entries.append((arc_rel, fp))
                asset_manifest_lines.append(f"{ast.sha256}  {arc_rel}")
        assets_sha = _sha256_bytes("\n".join(sorted(asset_manifest_lines)).encode("utf-8")) if asset_manifest_lines else ""

        web_entries: list[tuple[str, Path]] = []
        web_manifest_lines: list[str] = []
        if web_dist_root is not None and web_dist_root.is_dir():
            for site_dir in sorted(web_dist_root.glob(f"{pid}-*")):
                if not site_dir.is_dir():
                    continue
                for fp in sorted(p for p in site_dir.rglob("*") if p.is_file()):
                    rel = fp.relative_to(web_dist_root).as_posix()
                    web_entries.append((f"web/{rel}", fp))
                    web_manifest_lines.append(f"{sha256_file(fp)}  web/{rel}")
        web_sha = _sha256_bytes("\n".join(sorted(web_manifest_lines)).encode("utf-8")) if web_manifest_lines else ""

        manifest: dict[str, Any] = {
            "schema_version": 1,
            "project_id": pid,
            "source_node_id": state.node_id,
            "write_epoch": state.write_epoch,
            "lease_holder": state.lease_holder,
            "rev_id": rev_id,
            "head_sha256": head_sha,
            "db_sha256": db_sha,
            "assets_sha256": assets_sha,
            "assets_count": len(asset_entries),
            "web_sha256": web_sha,
            "web_files_count": len(web_entries),
            "created_at": utc_now_iso(),
        }

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
            mi = tarfile.TarInfo(name="manifest.json")
            mi.size = len(manifest_bytes)
            tf.addfile(mi, io.BytesIO(manifest_bytes))

            tf.add(db_file, arcname=f"db/{pid}.db")
            for arc_rel, fp in asset_entries:
                tf.add(fp, arcname=arc_rel)
            for arc_rel, fp in web_entries:
                tf.add(fp, arcname=arc_rel)

        return buf.getvalue(), manifest


class ReplicaSyncManager:
    """运行在网关内部的同步接收端、状态管理与零停机原子切库协调器。"""

    def __init__(
        self,
        *,
        node_id: str,
        node_mode: Literal["primary", "replica_ro"],
        runtimes: dict[str, ProjectRuntime],
        replica_root: Path,
        web_dist_root: Path,
        sync_token_sha256: str | None = None,
        allow_lease_promotion: bool = False,
        enable_offline_proposals: bool = True,
        persist_state: bool = True,
    ) -> None:
        self.node_id = node_id
        self.node_mode = node_mode
        self.runtimes = runtimes
        self.replica_root = replica_root.resolve()
        self.web_dist_root = web_dist_root.resolve()
        self.sync_token_sha256 = sync_token_sha256
        self.allow_lease_promotion = allow_lease_promotion
        self.enable_offline_proposals = enable_offline_proposals
        self.persist_state = persist_state
        self._lock = threading.RLock()
        self._states: dict[str, SyncState] = {}
        self._inboxes: dict[str, RemoteProposalInbox] = {}

        if self.persist_state:
            self.replica_root.mkdir(parents=True, exist_ok=True)
        for pid, rt in self.runtimes.items():
            self._states[pid] = self._load_or_init_state(pid, rt)
            if self.persist_state and enable_offline_proposals:
                self._inboxes[pid] = RemoteProposalInbox(self.replica_root / pid / "remote_proposals.db")

    def _state_path(self, project_id: str) -> Path:
        return self.replica_root / project_id / "sync_state.json"

    def _load_or_init_state(self, project_id: str, rt: ProjectRuntime) -> SyncState:
        sp = self._state_path(project_id)
        rev_id, head_sha = compute_db_head_state(rt.repo)
        if self.persist_state and sp.is_file():
            try:
                loaded = SyncState.model_validate_json(sp.read_text(encoding="utf-8"))
                loaded.node_id = self.node_id
                loaded.node_mode = self.node_mode
                loaded.rev_id = rev_id
                loaded.head_sha256 = head_sha
                return loaded
            except Exception:
                pass
        st = SyncState(
            project_id=project_id,
            node_id=self.node_id,
            node_mode=self.node_mode,
            write_epoch=1,
            lease_holder=self.node_id if self.node_mode == "primary" else "remote-primary",
            rev_id=rev_id,
            head_sha256=head_sha,
            updated_at=utc_now_iso(),
        )
        if self.persist_state:
            self._save_state(st)
        return st

    def _save_state(self, state: SyncState) -> None:
        if not self.persist_state:
            return
        sp = self._state_path(state.project_id)
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(state.model_dump_json(indent=2), encoding="utf-8")

    def verify_sync_token(self, header_value: str | None) -> None:
        if not self.sync_token_sha256:
            raise CanonBaseError("SYNC_DISABLED", "当前节点未开启同步接口", status_code=404)
        if not header_value:
            raise CanonBaseError("SYNC_UNAUTHORIZED", "缺少 X-CanonBase-Sync-Token 请求头", status_code=401)
        digest = hashlib.sha256(header_value.strip().encode("utf-8")).hexdigest()
        if not hmac.compare_digest(digest.lower(), self.sync_token_sha256.lower()):
            raise CanonBaseError("SYNC_UNAUTHORIZED", "同步密钥校验失败", status_code=401)

    def get_inbox(self, project_id: str) -> RemoteProposalInbox | None:
        return self._inboxes.get(project_id)

    def get_status(self, project_id: str) -> dict[str, Any]:
        rt = self.runtimes.get(project_id)
        if rt is None:
            raise CanonBaseError("PROJECT_NOT_FOUND", f"项目未注册: {project_id}", status_code=404)
        with self._lock:
            st = self._states[project_id]
            rev_id, head_sha = compute_db_head_state(rt.repo)
            st.rev_id = rev_id
            st.head_sha256 = head_sha
            inbox = self._inboxes.get(project_id)
            pending = inbox.count_pending(project_id) if inbox is not None else 0
            return {
                **st.model_dump(),
                "allow_lease_promotion": self.allow_lease_promotion,
                "pending_remote_proposals_count": pending,
            }

    async def apply_pushed_bundle(
        self,
        project_id: str,
        bundle_bytes: bytes,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """校验同步包完整性、校验写纪元防脑裂、零停机原子替换只读副本句柄。"""
        rt = self.runtimes.get(project_id)
        if rt is None:
            raise CanonBaseError("PROJECT_NOT_FOUND", f"项目未注册: {project_id}", status_code=404)
        if self.node_mode != "replica_ro":
            raise CanonBaseError(
                "NODE_NOT_REPLICA",
                f"当前节点模式为 '{self.node_mode}'，拒绝接收副本热推（仅 replica_ro 节点接受推送）",
                status_code=409,
            )

        proj_dir = self.replica_root / project_id
        proj_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        stage_dir = proj_dir / f"staging-{ts}"
        stage_dir.mkdir(parents=True, exist_ok=True)

        try:
            with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if member.name.startswith("/") or ".." in Path(member.name).parts:
                        raise CanonBaseError("UNSAFE_BUNDLE_PATH", f"非法同步包路径: {member.name}", status_code=400)
                tf.extractall(stage_dir, filter="data")

            manifest_fp = stage_dir / "manifest.json"
            if not manifest_fp.is_file():
                raise CanonBaseError("INVALID_BUNDLE", "同步包缺少 manifest.json", status_code=400)
            manifest = json.loads(manifest_fp.read_text(encoding="utf-8"))
            if manifest.get("project_id") != project_id:
                raise CanonBaseError("PROJECT_MISMATCH", "同步包 project_id 与目标路径不匹配", status_code=400)

            incoming_epoch = int(manifest["write_epoch"])
            incoming_rev = int(manifest["rev_id"])
            expected_db_sha = str(manifest["db_sha256"])

            staged_db = stage_dir / "db" / f"{project_id}.db"
            if not staged_db.is_file():
                raise CanonBaseError("INVALID_BUNDLE", "同步包缺少数据库文件", status_code=400)
            actual_db_sha = sha256_file(staged_db)
            if actual_db_sha != expected_db_sha:
                raise CanonBaseError("BUNDLE_CHECKSUM_MISMATCH", "数据库 SHA-256 校验失败", status_code=400)
            verify_sqlite_integrity(staged_db)

            async with rt.write_lock:
                with self._lock:
                    cur = self._states[project_id]
                    if incoming_epoch < cur.write_epoch:
                        raise CanonBaseError(
                            "STALE_WRITE_EPOCH",
                            f"拒绝过期纪元写入: incoming epoch={incoming_epoch} < local epoch={cur.write_epoch}",
                            status_code=409,
                        )
                    if not force and incoming_epoch == cur.write_epoch and incoming_rev < cur.rev_id:
                        raise CanonBaseError(
                            "STALE_REVISION",
                            f"拒绝回退版本号: incoming rev={incoming_rev} < local rev={cur.rev_id}",
                            status_code=409,
                        )

                    # 落盘不可变版本化副本文件，支持安全原子切换与最近 3 份保留
                    live_db = proj_dir / f"rev-e{incoming_epoch}-r{incoming_rev}-{actual_db_sha[:10]}.db"
                    shutil.copy2(staged_db, live_db)

                    # 同步非高密物理资产根目录映射
                    new_asset_roots: dict[str, str] | None = None
                    staged_assets = stage_dir / "assets"
                    if staged_assets.is_dir():
                        target_assets = proj_dir / "assets"
                        if target_assets.exists():
                            shutil.rmtree(target_assets)
                        shutil.copytree(staged_assets, target_assets)
                        new_asset_roots = {
                            alias_dir.name: str(alias_dir.resolve())
                            for alias_dir in target_assets.iterdir()
                            if alias_dir.is_dir()
                        }

                    # 同步静态 Web 视图
                    staged_web = stage_dir / "web"
                    if staged_web.is_dir():
                        self.web_dist_root.mkdir(parents=True, exist_ok=True)
                        for site_src in staged_web.iterdir():
                            if site_src.is_dir() and site_src.name.startswith(f"{project_id}-"):
                                site_dst = self.web_dist_root / site_src.name
                                if site_dst.exists():
                                    shutil.rmtree(site_dst)
                                shutil.copytree(site_src, site_dst)

                    # 零停机原子切换只读仓储句柄
                    new_repo = SQLiteCanonRepository(live_db, read_only=True)
                    rt.swap_repository(new_repo, new_asset_roots=new_asset_roots)

                    new_rev, new_head_sha = compute_db_head_state(new_repo)
                    updated = SyncState(
                        project_id=project_id,
                        node_id=self.node_id,
                        node_mode=self.node_mode,
                        write_epoch=incoming_epoch,
                        lease_holder=str(manifest.get("lease_holder", "remote-primary")),
                        rev_id=new_rev,
                        head_sha256=new_head_sha,
                        db_sha256=actual_db_sha,
                        assets_sha256=str(manifest.get("assets_sha256", "")),
                        web_sha256=str(manifest.get("web_sha256", "")),
                        updated_at=utc_now_iso(),
                    )
                    self._states[project_id] = updated
                    self._save_state(updated)

                    # 仅保留最近 3 份版本化副本文件，避免磁盘堆积
                    old_dbs = sorted(
                        (p for p in proj_dir.glob("rev-e*.db") if p.resolve() != live_db.resolve()),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    for stale in old_dbs[2:]:
                        try:
                            stale.unlink()
                        except OSError:
                            pass

                    return {
                        "ok": True,
                        "swapped": True,
                        "project_id": project_id,
                        "write_epoch": updated.write_epoch,
                        "rev_id": updated.rev_id,
                        "head_sha256": updated.head_sha256,
                        "db_sha256": updated.db_sha256,
                        "assets_count": int(manifest.get("assets_count", 0)),
                        "web_files_count": int(manifest.get("web_files_count", 0)),
                    }
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    async def promote_lease(
        self,
        project_id: str,
        *,
        expected_old_epoch: int,
        new_epoch: int,
        expected_head_sha256: str,
    ) -> dict[str, Any]:
        """Phase 2 A1 预埋接口：显式升主交接租约（默认 allow_lease_promotion=False 硬锁闭）。"""
        if not self.allow_lease_promotion:
            raise CanonBaseError(
                "PROMOTION_DISABLED",
                "当前节点未启用 Phase 2 云端升主开关（启动时需显式开启 --allow-lease-promotion）",
                status_code=403,
            )
        rt = self.runtimes.get(project_id)
        if rt is None:
            raise CanonBaseError("PROJECT_NOT_FOUND", f"项目未注册: {project_id}", status_code=404)
        async with rt.write_lock:
            with self._lock:
                st = self._states[project_id]
                if st.write_epoch != expected_old_epoch or new_epoch != expected_old_epoch + 1:
                    raise CanonBaseError(
                        "EPOCH_MISMATCH",
                        f"租约交接纪元不连续: local={st.write_epoch}, expected_old={expected_old_epoch}, new={new_epoch}",
                        status_code=409,
                    )
                if expected_head_sha256 and st.head_sha256 != expected_head_sha256:
                    raise CanonBaseError(
                        "HEAD_SHA_MISMATCH",
                        "云端副本尚未与主库对齐到同一 head_sha256，禁止移交写主权",
                        status_code=409,
                    )
                # 将最新副本复制为可写主库并原子切换为读写模式
                writable_db = self.replica_root / project_id / f"primary-e{new_epoch}.db"
                export_hot_backup_to_file(rt.repo, writable_db)
                rw_repo = SQLiteCanonRepository(writable_db, read_only=False)
                rt.swap_repository(rw_repo)
                self.node_mode = "primary"
                st.node_mode = "primary"
                st.write_epoch = new_epoch
                st.lease_holder = self.node_id
                st.updated_at = utc_now_iso()
                self._save_state(st)
                return {
                    "ok": True,
                    "promoted": True,
                    "project_id": project_id,
                    "node_mode": "primary",
                    "write_epoch": st.write_epoch,
                    "lease_holder": st.lease_holder,
                    "db_path": str(writable_db),
                }

    def export_hot_backup_bytes(self, project_id: str) -> tuple[bytes, str]:
        """导出当前项目一致性 Online Backup 字节流供主节点/灾备端 `backup-pull` 拉取。"""
        rt = self.runtimes.get(project_id)
        if rt is None:
            raise CanonBaseError("PROJECT_NOT_FOUND", f"项目未注册: {project_id}", status_code=404)
        with tempfile.TemporaryDirectory(prefix="canonbase_pull_bk_") as tmp:
            fp = Path(tmp) / f"{project_id}.db"
            sha = export_hot_backup_to_file(rt.repo, fp)
            return fp.read_bytes(), sha


# ---------- 客户端同步操作（供主节点 CLI 与定时任务调用） ----------


def resolve_replica_startup_paths(
    project_id: str,
    configured_db_path: str | Path,
    replica_root: Path,
) -> tuple[Path, dict[str, str] | None]:
    """只读副本节点冷启动时自动定位最新已同步的版本化 DB 与资产目录；若首次冷启无库则初始化只读空壳。"""
    proj_dir = (replica_root / project_id).resolve()
    proj_dir.mkdir(parents=True, exist_ok=True)

    synced_assets: dict[str, str] | None = None
    assets_dir = proj_dir / "assets"
    if assets_dir.is_dir():
        found = {
            sub.name: str(sub.resolve())
            for sub in assets_dir.iterdir()
            if sub.is_dir()
        }
        if found:
            synced_assets = found

    rev_dbs = sorted(
        proj_dir.glob("rev-e*.db"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if rev_dbs:
        return rev_dbs[0], synced_assets

    cfg_db = Path(configured_db_path).resolve()
    if cfg_db.is_file():
        return cfg_db, synced_assets

    # 首次空机冷启动：先初始化空表骨架再关闭，供后续以 ?mode=ro 挂载并等待首次 sync push
    bootstrap_db = proj_dir / "bootstrap-empty.db"
    if not bootstrap_db.is_file():
        seed_repo = SQLiteCanonRepository(bootstrap_db, read_only=False)
        try:
            seed_repo.initialize()
        finally:
            seed_repo.close()
    return bootstrap_db, synced_assets


def _sync_headers(sync_token: str) -> dict[str, str]:
    return {"X-CanonBase-Sync-Token": sync_token}


def load_primary_sync_state(state_file: Path, *, project_id: str, node_id: str = "home-primary") -> SyncState:
    if state_file.is_file():
        return SyncState.model_validate_json(state_file.read_text(encoding="utf-8"))
    st = SyncState(
        project_id=project_id,
        node_id=node_id,
        node_mode="primary",
        write_epoch=1,
        lease_holder=node_id,
    )
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(st.model_dump_json(indent=2), encoding="utf-8")
    return st


def sync_push_project(
    runtime: ProjectRuntime,
    *,
    remote_base_url: str,
    sync_token: str,
    state_file: Path,
    web_dist_root: Path | None = None,
    include_non_admin_assets: bool = True,
    force: bool = False,
    node_id: str = "home-primary",
    timeout_sec: float = 60.0,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """执行标准握手 -> 拉取云端离线提案 -> 增量比对 -> 原子热推全流程。"""
    pid = runtime.config.project_id
    base = remote_base_url.rstrip("/")
    local_state = load_primary_sync_state(state_file, project_id=pid, node_id=node_id)
    local_rev, local_head_sha = compute_db_head_state(runtime.repo)
    local_state.rev_id = local_rev
    local_state.head_sha256 = local_head_sha

    headers = _sync_headers(sync_token)
    client_kwargs: dict[str, Any] = {"timeout": timeout_sec, "trust_env": False}
    if transport is not None:
        client_kwargs["transport"] = transport

    with httpx.Client(**client_kwargs) as client:
        # 1. 握手读取云端四元组状态
        r_status = client.get(f"{base}/internal/sync/{pid}/status", headers=headers)
        if r_status.status_code != 200:
            raise CanonBaseError(
                "SYNC_HANDSHAKE_FAILED",
                f"云端握手失败 HTTP {r_status.status_code}: {r_status.text}",
                status_code=r_status.status_code,
            )
        remote_status = r_status.json()
        remote_epoch = int(remote_status.get("write_epoch", 1))
        if remote_epoch > local_state.write_epoch:
            raise CanonBaseError(
                "REMOTE_EPOCH_NEWER",
                f"云端写纪元 ({remote_epoch}) 高于本机 ({local_state.write_epoch})，中止推送以防脑裂！",
                status_code=409,
            )

        # 2. 若云端暂存箱有离线员工提案，自动拉回并入主库 cb_handoff 并 ACK
        pulled_proposals = 0
        if int(remote_status.get("pending_remote_proposals_count", 0)) > 0:
            r_props = client.get(f"{base}/internal/sync/{pid}/proposals", headers=headers)
            r_props.raise_for_status()
            proposals = r_props.json().get("proposals", [])
            acked_ids: list[str] = []
            for p in proposals:
                rec = HandoffRecord(
                    item_id=p["item_id"],
                    kind=p["kind"],
                    from_actor=p["from_actor"],
                    to_role=p["to_role"],
                    zone=p.get("zone", "C"),
                    status="open",
                    title=p["title"],
                    body_md=p.get("body_md", ""),
                    payload=p.get("payload", {}),
                    created_at=p.get("created_at", utc_now_iso()),
                    updated_at=utc_now_iso(),
                )
                runtime.repo.upsert_handoff(rec)
                acked_ids.append(rec.item_id)
            if acked_ids:
                r_ack = client.post(
                    f"{base}/internal/sync/{pid}/proposals/ack",
                    headers=headers,
                    json={"item_ids": acked_ids},
                )
                r_ack.raise_for_status()
                pulled_proposals = len(acked_ids)
                # 拉入提案后重新计算本地头状态
                local_rev, local_head_sha = compute_db_head_state(runtime.repo)
                local_state.rev_id = local_rev
                local_state.head_sha256 = local_head_sha

        # 3. 握手比对：若版本头与纪元一致且未强制推送，则直接短路
        if (
            not force
            and remote_epoch == local_state.write_epoch
            and int(remote_status.get("rev_id", -1)) == local_rev
            and str(remote_status.get("head_sha256", "")) == local_head_sha
            and str(remote_status.get("db_sha256", "")) != ""
        ):
            return {
                "ok": True,
                "skipped": True,
                "reason": "remote_already_up_to_date",
                "project_id": pid,
                "write_epoch": local_state.write_epoch,
                "rev_id": local_rev,
                "head_sha256": local_head_sha,
                "pulled_proposals": pulled_proposals,
            }

        # 4. 构造一致性同步包并推送至云端原子替换
        bundle_bytes, manifest = build_sync_bundle(
            runtime,
            state=local_state,
            web_dist_root=web_dist_root,
            include_non_admin_assets=include_non_admin_assets,
        )
        push_url = f"{base}/internal/sync/{pid}/push" + ("?force=true" if force else "")
        r_push = client.post(
            push_url,
            headers={**headers, "Content-Type": "application/gzip"},
            content=bundle_bytes,
        )
        if r_push.status_code != 200:
            raise CanonBaseError(
                "SYNC_PUSH_FAILED",
                f"云端推送失败 HTTP {r_push.status_code}: {r_push.text}",
                status_code=r_push.status_code,
            )
        push_res = r_push.json()
        local_state.db_sha256 = manifest["db_sha256"]
        local_state.assets_sha256 = manifest["assets_sha256"]
        local_state.web_sha256 = manifest["web_sha256"]
        local_state.updated_at = utc_now_iso()
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(local_state.model_dump_json(indent=2), encoding="utf-8")

        return {
            "ok": True,
            "skipped": False,
            "bundle_bytes": len(bundle_bytes),
            "pulled_proposals": pulled_proposals,
            "remote": push_res,
        }


def sync_pull_cloud_backup(
    *,
    project_id: str,
    remote_base_url: str,
    sync_token: str,
    backups_dir: Path,
    timeout_sec: float = 60.0,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """从云端拉取一致性 Online Backup 快照并落盘至本地不可变 backups/ 目录（附 manifest.sha256）。"""
    base = remote_base_url.rstrip("/")
    headers = _sync_headers(sync_token)
    client_kwargs: dict[str, Any] = {"timeout": timeout_sec, "trust_env": False}
    if transport is not None:
        client_kwargs["transport"] = transport

    with httpx.Client(**client_kwargs) as client:
        r = client.get(f"{base}/internal/sync/{project_id}/backup", headers=headers)
        if r.status_code != 200:
            raise CanonBaseError(
                "BACKUP_PULL_FAILED",
                f"云端热备拉取失败 HTTP {r.status_code}: {r.text}",
                status_code=r.status_code,
            )
        expected_sha = r.headers.get("x-canonbase-db-sha256", "").strip()
        raw = r.content
        actual_sha = _sha256_bytes(raw)
        if expected_sha and actual_sha != expected_sha:
            raise CanonBaseError("BACKUP_CHECKSUM_MISMATCH", "云端热备传输 SHA-256 不一致", status_code=500)

    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    snap_dir = backups_dir.resolve() / f"{ts}-{project_id}-cloud-pull"
    snap_dir.mkdir(parents=True, exist_ok=False)
    db_file = snap_dir / f"{project_id}.db"
    db_file.write_bytes(raw)
    verify_sqlite_integrity(db_file)
    (snap_dir / "manifest.sha256").write_text(f"{actual_sha}  {db_file.name}\n", encoding="utf-8")
    (snap_dir / "snapshot.json").write_text(
        json.dumps(
            {
                "project_id": project_id,
                "trigger": "cloud-pull",
                "source_url": base,
                "db_file": db_file.name,
                "sha256": actual_sha,
                "bytes": len(raw),
                "created_at": utc_now_iso(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "ok": True,
        "snapshot_dir": str(snap_dir),
        "db_sha256": actual_sha,
        "bytes": len(raw),
    }
