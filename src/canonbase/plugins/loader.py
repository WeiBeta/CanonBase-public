"""CanonBase 项目插件注册表与按名加载器。

业务线如需在项目独立 SQLite 内扩展自定义领域表、写前不变量钩子或专属 MCP 工具，
实现 `CanonBasePlugin` 协议后注册到 `PLUGIN_FACTORIES` 即可。
"""
# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

from collections.abc import Callable

from canonbase.core.models import CanonBaseError
from canonbase.plugins.base import CanonBasePlugin

PLUGIN_FACTORIES: dict[str, Callable[[], CanonBasePlugin]] = {}


def load_plugin(plugin_name: str | None) -> CanonBasePlugin | None:
    """按项目配置中的 `plugin` 名称实例化插件；为空则返回 None。"""
    if not plugin_name:
        return None
    factory = PLUGIN_FACTORIES.get(plugin_name)
    if factory is None:
        raise CanonBaseError(
            "UNKNOWN_PLUGIN",
            f"未注册的项目插件: {plugin_name}（已注册: {sorted(PLUGIN_FACTORIES)}）",
            status_code=500,
        )
    return factory()
