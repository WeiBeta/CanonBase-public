"""声明式违禁口径 Linter 引擎（写前硬阻断 + 员工出稿机械防泄密）。

彻底终结旧版 check.py 仅打软告警始终 exit 0 的隐患：
任一 blocker 违规即判定 passed=False 并返回精确行号、命中片段与改写建议。
"""

from __future__ import annotations

import re

from canonbase.core.config import LinterPolicy
from canonbase.core.models import LintResult, LintViolation

_META_ANNOTATION_RE = re.compile(r"\{\{.*?\}\}", flags=re.DOTALL)
_TBD_PLACEHOLDER_RE = re.compile(r"【\s*(?:待定|待补充|TBD|占位)[^】]*】")


def _line_of_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


class LinterEngine:
    """基于声明式 LinterPolicy 的文本合规与防泄密扫描器。"""

    def __init__(self, policy: LinterPolicy) -> None:
        self.policy = policy
        self._compiled: list[tuple[re.Pattern[str], int]] = []
        for idx, rule in enumerate(policy.rules):
            flags = re.IGNORECASE if rule.ignore_case else 0
            self._compiled.append((re.compile(rule.pattern, flags), idx))

    def lint_text(self, text: str, *, audience: str = "write") -> LintResult:
        """对输入正文或待发布稿件执行硬阻断扫描。

        audience 取值示例：'write'（库内写入前）、'public'（对外公开文案）、'staff_general'、'partner'。
        """
        violations: list[LintViolation] = []

        # 1. 全局红线：拦截交流批注 {{ ... }} 残留
        if self.policy.forbid_meta_annotations:
            for m in _META_ANNOTATION_RE.finditer(text):
                violations.append(
                    LintViolation(
                        rule_id="CORE-META-ANNOTATION",
                        category="meta_annotation",
                        severity="blocker",
                        matched_text=m.group(0)[:80],
                        line=_line_of_offset(text, m.start()),
                        message="正文中残留双大括号 {{ ... }} 交流批注，禁止写入或对外发布",
                        suggestion="剔除 {{ ... }} 批注内容后再提交",
                    )
                )

        aud_candidates = {audience}
        for suffix in ("_readonly", "_full"):
            if audience.endswith(suffix) and len(audience) > len(suffix):
                aud_candidates.add(audience[: -len(suffix)])
        if "guest" in aud_candidates:
            aud_candidates.add("public")

        # 2. 对外公开稿严禁残留 【待定】/【待补充】 占位符
        if self.policy.forbid_tbd_placeholders_on_public and bool(
            aud_candidates & {"public", "guest", "partner"}
        ):
            for m in _TBD_PLACEHOLDER_RE.finditer(text):
                violations.append(
                    LintViolation(
                        rule_id="CORE-PUBLIC-TBD",
                        category="placeholder",
                        severity="blocker",
                        matched_text=m.group(0),
                        line=_line_of_offset(text, m.start()),
                        message="对外稿件残留未定稿占位符",
                        suggestion="补全正式核定口径或移除占位段落",
                    )
                )

        # 3. 声明式项目规则集（自定义防泄密规则与合规/法务违禁词）
        for pattern, idx in self._compiled:
            rule = self.policy.rules[idx]
            if "*" not in rule.audiences and not (aud_candidates & set(rule.audiences)):
                continue
            for m in pattern.finditer(text):
                violations.append(
                    LintViolation(
                        rule_id=rule.rule_id,
                        category=rule.category,
                        severity=rule.severity,
                        matched_text=m.group(0)[:100],
                        line=_line_of_offset(text, m.start()),
                        message=rule.message,
                        suggestion=rule.suggestion,
                    )
                )

        blocker_count = sum(1 for v in violations if v.severity == "blocker")
        warning_count = sum(1 for v in violations if v.severity == "warning")
        return LintResult(
            passed=(blocker_count == 0),
            blocker_count=blocker_count,
            warning_count=warning_count,
            violations=violations,
        )


def check_dual_keywords(
    text: str,
    *,
    required_keywords: list[str] | None = None,
    forbidden_keywords: list[str] | None = None,
) -> LintResult:
    """正反双向关键词断言（正向新口径落位 + 反向旧口径/禁词清零）。"""
    violations: list[LintViolation] = []
    for kw in required_keywords or []:
        if kw and kw not in text:
            violations.append(
                LintViolation(
                    rule_id="DUAL-MISSING-NEW",
                    category="dual_keyword_check",
                    severity="blocker",
                    matched_text=kw,
                    line=1,
                    message=f"正向核验失败：新口径关键词未落位 -> {kw}",
                    suggestion="核查改写是否遗漏目标章节",
                )
            )
    for kw in forbidden_keywords or []:
        if kw and kw in text:
            pos = text.find(kw)
            violations.append(
                LintViolation(
                    rule_id="DUAL-STALE-OLD",
                    category="dual_keyword_check",
                    severity="blocker",
                    matched_text=kw,
                    line=_line_of_offset(text, pos),
                    message=f"反向扫零失败：旧口径关键词仍有残留 -> {kw}",
                    suggestion="定位并彻底清除旧口径表述",
                )
            )
    blocker_count = len(violations)
    return LintResult(passed=(blocker_count == 0), blocker_count=blocker_count, violations=violations)
