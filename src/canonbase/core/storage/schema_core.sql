-- 大罗洞观（CanonBase）通用微内核 SQLite DDL（v1）
-- 依赖 SQLite >= 3.45（本机实测 3.50.4，原生支持 WAL、FTS5、JSONB、部分索引）

-- 0. 实例元信息
CREATE TABLE IF NOT EXISTS cb_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 1. 文档注册表
CREATE TABLE IF NOT EXISTS cb_documents (
    doc_id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    doc_kind TEXT NOT NULL,
    zone TEXT NOT NULL DEFAULT 'shared'
        CHECK (zone IN ('shared', 'A', 'B', 'C')),
    dev_stage TEXT NOT NULL DEFAULT 'unspecified'
        CHECK (dev_stage IN ('unspecified', 'phase1_planned', 'phase2_tbd', 'concept', 'shipped')),
    disclosure_level TEXT NOT NULL DEFAULT 'professional'
        CHECK (disclosure_level IN ('public', 'professional', 'internal')),
    confidence TEXT NOT NULL DEFAULT 'confirmed'
        CHECK (confidence IN ('confirmed', 'draft', 'inferred', 'deprecated')),
    allowed_roles_json TEXT NOT NULL DEFAULT '["admin"]',
    stub_summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'archived', 'draft')),
    sort_order INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 2. 章节真源表（支持章节级 Patch、行内密级块、单节 STUB 与 jieba 影子列）
CREATE TABLE IF NOT EXISTS cb_sections (
    section_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL REFERENCES cb_documents(doc_id) ON DELETE CASCADE,
    parent_section_id TEXT REFERENCES cb_sections(section_id),
    section_key TEXT NOT NULL,
    heading TEXT NOT NULL,
    level INTEGER NOT NULL CHECK (level BETWEEN 1 AND 6),
    sort_order INTEGER NOT NULL,
    body_md TEXT NOT NULL,
    body_segmented TEXT NOT NULL DEFAULT '',
    allowed_roles_json TEXT NOT NULL DEFAULT '["admin"]',
    stub_summary TEXT NOT NULL DEFAULT '',
    dev_stage TEXT NOT NULL DEFAULT 'unspecified',
    disclosure_level TEXT NOT NULL DEFAULT 'professional'
        CHECK (disclosure_level IN ('public', 'professional', 'internal')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'archived', 'draft')),
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    UNIQUE (doc_id, section_key)
);
CREATE INDEX IF NOT EXISTS idx_cb_sections_doc_order ON cb_sections(doc_id, sort_order);
CREATE INDEX IF NOT EXISTS idx_cb_sections_status ON cb_sections(status);

-- 3. 结构化业务参数表（强制非空作用域 + 无浮点定点 + Unbound 禁值约束）
CREATE TABLE IF NOT EXISTS cb_params (
    param_key TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    name TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (length(trim(scope)) > 0),
    value_raw TEXT,
    value_scale INTEGER NOT NULL DEFAULT 0,
    unit TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'unbound', 'draft')),
    fallback_wording TEXT NOT NULL DEFAULT '',
    allowed_roles_json TEXT NOT NULL DEFAULT '["admin"]',
    zone TEXT NOT NULL DEFAULT 'shared' CHECK (zone IN ('shared', 'A', 'B', 'C')),
    source_section_id TEXT REFERENCES cb_sections(section_id),
    notes TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    CHECK (status != 'unbound' OR value_raw IS NULL)
);
CREATE INDEX IF NOT EXISTS idx_cb_params_cat_status ON cb_params(category, status);

-- 4. 决策裁定与反纠偏台账表（推翻历史 / 有意设计勿修正 / 待办）
CREATE TABLE IF NOT EXISTS cb_decisions (
    decision_id TEXT PRIMARY KEY,
    decision_type TEXT NOT NULL
        CHECK (decision_type IN ('ruling', 'superseded_fact', 'intentional_design', 'open_item', 'lesson')),
    target_ref TEXT NOT NULL,
    zone TEXT NOT NULL DEFAULT 'shared' CHECK (zone IN ('shared', 'A', 'B', 'C')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'closed', 'pending')),
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    old_claim TEXT NOT NULL DEFAULT '',
    new_claim TEXT NOT NULL DEFAULT '',
    close_mode TEXT NOT NULL DEFAULT '',
    needs_live_verify INTEGER NOT NULL DEFAULT 0 CHECK (needs_live_verify IN (0, 1)),
    confirmed_by TEXT NOT NULL DEFAULT '',
    allowed_roles_json TEXT NOT NULL DEFAULT '["admin"]',
    effective_date TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cb_decisions_active_ruling
    ON cb_decisions(target_ref)
    WHERE decision_type = 'ruling' AND status = 'active';
