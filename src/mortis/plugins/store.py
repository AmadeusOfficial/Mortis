"""插件索引：读取、缓存、兼容性判断和下载校验。

插件索引是静态 JSON（schema 1 或 2）：`plugins` 是插件条目；schema 2 还可以带
`community_sources`，只有官方索引用它维护官方收录的社区源目录。下载地址可以是
http(s):// 绝对地址，也可以相对索引地址解析。读取索引不会自动安装；安装仍然走
PluginInstaller 的预览、信任确认和覆盖流程。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx2 as httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mortis.errors import UserError
from mortis.plugins.loader import (
    API_VERSION_MAX,
    API_VERSION_MIN,
    _version_tuple,
    has_namespace,
    id_problem,
)
from mortis.plugins.packaging import Upload
from mortis.version import get_version

INDEX_SCHEMA = 2
SUPPORTED_SCHEMAS = (1, 2)
INDEX_MAX_BYTES = 1024 * 1024
INDEX_TIMEOUT_SECONDS = 10.0
INDEX_TTL_SECONDS = 3600.0
CACHE_FOLDER = Path("cache") / "plugins"
OFFICIAL_INDEX_URL = "https://amadeusofficial.github.io/mortis-plugins/index.json"

_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


class StoreEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    summary: str = ""
    author: str = ""
    version: str
    api_version: int
    min_mortis_version: str | None = None
    official: bool = False
    """只用于兼容官方索引里原有的字段；是否官方由插件源决定，不能信任远程值。"""
    download: str
    sha256: str
    changelog: str = ""


class CommunitySource(BaseModel):
    """官方索引里收录的社区源目录项。"""

    model_config = ConfigDict(extra="ignore")

    name: str
    url: str
    author: str = ""


class StoreIndex(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_version: int = Field(default=INDEX_SCHEMA, alias="schema")
    updated_at: str | None = None
    plugins: list[StoreEntry] = []
    community_sources: list[CommunitySource] = []


@dataclass(frozen=True)
class IndexResult:
    index: StoreIndex
    from_cache: bool
    warning: str | None
    fetched_at: float


@dataclass(frozen=True)
class StoreCheck:
    entry: StoreEntry
    download_url: str
    compatible: bool
    reason: str | None
    installed: bool
    installed_version: str | None
    update_available: bool


def _check_http_url(url: str, *, what: str) -> str:
    value = url.strip()
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UserError(f"{what}不是 http/https 地址")
    return value


def parse_index(text: str) -> StoreIndex:
    try:
        raw: Any = json.loads(text)
    except json.JSONDecodeError as error:
        raise UserError(f"插件索引不是有效的 JSON：{error.msg}") from None
    if not isinstance(raw, dict):
        raise UserError("插件索引格式不对：最外层必须是对象")
    schema = raw.get("schema")
    if schema not in SUPPORTED_SCHEMAS:
        raise UserError("插件索引格式不对：schema 必须是 1 或 2")
    plugins = raw.get("plugins")
    if not isinstance(plugins, list):
        raise UserError("插件索引格式不对：缺少 plugins 列表")
    try:
        index = StoreIndex.model_validate(raw)
    except ValidationError as error:
        raise UserError(f"插件索引格式不对：{_first_problem(error)}") from None
    if schema == 1:
        # schema 1 没有社区源目录；远程就算塞了字段也不认。
        index.community_sources = []
    seen: set[str] = set()
    for entry in index.plugins:
        if id_problem(entry.id) or not has_namespace(entry.id):
            raise UserError(f"插件索引里的 id「{entry.id}」不合格，需要带命名空间的 作者.名字")
        if entry.id in seen:
            raise UserError(f"插件索引里重复的插件 id：{entry.id}")
        seen.add(entry.id)
        if entry.api_version < 0:
            raise UserError(f"插件 {entry.id} 的 api_version 不合法")
        if not _SHA256.fullmatch(entry.sha256):
            raise UserError(f"插件 {entry.id} 的 sha256 必须是 64 位十六进制")
        entry.sha256 = entry.sha256.lower()
        if _version_tuple(entry.version) is None:
            raise UserError(f"插件 {entry.id} 的 version「{entry.version}」不是版本号")
        if not entry.download.strip():
            raise UserError(f"插件 {entry.id} 缺少 download 地址")
        if (
            entry.min_mortis_version is not None
            and _version_tuple(entry.min_mortis_version) is None
        ):
            raise UserError(
                f"插件 {entry.id} 的 min_mortis_version「{entry.min_mortis_version}」不是版本号"
            )
    seen_sources: set[str] = set()
    for source in index.community_sources:
        source.name = source.name.strip()
        source.author = source.author.strip()
        if not source.name:
            raise UserError("插件索引里的社区源缺少名称")
        source.url = _check_http_url(source.url, what="插件索引里的社区源地址")
        if source.url in seen_sources:
            raise UserError(f"插件索引里重复的社区源：{source.url}")
        seen_sources.add(source.url)
    return index


def _first_problem(error: ValidationError) -> str:
    problem = error.errors()[0]
    location = ".".join(str(part) for part in problem.get("loc", ()))
    message = str(problem.get("msg", "字段不合法"))
    return f"{location}：{message}" if location else message


def compat_problem(entry: StoreEntry, *, current_version: str | None = None) -> str | None:
    """当前宿主能不能装这个条目；能装返回 None，不能装返回中文原因。"""
    if entry.api_version > API_VERSION_MAX:
        return (
            f"需要新版莫提斯：插件接口版本 {entry.api_version}，本版只支持 "
            f"{API_VERSION_MIN} 到 {API_VERSION_MAX}"
        )
    if entry.api_version < API_VERSION_MIN:
        return (
            f"插件太旧：接口版本 {entry.api_version}，本版只支持 "
            f"{API_VERSION_MIN} 到 {API_VERSION_MAX}"
        )
    if entry.min_mortis_version is None:
        return None
    wanted = _version_tuple(entry.min_mortis_version)
    if wanted is None:
        return f"min_mortis_version「{entry.min_mortis_version}」不是版本号"
    current_text = current_version or get_version()
    current = _version_tuple(current_text)
    # 从源码目录直接运行时版本是 0.0.0，不拿它挡插件（和 loader 一致）。
    if current is not None and current != (0, 0, 0) and current < wanted:
        return f"需要新版莫提斯：插件需要 {entry.min_mortis_version} 或更高，当前是 {current_text}"
    return None


def resolve_download(entry: StoreEntry, index_url: str) -> str:
    url = urljoin(index_url, entry.download.strip())
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UserError(f"插件 {entry.id} 的下载地址不是 http/https 地址")
    return url


def compare_versions(left: str, right: str) -> int:
    """比较版本号：left 比 right 新返回正数，旧返回负数，相同返回 0。"""
    a = _version_tuple(left)
    b = _version_tuple(right)
    if a is None or b is None:
        raise UserError("版本号不合法")
    length = max(len(a), len(b))
    a = a + (0,) * (length - len(a))
    b = b + (0,) * (length - len(b))
    return (a > b) - (a < b)


def cache_path(data_dir: Path, url: str) -> Path:
    """每个索引地址单独一个缓存文件，互不覆盖。"""
    key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return data_dir / CACHE_FOLDER / f"{key}.json"


def _read_cache(path: Path, url: str) -> tuple[StoreIndex, float] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or raw.get("index_url") != url:
        return None
    fetched_at = raw.get("fetched_at")
    text = raw.get("index")
    if not isinstance(fetched_at, (int, float)) or not isinstance(text, str):
        return None
    try:
        index = parse_index(text)
    except UserError:
        return None
    return index, float(fetched_at)


def read_cached_index(path: Path, url: str) -> IndexResult | None:
    """只读缓存，不联网；用于停用的源在管理弹窗里显示上次同步到的插件数。"""
    cached = _read_cache(path, url)
    if cached is None:
        return None
    index, fetched_at = cached
    return IndexResult(index=index, from_cache=True, warning=None, fetched_at=fetched_at)


def _write_cache(path: Path, url: str, text: str, fetched_at: float) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"index_url": url, "fetched_at": fetched_at, "index": text}
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        # 缓存写不了不影响使用，只是下次还要联网。
        pass


def _download_text(client: httpx.Client, url: str) -> str:
    chunks: list[bytes] = []
    total = 0
    try:
        with client.stream(
            "GET", url, timeout=INDEX_TIMEOUT_SECONDS, follow_redirects=True
        ) as response:
            if response.status_code >= 400:
                raise UserError(f"HTTP {response.status_code}")
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > INDEX_MAX_BYTES:
                    raise UserError("插件源返回的内容太大（上限 1 MB）")
                chunks.append(chunk)
    except UserError:
        raise
    except httpx.TimeoutException:
        raise UserError("连接超时") from None
    except httpx.HTTPError as error:
        raise UserError(f"无法连接（{type(error).__name__}）") from None
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        raise UserError("插件源返回的不是 UTF-8 文本") from None


def load_index(
    client: httpx.Client,
    url: str,
    path: Path,
    *,
    ttl: float = INDEX_TTL_SECONDS,
    now: float | None = None,
    refresh: bool = False,
) -> IndexResult:
    """读取索引；缓存未过期直接用缓存，拉取失败时退回旧缓存并带上提示。"""
    current = time.time() if now is None else now
    cached = _read_cache(path, url)
    if cached is not None and not refresh:
        index, fetched_at = cached
        if current - fetched_at < ttl:
            return IndexResult(index=index, from_cache=True, warning=None, fetched_at=fetched_at)
    try:
        text = _download_text(client, url)
        index = parse_index(text)
    except UserError as error:
        if cached is not None:
            index, fetched_at = cached
            return IndexResult(
                index=index,
                from_cache=True,
                warning=f"更新失败，显示的是上次缓存：{error}",
                fetched_at=fetched_at,
            )
        raise
    _write_cache(path, url, text, current)
    return IndexResult(index=index, from_cache=False, warning=None, fetched_at=current)


def check_entry(
    entry: StoreEntry,
    *,
    index_url: str,
    installed_version: str | None,
    current_version: str | None = None,
) -> StoreCheck:
    reason = compat_problem(entry, current_version=current_version)
    update_available = False
    if installed_version is not None:
        try:
            update_available = compare_versions(entry.version, installed_version) > 0
        except UserError:
            update_available = False
    download_url = ""
    try:
        download_url = resolve_download(entry, index_url)
    except UserError:
        if reason is None:
            reason = "下载地址不合法"
    return StoreCheck(
        entry=entry,
        download_url=download_url,
        compatible=reason is None and bool(download_url),
        reason=reason,
        installed=installed_version is not None,
        installed_version=installed_version,
        update_available=update_available,
    )


def download_to_upload(
    client: httpx.Client,
    url: str,
    upload: Upload,
    expected_sha256: str,
) -> None:
    """流式下载插件 zip，边写临时文件边算 sha256；不对或中断都会清理临时文件。"""
    digest = hashlib.sha256()
    try:
        with client.stream(
            "GET", url, timeout=INDEX_TIMEOUT_SECONDS, follow_redirects=True
        ) as response:
            if response.status_code >= 400:
                raise UserError(f"下载插件包失败：HTTP {response.status_code}")
            for chunk in response.iter_bytes():
                if not chunk:
                    continue
                digest.update(chunk)
                upload.write(chunk)
    except UserError:
        upload.abort()
        raise
    except httpx.TimeoutException:
        upload.abort()
        raise UserError("下载插件包失败：连接超时") from None
    except httpx.HTTPError as error:
        upload.abort()
        raise UserError(f"下载插件包失败：{type(error).__name__}") from None
    if digest.hexdigest() != expected_sha256:
        upload.abort()
        raise UserError("下载的插件包 SHA-256 和索引不一致，已拒绝安装")