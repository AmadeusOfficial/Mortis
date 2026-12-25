import logging
import threading
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from mortis.api.deps import ServicesDep
from mortis.config.models import PluginsConfig, PluginSourceConfig, validation_problems
from mortis.errors import UserError
from mortis.extensions.host import (
    EXECUTABLES,
    HasSecrets,
    PluginHost,
    open_host,
    plugin_secrets,
    plugin_settings,
)
from mortis.playback.players import player_host, unavailable_reason
from mortis.plugin_api import (
    Account,
    HookPlugin,
    PlayerPlugin,
    SourceAuthError,
    SourceError,
    SourcePlugin,
)
from mortis.plugins.oauth import OAuthStates, authorize_url, client_values, exchange_code
from mortis.plugins.packaging import PluginInstaller, Preview
from mortis.plugins.registry import USER_FOLDER, PluginInfo
from mortis.plugins.settings_form import form_schema, storable
from mortis.plugins.sources import (
    OFFICIAL_SOURCE_ID,
    SourceDef,
    configured_sources,
)
from mortis.plugins.sources import (
    source_id as make_source_id,
)
from mortis.plugins.store import (
    OFFICIAL_INDEX_URL,
    IndexResult,
    StoreCheck,
    StoreEntry,
    check_entry,
    compare_versions,
    compat_problem,
    download_to_upload,
    load_index,
    read_cached_index,
    resolve_download,
)
from mortis.plugins.store import (
    cache_path as store_cache_path,
)
from mortis.services import Services

router = APIRouter(prefix="/api")
_LOG = logging.getLogger("mortis.plugins")


def _log_plugin_message(message: str) -> None:
    """设置页上调用插件（检查提示、登录、账号）时，插件的日志写进后端日志，不丢掉。"""
    _LOG.info("%s", message)


_states = OAuthStates()
TOKEN_KEYS = frozenset({"refresh_token", "expires_at", "redirect_uri"})
"""宿主登录时写的键，设置页不显示也不能改。"""
PLAYER_HOST_KEYS = frozenset({EXECUTABLES})
"""播放插件设置里由宿主写的键，设置页不显示，保存设置时保留原值。"""


class HookOut(BaseModel):
    id: str
    event: str
    data_types: list[str]
    writes: list[str]


class HookStateOut(HookOut):
    """设置页显示的钩子：清单声明加运行状态。原因和失败记录只在内存里，重启后只剩通用提示。"""

    disabled: bool = False
    reason: str | None = None
    failures: int = 0
    last_error: str | None = None
    runs: int = 0
    # 钩子声明了 Settings、Secrets 才有；密钥只回传填没填。
    settings_schema: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None
    secrets_schema: dict[str, Any] | None = None
    secrets: dict[str, bool] | None = None


class PluginOut(BaseModel):
    id: str
    name: str
    version: str
    # 这一条提供什么：data_type、source、player、hook 的任意组合。
    capabilities: list[str] = []
    # 这个包带的来源和播放条目的 id；没有成员的才是自己带设置和开关的叶子。
    members: list[str] = []
    # 清单里声明的事件钩子。
    hooks: list[HookStateOut] = []
    origin: str
    enabled: bool
    error: str | None
    # 覆盖升级之后，磁盘上已是新版而内存里还是旧对象，重启莫提斯才完全生效。
    restart_pending: bool = False
    parent: str | None = None
    data_type: str | None = None
    settings_schema: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None
    secrets_schema: dict[str, Any] | None = None
    secrets: dict[str, bool] | None = None
    oauth: bool = False
    # OAuth 应用的 App ID、App Secret 存在哪两个密钥键里。
    oauth_client_keys: list[str] = []
    oauth_register_url: str = ""
    oauth_token_page_url: str = ""
    logged_in: bool = False
    expires_at: int | None = None
    notice: str | None = None
    # 只有播放插件有：能不能用，以及实际会启动的程序路径。
    available: bool | None = None
    detected_path: str | None = None
    file_kinds: list[str] | None = None
    stream_kinds: list[str] | None = None
    """只有播放插件有：能做哪种网页播放，空列表表示不做。"""


class AccountOut(BaseModel):
    account: Account | None = None
    error: str | None = None


class PluginUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    settings: dict[str, Any] | None = None
    secrets: dict[str, str] | None = None


class HookUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    settings: dict[str, Any] | None = None
    secrets: dict[str, str] | None = None


def _secret_keys(plugin: HasSecrets) -> list[str]:
    return [key for key in plugin.Secrets.model_fields if key not in TOKEN_KEYS]


def _secrets_schema(plugin: HasSecrets, keys: list[str]) -> dict[str, Any]:
    schema = plugin.Secrets.model_json_schema()
    schema["properties"] = {
        key: value for key, value in schema.get("properties", {}).items() if key in keys
    }
    return schema


def _hook_object(info: PluginInfo, hook_id: str) -> HookPlugin | None:
    if info.package is None:
        return None
    return next((hook for hook in info.package.hooks if hook.id == hook_id), None)


def _hook_out(services: Services, info: PluginInfo, entry: Any) -> HookStateOut:
    status = services.plugins.hook_status(entry.id)
    out = HookStateOut(
        id=entry.id,
        event=entry.event,
        data_types=list(entry.data_types),
        writes=list(entry.writes),
        disabled=status.disabled,
        reason=status.reason,
        failures=status.failures,
        last_error=status.last_error,
        runs=status.runs,
    )
    hook = _hook_object(info, entry.id)
    if hook is None:
        return out
    store = services.config_store
    if hook.Settings.model_fields:
        out.settings_schema = form_schema(hook.Settings)
        out.settings = plugin_settings(store.load_config(), hook).model_dump(mode="json")
    keys = _secret_keys(hook)
    if keys:
        current = plugin_secrets(store.load_secrets(), hook)
        out.secrets_schema = _secrets_schema(hook, keys)
        out.secrets = {key: bool(getattr(current, key)) for key in keys}
    return out


def _out(services: Services, info: PluginInfo, restart_pending: bool = False) -> PluginOut:
    out = PluginOut(
        id=info.id,
        name=info.name,
        version=info.version,
        capabilities=list(info.capabilities),
        members=[item.id for item in services.plugins.all() if item.parent == info.id],
        hooks=[_hook_out(services, info, h) for h in info.hooks],
        data_type=info.data_type,
        origin=info.origin,
        enabled=info.enabled,
        error=info.error,
        restart_pending=restart_pending,
        parent=info.parent,
    )
    plugin = info.plugin
    if isinstance(plugin, PlayerPlugin):
        return _player_out(services, plugin, out)
    if not isinstance(plugin, SourcePlugin):
        return out
    store = services.config_store
    secrets = store.load_secrets()
    values = secrets.sources.get(plugin.id, {})
    keys = _secret_keys(plugin)
    out.data_type = plugin.data_type
    out.settings_schema = form_schema(plugin.Settings)
    out.settings = plugin_settings(store.load_config(), plugin).model_dump(mode="json")
    out.secrets_schema = _secrets_schema(plugin, keys)
    out.secrets = {key: bool(getattr(plugin_secrets(secrets, plugin), key)) for key in keys}
    out.oauth = plugin.oauth is not None
    if plugin.oauth is not None:
        out.oauth_client_keys = [plugin.oauth.client_id_key, plugin.oauth.client_secret_key]
        out.oauth_register_url = plugin.oauth.register_url
        out.oauth_token_page_url = plugin.oauth.token_page_url
    out.logged_in = bool(values.get("access_token"))
    out.expires_at = int(values["expires_at"]) if values.get("expires_at") else None
    with services.http_client() as client:
        host = PluginHost(plugin, client, store, _log_plugin_message)
        out.notice = plugin.disabled_reason(host)
    return out


def _player_out(services: Services, plugin: PlayerPlugin, out: PluginOut) -> PluginOut:
    host = player_host(plugin, services.launcher, services.config_store)
    schema = form_schema(plugin.Settings)
    schema["properties"] = {
        key: value
        for key, value in schema.get("properties", {}).items()
        if key not in PLAYER_HOST_KEYS
    }
    if "required" in schema:
        schema["required"] = [key for key in schema["required"] if key not in PLAYER_HOST_KEYS]
    out.settings_schema = schema
    out.settings = {
        key: value
        for key, value in host.settings.model_dump(mode="json").items()
        if key not in PLAYER_HOST_KEYS
    }
    out.file_kinds = list(plugin.file_kinds)
    out.stream_kinds = list(plugin.stream_kinds)
    out.notice = unavailable_reason(plugin, host)
    out.available = out.notice is None
    try:
        out.detected_path = plugin.detected_path(host)
    except Exception:
        out.detected_path = None
    return out


