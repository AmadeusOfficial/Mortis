"""核心业务看到的扩展接口：只按能力查实现，不碰插件加载器。

`PluginRegistry` 在插件层实现这个接口；业务代码只从 `Services.extensions` 拿它。
"""

from dataclasses import dataclass
from typing import Protocol

from mortis.plugin_api import DataTypePlugin, HookPlugin, PlayerPlugin, SourcePlugin


class HookDeclaration(Protocol):
    """钩子清单里的声明（`ManifestHook` 结构上满足）。"""

    id: str
    event: str
    data_types: tuple[str, ...]
    writes: tuple[str, ...]


@dataclass(frozen=True)
class Subscriber:
    """订阅了某个事件的钩子：所在包 id、钩子对象、清单里的声明（事件、数据类型、权限）。"""

    plugin_id: str
    hook: HookPlugin
    entry: HookDeclaration


@dataclass(frozen=True)
class ExtensionStatus:
    """插件管理 / 播放选择需要的只读状态。"""

    id: str
    name: str
    enabled: bool
    active: bool
    capabilities: tuple[str, ...]
    error: str | None = None
    data_type: str | None = None
    parent: str | None = None
    has_package: bool = False
    """这一条是加载好的包条目（含简写，含带子项的包）；没加载的条目为假。"""
    self_kind: str | None = None
    """这一条自己的对象是什么扩展（data_type/source/player）；包条目或没加载时为空。"""


class ExtensionRegistry(Protocol):
    def data_types(self) -> list[tuple[str, DataTypePlugin]]: ...

    def sources(self, data_type_id: str) -> list[SourcePlugin]: ...

    def source(self, source_id: str) -> SourcePlugin | None: ...

    def players(self) -> list[PlayerPlugin]: ...

    def player(self, player_id: str) -> PlayerPlugin | None: ...

    def status(self, extension_id: str) -> ExtensionStatus | None: ...

    def all_statuses(self) -> list[ExtensionStatus]: ...

    def hooks(self) -> list[tuple[str, HookPlugin]]: ...

    def subscribers(self, event_type: str, data_type: str) -> list[Subscriber]: ...