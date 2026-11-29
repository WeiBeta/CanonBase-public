"""多级 RBAC 视野隔离裁剪、行内密级块剥离与 STUB 防脑补占位引擎。"""

from __future__ import annotations

import re

from canonbase.core.models import DocumentRecord, SectionRecord

# 行内密级块语法：<!-- cb:roles=admin_full,staff_ops -->...<!-- /cb -->
_INLINE_BLOCK_RE = re.compile(
    r"<!--\s*cb:roles=([a-zA-Z0-9_,\-\s]+?)\s*-->(.*?)<!--\s*/cb\s*-->",
    flags=re.DOTALL,
)

DEFAULT_STUB_TEMPLATE = (
    "> 🔒 **[视野隔离占位 / STUB]**：当前角色（`{role}`）无权查阅《{heading}》正文内容。"
    "严禁基于上下文猜测推演被屏蔽细节；如需正式口径请查阅已授权公开章节或联系管理员。"
)


# 全局最高只读穿透角色集（涵盖新旧命名及 _full/_readonly 后缀）
FULL_READ_ROLES = frozenset(
    {"admin", "admin_full", "admin_readonly", "executive_full", "executive_readonly"}
)


def normalize_data_tier(role: str) -> str:
    """将带动作后缀的角色名（如 admin_readonly / co_admin_readonly / user_readonly / guest_readonly）归一为纯数据视野层。"""
    r = role.strip()
    for suffix in ("_readonly", "_full"):
        if r.endswith(suffix) and len(r) > len(suffix):
            return r[: -len(suffix)]
    return r


def role_has_access(role: str, allowed_roles: list[str]) -> bool:
    """判定指定角色是否有权读取目标对象（admin / executive 家族拥有全局只读穿透权；支持视野层与动作后缀正交匹配）。"""
    tier = normalize_data_tier(role)
    if role in FULL_READ_ROLES or tier == "admin":
        return True
    allowed_set = set(allowed_roles)
    return (
        role in allowed_set
        or tier in allowed_set
        or "*" in allowed_set
        or "public" in allowed_set
        or "guest" in allowed_set
    )


def strip_inline_restricted_blocks(body_md: str, role: str) -> tuple[str, int]:
    """剥离正文中当前角色无权查看的 <!-- cb:roles=... --> 内联块，返回 (脱敏正文, 剥离块数)。"""
    tier = normalize_data_tier(role)
    if role in FULL_READ_ROLES or tier == "admin":
        # 管理员查看完整内容（仅剥离外层注释标记与边界换行，完整保留行首 Markdown 缩进）
        cleaned = _INLINE_BLOCK_RE.sub(lambda m: m.group(2).strip("\n"), body_md)
        return cleaned, 0

    redacted_count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal redacted_count
        allowed = {r.strip() for r in match.group(1).split(",") if r.strip()}
        if role in allowed or tier in allowed or "*" in allowed:
            return match.group(2).strip("\n")
        redacted_count += 1
        return ""

    result = _INLINE_BLOCK_RE.sub(_repl, body_md)
    # 合并多余连续空行
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result, redacted_count


def render_section_for_role(section: SectionRecord, role: str) -> dict:
    """按调用者角色投影单节内容；无权时返回防脑补 STUB 占位而非静默留空。"""
    if not role_has_access(role, section.allowed_roles):
        stub = section.stub_summary.strip() or DEFAULT_STUB_TEMPLATE.format(
            role=role, heading=section.heading
        )
        return {
            "section_id": section.section_id,
            "doc_id": section.doc_id,
            "section_key": section.section_key,
            "heading": section.heading,
            "level": section.level,
            "body_md": stub,
            "stubbed": True,
            "inline_redacted_blocks": 0,
            "dev_stage": section.dev_stage,
            "disclosure_level": section.disclosure_level,
            "revision": section.revision,
        }

    cleaned_body, inline_count = strip_inline_restricted_blocks(section.body_md, role)
    return {
        "section_id": section.section_id,
        "doc_id": section.doc_id,
        "section_key": section.section_key,
        "heading": section.heading,
        "level": section.level,
        "body_md": cleaned_body,
        "stubbed": False,
        "inline_redacted_blocks": inline_count,
        "dev_stage": section.dev_stage,
        "disclosure_level": section.disclosure_level,
        "revision": section.revision,
    }


def assemble_document_for_role(
    doc: DocumentRecord,
    sections: list[SectionRecord],
    role: str,
    *,
    include_stubs: bool = True,
    max_chars: int = 200_000,
) -> dict:
    """按角色整篇拼装文档，保留完整上下文连贯性，并对超长返回执行受控截断预警。"""
    if not role_has_access(role, doc.allowed_roles):
        stub = doc.stub_summary.strip() or DEFAULT_STUB_TEMPLATE.format(
            role=role, heading=doc.title
        )
        return {
            "doc_id": doc.doc_id,
            "title": doc.title,
            "full_markdown": f"# {doc.title}\n\n{stub}\n",
            "section_count": len(sections),
            "redacted_count": len(sections),
            "stubbed_document": True,
            "truncated": False,
            "total_chars": len(stub),
            "warnings": ["整篇文档超出当前角色权限，已返回防脑补 STUB 占位"],
        }

    chunks: list[str] = [f"# {doc.title}\n"]
    redacted_count = 0
    for sec in sections:
        proj = render_section_for_role(sec, role)
        if proj["stubbed"]:
            redacted_count += 1
            if not include_stubs:
                continue
        else:
            redacted_count += 1 if proj["inline_redacted_blocks"] > 0 else 0
        prefix = "#" * max(2, min(6, sec.level))
        chunks.append(f"{prefix} {sec.heading}\n\n{proj['body_md']}\n")

    full_md = "\n".join(chunks)
    warnings: list[str] = []
    truncated = False
    if len(full_md) > max_chars:
        full_md = (
            full_md[:max_chars]
            + f"\n\n> ⚠️ **[上下文保护截断]**：正文总长超当前角色上限（{max_chars} 字符），"
            "请按节调用 `get_section` 精确阅读剩余章节。\n"
        )
        truncated = True
        warnings.append(f"正文已按角色限额截断至 {max_chars} 字符")

    return {
        "doc_id": doc.doc_id,
        "title": doc.title,
        "full_markdown": full_md,
        "section_count": len(sections),
        "redacted_count": redacted_count,
        "stubbed_document": False,
        "truncated": truncated,
        "total_chars": len(full_md),
        "warnings": warnings,
    }