def _reload(services: Services, request: Request) -> None:
    services.plugins.load(services.config_store.load_config().plugins.disabled)
    with services.locks.hold("catalog-write"), request.app.state.session_factory() as session:
        services.plugins.sync_catalog(session)
        session.commit()


def _source(services: Services, plugin_id: str) -> SourcePlugin:
    plugin = services.plugins.source(plugin_id)
    if plugin is None:
        raise UserError("插件不存在或没有启用", status_code=404)
    return plugin


_installer_guard = threading.Lock()


def _installer(services: Services, request: Request) -> PluginInstaller:
    """每个应用一个安装器：令牌和待重启名单都在它里面。"""
    with _installer_guard:
        state = request.app.state
        installer: PluginInstaller | None = getattr(state, "plugin_installer", None)
        if installer is None:
            installer = PluginInstaller(
                services.data_dir / USER_FOLDER,
                services.plugins,
                services.locks,
                lambda: _reload(services, request),
                pause=request.app.state.task_runner.pause_plugin,
            )
            state.plugin_installer = installer
        return installer


class FileOut(BaseModel):
    path: str
    size: int
    sha256: str


class ExistingOut(BaseModel):
    id: str
    name: str
    version: str
    package_hash: str
    added: list[str]
    removed: list[str]
    changed: list[str]


class SourceEntryOut(BaseModel):
    id: str
    name: str
    data_type: str


class PlayerEntryOut(BaseModel):
    id: str
    name: str


class PreviewOut(BaseModel):
    token: str
    expires_in: int
    id: str
    name: str
    version: str
    api_version: int
    min_mortis_version: str | None
    capabilities: list[str]
    sources: list[SourceEntryOut]
    players: list[PlayerEntryOut]
    hooks: list[HookOut]
    files: list[FileOut]
    total_size: int
    package_hash: str
    existing: ExistingOut | None
    needs_restart: bool


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str
    trust: bool = False


class InstallOut(BaseModel):
    id: str
    name: str
    version: str
    previous_version: str | None
    replaced: bool
    needs_restart: bool


class UninstallOut(BaseModel):
    id: str
    name: str


def _preview_out(preview: Preview) -> PreviewOut:
    return PreviewOut(
        token=preview.token,
        expires_in=preview.expires_in,
        id=preview.id,
        name=preview.name,
        version=preview.version,
        api_version=preview.api_version,
        min_mortis_version=preview.min_mortis_version,
        capabilities=list(preview.capabilities),
        sources=[SourceEntryOut(id=i, name=n, data_type=d) for i, n, d in preview.sources],
        players=[PlayerEntryOut(id=i, name=n) for i, n in preview.players],
        hooks=[
            HookOut(id=h.id, event=h.event, data_types=list(h.data_types), writes=list(h.writes))
            for h in preview.hooks
        ],
        files=[FileOut(path=f.path, size=f.size, sha256=f.sha256) for f in preview.files],
        total_size=preview.total_size,
        package_hash=preview.package_hash,
        existing=(
            ExistingOut(
                id=preview.existing.id,
                name=preview.existing.name,
                version=preview.existing.version,
                package_hash=preview.existing.package_hash,
                added=list(preview.existing.added),
                removed=list(preview.existing.removed),
                changed=list(preview.existing.changed),
            )
            if preview.existing is not None
            else None
        ),
        needs_restart=preview.needs_restart,
    )


@router.post("/plugins/import/check", response_model=PreviewOut)
async def check_plugin_package(services: ServicesDep, request: Request) -> PreviewOut:
    """上传 zip 做静态检查，不执行任何插件代码；返回预览和一次性确认令牌。请求体就是 zip 本身。"""
    installer = _installer(services, request)
    declared = request.headers.get("content-length")
    if (
        declared is not None
        and declared.isdigit()
        and int(declared) > installer.limits.max_zip_bytes
    ):
        raise UserError("压缩包太大", status_code=413)
    upload = installer.begin_upload()
    try:
        async for chunk in request.stream():
            upload.write(chunk)
    except BaseException:
        upload.abort()
        raise
    preview = await run_in_threadpool(upload.finish)
    return _preview_out(preview)


