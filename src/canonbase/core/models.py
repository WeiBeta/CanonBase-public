"""CanonBase 核心领域数据模型（Pydantic v2）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

ZoneLiteral = Literal["shared", "A", "B", "C"]
StatusLiteral = Literal["active", "superseded", "archived", "draft"]
DisclosureLiteral = Literal["public", "professional", "internal"]
ParamStatusLiteral = Literal["active", "superseded", "unbound", "draft"]
DecisionTypeLiteral = Literal[
    "ruling", "superseded_fact", "intentional_design", "open_item", "lesson"
]
DecisionStatusLiteral = Literal["active", "superseded", "closed", "pending"]
NodeKindLiteral = Literal["document", "section", "param", "decision", "asset", "entity"]
EdgeTypeLiteral = Literal[
    "depends_on",
    "references",
    "supersedes",
    "derived_from",
    "rendered_in",
    "implemented_by",
    "conflicts_with",
]
HandoffKindLiteral = Literal["task", "notice", "conflict", "change_proposal"]
HandoffStatusLiteral = Literal[
    "open", "pending_review", "approved", "applied", "rejected", "closed"
]


class CanonBaseError(Exception):
    """CanonBase 基础业务异常，携带协议层语义错误码。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": self.code,
            "message": self.message,
            "details": self.details,
        }


class ActorContext(BaseModel):
    """鉴权通过后的调用者身份上下文（与单个 project_id 硬绑定）。"""

    project_id: str
    actor_id: str
    role: str
    allowed_tools: set[str] = Field(default_factory=set)
    writable_zones: set[str] = Field(default_factory=set)
    can_view_superseded: bool = False
    max_assemble_chars: int = 200_000
    rate_limit_per_min: int = 300


class DocumentRecord(BaseModel):
    doc_id: str
    slug: str
    title: str
    doc_kind: str = "canon_md"
    zone: ZoneLiteral = "shared"
    dev_stage: str = "unspecified"
    disclosure_level: DisclosureLiteral = "professional"
    confidence: str = "confirmed"
    allowed_roles: list[str] = Field(default_factory=lambda: ["admin"])
    stub_summary: str = ""
    status: StatusLiteral = "active"
    sort_order: int = 0
    revision: int = 1
    created_at: str = ""
    updated_at: str = ""


class SectionRecord(BaseModel):
    section_id: str
    doc_id: str
    parent_section_id: str | None = None
    section_key: str
    heading: str
    level: int = Field(default=2, ge=1, le=6)
    sort_order: int = 0
    body_md: str
    body_segmented: str = ""
    allowed_roles: list[str] = Field(default_factory=lambda: ["admin"])
    stub_summary: str = ""
    dev_stage: str = "unspecified"
    disclosure_level: DisclosureLiteral = "professional"
    status: StatusLiteral = "active"
    content_sha256: str = ""
    revision: int = 1
    updated_at: str = ""


class ParamRecord(BaseModel):
    param_key: str
    category: str
    name: str
    scope: str
    value_raw: str | None = None
    value_scale: int = 0
    unit: str = ""
    status: ParamStatusLiteral = "active"
    fallback_wording: str = ""
    allowed_roles: list[str] = Field(default_factory=lambda: ["admin"])
    zone: ZoneLiteral = "shared"
    source_section_id: str | None = None
    notes: str = ""
    revision: int = 1
    updated_at: str = ""


class DecisionRecord(BaseModel):
    decision_id: str
    decision_type: DecisionTypeLiteral
    target_ref: str
    zone: ZoneLiteral = "shared"
    status: DecisionStatusLiteral = "active"
    title: str
    summary: str
    old_claim: str = ""
    new_claim: str = ""
    close_mode: str = ""
    needs_live_verify: bool = False
    confirmed_by: str = ""
    allowed_roles: list[str] = Field(default_factory=lambda: ["admin"])
    effective_date: str = ""
    revision: int = 1
    updated_at: str = ""


class EdgeRecord(BaseModel):
    edge_id: int | None = None
    from_kind: NodeKindLiteral
    from_id: str
    to_kind: NodeKindLiteral
    to_id: str
    edge_type: EdgeTypeLiteral
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""


class AssetRecord(BaseModel):
    asset_id: str
    title: str
    category: str
    root_alias: str
    rel_path: str
    mime_type: str
    bytes: int
    sha256: str
    version_tag: str = ""
    frozen: bool = False
    allowed_roles: list[str] = Field(default_factory=lambda: ["admin"])
    mirror_text: str = ""
    mirror_segmented: str = ""
    mirror_source_sha256: str = ""
    mirror_status: Literal["fresh", "stale", "unindexed", "error"] = "unindexed"
    updated_at: str = ""


class RevisionRecord(BaseModel):
    rev_id: int | None = None
    idempotency_key: str
    actor_id: str
    actor_role: str
    target_kind: str
    target_id: str
    action: Literal[
        "create", "patch", "update", "delete", "rollback", "import", "proposal_apply"
    ]
    before_revision: int
    after_revision: int
    before_sha256: str = ""
    after_sha256: str = ""
    unified_diff: str = ""
    snapshot_text: str | None = None
    reason: str = ""
    created_at: str = ""


class HandoffRecord(BaseModel):
    item_id: str
    kind: HandoffKindLiteral
    zone: ZoneLiteral = "C"
    from_actor: str
    to_role: str
    title: str
    body_md: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    status: HandoffStatusLiteral = "open"
    resolution_note: str = ""
    linked_rev_id: int | None = None
    created_at: str = ""
    updated_at: str = ""


class LintViolation(BaseModel):
    rule_id: str
    category: str
    severity: Literal["blocker", "warning"] = "blocker"
    matched_text: str
    line: int = 1
    message: str
    suggestion: str = ""


class LintResult(BaseModel):
    passed: bool
    blocker_count: int
    warning_count: int = 0
    violations: list[LintViolation] = Field(default_factory=list)


class SearchHit(BaseModel):
    kind: Literal["section", "param", "asset"]
    id: str
    doc_id: str | None = None
    title: str
    snippet: str
    score: float
    disclosure_level: str = "professional"
    status: str = "active"
    warnings: list[str] = Field(default_factory=list)


class ImpactReport(BaseModel):
    root_kind: str
    root_id: str
    direction: Literal["downstream", "upstream", "both"]
    depth: int
    nodes: list[dict[str, str]] = Field(default_factory=list)
    edges: list[EdgeRecord] = Field(default_factory=list)


class PatchRequest(BaseModel):
    section_id: str
    expected_revision: int
    idempotency_key: str
    mode: Literal["replace_exact", "replace_full"] = "replace_exact"
    target: str | None = None
    replacement: str
    reason: str = ""


class PatchResult(BaseModel):
    rev_id: int
    section_id: str
    new_revision: int
    content_sha256: str
    unified_diff: str
    idempotent_replay: bool = False
    impacted_nodes: list[dict[str, str]] = Field(default_factory=list)
