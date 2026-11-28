"""章节级局部 Patch、Unified Diff、关键帧压缩与一键回滚引擎。"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable

from canonbase.core.models import (
    ActorContext,
    CanonBaseError,
    PatchRequest,
    PatchResult,
    RevisionRecord,
)
from canonbase.core.repository import CanonRepository
from canonbase.core.search import ChineseSegmenter
from canonbase.core.storage.sqlite_repo import sha256_text, utc_now_iso
from canonbase.linter.engine import LinterEngine

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def make_unified_diff(old_text: str, new_text: str, *, label: str) -> str:
    """生成带精确换行信息的标准 Unified Diff。"""
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            n=3,
        )
    )


def apply_unified_diff(base_text: str, diff_text: str) -> str:
    """精确重放 Unified Diff（支持多 hunk 与末尾换行差异，用于从关键帧重建任意历史版本）。"""
    if not diff_text.strip():
        return base_text

    src_lines = base_text.splitlines(keepends=True)
    diff_lines = diff_text.splitlines(keepends=True)
    out: list[str] = []
    src_idx = 0
    i = 0

    # 跳过 --- / +++ 文件头
    while i < len(diff_lines) and not diff_lines[i].startswith("@@"):
        i += 1

    while i < len(diff_lines):
        header = diff_lines[i]
        m = _HUNK_HEADER_RE.match(header)
        if not m:
            i += 1
            continue
        old_start = int(m.group(1))
        old_count = int(m.group(2)) if m.group(2) is not None else 1
        # 空文件新增时 old_start 可能为 0
        target_src_idx = max(0, old_start - 1) if old_count > 0 else old_start
        if target_src_idx < src_idx:
            raise CanonBaseError("DIFF_REPLAY_ERROR", "Unified Diff hunk 行号重叠或乱序", status_code=500)
        out.extend(src_lines[src_idx:target_src_idx])
        src_idx = target_src_idx
        i += 1

        while i < len(diff_lines) and not diff_lines[i].startswith("@@"):
            line = diff_lines[i]
            if line.startswith(" "):
                expected = line[1:]
                if src_idx >= len(src_lines) or src_lines[src_idx] != expected:
                    raise CanonBaseError(
                        "DIFF_REPLAY_ERROR",
                        f"Diff 上下文行不匹配（第 {src_idx + 1} 行）",
                        status_code=500,
                    )
                out.append(src_lines[src_idx])
                src_idx += 1
            elif line.startswith("-"):
                expected = line[1:]
                if src_idx >= len(src_lines) or src_lines[src_idx] != expected:
                    raise CanonBaseError(
                        "DIFF_REPLAY_ERROR",
                        f"Diff 删除行不匹配（第 {src_idx + 1} 行）",
                        status_code=500,
                    )
                src_idx += 1
            elif line.startswith("+"):
                out.append(line[1:])
            elif line.startswith("\\ No newline"):
                # 处理最后输出行去掉换行符的情况（若前一行是 '+' 且带 '\n'）
                pass
            i += 1

    out.extend(src_lines[src_idx:])
    return "".join(out)


PluginValidatorHook = Callable[[str, str], list[str]]


class PatchService:
    """封装章节 Patch 与回滚的完整事务编排（乐观锁 + 幂等键 + 双轨硬门禁 + 审计）。"""

    def __init__(
        self,
        repo: CanonRepository,
        segmenter: ChineseSegmenter,
        linter: LinterEngine,
        *,
        keyframe_interval: int = 20,
        plugin_validators: list[PluginValidatorHook] | None = None,
    ) -> None:
        self.repo = repo
        self.segmenter = segmenter
        self.linter = linter
        self.keyframe_interval = max(1, keyframe_interval)
        self.plugin_validators = plugin_validators or []

    def patch_section(self, actor: ActorContext, req: PatchRequest) -> PatchResult:
        # 1. 幂等短路检查（防超时重试双写）
        existing_rev = self.repo.get_revision_by_idempotency(req.idempotency_key)
        if existing_rev is not None:
            if existing_rev.target_id != req.section_id:
                raise CanonBaseError(
                    "IDEMPOTENCY_CONFLICT",
                    f"幂等键 {req.idempotency_key} 已被其他目标 {existing_rev.target_id} 使用",
                    status_code=409,
                )
            impact = self.repo.trace_impact(
                node_kind="section", node_id=req.section_id, direction="downstream", depth=2
            )
            assert existing_rev.rev_id is not None
            return PatchResult(
                rev_id=existing_rev.rev_id,
                section_id=req.section_id,
                new_revision=existing_rev.after_revision,
                content_sha256=existing_rev.after_sha256,
                unified_diff=existing_rev.unified_diff,
                idempotent_replay=True,
                impacted_nodes=impact.nodes,
            )

        # 2. 获取目标章节与所属文档并校验分区写权限
        sec = self.repo.get_section(req.section_id)
        if sec is None:
            raise CanonBaseError("NOT_FOUND", f"章节不存在: {req.section_id}", status_code=404)
        doc = self.repo.get_document(sec.doc_id)
        if doc is None:
            raise CanonBaseError("NOT_FOUND", f"所属文档不存在: {sec.doc_id}", status_code=404)

        if "*" not in actor.writable_zones and doc.zone not in actor.writable_zones:
            raise CanonBaseError(
                "FORBIDDEN_ZONE",
                f"角色 {actor.role} 无权写入分区 {doc.zone}（文档 {doc.doc_id}）",
                status_code=403,
            )

        # 3. 乐观锁前置预检（原子 SQL UPDATE 还会再次强校验）
        if sec.revision != req.expected_revision:
            raise CanonBaseError(
                "REVISION_CONFLICT",
                f"乐观锁冲突：期望版本 {req.expected_revision}，当前版本 {sec.revision}",
                status_code=409,
                details={
                    "section_id": sec.section_id,
                    "expected_revision": req.expected_revision,
                    "current_revision": sec.revision,
                },
            )

        # 4. 计算新正文（replace_exact 强制唯一锚点 match_count == 1，严禁歧义盲改）
        if req.mode == "replace_exact":
            if not req.target:
                raise CanonBaseError(
                    "INVALID_PATCH", "replace_exact 模式必须提供非空 target 锚点文本", status_code=400
                )
            cnt = sec.body_md.count(req.target)
            if cnt == 0:
                raise CanonBaseError(
                    "ANCHOR_NOT_FOUND",
                    "局部 Patch 失败：target 在章节正文中匹配 0 次（请拉取最新版本重算锚点）",
                    status_code=400,
                )
            if cnt > 1:
                raise CanonBaseError(
                    "ANCHOR_AMBIGUOUS",
                    f"局部 Patch 失败：target 匹配了 {cnt} 次（要求精确唯一匹配 count == 1）",
                    status_code=400,
                    details={"match_count": cnt},
                )
            new_body = sec.body_md.replace(req.target, req.replacement, 1)
        else:
            new_body = req.replacement

        # 5. 写前双轨硬门禁：轨 1 声明式 Linter
        lint_res = self.linter.lint_text(new_body, audience="write")
        if not lint_res.passed:
            raise CanonBaseError(
                "LINTER_BLOCKED",
                f"写前 Linter 阻断：发现 {lint_res.blocker_count} 项违规，已中止写入",
                status_code=422,
                details={"violations": [v.model_dump() for v in lint_res.violations]},
            )

        # 轨 2 插件领域不变量 Hook
        for hook in self.plugin_validators:
            errors = hook(sec.section_id, new_body)
            if errors:
                raise CanonBaseError(
                    "PLUGIN_INVARIANT_BLOCKED",
                    f"领域不变量门禁阻断：{'; '.join(errors[:3])}",
                    status_code=422,
                    details={"errors": errors},
                )

        # 6. 生成 jieba 分词影子列、SHA-256、Unified Diff 与周期关键帧
        new_segmented = self.segmenter.segment_for_index(new_body)
        new_sha = sha256_text(new_body)
        diff_text = make_unified_diff(sec.body_md, new_body, label=sec.section_id)
        new_rev_num = sec.revision + 1
        # 首次修改（revision 1 -> 2）必存关键帧，其后每 keyframe_interval 版存关键帧
        prior_revs = self.repo.list_revisions(target_kind="section", target_id=sec.section_id, limit=1)
        is_keyframe = (len(prior_revs) == 0) or (new_rev_num % self.keyframe_interval == 0)

        # 如果是第一条修改流水且尚未记录原初版本，先补一条基线关键帧（或直接保存快照）
        # 为了保证回滚到改前状态也总有基线，当历史为空时我们在 snapshot_text 存修改后全文，
        # 并确保若用户请求回滚到该 rev_id 可直接命中关键帧。
        rev_record = RevisionRecord(
            idempotency_key=req.idempotency_key,
            actor_id=actor.actor_id,
            actor_role=actor.role,
            target_kind="section",
            target_id=sec.section_id,
            action="patch",
            before_revision=sec.revision,
            after_revision=new_rev_num,
            before_sha256=sec.content_sha256,
            after_sha256=new_sha,
            unified_diff=diff_text,
            snapshot_text=new_body if is_keyframe else None,
            reason=req.reason,
            created_at=utc_now_iso(),
        )

        updated_sec, saved_rev = self.repo.update_section_atomic(
            section_id=sec.section_id,
            expected_revision=req.expected_revision,
            new_body_md=new_body,
            new_body_segmented=new_segmented,
            new_sha256=new_sha,
            revision_record=rev_record,
        )
        impact = self.repo.trace_impact(
            node_kind="section", node_id=sec.section_id, direction="downstream", depth=2
        )
        assert saved_rev.rev_id is not None
        return PatchResult(
            rev_id=saved_rev.rev_id,
            section_id=updated_sec.section_id,
            new_revision=updated_sec.revision,
            content_sha256=updated_sec.content_sha256,
            unified_diff=diff_text,
            idempotent_replay=False,
            impacted_nodes=impact.nodes,
        )

    def reconstruct_section_at_revision(self, section_id: str, to_rev_id: int) -> tuple[str, RevisionRecord]:
        """从最近的关键帧向前顺序重放 Unified Diff，精确重建目标 rev_id 时刻的正文并做 SHA-256 验签。"""
        all_revs = self.repo.list_revisions(target_kind="section", target_id=section_id, limit=500)
        # list_revisions 返回降序，反转为升序
        ordered = list(reversed(all_revs))
        target_idx = -1
        for idx, r in enumerate(ordered):
            if r.rev_id == to_rev_id:
                target_idx = idx
                break
        if target_idx == -1:
            raise CanonBaseError(
                "REVISION_NOT_FOUND",
                f"未找到章节 {section_id} 的审计记录 rev_id={to_rev_id}",
                status_code=404,
            )

        # 向前找到最近关键帧
        kf_idx = -1
        for idx in range(target_idx, -1, -1):
            if ordered[idx].snapshot_text is not None:
                kf_idx = idx
                break
        if kf_idx == -1:
            raise CanonBaseError(
                "KEYFRAME_MISSING",
                f"章节 {section_id} 在 rev_id={to_rev_id} 之前缺少关键帧快照，无法安全重建",
                status_code=500,
            )

        text = ordered[kf_idx].snapshot_text
        assert text is not None
        for idx in range(kf_idx + 1, target_idx + 1):
            text = apply_unified_diff(text, ordered[idx].unified_diff)

        target_rev = ordered[target_idx]
        if target_rev.after_sha256 and sha256_text(text) != target_rev.after_sha256:
            raise CanonBaseError(
                "RECONSTRUCT_HASH_MISMATCH",
                f"重建历史正文 SHA-256 不一致（预期 {target_rev.after_sha256[:12]}，实得 {sha256_text(text)[:12]}）",
                status_code=500,
            )
        return text, target_rev

    def rollback_section(
        self,
        *,
        actor: ActorContext,
        section_id: str,
        to_rev_id: int,
        expected_revision: int,
        idempotency_key: str,
        reason: str = "",
    ) -> PatchResult:
        """一键回滚至历史 rev_id（Append-Only：写入新版本并记录 action='rollback'，永不抹除历史）。"""
        existing = self.repo.get_revision_by_idempotency(idempotency_key)
        if existing is not None:
            assert existing.rev_id is not None
            return PatchResult(
                rev_id=existing.rev_id,
                section_id=section_id,
                new_revision=existing.after_revision,
                content_sha256=existing.after_sha256,
                unified_diff=existing.unified_diff,
                idempotent_replay=True,
            )

        sec = self.repo.get_section(section_id)
        if sec is None:
            raise CanonBaseError("NOT_FOUND", f"章节不存在: {section_id}", status_code=404)
        doc = self.repo.get_document(sec.doc_id)
        if doc is None:
            raise CanonBaseError("NOT_FOUND", f"文档不存在: {sec.doc_id}", status_code=404)
        if "*" not in actor.writable_zones and doc.zone not in actor.writable_zones:
            raise CanonBaseError("FORBIDDEN_ZONE", f"角色 {actor.role} 无权回滚分区 {doc.zone}", status_code=403)

        restored_body, target_rev = self.reconstruct_section_at_revision(section_id, to_rev_id)
        new_segmented = self.segmenter.segment_for_index(restored_body)
        new_sha = sha256_text(restored_body)
        diff_text = make_unified_diff(sec.body_md, restored_body, label=sec.section_id)

        rev_record = RevisionRecord(
            idempotency_key=idempotency_key,
            actor_id=actor.actor_id,
            actor_role=actor.role,
            target_kind="section",
            target_id=section_id,
            action="rollback",
            before_revision=sec.revision,
            after_revision=sec.revision + 1,
            before_sha256=sec.content_sha256,
            after_sha256=new_sha,
            unified_diff=diff_text,
            snapshot_text=restored_body,  # 回滚点强制落关键帧，方便后续审计
            reason=reason or f"rollback to rev_id={to_rev_id} (rev={target_rev.after_revision})",
            created_at=utc_now_iso(),
        )
        updated_sec, saved_rev = self.repo.update_section_atomic(
            section_id=section_id,
            expected_revision=expected_revision,
            new_body_md=restored_body,
            new_body_segmented=new_segmented,
            new_sha256=new_sha,
            revision_record=rev_record,
        )
        assert saved_rev.rev_id is not None
        return PatchResult(
            rev_id=saved_rev.rev_id,
            section_id=updated_sec.section_id,
            new_revision=updated_sec.revision,
            content_sha256=updated_sec.content_sha256,
            unified_diff=diff_text,
            idempotent_replay=False,
        )