@router.post("/plugins/import/confirm", response_model=InstallOut)
async def confirm_plugin_package(
    body: ConfirmIn, services: ServicesDep, request: Request
) -> InstallOut:
    if not body.trust:
        raise UserError("要先确认信任这个插件才能导入")
    installer = _installer(services, request)
    result = await run_in_threadpool(installer.confirm, body.token)
    return InstallOut(
        id=result.id,
        name=result.name,
        version=result.version,
        previous_version=result.previous_version,
        replaced=result.replaced,
        needs_restart=result.needs_restart,
    )


@router.delete("/plugins/{plugin_id}", response_model=UninstallOut)
def uninstall_plugin(plugin_id: str, services: ServicesDep, request: Request) -> UninstallOut:
    done_id, name = _installer(services, request).uninstall(plugin_id)
    return UninstallOut(id=done_id, name=name)


@router.get("/plugins", response_model=list[PluginOut])
def list_plugins(services: ServicesDep, request: Request) -> list[PluginOut]:
    pending = _installer(services, request).pending_restart
    return [_out(services, info, info.id in pending) for info in services.plugins.all()]


@router.post("/plugins/reload", response_model=list[PluginOut])
def reload_plugins(services: ServicesDep, request: Request) -> list[PluginOut]:
    _reload(services, request)
    return list_plugins(services, request)


class PluginStoreEntryOut(BaseModel):
    id: str
    name: str
    summary: str
    author: str
    version: str
    api_version: int
    min_mortis_version: str | None
    official: bool
    changelog: str
    download_url: str
    installed: bool
    installed_version: str | None
    update_available: bool
    compatible: bool
    reason: str | None


class PluginSourceOut(BaseModel):
    id: str
    name: str
    url: str
    kind: str
    enabled: bool
    removable: bool
    toggleable: bool
    plugin_count: int | None = None
    plugins: list[PluginStoreEntryOut] = []
    error: str | None = None
    warning: str | None = None
    from_cache: bool = False
    fetched_at: float | None = None


class PluginStoreOut(BaseModel):
    sources: list[PluginSourceOut]
    synced_at: float | None = None


class PluginSourceAddIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str


class PluginSourceToggleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class PluginSourceActionOut(BaseModel):
    id: str
    name: str
    url: str
    kind: str
    enabled: bool


def _entry_out(check: StoreCheck, *, official: bool) -> PluginStoreEntryOut:
    entry = check.entry
    return PluginStoreEntryOut(
        id=entry.id,
        name=entry.name,
        summary=entry.summary,
        author=entry.author,
        version=entry.version,
        api_version=entry.api_version,
        min_mortis_version=entry.min_mortis_version,
        # 是否官方只看插件源，不信任远程索引自己写的 official。
        official=official,
        changelog=entry.changelog,
        download_url=check.download_url,
        installed=check.installed,
        installed_version=check.installed_version,
        update_available=check.update_available,
        compatible=check.compatible,
        reason=check.reason,
    )


def _failed_source(source: SourceDef, error: str) -> PluginSourceOut:
    return PluginSourceOut(
        id=source.id,
        name=source.name,
        url=source.url,
        kind=source.kind,
        enabled=source.enabled,
        removable=source.removable,
        toggleable=source.toggleable,
        error=error,
    )


