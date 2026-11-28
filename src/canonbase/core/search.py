"""中文分词（jieba 搜索模式 + 自定义词典）与 FTS5 安全查询构造器。

核心设计目标：
1. 保障中文二字核心术语（如「托管」「泊位」「维保」「审计」）100% 召回；
2. 保留完整工程/业务编号（如 OPS-012、DOC-SIGN-02、F05、T3_CORE）不被连字符或下划线拆碎；
3. 自动转义 FTS5 特殊符号，防止查询语法报错。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

import jieba

# 静音 jieba 初始化日志，严禁污染 MCP 传输输出
jieba.setLogLevel(logging.WARNING)

_ID_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/]{1,63}")
_ZH_WORD_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_PUNCT_ONLY_RE = re.compile(r"^[\W_]+$", re.UNICODE)


class ChineseSegmenter:
    """带项目专属自定义词典的中文分词与 FTS5 查询构造器。"""

    def __init__(self, custom_words: Iterable[str] = ()) -> None:
        self._tokenizer = jieba.Tokenizer()
        # 预热默认词典并注入项目业务术语
        self._tokenizer.initialize()
        self.add_words(custom_words)

    def add_words(self, words: Iterable[str]) -> None:
        for w in words:
            cleaned = w.strip()
            if cleaned:
                self._tokenizer.add_word(cleaned, freq=100_000)

    def segment_for_index(self, text: str) -> str:
        """为 FTS5 影子列生成空格分隔词流（兼顾二字中文词与完整编号）。"""
        if not text:
            return ""
        tokens: list[str] = []

        # 1. 保留完整 ASCII 编号（并追加将 - / 转为下划线的规范形式以防 unicode61 分割）
        for m in _ID_TOKEN_RE.finditer(text):
            raw = m.group(0).lower()
            tokens.append(raw)
            norm = re.sub(r"[-./]", "_", raw)
            if norm != raw:
                tokens.append(norm)

        # 2. jieba 搜索引擎模式切词（对长中文短语同时产出完整词与子词）
        for tok in self._tokenizer.cut_for_search(text):
            t = tok.strip().lower()
            if not t or _PUNCT_ONLY_RE.match(t):
                continue
            tokens.append(t)

        # 3. 补充中文 2-gram 兜底，确保词典未收录的新造二字专业词（如「托管」「泊位」「维保」）仍可精确命中
        for m in _ZH_WORD_RE.finditer(text):
            chunk = m.group(0)
            if 2 <= len(chunk) <= 16:
                for i in range(len(chunk) - 1):
                    tokens.append(chunk[i : i + 2])

        # 去重但保持顺序（减小 FTS5 索引体积）
        seen: set[str] = set()
        deduped: list[str] = []
        for t in tokens:
            if t not in seen:
                seen.add(t)
                deduped.append(t)
        return " ".join(deduped)

    def build_fts_queries(self, query: str) -> tuple[str, str]:
        """将用户输入转为 (strict_and_query, relaxed_or_query) 两条安全 FTS5 MATCH 表达式。"""
        raw = query.strip()
        if not raw:
            return "", ""

        terms: list[str] = []
        # 先按空白粗分，识别完整 ID token
        for part in re.split(r"\s+", raw):
            if not part:
                continue
            if _ID_TOKEN_RE.fullmatch(part):
                norm = re.sub(r"[-./]", "_", part.lower())
                terms.append(norm)
            else:
                sub = [
                    t.strip().lower()
                    for t in self._tokenizer.cut(part)
                    if t.strip() and not _PUNCT_ONLY_RE.match(t.strip())
                ]
                if sub:
                    terms.extend(sub)
                else:
                    terms.append(part.lower())

        # 去重保序并转义双引号，确保 FTS5 永远不会把 '-' 当作 NOT 运算符
        seen: set[str] = set()
        quoted: list[str] = []
        for t in terms:
            if t not in seen:
                seen.add(t)
                escaped = t.replace('"', '""')
                quoted.append(f'"{escaped}"')

        if not quoted:
            return "", ""
        if len(quoted) == 1:
            return quoted[0], quoted[0]
        return " AND ".join(quoted), " OR ".join(quoted)
