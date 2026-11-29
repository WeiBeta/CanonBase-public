"""按角色物理隔离的纯离线静态 Web 编译器（Jinja2 + 零外部 CDN + 前端中文秒搜 + 出站零泄露硬门禁 + UTF-8 ZIP）。"""

from __future__ import annotations

import hashlib
import html
import json
import re
import zipfile
from pathlib import Path
from typing import Any

from jinja2 import BaseLoader, Environment

from canonbase.core.models import ActorContext, CanonBaseError
from canonbase.core.redaction import role_has_access
from canonbase.core.service import ProjectRuntime

# ---------- 轻量纯 Python Markdown -> HTML（零外部依赖、安全转义） ----------


def _inline_md(text: str) -> str:
    escaped = html.escape(text, quote=False)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"~~([^~]+)~~", r"<del>\1</del>", escaped)
    return escaped


def render_markdown_to_html(md_text: str) -> str:
    """将受控 Markdown 正文转为整洁语义 HTML（支持标题、表格、列表、引用、围栏代码块）。"""
    lines = md_text.replace("\r\n", "\n").splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        ln = lines[i]
        stripped = ln.strip()

        if not stripped:
            i += 1
            continue

        # 围栏代码块
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            out.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
            continue

        # 水平分割线
        if stripped in ("---", "***", "___"):
            out.append("<hr>")
            i += 1
            continue

        # 标题
        m_h = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if m_h:
            lvl = len(m_h.group(1))
            out.append(f"<h{lvl}>{_inline_md(m_h.group(2).strip())}</h{lvl}>")
            i += 1
            continue

        # 引用块（特别识别 STUB 占位卡片）
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            q_joined = "<br>".join(_inline_md(q) for q in q_lines if q)
            cls = "stub-card" if ("STUB" in q_joined or "视野隔离占位" in q_joined) else "callout"
            out.append(f'<blockquote class="{cls}">{q_joined}</blockquote>')
            continue

        # Markdown 表格
        if stripped.startswith("|") and i + 1 < n and re.match(r"^\|[\s:|-]+\|?$", lines[i + 1].strip()):
            hdr_cells = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            body_rows: list[list[str]] = []
            while i < n and lines[i].strip().startswith("|"):
                body_rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            thead = "".join(f"<th>{_inline_md(c)}</th>" for c in hdr_cells)
            tbody_parts = []
            for row in body_rows:
                tds = "".join(f"<td>{_inline_md(c)}</td>" for c in row)
                tbody_parts.append(f"<tr>{tds}</tr>")
            out.append(
                f'<div class="table-wrap"><table><thead><tr>{thead}</tr></thead>'
                f'<tbody>{"".join(tbody_parts)}</tbody></table></div>'
            )
            continue

        # 无序列表
        if re.match(r"^\s*[-*]\s+", ln):
            items: list[str] = []
            while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
                items.append(re.sub(r"^\s*[-*]\s+", "", lines[i]))
                i += 1
            lis = "".join(f"<li>{_inline_md(it)}</li>" for it in items)
            out.append(f"<ul>{lis}</ul>")
            continue

        # 普通段落
        p_lines = [stripped]
        i += 1
        while i < n and lines[i].strip() and not re.match(r"^(#{1,6}\s+|```|>|\||[-*]\s+|---$)", lines[i].strip()):
            p_lines.append(lines[i].strip())
            i += 1
        out.append(f"<p>{_inline_md(' '.join(p_lines))}</p>")

    return "\n".join(out)


# ---------- 离线纯本地静态样式与前端中文搜索脚本（零 CDN 依赖） ----------