def _store_snapshot(services: Services, *, refresh: bool = False) -> PluginStoreOut:
    config = services.config_store.load_config()
    installed = {info.id: info.version for info in services.plugins.all()}
    with services.http_client() as client:
        official_result: IndexResult | None = None
        official_error: str | None = None
        try:
            official_result = load_index(
                client,
                OFFICIAL_INDEX_URL,
                store_cache_path(services.data_dir, OFFICIAL_INDEX_URL),
                refresh=refresh,
            )
        except UserError as error:
            official_error = error.message
        official_index = official_result.index if official_result is not None else None
        definitions = configured_sources(official_index, config.plugins)
        source_outs: list[PluginSourceOut] = []
        synced_at: float | None = None
        for source in definitions:
            cache = store_cache_path(services.data_dir, source.url)
            if not source.enabled:
                cached = read_cached_index(cache, source.url)
                source_outs.append(
                    PluginSourceOut(
                        id=source.id,
                        name=source.name,
                        url=source.url,
                        kind=source.kind,
                        enabled=False,
                        removable=source.removable,
                        toggleable=source.toggleable,
                        plugin_count=len(cached.index.plugins) if cached is not None else None,
                        from_cache=cached is not None,
                        fetched_at=cached.fetched_at if cached is not None else None,
                    )
                )
                continue
            result: IndexResult | None = None
            if source.id == OFFICIAL_SOURCE_ID:
                if official_error is not None:
                    source_outs.append(_failed_source(source, official_error))
                    continue
                result = official_result
            else:
                try:
                    result = load_index(client, source.url, cache, refresh=refresh)
                except UserError as failure:
                    source_outs.append(_failed_source(source, failure.message))
                    continue
            assert result is not None
            entries = [
                _entry_out(
                    check_entry(
                        entry,
                        index_url=source.url,
                        installed_version=installed.get(entry.id),
                    ),
                    official=source.is_official,
                )
                for entry in result.index.plugins
            ]
            source_outs.append(
                PluginSourceOut(
                    id=source.id,
                    name=source.name,
                    url=source.url,
                    kind=source.kind,
                    enabled=True,
                    removable=source.removable,
                    toggleable=source.toggleable,
                    plugin_count=len(entries),
                    plugins=entries,
                    warning=result.warning,
                    from_cache=result.from_cache,
                    fetched_at=result.fetched_at,
                )
            )
            if synced_at is None or result.fetched_at > synced_at:
                synced_at = result.fetched_at
    return PluginStoreOut(sources=source_outs, synced_at=synced_at)


def _cached_sources(services: Services, config: PluginsConfig) -> list[SourceDef]:
    cached = read_cached_index(
        store_cache_path(services.data_dir, OFFICIAL_INDEX_URL), OFFICIAL_INDEX_URL
    )
    return configured_sources(cached.index if cached is not None else None, config)


def _action_out(source: SourceDef, *, enabled: bool) -> PluginSourceActionOut:
    return PluginSourceActionOut(
        id=source.id,
        name=source.name,
        url=source.url,
        kind=source.kind,
        enabled=enabled,
    )


@router.get("/plugins/store", response_model=PluginStoreOut)
def list_plugin_store(
    services: ServicesDep, refresh: bool = Query(default=False)
) -> PluginStoreOut:
    """列出所有插件源和其中的插件；不管条目里的 official，是否官方只由来源决定。"""
    return _store_snapshot(services, refresh=refresh)


@router.post("/plugins/sources", response_model=PluginSourceActionOut)
def add_plugin_source(body: PluginSourceAddIn, services: ServicesDep) -> PluginSourceActionOut:
    url = body.url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UserError("插件源地址要以 http:// 或 https:// 开头", status_code=400)
    config = services.config_store.load_config()
    if url == OFFICIAL_INDEX_URL:
        raise UserError("官方插件源已内置，不用重复添加", status_code=400)
    if any(item.url == url for item in config.plugins.custom_sources):
        raise UserError("这个插件源已经在自定义插件源里", status_code=400)
    if any(
        source.url == url and source.kind != "custom"
        for source in _cached_sources(services, config.plugins)
    ):
        raise UserError("这个插件源已在官方源或官方收录列表里", status_code=400)
    with services.http_client() as client:
        try:
            load_index(
                client,
                url,
                store_cache_path(services.data_dir, url),
                refresh=True,
            )
        except UserError as error:
            raise UserError(f"无法添加这个插件源：{error.message}", status_code=400) from None
    updated = config.plugins.model_copy(deep=True)
    updated.custom_sources.append(PluginSourceConfig(url=url))
    services.config_store.save_section("plugins", updated)
    source = SourceDef(
        id=make_source_id("custom", url),
        name=parsed.hostname or url,
        url=url,
        kind="custom",
        enabled=True,
    )
    return _action_out(source, enabled=True)


