"""CanonBase 抽象存储仓储协议（CanonRepository）。

遵循 ADR-0004：上层 MCP 工具、Linter、人读编译器与业务插件严禁直接编写 SQLite 专有 SQL，
所有数据访问经本 Protocol 抽象，以便未来触发阈值时平滑新增 PostgreSQL 后端实现。
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from canonbase.core.models import (
    AssetRecord,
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


class CanonRepository(Protocol):
    """知识库存储引擎统一契约。"""

    def initialize(self) -> None:
        """初始化底层 Schema、触发器与元数据。"""

    def close(self) -> None:
        """安全释放连接资源。"""

    # --- Documents & Sections ---
    def upsert_document(self, doc: DocumentRecord) -> DocumentRecord: ...

    def get_document(self, doc_id: str) -> DocumentRecord | None: ...

    def list_documents(self, *, status: str | None = "active") -> list[DocumentRecord]: ...

    def upsert_section(self, section: SectionRecord) -> SectionRecord: ...

    def get_section(self, section_id: str) -> SectionRecord | None: ...

    def list_sections(
        self, doc_id: str, *, status: str | None = "active"
    ) -> list[SectionRecord]: ...

    def update_section_atomic(
        self,
        *,
        section_id: str,
        expected_revision: int,
        new_body_md: str,
        new_body_segmented: str,
        new_sha256: str,
        revision_record: RevisionRecord,
    ) -> tuple[SectionRecord, RevisionRecord]: ...

    # --- Params ---
    def upsert_param_atomic(
        self,
        param: ParamRecord,
        *,
        expected_revision: int | None,
        revision_record: RevisionRecord,
    ) -> tuple[ParamRecord, RevisionRecord]: ...

    def query_params(
        self,
        *,
        category: str | None = None,
        key_prefix: str | None = None,
        keyword: str | None = None,
        include_superseded: bool = False,
        include_unbound: bool = True,
    ) -> list[ParamRecord]: ...

    # --- Decisions ---
    def upsert_decision_atomic(
        self,
        decision: DecisionRecord,
        *,
        revision_record: RevisionRecord,
    ) -> tuple[DecisionRecord, RevisionRecord]: ...

    def query_decisions(
        self,
        *,
        target_ref: str | None = None,
        decision_type: str | None = None,
        status: str | None = "active",
    ) -> list[DecisionRecord]: ...

    # --- Edges & Causal Graph ---
    def add_edge(self, edge: EdgeRecord) -> EdgeRecord: ...

    def remove_edge(
        self,
        *,
        from_kind: str,
        from_id: str,
        to_kind: str,
        to_id: str,
        edge_type: str,
    ) -> bool: ...

    def trace_impact(
        self,
        *,
        node_kind: str,
        node_id: str,
        direction: str = "both",
        depth: int = 2,
    ) -> ImpactReport: ...

    # --- Assets ---
    def upsert_asset(self, asset: AssetRecord) -> AssetRecord: ...

    def get_asset(self, asset_id: str) -> AssetRecord | None: ...

    def list_assets(self, *, category: str | None = None) -> list[AssetRecord]: ...

    # --- Revisions ---
    def get_revision_by_idempotency(self, idempotency_key: str) -> RevisionRecord | None: ...

    def get_revision(self, rev_id: int) -> RevisionRecord | None: ...

    def list_revisions(
        self, *, target_kind: str | None = None, target_id: str | None = None, limit: int = 50
    ) -> list[RevisionRecord]: ...

    # --- Handoff & Proposals ---
    def upsert_handoff(self, item: HandoffRecord) -> HandoffRecord: ...

    def get_handoff(self, item_id: str) -> HandoffRecord | None: ...

    def list_handoffs(
        self,
        *,
        to_role: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[HandoffRecord]: ...

    # --- Search ---
    def search_fts(
        self,
        *,
        segmented_query: str,
        raw_query: str,
        scope: str = "all",
        limit: int = 10,
        include_superseded: bool = False,
    ) -> list[SearchHit]: ...

    # --- Maintenance & Backup ---
    def checkpoint(self) -> dict[str, int]: ...

    def online_backup(self, dest_db_path: Path) -> dict[str, int | str]: ...
