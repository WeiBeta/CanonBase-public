"""项目运行时服务层（ProjectRuntime）。

将仓储、分词检索、RBAC 视野裁剪、Linter、Patch/回滚、因果影响面追踪与每项目异步写锁
收口为统一无协议耦合的业务入口，供 FastMCP 网关与 CLI 共同调用。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from canonbase.core.config import ProjectConfig
from canonbase.core.models import (
    ActorContext,
    CanonBaseError,
    DecisionRecord,
    DocumentRecord,
    EdgeRecord,
    HandoffRecord,
    LintResult,
    ParamRecord,
    PatchRequest,
    PatchResult,
    RevisionRecord,
    SearchHit,
    SectionRecord,
)
from canonbase.core.patch import PatchService
from canonbase.core.redaction import (
    assemble_document_for_role,
    render_section_for_role,
    role_has_access,
    strip_inline_restricted_blocks,
)
from canonbase.core.search import ChineseSegmenter
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository, sha256_text, utc_now_iso
from canonbase.linter.engine import LinterEngine
from canonbase.plugins.base import CanonBasePlugin
from canonbase.plugins.loader import load_plugin


class ProjectRuntime:
    """单个知识库项目的运行态内核（持有独立 SQLite WAL 仓储与专属异步写锁）。"""

    def __init__(
        self,
        config: ProjectConfig,
        repo: SQLiteCanonRepository,
        *,
        plugin: CanonBasePlugin | None = None,
    ) -> None:
        self.config = config
        self.repo = repo
        self.read_only = bool(getattr(repo, "read_only", False))
        resolved_plugin = plugin if plugin is not None else load_plugin(config.plugin)
        self.plugin = resolved_plugin
        self.write_lock = asyncio.Lock()

        self.repo.initialize()
        custom_words = list(config.custom_dict_words)
        validator_hooks = []
        if resolved_plugin is not None:
            if not self.read_only:
                resolved_plugin.register_schema(self.repo)
            custom_words.extend(resolved_plugin.get_custom_dict_words())
            validator_hooks.extend(resolved_plugin.get_validator_hooks(self.repo))

        self.segmenter = ChineseSegmenter(custom_words)
        self.linter = LinterEngine(config.linter)
        self.patch_service = PatchService(
            repo=self.repo,
            segmenter=self.segmenter,
            linter=self.linter,
            keyframe_interval=config.keyframe_interval,
            plugin_validators=validator_hooks,
        )

    def swap_repository(
        self,
        new_repo: SQLiteCanonRepository,
        *,
        new_asset_roots: dict[str, str] | None = None,
    ) -> None:
        """原子替换底层 SQLite 仓储句柄（用于云端 replica_ro 收到新快照后的零停机切库）。"""
        old_repo = self.repo
        new_repo.initialize()
        validator_hooks = (
            list(self.plugin.get_validator_hooks(new_repo)) if self.plugin is not None else []
        )
        self.repo = new_repo
        self.read_only = bool(getattr(new_repo, "read_only", False))
        if new_asset_roots is not None:
            self.config.asset_roots = dict(new_asset_roots)
        self.patch_service = PatchService(
            repo=new_repo,
            segmenter=self.segmenter,
            linter=self.linter,
            keyframe_interval=self.config.keyframe_interval,
            plugin_validators=validator_hooks,
        )
        old_repo.close()

    def close(self) -> None:
        self.repo.close()

    # ---------- 权限断言辅助 ----------
    @staticmethod
    def _assert_zone_writable(actor: ActorContext, zone: str) -> None:
        if "*" in actor.writable_zones or zone in actor.writable_zones:
            return
        raise CanonBaseError(
            "FORBIDDEN_ZONE",
            f"角色 {actor.role} 无权写入分区 {zone}",
            status_code=403,
        )

    # ---------- 引导初始化辅助（供测试与迁移器写入初始文档/章节） ----------
    def seed_document(self, doc: DocumentRecord) -> DocumentRecord:
        return self.repo.upsert_document(doc)

    def seed_section(self, section: SectionRecord) -> SectionRecord:
        if not section.body_segmented:
            section.body_segmented = self.segmenter.segment_for_index(section.body_md)
        if not section.content_sha256:
            section.content_sha256 = sha256_text(section.body_md)
        return self.repo.upsert_section(section)

    # ---------- 只读与因果洞观工具 ----------
    def get_index_brief(
        self, actor: ActorContext, *, max_chars: int | None = None
    ) -> dict[str, Any]:
        """动态编译预算受控的全局热启动导读目录（按角色严格裁剪，硬预算截断）。"""
        budget = min(max_chars or self.config.index_budget_chars, self.config.index_budget_chars)

        docs = self.repo.list_documents(status="active")
        toc: list[dict[str, Any]] = []
        for d in docs:
            accessible = role_has_access(actor.role, d.allowed_roles)
            toc.append(
                {
                    "doc_id": d.doc_id,
                    "slug": d.slug,
                    "title": d.title,
                    "zone": d.zone,
                    "disclosure_level": d.disclosure_level,
                    "accessible": accessible,
                    "stub_summary": "" if accessible else d.stub_summary,
                }
            )

        # 高频活跃参数摘要（仅返回角色有权读取的）
        params = [
            {
                "param_key": p.param_key,
                "name": p.name,
                "scope": p.scope,
                "value": f"{p.value_raw}{p.unit}" if p.value_raw is not None else "(unbound)",
                "status": p.status,
            }
            for p in self.repo.query_params(include_superseded=False, include_unbound=True)
            if role_has_access(actor.role, p.allowed_roles)
        ][:30]

        # 硬口径与防误纠决策提示
        decisions = [
            {
                "decision_id": dec.decision_id,
                "type": dec.decision_type,
                "target_ref": dec.target_ref,
                "title": dec.title,
                "summary": dec.summary,
            }
            for dec in self.repo.query_decisions(status="active")
            if role_has_access(actor.role, dec.allowed_roles)
            and dec.decision_type in ("ruling", "intentional_design")
        ][:15]

        # 近 3 条自动轮转变更摘要（管理员/设计/工程角色可见）
        recent_changes: list[dict[str, Any]] = []
        if actor.role in ("admin", "admin_full", "admin_readonly", "executive_full", "executive_readonly", "design", "engineering"):
            for r in self.repo.list_revisions(limit=3):
                recent_changes.append(
                    {
                        "rev_id": r.rev_id,
                        "target": f"{r.target_kind}:{r.target_id}",
                        "action": r.action,
                        "actor": r.actor_id,
                        "reason": r.reason,
                        "created_at": r.created_at,
                    }
                )

        open_handoffs = len(self.repo.list_handoffs(status="open", limit=200)) + len(
            self.repo.list_handoffs(status="pending_review", limit=200)
        )

        brief: dict[str, Any] = {
            "project_id": self.config.project_id,
            "display_name": self.config.display_name,
            "role": actor.role,
            "budget_chars": budget,
            "toc": toc,
            "key_params": params,
            "guardrails_and_decisions": decisions,
            "recent_changes": recent_changes,
            "open_handoffs_count": open_handoffs,
            "budget_truncated": False,
        }

        # 硬预算执法：按优先级裁剪（先缩 key_params → decisions → recent_changes）
        serialized = json.dumps(brief, ensure_ascii=False)
        while len(serialized) > budget and (brief["key_params"] or brief["guardrails_and_decisions"]):
            brief["budget_truncated"] = True
            if len(brief["key_params"]) > 5:
                brief["key_params"].pop()
            elif len(brief["guardrails_and_decisions"]) > 3:
                brief["guardrails_and_decisions"].pop()
            elif brief["recent_changes"]:
                brief["recent_changes"].pop()
            else:
                break
            serialized = json.dumps(brief, ensure_ascii=False)

        brief["used_chars"] = len(serialized)
        return brief

    def search_knowledge(
        self,
        actor: ActorContext,
        *,
        query: str,
        scope: str = "all",
        limit: int = 10,
        include_superseded: bool = False,
    ) -> list[SearchHit]:
        """双轨中文分词检索：严格执行密级预过滤、行内块剥离与旧口径拦截。"""
        allow_superseded = include_superseded and actor.can_view_superseded
        strict_q, relaxed_q = self.segmenter.build_fts_queries(query)
        fetch_cap = min(max(limit * 3, 15), 50)

        raw_hits = self.repo.search_fts(
            segmented_query=strict_q,
            raw_query=query,
            scope=scope,
            limit=fetch_cap,
            include_superseded=allow_superseded,
        )
        if not raw_hits and relaxed_q and relaxed_q != strict_q:
            raw_hits = self.repo.search_fts(
                segmented_query=relaxed_q,
                raw_query=query,
                scope=scope,
                limit=fetch_cap,
                include_superseded=allow_superseded,
            )

        filtered: list[SearchHit] = []
        for h in raw_hits:
            if h.kind == "section":
                sec = self.repo.get_section(h.id)
                if sec is None:
                    continue
                doc = self.repo.get_document(sec.doc_id)
                if doc is None or not role_has_access(actor.role, doc.allowed_roles):
                    continue
                if not role_has_access(actor.role, sec.allowed_roles):
                    continue
                # 对返回摘要同样剥离行内受限块，确保 0 泄密
                clean_body, _ = strip_inline_restricted_blocks(sec.body_md, actor.role)
                h.snippet = clean_body[:240]
                # 若存在针对该章节的防误纠/推翻警示，主动附带提醒
                warns = self.repo.query_decisions(target_ref=sec.section_id, status="active")
                h.warnings = [f"[{w.decision_type}] {w.title}" for w in warns]
                filtered.append(h)
            elif h.kind == "param":
                params = self.repo.query_params(
                    key_prefix=h.id, include_superseded=allow_superseded, include_unbound=True
                )
                exact = next((p for p in params if p.param_key == h.id), None)
                if exact is None or not role_has_access(actor.role, exact.allowed_roles):
                    continue
                filtered.append(h)
            elif h.kind == "asset":
                asset = self.repo.get_asset(h.id)
                if asset is None or not role_has_access(actor.role, asset.allowed_roles):
                    continue
                filtered.append(h)

            if len(filtered) >= limit:
                break

        return filtered

    def get_section(self, actor: ActorContext, section_id: str) -> dict[str, Any]:
        sec = self.repo.get_section(section_id)
        if sec is None:
            raise CanonBaseError("NOT_FOUND", f"章节不存在: {section_id}", status_code=404)
        doc = self.repo.get_document(sec.doc_id)
        if doc is None:
            raise CanonBaseError("NOT_FOUND", f"所属文档不存在: {sec.doc_id}", status_code=404)

        if not role_has_access(actor.role, doc.allowed_roles):
            stub = doc.stub_summary or f"文档《{doc.title}》超出角色 {actor.role} 权限。"
            return {
                "section_id": sec.section_id,
                "doc_id": sec.doc_id,
                "section_key": sec.section_key,
                "heading": sec.heading,
                "body_md": stub,
                "stubbed": True,
                "revision": sec.revision,
                "linked_decisions": [],
            }

        proj = render_section_for_role(sec, actor.role)
        linked = [
            d.model_dump()
            for d in self.repo.query_decisions(target_ref=sec.section_id, status="active")
            if role_has_access(actor.role, d.allowed_roles)
        ]
        proj["linked_decisions"] = linked
        return proj

    def assemble_document(
        self, actor: ActorContext, doc_id: str, *, include_stubs: bool = True
    ) -> dict[str, Any]:
        doc = self.repo.get_document(doc_id)
        if doc is None:
            raise CanonBaseError("NOT_FOUND", f"文档不存在: {doc_id}", status_code=404)
        sections = self.repo.list_sections(doc_id, status="active")
        return assemble_document_for_role(
            doc,
            sections,
            actor.role,
            include_stubs=include_stubs,
            max_chars=actor.max_assemble_chars,
        )

    def query_params(
        self,
        actor: ActorContext,
        *,
        category: str | None = None,
        key_prefix: str | None = None,
        keyword: str | None = None,
        include_superseded: bool = False,
        include_unbound: bool = True,
    ) -> list[ParamRecord]:
        allow_sup = include_superseded and actor.can_view_superseded
        params = self.repo.query_params(
            category=category,
            key_prefix=key_prefix,
            keyword=keyword,
            include_superseded=allow_sup,
            include_unbound=include_unbound,
        )
        return [p for p in params if role_has_access(actor.role, p.allowed_roles)]

    def get_decisions(
        self,
        actor: ActorContext,
        *,
        target_ref: str | None = None,
        decision_type: str | None = None,
        status: str | None = "active",
    ) -> list[DecisionRecord]:
        decs = self.repo.query_decisions(
            target_ref=target_ref, decision_type=decision_type, status=status
        )
        return [d for d in decs if role_has_access(actor.role, d.allowed_roles)]

    def trace_impact(
        self,
        actor: ActorContext,
        *,
        node_kind: str,
        node_id: str,
        direction: str = "both",
        depth: int = 2,
    ) -> dict[str, Any]:
        _ = actor
        return self.repo.trace_impact(
            node_kind=node_kind, node_id=node_id, direction=direction, depth=depth
        ).model_dump()

    def list_assets(self, actor: ActorContext, *, category: str | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for a in self.repo.list_assets(category=category):
            if not role_has_access(actor.role, a.allowed_roles):
                continue
            d = a.model_dump(exclude={"mirror_text", "mirror_segmented"})
            d["download_url"] = f"/assets/{self.config.project_id}/{a.asset_id}/download"
            out.append(d)
        return out

    def get_asset_mirror(
        self, actor: ActorContext, asset_id: str, *, max_chars: int = 20_000, offset: int = 0
    ) -> dict[str, Any]:
        asset = self.repo.get_asset(asset_id)
        if asset is None:
            raise CanonBaseError("NOT_FOUND", f"资产不存在: {asset_id}", status_code=404)
        if not role_has_access(actor.role, asset.allowed_roles):
            raise CanonBaseError("FORBIDDEN", f"角色 {actor.role} 无权查看资产 {asset_id}", status_code=403)
        text = asset.mirror_text
        start = max(0, offset)
        limit = max(1, min(max_chars, 120_000))
        chunk = text[start : start + limit]
        end = start + len(chunk)
        truncated = end < len(text)
        return {
            "asset_id": asset.asset_id,
            "title": asset.title,
            "rel_path": asset.rel_path,
            "sha256": asset.sha256,
            "frozen": asset.frozen,
            "mirror_status": asset.mirror_status,
            "total_chars": len(text),
            "offset": start,
            "next_offset": end if truncated else None,
            "mirror_text": chunk,
            "truncated": truncated,
            "download_url": f"/assets/{self.config.project_id}/{asset.asset_id}/download",
        }

    def lint_outgoing_draft(
        self, actor: ActorContext, *, text: str, audience: str = "public"
    ) -> LintResult:
        """无副作用出稿硬检工具：供员工 WorkBuddy + DeepSeek 出稿前强制扫描违禁词与涉密词。"""
        _ = actor
        return self.linter.lint_text(text, audience=audience)

    # ---------- 写入与治理工具（全部走每项目异步写锁） ----------
    async def patch_section(self, actor: ActorContext, req: PatchRequest) -> PatchResult:
        async with self.write_lock:
            return self.patch_service.patch_section(actor, req)

    async def rollback_section(
        self,
        actor: ActorContext,
        *,
        section_id: str,
        to_rev_id: int,
        expected_revision: int,
        idempotency_key: str,
        reason: str = "",
    ) -> PatchResult:
        async with self.write_lock:
            return self.patch_service.rollback_section(
                actor=actor,
                section_id=section_id,
                to_rev_id=to_rev_id,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                reason=reason,
            )

    async def upsert_param(
        self,
        actor: ActorContext,
        param: ParamRecord,
        *,
        expected_revision: int | None,
        idempotency_key: str,
        reason: str = "",
    ) -> dict[str, Any]:
        async with self.write_lock:
            existing_rev = self.repo.get_revision_by_idempotency(idempotency_key)
            if existing_rev is not None:
                return {
                    "rev_id": existing_rev.rev_id,
                    "param_key": param.param_key,
                    "new_revision": existing_rev.after_revision,
                    "idempotent_replay": True,
                }
            self._assert_zone_writable(actor, param.zone)
            if not param.scope.strip():
                raise CanonBaseError("INVALID_PARAM", "数字/参数必须显式声明非空 scope（作用域）", status_code=422)
            if param.status == "unbound" and param.value_raw is not None:
                raise CanonBaseError(
                    "UNBOUND_CARRIES_VALUE",
                    "status='unbound' 参数严禁填入占位数值（value_raw 必须为 null）",
                    status_code=422,
                )
            lint_res = self.linter.lint_text(
                f"{param.name}\n{param.scope}\n{param.fallback_wording}\n{param.notes}",
                audience="write",
            )
            if not lint_res.passed:
                raise CanonBaseError(
                    "LINTER_BLOCKED",
                    f"参数写前 Linter 阻断：{lint_res.blocker_count} 项违规",
                    status_code=422,
                    details={"violations": [v.model_dump() for v in lint_res.violations]},
                )

            rev_rec = RevisionRecord(
                idempotency_key=idempotency_key,
                actor_id=actor.actor_id,
                actor_role=actor.role,
                target_kind="param",
                target_id=param.param_key,
                action="update",
                before_revision=expected_revision or 0,
                after_revision=(expected_revision or 0) + 1,
                after_sha256=sha256_text(param.model_dump_json()),
                snapshot_text=param.model_dump_json(),
                reason=reason,
                created_at=utc_now_iso(),
            )
            saved_param, saved_rev = self.repo.upsert_param_atomic(
                param, expected_revision=expected_revision, revision_record=rev_rec
            )
            on_param_hook = getattr(self.plugin, "on_param_upserted", None)
            if callable(on_param_hook):
                on_param_hook(self.repo, saved_param)
            impact = self.repo.trace_impact(
                node_kind="param", node_id=param.param_key, direction="downstream", depth=2
            )
            return {
                "rev_id": saved_rev.rev_id,
                "param_key": saved_param.param_key,
                "new_revision": saved_param.revision,
                "idempotent_replay": False,
                "impacted_downstream": impact.nodes,
            }

    async def record_decision(
        self,
        actor: ActorContext,
        decision: DecisionRecord,
        *,
        idempotency_key: str,
        reason: str = "",
    ) -> dict[str, Any]:
        async with self.write_lock:
            existing_rev = self.repo.get_revision_by_idempotency(idempotency_key)
            if existing_rev is not None:
                return {
                    "rev_id": existing_rev.rev_id,
                    "decision_id": decision.decision_id,
                    "idempotent_replay": True,
                }
            self._assert_zone_writable(actor, decision.zone)
            rev_rec = RevisionRecord(
                idempotency_key=idempotency_key,
                actor_id=actor.actor_id,
                actor_role=actor.role,
                target_kind="decision",
                target_id=decision.decision_id,
                action="update",
                before_revision=0,
                after_revision=1,
                reason=reason,
                created_at=utc_now_iso(),
            )
            saved, saved_rev = self.repo.upsert_decision_atomic(decision, revision_record=rev_rec)
            return {
                "rev_id": saved_rev.rev_id,
                "decision_id": saved.decision_id,
                "status": saved.status,
                "idempotent_replay": False,
            }

    async def link_edge(
        self, actor: ActorContext, edge: EdgeRecord, *, action: str = "add"
    ) -> dict[str, Any]:
        async with self.write_lock:
            if not actor.writable_zones:
                raise CanonBaseError("FORBIDDEN", f"角色 {actor.role} 无写权限", status_code=403)
            if action == "remove":
                removed = self.repo.remove_edge(
                    from_kind=edge.from_kind,
                    from_id=edge.from_id,
                    to_kind=edge.to_kind,
                    to_id=edge.to_id,
                    edge_type=edge.edge_type,
                )
                return {"ok": True, "removed": removed}
            saved = self.repo.add_edge(edge)
            return {"ok": True, "edge_id": saved.edge_id}

    async def submit_handoff(
        self,
        actor: ActorContext,
        *,
        kind: str,
        to_role: str,
        title: str,
        body_md: str = "",
        payload: dict[str, Any] | None = None,
        zone: str = "C",
    ) -> HandoffRecord:
        async with self.write_lock:
            item_id = f"HO-{utc_now_iso()[:10].replace('-', '')}-{uuid.uuid4().hex[:6].upper()}"
            status = "pending_review" if kind == "change_proposal" else "open"
            rec = HandoffRecord(
                item_id=item_id,
                kind=kind,  # type: ignore[arg-type]
                zone=zone,  # type: ignore[arg-type]
                from_actor=actor.actor_id,
                to_role=to_role,
                title=title,
                body_md=body_md,
                payload=payload or {},
                status=status,  # type: ignore[arg-type]
            )
            return self.repo.upsert_handoff(rec)

    def list_handoffs(
        self,
        actor: ActorContext,
        *,
        to_role: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[HandoffRecord]:
        _ = actor
        return self.repo.list_handoffs(to_role=to_role, kind=kind, status=status, limit=limit)

    async def approve_proposal(
        self,
        actor: ActorContext,
        *,
        item_id: str,
        decision: str,
        idempotency_key: str,
        note: str = "",
    ) -> dict[str, Any]:
        """显式审批暂存提案（继承库 A 待回写清单显式批准机制）。"""
        async with self.write_lock:
            item = self.repo.get_handoff(item_id)
            if item is None:
                raise CanonBaseError("NOT_FOUND", f"工单/提案不存在: {item_id}", status_code=404)
            if item.status in ("applied", "rejected", "closed"):
                return {
                    "item_id": item.item_id,
                    "status": item.status,
                    "linked_rev_id": item.linked_rev_id,
                    "idempotent_replay": True,
                }

            if decision == "reject":
                item.status = "rejected"
                item.resolution_note = note
                item.updated_at = utc_now_iso()
                self.repo.upsert_handoff(item)
                return {"item_id": item.item_id, "status": "rejected", "applied_rev_ids": []}

            if decision == "mark_resolved":
                item.status = "closed"
                item.resolution_note = note or "主会话已手工执行并闭环"
                item.updated_at = utc_now_iso()
                self.repo.upsert_handoff(item)
                return {
                    "item_id": item.item_id,
                    "status": "closed",
                    "resolution_note": item.resolution_note,
                    "applied_rev_ids": [],
                }

            if item.kind != "change_proposal":
                raise CanonBaseError("INVALID_KIND", f"{item_id} 不是 change_proposal 类型（可使用 decision='mark_resolved' 结单）", status_code=400)

            if decision != "approve_and_apply":
                raise CanonBaseError(
                    "INVALID_DECISION", "decision 仅支持 approve_and_apply、mark_resolved 或 reject", status_code=400
                )

            patches_raw = item.payload.get("patches", [])
            if not patches_raw:
                raise CanonBaseError("EMPTY_PROPOSAL", "提案载荷缺少 patches 列表", status_code=400)

            applied_revs: list[int] = []
            for idx, p_raw in enumerate(patches_raw):
                req = PatchRequest(
                    section_id=p_raw["section_id"],
                    expected_revision=int(p_raw["expected_revision"]),
                    idempotency_key=f"{idempotency_key}:p{idx}",
                    mode=p_raw.get("mode", "replace_exact"),
                    target=p_raw.get("target"),
                    replacement=p_raw["replacement"],
                    reason=f"[proposal:{item_id}] {p_raw.get('reason', note)}",
                )
                res = self.patch_service.patch_section(actor, req)
                applied_revs.append(res.rev_id)

            item.status = "applied"
            item.resolution_note = note
            item.linked_rev_id = applied_revs[-1]
            item.updated_at = utc_now_iso()
            self.repo.upsert_handoff(item)
            return {
                "item_id": item.item_id,
                "status": "applied",
                "applied_rev_ids": applied_revs,
            }
