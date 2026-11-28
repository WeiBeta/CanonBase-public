"""CanonBase 项目扩展插件协议与注册表。"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from canonbase.core.patch import PluginValidatorHook
from canonbase.core.storage.sqlite_repo import SQLiteCanonRepository

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from canonbase.core.models import ActorContext
    from canonbase.core.service import ProjectRuntime


class CanonBasePlugin(Protocol):
    """复杂业务线可实现的同库扩展插件协议（普通商业知识库无需编写插件）。"""

    plugin_id: str

    def register_schema(self, repo: SQLiteCanonRepository) -> None:
        """在项目 .db 中初始化领域专属扩展表。"""

    def get_validator_hooks(self, repo: SQLiteCanonRepository) -> list[PluginValidatorHook]:
        """返回写前领域不变量检查钩子列表。"""

    def get_custom_dict_words(self) -> list[str]:
        """返回附加至 jieba 分词器的领域专有名词列表。"""

    def register_mcp_tools(
        self,
        mcp: FastMCP,
        runtime: ProjectRuntime,
        require_actor: Callable[[], ActorContext],
        guard: Callable[[Callable[..., Any]], Callable[..., Any]],
    ) -> None:
        """向项目专属 FastMCP 实例注册领域扩展工具（可选，默认空实现）。"""