_STYLE_CSS = """\
:root {
  --bg: #f6f8fb; --card: #ffffff; --text: #1b2430; --muted: #5b6778;
  --accent: #1d4ed8; --accent-soft: #eff6ff; --border: #dce3ee;
  --warn-bg: #fff7ed; --warn-bd: #fb923c; --stub-bg: #fef2f2; --stub-bd: #ef4444;
}
* { box-sizing: border-box; }
body {
  margin: 0; font-family: "Microsoft YaHei", "PingFang SC", system-ui, -apple-system, sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.65;
}
.topbar {
  background: #102a43; color: #fff; padding: 12px 24px;
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
}
.topbar a { color: #93c5fd; text-decoration: none; margin-left: 16px; font-size: 14px; }
.topbar a:hover { text-decoration: underline; }
.badge {
  display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
  background: #f59e0b; color: #111827; margin-left: 8px;
}
.badge-stub { background: #fee2e2; color: #991b1b; }
.badge-ok { background: #dcfce7; color: #166534; }
.badge-frozen { background: #e0e7ff; color: #3730a3; }
.banner-meta {
  background: #fffbeb; border-bottom: 1px solid #fde68a; color: #78350f;
  padding: 8px 24px; font-size: 13px;
}
.container { max-width: 1120px; margin: 24px auto; padding: 0 20px 48px; }
.card {
  background: var(--card); border: 1px solid var(--border); border-radius: 10px;
  padding: 20px 24px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(16,42,67,.05);
}
.search-box { display: flex; gap: 10px; margin-bottom: 14px; }
.search-box input {
  flex: 1; padding: 10px 14px; font-size: 15px; border: 1px solid var(--border);
  border-radius: 8px; outline: none;
}
.search-box input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(29,78,216,.12); }
.search-results { list-style: none; padding: 0; margin: 0; }
.search-results li {
  padding: 10px 12px; border-bottom: 1px solid var(--border);
}
.search-results li a { font-weight: 600; color: var(--accent); text-decoration: none; }
.search-results .snip { font-size: 13px; color: var(--muted); margin-top: 4px; }
.toc-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 12px; }
.toc-item {
  display: block; padding: 14px 16px; border: 1px solid var(--border); border-radius: 8px;
  text-decoration: none; color: var(--text); background: #fff;
}
.toc-item:hover { border-color: var(--accent); background: var(--accent-soft); }
.toc-item.is-stub { background: #fafafa; border-style: dashed; }
.stub-card {
  border-left: 4px solid var(--stub-bd); background: var(--stub-bg);
  padding: 14px 18px; margin: 16px 0; border-radius: 6px; color: #7f1d1d;
}
.callout {
  border-left: 4px solid var(--accent); background: var(--accent-soft);
  padding: 12px 16px; margin: 14px 0; border-radius: 6px;
}
.table-wrap { overflow-x: auto; margin: 14px 0; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th, td { border: 1px solid var(--border); padding: 8px 10px; text-align: left; vertical-align: top; }
th { background: #f1f5f9; font-weight: 600; }
pre { background: #0f172a; color: #e2e8f0; padding: 14px; border-radius: 8px; overflow-x: auto; font-size: 13px; }
code { background: #eef2ff; padding: 1px 5px; border-radius: 4px; font-size: 0.92em; }
pre code { background: transparent; padding: 0; }
.muted { color: var(--muted); font-size: 13px; }
"""