@router.patch("/plugins/sources/{source_id_value}", response_model=PluginSourceActionOut)
def toggle_plugin_source(
    source_id_value: str, body: PluginSourceToggleIn, services: ServicesDep
) -> PluginSourceActionOut:
    if source_id_value == OFFICIAL_SOURCE_ID:
        raise UserError("官方插件源不能停用", status_code=400)
    config = services.config_store.load_config()
    source = next(
        (item for item in _cached_sources(services, config.plugins) if item.id == source_id_value),
        None,
    )
    if source is None or not source.toggleable:
        raise UserError("插件源不存在", status_code=404)
    updated = config.plugins.model_copy(deep=True)
    remaining = [url for url in updated.disabled_sources if url != source.url]
    if not body.enabled:
        remaining.append(source.url)
    updated.disabled_sources = remaining
    services.config_store.save_section("plugins", updated)
    return _action_out(source, enabled=body.enabled)


@router.delete("/plugins/sources/{source_id_value}", response_model=PluginSourceActionOut)
def remove_plugin_source(source_id_value: str, services: ServicesDep) -> PluginSourceActionOut:
    if source_id_value == OFFICIAL_SOURCE_ID:
        raise UserError("官方插件源不能移除", status_code=400)
    config = services.config_store.load_config()
    custom = next(
        (
            item
            for item in config.plugins.custom_sources
            if make_source_id("custom", item.url) == source_id_value
        ),
        None,
    )
    if custom is None:
        curated = next(
            (
                item
                for item in _cached_sources(services, config.plugins)
                if item.id == source_id_value
            ),
            None,
        )
        if curated is not None and curated.kind == "curated":
            raise UserError("官方收录的社区源不能移除，可以停用", status_code=400)
        raise UserError("插件源不存在", status_code=404)
    name = custom.name.strip() or urlparse(custom.url).hostname or custom.url
    updated = config.plugins.model_copy(deep=True)
    updated.custom_sources = [
        item for item in updated.custom_sources if item.url != custom.url
    ]
    updated.disabled_sources = [url for url in updated.disabled_sources if url != custom.url]
    services.config_store.save_section("plugins", updated)
    source = SourceDef(
        id=source_id_value,
        name=name,
        url=custom.url,
        kind="custom",
        enabled=False,
    )
    # 移除源不卸载已安装的插件，只把源从列表里拿掉。
    return _action_out(source, enabled=False)


@router.post("/plugins/store/{plugin_id}/preview", response_model=PreviewOut)
def preview_store_plugin(
    plugin_id: str,
    services: ServicesDep,
    request: Request,
    source: str | None = Query(default=None),
) -> PreviewOut:
    """按插件源里的条目下载插件包，校验 sha256 后交给导入预览；安装和更新都走信任确认。"""
    config = services.config_store.load_config()
    info = services.plugins.get(plugin_id)
    with services.http_client() as client:
        official_result: IndexResult | None = None
        try:
            official_result = load_index(
                client,
                OFFICIAL_INDEX_URL,
                store_cache_path(services.data_dir, OFFICIAL_INDEX_URL),
            )
        except UserError:
            pass
        definitions = configured_sources(
            official_result.index if official_result is not None else None, config.plugins
        )
        if source is not None:
            definitions = [item for item in definitions if item.id == source]
            if not definitions:
                raise UserError("插件源不存在", status_code=404)
        found: tuple[SourceDef, StoreEntry] | None = None
        for definition in definitions:
            if not definition.enabled:
                continue
            if definition.id == OFFICIAL_SOURCE_ID:
                if official_result is None:
                    continue
                result = official_result
            else:
                try:
                    result = load_index(
                        client,
                        definition.url,
                        store_cache_path(services.data_dir, definition.url),
                    )
                except UserError:
                    continue
            entry = next(
                (item for item in result.index.plugins if item.id == plugin_id), None
            )
            if entry is not None:
                found = (definition, entry)
                break
        if found is None:
            raise UserError("插件源里没有这个插件", status_code=404)
        definition, entry = found
        if info is not None and compare_versions(entry.version, info.version) <= 0:
            raise UserError("已经是最新版本，没有可更新的内容", status_code=400)
        problem = compat_problem(entry)
        if problem is not None:
            raise UserError(problem, status_code=400)
        download_url = resolve_download(entry, definition.url)
        installer = _installer(services, request)
        upload = installer.begin_upload()
        try:
            download_to_upload(client, download_url, upload, entry.sha256)
            preview = upload.finish()
        except BaseException:
            upload.abort()
            raise
    if preview.id != entry.id:
        raise UserError("插件包里的插件 id 和索引不一致，已拒绝安装")
    if preview.version != entry.version:
        raise UserError("插件包版本和索引不一致，已拒绝安装")
    return _preview_out(preview)


