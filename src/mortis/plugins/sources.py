"""插件源定义：官方内置源、官方收录的社区源、用户自定义源。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

from mortis.config.models import PluginsConfig
from mortis.plugins.store import OFFICIAL_INDEX_URL, StoreIndex

SourceKind = Literal["official", "curated", "custom"]

OFFICIAL_SOURCE_ID = "official"
OFFICIAL_SOURCE_NAME = "官方插件源"


@dataclass(frozen=True)
class SourceDef:
    id: str
    name: str
    url: str
    kind: SourceKind
    enabled: bool = True

    @property
    def is_official(self) -> bool:
        return self.kind == "official"

    @property
    def removable(self) -> bool:
        return self.kind == "custom"

    @property
    def toggleable(self) -> bool:
        return self.kind != "official"


def source_id(kind: SourceKind, url: str) -> str:
    if kind == "official":
        return OFFICIAL_SOURCE_ID
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
    return f"{kind}-{digest}"


def _display_name(explicit: str, url: str) -> str:
    name = explicit.strip()
    if name:
        return name
    return urlparse(url).hostname or url


def official_source() -> SourceDef:
    return SourceDef(
        id=OFFICIAL_SOURCE_ID,
        name=OFFICIAL_SOURCE_NAME,
        url=OFFICIAL_INDEX_URL,
        kind="official",
        enabled=True,
    )


def configured_sources(
    official_index: StoreIndex | None, config: PluginsConfig
) -> list[SourceDef]:
    disabled = set(config.disabled_sources)
    sources = [official_source()]
    seen = {OFFICIAL_INDEX_URL}
    if official_index is not None:
        for item in official_index.community_sources:
            if item.url in seen:
                continue
            seen.add(item.url)
            sources.append(
                SourceDef(
                    id=source_id("curated", item.url),
                    name=_display_name(item.name, item.url),
                    url=item.url,
                    kind="curated",
                    enabled=item.url not in disabled,
                )
            )
    for item in config.custom_sources:
        if item.url in seen:
            continue
        seen.add(item.url)
        sources.append(
            SourceDef(
                id=source_id("custom", item.url),
                name=_display_name(item.name, item.url),
                url=item.url,
                kind="custom",
                enabled=item.url not in disabled,
            )
        )
    return sources


def curated_sources(
    official_index: StoreIndex | None, config: PluginsConfig
) -> list[SourceDef]:
    return [
        source
        for source in configured_sources(official_index, config)
        if source.kind == "curated"
    ]


def custom_sources(config: PluginsConfig) -> list[SourceDef]:
    return [source for source in configured_sources(None, config) if source.kind == "custom"]