_APP_JS = """\
(function () {
  var input = document.getElementById("cb-search-input");
  var resultsEl = document.getElementById("cb-search-results");
  var statusEl = document.getElementById("cb-search-status");
  if (!input || !resultsEl) return;

  var indexData = window.__CB_SEARCH_INDEX__ || [];
  function renderResults(q) {
    var trimmed = (q || "").trim().toLowerCase();
    resultsEl.innerHTML = "";
    if (!trimmed) {
      if (statusEl) statusEl.textContent = "支持 2 字中文与编号即时离线检索（已按当前角色严格隔离）。";
      return;
    }
    var terms = trimmed.split(/\\s+/).filter(Boolean);
    var scored = [];
    for (var i = 0; i < indexData.length; i++) {
      var item = indexData[i];
      var hayTitle = (item.title || "").toLowerCase();
      var hayTokens = (item.tokens || "").toLowerCase();
      var hayBody = (item.snippet || "").toLowerCase();
      var score = 0;
      var matchedAll = true;
      for (var t = 0; t < terms.length; t++) {
        var term = terms[t];
        var hit = false;
        if (hayTitle.indexOf(term) !== -1) { score += 10; hit = true; }
        if (hayTokens.indexOf(term) !== -1) { score += 5; hit = true; }
        if (hayBody.indexOf(term) !== -1) { score += 2; hit = true; }
        if (!hit) { matchedAll = false; break; }
      }
      if (matchedAll && score > 0) {
        scored.push({ score: score, item: item });
      }
    }
    scored.sort(function (a, b) { return b.score - a.score; });
    var top = scored.slice(0, 20);
    if (statusEl) statusEl.textContent = "命中 " + scored.length + " 条（展示前 " + top.length + " 条）";
    for (var j = 0; j < top.length; j++) {
      var it = top[j].item;
      var li = document.createElement("li");
      var a = document.createElement("a");
      a.href = it.url;
      a.textContent = "[" + it.kind + "] " + it.title;
      var div = document.createElement("div");
      div.className = "snip";
      div.textContent = it.snippet;
      li.appendChild(a);
      li.appendChild(div);
      resultsEl.appendChild(li);
    }
  }
  input.addEventListener("input", function () { renderResults(input.value); });
})();
"""

_BASE_TMPL = """\
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ page_title }} · {{ display_name }}</title>
  <link rel="stylesheet" href="{{ asset_prefix }}assets/style.css">
</head>
<body>
  <header class="topbar">
    <div>
      <strong>{{ display_name }}</strong>
      <span class="badge">角色视野：{{ role }}</span>
    </div>
    <nav>
      <a href="{{ asset_prefix }}index.html">首页与检索</a>
      <a href="{{ asset_prefix }}params.html">量化参数表</a>
      <a href="{{ asset_prefix }}assets.html">成品资产清册</a>
    </nav>
  </header>
  <div class="banner-meta">
    ⛔ 单向离线编译产物（GENERATED FILE: DO NOT EDIT）｜源库指纹：<code>{{ source_sha[:16] }}</code>｜严禁越权传播或向未授权受众披露受限内容
  </div>
  <main class="container">
    {{ content_html }}
  </main>
  {% if include_search_js %}
  <script src="{{ asset_prefix }}assets/search-index.js"></script>
  <script src="{{ asset_prefix }}assets/app.js"></script>
  {% endif %}
</body>
</html>
"""

_ENV = Environment(loader=BaseLoader(), autoescape=False)


def _actor_for_role(runtime: ProjectRuntime, role: str) -> ActorContext:
    pol = runtime.config.roles.get(role)
    if pol is None:
        raise CanonBaseError("ROLE_NOT_CONFIGURED", f"未配置角色策略: {role}", status_code=400)
    return ActorContext(
        project_id=runtime.config.project_id,
        actor_id=f"compiler:{role}",
        role=role,
        allowed_tools=set(pol.allowed_tools),
        writable_zones=set(pol.writable_zones),
        can_view_superseded=pol.can_view_superseded,
        max_assemble_chars=300_000,
    )


def _compute_db_content_sha(runtime: ProjectRuntime) -> str:
    h = hashlib.sha256()
    conn = runtime.repo.connection
    for r in conn.execute("SELECT section_id, content_sha256 FROM cb_sections ORDER BY section_id").fetchall():
        h.update(f"{r['section_id']}:{r['content_sha256']}\n".encode())
    for r in conn.execute("SELECT param_key, revision, value_raw FROM cb_params ORDER BY param_key").fetchall():
        h.update(f"{r['param_key']}:{r['revision']}:{r['value_raw']}\n".encode())
    return h.hexdigest().upper()