@router.put("/plugins/{plugin_id}", response_model=PluginOut)
def update_plugin(
    plugin_id: str, update: PluginUpdate, services: ServicesDep, request: Request
) -> PluginOut:
    info = services.plugins.get(plugin_id)
    if info is None:
        raise UserError("插件不存在", status_code=404)
    store = services.config_store
    plugin = info.plugin
    if update.settings is not None and not isinstance(plugin, SourcePlugin | PlayerPlugin):
        raise UserError("这个插件没有可改的设置")
    if update.secrets is not None and not isinstance(plugin, SourcePlugin):
        raise UserError("这个插件没有密钥")
    if update.settings is not None:
        assert isinstance(plugin, SourcePlugin | PlayerPlugin)
        submitted = update.settings
        if isinstance(plugin, PlayerPlugin):
            submitted = {k: v for k, v in submitted.items() if k not in PLAYER_HOST_KEYS}
        try:
            values = storable(plugin.Settings.model_validate(submitted).model_dump(mode="json"))
        except ValidationError as error:
            raise UserError(f"设置不合法：{validation_problems(error)}") from None
        if isinstance(plugin, PlayerPlugin):
            kept = PLAYER_HOST_KEYS & set(values)

            def keep_host_keys(current: dict[str, Any]) -> dict[str, Any]:
                mine = {k: v for k, v in values.items() if k not in kept}
                return {**mine, **{k: current[k] for k in kept if k in current}}

            store.update_plugin_settings(plugin_id, keep_host_keys)
        else:
            store.save_plugin(plugin_id, values=values)
    if update.secrets is not None:
        assert isinstance(plugin, SourcePlugin)
        allowed = set(_secret_keys(plugin))
        unknown = sorted(set(update.secrets) - allowed)
        if unknown:
            raise UserError(f"没有这些密钥：{'、'.join(unknown)}")
        changes: dict[str, Any] = {key: value.strip() for key, value in update.secrets.items()}
        if "access_token" in changes and plugin.oauth is not None:
            # 手填的令牌没有续期信息，旧的续期令牌和到期时间不能留着去覆盖它。
            changes.update({"refresh_token": "", "expires_at": 0})
        store.update_plugin_secrets(plugin_id, changes)
    if update.enabled is not None and update.enabled != info.enabled:
        store.save_plugin(plugin_id, disabled=not update.enabled)
        _reload(services, request)
    refreshed = services.plugins.get(plugin_id)
    assert refreshed is not None
    return _out(services, refreshed)


@router.post("/plugins/{plugin_id}/hooks/{hook_id}/enable", response_model=PluginOut)
def enable_hook(plugin_id: str, hook_id: str, services: ServicesDep, request: Request) -> PluginOut:
    """重新启用被熔断或手动停用的钩子：清失败记录、从停用名单去掉并写进设置文件。"""
    info = services.plugins.get(plugin_id)
    if info is None or all(h.id != hook_id for h in info.hooks):
        raise UserError("这个插件里没有这个钩子", status_code=404)
    services.plugins.enable_hook(hook_id)
    services.config_store.save_plugin(hook_id, disabled=False)
    _reload(services, request)
    refreshed = services.plugins.get(plugin_id)
    assert refreshed is not None
    return _out(services, refreshed)