CREATE INDEX IF NOT EXISTS idx_cb_decisions_target ON cb_decisions(target_ref, status);

-- 5. 通用有向因果/依赖边图谱
CREATE TABLE IF NOT EXISTS cb_edges (
    edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_kind TEXT NOT NULL CHECK (from_kind IN ('document', 'section', 'param', 'decision', 'asset', 'entity')),
    from_id TEXT NOT NULL,
    to_kind TEXT NOT NULL CHECK (to_kind IN ('document', 'section', 'param', 'decision', 'asset', 'entity')),
    to_id TEXT NOT NULL,
    edge_type TEXT NOT NULL
        CHECK (edge_type IN ('depends_on', 'references', 'supersedes', 'derived_from', 'rendered_in', 'implemented_by', 'conflicts_with')),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (from_kind, from_id, to_kind, to_id, edge_type)
);
CREATE INDEX IF NOT EXISTS idx_cb_edges_from ON cb_edges(from_kind, from_id, edge_type);
CREATE INDEX IF NOT EXISTS idx_cb_edges_to ON cb_edges(to_kind, to_id, edge_type);

-- 6. 成品与外部文件资产指针表（强哈希 + 路径防逃逸 + 冻结锁 + 自动镜像）
CREATE TABLE IF NOT EXISTS cb_assets (
    asset_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    root_alias TEXT NOT NULL,
    rel_path TEXT NOT NULL
        CHECK (instr(rel_path, '..') = 0 AND substr(rel_path, 1, 1) != '/' AND instr(rel_path, ':') = 0),
    mime_type TEXT NOT NULL,
    bytes INTEGER NOT NULL CHECK (bytes >= 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    version_tag TEXT NOT NULL DEFAULT '',
    frozen INTEGER NOT NULL DEFAULT 0 CHECK (frozen IN (0, 1)),
    allowed_roles_json TEXT NOT NULL DEFAULT '["admin"]',
    mirror_text TEXT NOT NULL DEFAULT '',
    mirror_segmented TEXT NOT NULL DEFAULT '',
    mirror_source_sha256 TEXT NOT NULL DEFAULT '',
    mirror_status TEXT NOT NULL DEFAULT 'unindexed'
        CHECK (mirror_status IN ('fresh', 'stale', 'unindexed', 'error')),
    updated_at TEXT NOT NULL,
    UNIQUE (root_alias, rel_path)
);

-- 7. Append-Only 不可变审计流水与回滚表
CREATE TABLE IF NOT EXISTS cb_revisions (
    rev_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    actor_id TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('create', 'patch', 'update', 'delete', 'rollback', 'import', 'proposal_apply')),
    before_revision INTEGER NOT NULL,
    after_revision INTEGER NOT NULL,
    before_sha256 TEXT NOT NULL DEFAULT '',
    after_sha256 TEXT NOT NULL DEFAULT '',
    unified_diff TEXT NOT NULL DEFAULT '',
    snapshot_text TEXT,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cb_revisions_target ON cb_revisions(target_kind, target_id, rev_id DESC);

-- 8. 跨 Harness 工单与显式审批提案信箱
CREATE TABLE IF NOT EXISTS cb_handoff_inbox (
    item_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('task', 'notice', 'conflict', 'change_proposal')),
    zone TEXT NOT NULL DEFAULT 'C' CHECK (zone IN ('shared', 'A', 'B', 'C')),
    from_actor TEXT NOT NULL,
    to_role TEXT NOT NULL,
    title TEXT NOT NULL,
    body_md TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'pending_review', 'approved', 'applied', 'rejected', 'closed')),
    resolution_note TEXT NOT NULL DEFAULT '',
    linked_rev_id INTEGER REFERENCES cb_revisions(rev_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cb_handoff_role_status ON cb_handoff_inbox(to_role, status, updated_at DESC);

-- 9. FTS5 中文全文检索虚拟表（绑定 jieba 预处理影子列 + 同步触发器）
CREATE VIRTUAL TABLE IF NOT EXISTS cb_sections_fts USING fts5(
    section_key,
    heading,
    body_segmented,
    content='cb_sections',
    content_rowid='rowid',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS trg_cb_sections_ai AFTER INSERT ON cb_sections BEGIN
    INSERT INTO cb_sections_fts(rowid, section_key, heading, body_segmented)
    VALUES (new.rowid, new.section_key, new.heading, new.body_segmented);
END;
CREATE TRIGGER IF NOT EXISTS trg_cb_sections_ad AFTER DELETE ON cb_sections BEGIN
    INSERT INTO cb_sections_fts(cb_sections_fts, rowid, section_key, heading, body_segmented)
    VALUES ('delete', old.rowid, old.section_key, old.heading, old.body_segmented);
END;
CREATE TRIGGER IF NOT EXISTS trg_cb_sections_au AFTER UPDATE OF section_key, heading, body_segmented ON cb_sections BEGIN
    INSERT INTO cb_sections_fts(cb_sections_fts, rowid, section_key, heading, body_segmented)
    VALUES ('delete', old.rowid, old.section_key, old.heading, old.body_segmented);
    INSERT INTO cb_sections_fts(rowid, section_key, heading, body_segmented)
    VALUES (new.rowid, new.section_key, new.heading, new.body_segmented);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS cb_params_fts USING fts5(
    param_key,
    name,
    scope,
    fallback_wording,
    content='cb_params',
    content_rowid='rowid',
    tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS trg_cb_params_ai AFTER INSERT ON cb_params BEGIN
    INSERT INTO cb_params_fts(rowid, param_key, name, scope, fallback_wording)
    VALUES (new.rowid, new.param_key, new.name, new.scope, new.fallback_wording);
END;
CREATE TRIGGER IF NOT EXISTS trg_cb_params_ad AFTER DELETE ON cb_params BEGIN
    INSERT INTO cb_params_fts(cb_params_fts, rowid, param_key, name, scope, fallback_wording)
    VALUES ('delete', old.rowid, old.param_key, old.name, old.scope, old.fallback_wording);
END;
CREATE TRIGGER IF NOT EXISTS trg_cb_params_au AFTER UPDATE OF param_key, name, scope, fallback_wording ON cb_params BEGIN
    INSERT INTO cb_params_fts(cb_params_fts, rowid, param_key, name, scope, fallback_wording)
    VALUES ('delete', old.rowid, old.param_key, old.name, old.scope, old.fallback_wording);
    INSERT INTO cb_params_fts(rowid, param_key, name, scope, fallback_wording)
    VALUES (new.rowid, new.param_key, new.name, new.scope, new.fallback_wording);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS cb_assets_fts USING fts5(
    title,
    rel_path,
    mirror_segmented,
    content='cb_assets',
    content_rowid='rowid',
    tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS trg_cb_assets_ai AFTER INSERT ON cb_assets BEGIN
    INSERT INTO cb_assets_fts(rowid, title, rel_path, mirror_segmented)
    VALUES (new.rowid, new.title, new.rel_path, new.mirror_segmented);
END;
CREATE TRIGGER IF NOT EXISTS trg_cb_assets_ad AFTER DELETE ON cb_assets BEGIN
    INSERT INTO cb_assets_fts(cb_assets_fts, rowid, title, rel_path, mirror_segmented)
    VALUES ('delete', old.rowid, old.title, old.rel_path, old.mirror_segmented);
END;
CREATE TRIGGER IF NOT EXISTS trg_cb_assets_au AFTER UPDATE OF title, rel_path, mirror_segmented ON cb_assets BEGIN
    INSERT INTO cb_assets_fts(cb_assets_fts, rowid, title, rel_path, mirror_segmented)
    VALUES ('delete', old.rowid, old.title, old.rel_path, old.mirror_segmented);
    INSERT INTO cb_assets_fts(rowid, title, rel_path, mirror_segmented)
    VALUES (new.rowid, new.title, new.rel_path, new.mirror_segmented);
END;