def _safe_filename(slug: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", slug)


def compile_static_web_for_role(
    runtime: ProjectRuntime,
    *,
    role: str,
    output_dir: Path,
    gateway_base_url: str = "",
) -> dict[str, Any]:
    """为单个角色编译纯离线、零 CDN、经出站 Linter 硬门禁校验的静态 Web 站点。"""
    actor = _actor_for_role(runtime, role)
    source_sha = _compute_db_content_sha(runtime)
    tmpl = _ENV.from_string(_BASE_TMPL)

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "docs").mkdir(exist_ok=True)
    (output_dir / "assets").mkdir(exist_ok=True)

    docs = runtime.repo.list_documents(status="active")
    params = runtime.query_params(actor, include_superseded=False, include_unbound=True)
    assets = [a for a in runtime.repo.list_assets() if role_has_access(role, a.allowed_roles)]

    search_entries: list[dict[str, str]] = []
    toc_cards_html: list[str] = []
    rendered_files: dict[str, str] = {}
    stubbed_docs = 0

    # 1. 文档页 docs/{slug}.html
    for d in docs:
        asm = runtime.assemble_document(actor, d.doc_id, include_stubs=True)
        fname = f"{_safe_filename(d.slug)}.html"
        rel_url = f"docs/{fname}"
        is_stub = bool(asm["stubbed_document"])
        if is_stub:
            stubbed_docs += 1

        body_html = render_markdown_to_html(asm["full_markdown"])
        doc_page = tmpl.render(
            page_title=d.title,
            display_name=runtime.config.display_name,
            role=role,
            source_sha=source_sha,
            asset_prefix="../",
            include_search_js=False,
            content_html=f'<article class="card">{body_html}</article>',
        )
        rendered_files[rel_url] = doc_page

        badge = '<span class="badge badge-stub">STUB 占位</span>' if is_stub else '<span class="badge badge-ok">已授权</span>'
        cls = "toc-item is-stub" if is_stub else "toc-item"
        toc_cards_html.append(
            f'<a class="{cls}" href="{rel_url}">'
            f'<div><strong>{html.escape(d.title)}</strong> {badge}</div>'
            f'<div class="muted">{html.escape(d.slug)}</div>'
            f"</a>"
        )

        # 仅把当前角色真实有权看到的正文加入搜索索引（绝不索引被屏蔽内容！）
        if not is_stub:
            plain = re.sub(r"\s+", " ", asm["full_markdown"]).strip()
            seg_tokens = runtime.segmenter.segment_for_index(plain[:6000])
            search_entries.append(
                {
                    "kind": "文档",
                    "title": d.title,
                    "url": rel_url,
                    "tokens": seg_tokens[:4000],
                    "snippet": plain[:220],
                }
            )

    # 2. 量化参数页 params.html
    param_rows_html: list[str] = []
    for p in params:
        param_rows_html.append(
            "<tr>"
            f"<td><code>{html.escape(p.param_key)}</code></td>"
            f"<td><strong>{html.escape(p.name)}</strong></td>"
            f"<td>{html.escape(p.value_raw or '(unbound)')}{html.escape(p.unit)}</td>"
            f"<td>{html.escape(p.scope)}</td>"
            f"<td>{html.escape(p.fallback_wording)}</td>"
            "</tr>"
        )
        search_entries.append(
            {
                "kind": "参数",
                "title": f"{p.name} ({p.param_key})",
                "url": "params.html",
                "tokens": runtime.segmenter.segment_for_index(f"{p.name} {p.scope} {p.value_raw or ''}"),
                "snippet": f"值：{p.value_raw or '(unbound)'}{p.unit}｜作用域：{p.scope}",
            }
        )

    params_content = (
        '<section class="card">'
        f"<h1>量化规则与结构化参数（共 {len(params)} 项｜当前角色可见）</h1>"
        '<p class="muted">每项参数均强制附带作用域（scope）与对外备询口径，禁止脱离作用域引用数字。</p>'
        '<div class="table-wrap"><table>'
        "<thead><tr><th>参数键</th><th>名称</th><th>数值</th><th>作用域（Scope）</th><th>对外备询口径</th></tr></thead>"
        f'<tbody>{"".join(param_rows_html)}</tbody>'
        "</table></div></section>"
    )
    rendered_files["params.html"] = tmpl.render(
        page_title="量化参数表",
        display_name=runtime.config.display_name,
        role=role,
        source_sha=source_sha,
        asset_prefix="",
        include_search_js=False,
        content_html=params_content,
    )

    # 3. 成品资产页 assets.html
    asset_rows_html: list[str] = []
    for a in assets:
        dl_url = f"{gateway_base_url}/assets/{runtime.config.project_id}/{a.asset_id}/download"
        frozen_tag = '<span class="badge badge-frozen">FROZEN 冻结</span>' if a.frozen else ""
        asset_rows_html.append(
            "<tr>"
            f"<td>{html.escape(a.category)}</td>"
            f"<td><strong>{html.escape(a.title)}</strong> {frozen_tag}</td>"
            f"<td><code>{html.escape(a.version_tag)}</code></td>"
            f"<td>{a.bytes:,} B</td>"
            f"<td><code>{a.sha256[:12]}</code></td>"
            f'<td><a href="{html.escape(dl_url)}">网关受控下载</a></td>'
            "</tr>"
        )
        if a.mirror_status == "fresh" and a.mirror_text and role_has_access(role, a.allowed_roles):
            # 仅对通过当前角色出站 Linter 的安全摘要写入前端搜索索引，否则只索引标题
            raw_snippet = re.sub(r"\s+", " ", a.mirror_text[:180]).strip()
            safe_snippet = (
                raw_snippet
                if role in ("admin", "admin_full", "admin_readonly", "executive_full", "executive_readonly")
                or runtime.linter.lint_text(raw_snippet, audience=role).passed
                else f"成品文件（{a.category}），请经受控下载口查阅正文"
            )
            search_entries.append(
                {
                    "kind": "成品",
                    "title": a.title,
                    "url": "assets.html",
                    "tokens": runtime.segmenter.segment_for_index(a.title),
                    "snippet": f"[{a.category}] {safe_snippet}",
                }
            )

    assets_content = (
        '<section class="card">'
        f"<h1>成品资产清册（共 {len(assets)} 份｜当前角色可见）</h1>"
        '<p class="muted">下载链接指向局域网 CanonBase 网关受控下载口，需携带有效 Bearer Token 鉴权。</p>'
        '<div class="table-wrap"><table>'
        "<thead><tr><th>类别</th><th>文件名称</th><th>版本标签</th><th>体积</th><th>SHA-256</th><th>下载</th></tr></thead>"
        f'<tbody>{"".join(asset_rows_html)}</tbody>'
        "</table></div></section>"
    )
    rendered_files["assets.html"] = tmpl.render(
        page_title="成品资产清册",
        display_name=runtime.config.display_name,
        role=role,
        source_sha=source_sha,
        asset_prefix="",
        include_search_js=False,
        content_html=assets_content,
    )

    # 4. 首页 index.html（含纯离线中文搜索框与目录树）
    index_content = (
        '<section class="card">'
        "<h1>全局离线中文检索</h1>"
        '<div class="search-box">'
        '<input id="cb-search-input" type="search" placeholder="输入二字中文术语、规则名或编号（如：撮合、保证金、宠伴、退店）...">'
        "</div>"
        '<div id="cb-search-status" class="muted">支持 2 字中文与编号即时离线检索（已按当前角色严格隔离）。</div>'
        '<ul id="cb-search-results" class="search-results"></ul>'
        "</section>"
        '<section class="card">'
        f"<h2>知识库文档目录（共 {len(docs)} 篇｜其中 STUB 占位 {stubbed_docs} 篇）</h2>"
        f'<div class="toc-grid">{"".join(toc_cards_html)}</div>'
        "</section>"
    )
    rendered_files["index.html"] = tmpl.render(
        page_title="首页与检索",
        display_name=runtime.config.display_name,
        role=role,
        source_sha=source_sha,
        asset_prefix="",
        include_search_js=True,
        content_html=index_content,
    )

    # 5. 搜索索引 JSON & JS（兼顾 HTTP 与本地 file:// 双击离线使用）
    search_json_text = json.dumps(search_entries, ensure_ascii=False, indent=2) + "\n"
    search_js_text = f"window.__CB_SEARCH_INDEX__ = {json.dumps(search_entries, ensure_ascii=False)};\n"
    rendered_files["assets/search-index.json"] = search_json_text
    rendered_files["assets/search-index.js"] = search_js_text
    rendered_files["assets/style.css"] = _STYLE_CSS
    rendered_files["assets/app.js"] = _APP_JS

    # 6. 出站零泄露机械门禁：非高管角色编译产物全量过 Linter，命中任一 blocker 立刻中止！
    leak_block_count = 0
    if role not in ("admin", "admin_full", "admin_readonly", "executive_full", "executive_readonly"):
        leak_hits: list[str] = []
        for rel_p, content in rendered_files.items():
            if rel_p.endswith((".css", "app.js")):
                continue
            res = runtime.linter.lint_text(content, audience=role)
            if not res.passed:
                leak_block_count += res.blocker_count
                for v in res.violations[:3]:
                    leak_hits.append(f"{rel_p}:{v.line} [{v.rule_id}] {v.matched_text}")
        if leak_hits:
            raise CanonBaseError(
                "WEB_COMPILE_LEAK_BLOCKED",
                f"角色 {role} 静态 Web 出站防泄密门禁拦截 {leak_block_count} 处违例：{'; '.join(leak_hits[:3])}",
                status_code=500,
                details={"role": role, "violations": leak_hits[:10]},
            )

    # 7. 落盘文件并生成 MANIFEST.json
    manifest_files: list[dict[str, Any]] = []
    for rel_p in sorted(rendered_files.keys()):
        target = output_dir / rel_p
        target.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = rendered_files[rel_p].encode("utf-8")
        target.write_bytes(raw_bytes)
        manifest_files.append(
            {
                "path": rel_p,
                "bytes": len(raw_bytes),
                "sha256": hashlib.sha256(raw_bytes).hexdigest().upper(),
            }
        )

    manifest = {
        "project_id": runtime.config.project_id,
        "role": role,
        "source_sha256": source_sha,
        "offline_zero_cdn": True,
        "leak_scan_block_count": leak_block_count,
        "doc_count": len(docs),
        "stubbed_doc_count": stubbed_docs,
        "param_count": len(params),
        "asset_count": len(assets),
        "file_count": len(manifest_files),
        "files": manifest_files,
    }
    (output_dir / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "ok": True,
        "role": role,
        "output_dir": str(output_dir),
        "source_sha256": source_sha,
        "leak_scan_block_count": leak_block_count,
        "file_count": len(manifest_files) + 1,
        "doc_count": len(docs),
        "stubbed_doc_count": stubbed_docs,
        "param_count": len(params),
        "asset_count": len(assets),
    }


def package_web_zip(site_dir: Path, zip_path: Path, *, root_folder_name: str | None = None) -> dict[str, Any]:
    """使用 Python `zipfile` 严格按 UTF-8 标志位（0x800）打包中文安全离线 Web 分发包。"""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    prefix = root_folder_name or site_dir.name
    files = sorted(p for p in site_dir.rglob("*") if p.is_file())
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fp in files:
            arcname = f"{prefix}/{fp.relative_to(site_dir).as_posix()}"
            zf.write(fp, arcname)
    zip_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest().upper()
    return {
        "zip_path": str(zip_path),
        "file_count": len(files),
        "bytes": zip_path.stat().st_size,
        "sha256": zip_sha,
    }