@router.put("/plugins/{plugin_id}/hooks/{hook_id}", response_model=PluginOut)
def update_hook(
    plugin_id: str, hook_id: str, update: HookUpdate, services: ServicesDep
) -> PluginOut:
    """改钩子的设置和密钥，按钩子 id 存；先全部校验，再写文件。"""
    info = services.plugins.get(plugin_id)
    hook = _hook_object(info, hook_id) if info is not None else None
    if info is None or hook is None or all(h.id != hook_id for h in info.hooks):
        raise UserError("这个插件里没有这个钩子", status_code=404)
    values: dict[str, Any] | None = None
    if update.settings is not None:
        if not hook.Settings.model_fields:
            raise UserError("这个钩子没有可改的设置")
        try:
            values = storable(hook.Settings.model_validate(update.settings).model_dump(mode="json"))
        except ValidationError as error:
            raise UserError(f"设置不合法：{validation_problems(error)}", status_code=422) from None
    changes: dict[str, Any] | None = None
    if update.secrets is not None:
        allowed = set(_secret_keys(hook))
        if not allowed:
            raise UserError("这个钩子没有密钥")
        unknown = sorted(set(update.secrets) - allowed)
        if unknown:
            raise UserError(f"没有这些密钥：{'、'.join(unknown)}")
        changes = {key: value.strip() for key, value in update.secrets.items()}
    store = services.config_store
    if values is not None:
        store.save_plugin(hook_id, values=values)
    if changes is not None:
        store.update_plugin_secrets(hook_id, changes)
    return _out(services, info)


@router.get("/plugins/{plugin_id}/oauth/login")
def oauth_login(plugin_id: str, services: ServicesDep, request: Request) -> RedirectResponse:
    plugin = _source(services, plugin_id)
    if plugin.oauth is None:
        raise UserError(f"{plugin.name} 不需要登录")
    values = services.config_store.load_secrets().sources.get(plugin.id, {})
    client_id, client_secret = client_values(plugin, values)
    if not client_id or not client_secret:
        raise UserError(f"先在设置页填 {plugin.name} 的 App ID 和 App Secret")
    redirect_uri = str(request.url_for("oauth_callback", plugin_id=plugin_id))
    state = _states.issue(plugin_id, redirect_uri)
    return RedirectResponse(authorize_url(plugin, client_id, redirect_uri, state))


def _back(plugin_id: str, reason: str | None = None) -> RedirectResponse:
    """授权页跳回来时浏览器是整页导航，失败也跳回设置页，由页面显示原因。"""
    query = {"plugin": plugin_id, "login": "ok" if reason is None else "failed"}
    if reason is not None:
        query["reason"] = reason
    return RedirectResponse(f"/settings?{urlencode(query)}")


@router.get("/plugins/{plugin_id}/oauth/callback", name="oauth_callback")
def oauth_callback(
    plugin_id: str,
    services: ServicesDep,
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
) -> RedirectResponse:
    plugin = _source(services, plugin_id)
    redirect_uri = _states.take(plugin_id, state)
    if redirect_uri is None:
        return _back(plugin_id, "登录已过期，请重新点登录")
    if error or not code:
        return _back(plugin_id, "在授权页取消了授权" if error else "授权页没有返回授权码")
    with open_host(services, plugin, _log_plugin_message) as host:
        try:
            exchange_code(host, code, redirect_uri)
        except SourceError as failure:
            return _back(plugin_id, f"换取令牌失败：{failure.message}")
    return _back(plugin_id)


@router.get("/plugins/{plugin_id}/account", response_model=AccountOut)
def plugin_account(plugin_id: str, services: ServicesDep) -> AccountOut:
    plugin = _source(services, plugin_id)
    with open_host(services, plugin, _log_plugin_message) as host:
        try:
            return AccountOut(account=plugin.account(host))
        except SourceAuthError:
            return AccountOut(error="令牌已失效，请重新登录")
        except SourceError as failure:
            return AccountOut(error=failure.message)


@router.delete("/plugins/{plugin_id}/oauth", response_model=PluginOut)
def oauth_logout(plugin_id: str, services: ServicesDep) -> PluginOut:
    plugin = _source(services, plugin_id)
    services.config_store.update_plugin_secrets(
        plugin.id, {"access_token": "", "refresh_token": "", "expires_at": 0}
    )
    info = services.plugins.get(plugin_id)
    assert info is not None
    return _out(services, info)
