"""插件商店：索引解析、多插件源、缓存、安装/更新预览和源管理。"""

import hashlib
import io
import json
import zipfile
from pathlib import Path

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mortis.api.app import create_app
from mortis.config.models import PluginsConfig
from mortis.errors import UserError
from mortis.plugins import store
from mortis.plugins.packaging import Limits, PluginInstaller
from mortis.plugins.registry import PluginRegistry
from mortis.services import KeyedLocks
from mortis.settings import Settings

LOCAL = "http://127.0.0.1"
OFFICIAL = store.OFFICIAL_INDEX_URL
CURATED_URL = "http://community.test/index.json"
CUSTOM_URL = "http://custom.test/index.json"
PID = "me.hello"
SHA = "a" * 64

CODE = """
from mortis.plugin_api import Hit, SourcePlugin


class Src(SourcePlugin):
    id = "{pid}"
    name = "来源"
    data_type = "movie"
    provider = "me"

    def search(self, host, title):
        return [Hit(external_id="1", title=title)]

    def fetch(self, host, external_id):
        return {{}}

    def candidates(self, raw):
        return {{}}


PLUGIN = Src()
"""

TOML = """id = "{pid}"
name = "示例"
version = "{version}"

[mortis]
api_version = 1
"""


def make_zip(pid: str = PID, version: str = "2.0", toml: str | None = None) -> bytes:
    files = {
        "plugin.toml": (toml or TOML.format(pid=pid, version=version)).encode(),
        "__init__.py": CODE.format(pid=pid).encode(),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def entry(version: str = "2.0", **changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "id": PID,
        "name": "示例",
        "summary": "测试用来源",
        "author": "我",
        "version": version,
        "api_version": 1,
        "min_mortis_version": None,
        "official": False,
        "download": f"dist/{PID}-{version}.zip",
        "sha256": SHA,
        "changelog": "修复问题",
    }
    value.update(changes)
    return value


def index_text(
    *entries: dict[str, object],
    schema: int = 1,
    community_sources: list[dict[str, str]] | None = None,
) -> str:
    payload: dict[str, object] = {"schema": schema, "plugins": list(entries)}
    if community_sources is not None:
        payload["community_sources"] = community_sources
    return json.dumps(payload, ensure_ascii=False)


def install_fixture(data_dir: Path, version: str = "1.0", pid: str = PID) -> None:
    folder = data_dir / "plugins" / pid
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.toml").write_text(
        TOML.format(pid=pid, version=version), encoding="utf-8"
    )
    (folder / "__init__.py").write_text(CODE.format(pid=pid), encoding="utf-8")


def make_app(data_dir: Path, handler):  # noqa: ANN001, ANN202
    return create_app(
        Settings(data_dir=data_dir),
        http_transport=httpx.MockTransport(handler),
        start_worker=False,
    )


def route_handler(
    *,
    official: str | None = None,
    curated: str | None = None,
    custom: str | None = None,
    packages: dict[str, bytes] | None = None,
):  # noqa: ANN202
    packages = packages or {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == OFFICIAL and official is not None:
            return httpx.Response(200, text=official)
        if url == CURATED_URL and curated is not None:
            return httpx.Response(200, text=curated)
        if url == CUSTOM_URL and custom is not None:
            return httpx.Response(200, text=custom)
        for suffix, package in packages.items():
            if url.endswith(suffix):
                return httpx.Response(200, content=package)
        if url == OFFICIAL or url in (CURATED_URL, CUSTOM_URL):
            return httpx.Response(503)
        return httpx.Response(404)

    return handler


def test_parse_valid_index_schema_1_and_resolve_relative_download() -> None:
    parsed = store.parse_index(index_text(entry()))
    assert [item.id for item in parsed.plugins] == [PID]
    assert store.resolve_download(parsed.plugins[0], "http://index.test/index.json") == (
        f"http://index.test/dist/{PID}-2.0.zip"
    )


def test_parse_schema_2_community_sources_and_rejects_bad_values() -> None:
    parsed = store.parse_index(
        index_text(
            entry(),
            schema=2,
            community_sources=[{"name": "阿马迪斯的插件", "url": CURATED_URL, "author": "a"}],
        )
    )
    assert [item.name for item in parsed.community_sources] == ["阿马迪斯的插件"]
    assert parsed.community_sources[0].url == CURATED_URL
    # schema 1 不认远程塞进去的社区目录。
    old = store.parse_index(
        index_text(entry(), schema=1, community_sources=[{"name": "x", "url": CURATED_URL}])
    )
    assert old.community_sources == []
    with pytest.raises(UserError, match="名称"):
        store.parse_index(
            index_text(entry(), schema=2, community_sources=[{"name": "", "url": CURATED_URL}])
        )
    with pytest.raises(UserError, match="http/https"):
        store.parse_index(
            index_text(
                entry(), schema=2, community_sources=[{"name": "x", "url": "ftp://x/index.json"}]
            )
        )
    with pytest.raises(UserError, match="重复"):
        store.parse_index(
            index_text(
                entry(),
                schema=2,
                community_sources=[
                    {"name": "x", "url": CURATED_URL},
                    {"name": "y", "url": CURATED_URL},
                ],
            )
        )


def test_parse_index_rejects_bad_schema_missing_field_and_bad_hash() -> None:
    with pytest.raises(UserError, match="schema"):
        store.parse_index(json.dumps({"schema": 3, "plugins": []}))
    with pytest.raises(UserError, match="不是有效的 JSON"):
        store.parse_index("{")
    bad = entry()
    del bad["version"]
    with pytest.raises(UserError, match="version"):
        store.parse_index(index_text(bad))
    with pytest.raises(UserError, match="sha256"):
        store.parse_index(index_text(entry(sha256="abc")))
    with pytest.raises(UserError, match="命名空间"):
        store.parse_index(index_text(entry(id="hello")))
    with pytest.raises(UserError, match="重复"):
        store.parse_index(index_text(entry(), entry()))


def test_compat_problem_explains_new_host_and_old_plugin() -> None:
    newer = store.parse_index(index_text(entry(api_version=99))).plugins[0]
    assert "需要新版莫提斯" in (store.compat_problem(newer, current_version="0.2.10") or "")
    older = store.parse_index(index_text(entry(api_version=0))).plugins[0]
    assert "插件太旧" in (store.compat_problem(older, current_version="0.2.10") or "")
    needs = store.parse_index(index_text(entry(min_mortis_version="9.0"))).plugins[0]
    assert "需要新版莫提斯" in (store.compat_problem(needs, current_version="0.2.10") or "")
    fine = store.parse_index(index_text(entry(min_mortis_version="0.1.0"))).plugins[0]
    assert store.compat_problem(fine, current_version="0.2.10") is None


def test_load_index_cache_ttl_refresh_and_fallback(tmp_path: Path) -> None:
    calls: list[str] = []
    fail = False

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if fail:
            return httpx.Response(503)
        return httpx.Response(200, text=index_text(entry()))

    path = store.cache_path(tmp_path, "http://index.test/index.json")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = store.load_index(client, "http://index.test/index.json", path, now=1000.0)
        assert not first.from_cache and first.warning is None
        second = store.load_index(
            client, "http://index.test/index.json", path, now=1100.0
        )
        assert second.from_cache and len(calls) == 1
        refreshed = store.load_index(
            client, "http://index.test/index.json", path, now=1200.0, refresh=True
        )
        assert not refreshed.from_cache and len(calls) == 2
        fail = True
        stale = store.load_index(client, "http://index.test/index.json", path, now=5000.0)
        assert stale.from_cache and stale.warning and "上次缓存" in stale.warning
        assert [item.id for item in stale.index.plugins] == [PID]
        cached = store.read_cached_index(path, "http://index.test/index.json")
        assert cached is not None and [item.id for item in cached.index.plugins] == [PID]


def test_store_fresh_install_uses_built_in_official_source(tmp_path: Path) -> None:
    data = tmp_path / "data"
    handler = route_handler(official=index_text(entry(version="2.0")))
    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.get("/api/plugins/store")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["synced_at"] is not None
        source = body["sources"][0]
        assert source["kind"] == "official" and source["enabled"] is True
        assert source["url"] == OFFICIAL and source["removable"] is False
        assert source["toggleable"] is False
        assert source["plugin_count"] == 1
        plugin = source["plugins"][0]
        assert plugin["official"] is True
        assert plugin["installed"] is False and plugin["installed_version"] is None
        assert plugin["update_available"] is False
        assert client.get("/api/plugins").json() == []


def test_store_lists_curated_and_custom_and_forces_community_untrusted(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    install_fixture(data, "1.0")
    (data / "config.toml").write_text(
        f'[plugins]\n'
        f'disabled = []\n'
        f'disabled_sources = []\n'
        f'[[plugins.custom_sources]]\nurl = "{CUSTOM_URL}"\nname = "我的源"\n',
        encoding="utf-8",
    )
    official_index = index_text(
        entry(version="2.0"),
        schema=2,
        community_sources=[{"name": "社区源", "url": CURATED_URL}],
    )
    curated_index = index_text(
        entry(id="me.community", version="1.0", official=True),
        schema=2,
    )
    custom_index = index_text(entry(id="me.custom", version="1.0", official=True))
    app = make_app(
        data,
        route_handler(official=official_index, curated=curated_index, custom=custom_index),
    )
    with TestClient(app, base_url=LOCAL) as client:
        body = client.get("/api/plugins/store").json()
    kinds = [source["kind"] for source in body["sources"]]
    assert kinds == ["official", "curated", "custom"]
    official = body["sources"][0]
    hello = official["plugins"][0]
    assert hello["installed"] is True and hello["installed_version"] == "1.0"
    assert hello["version"] == "2.0" and hello["update_available"] is True
    curated = body["sources"][1]
    assert curated["name"] == "社区源"
    assert curated["removable"] is False and curated["toggleable"] is True
    # 远程索引自称 official 也不能当官方。
    assert curated["plugins"][0]["official"] is False
    custom = body["sources"][2]
    assert custom["name"] == "我的源"
    assert custom["removable"] is True and custom["toggleable"] is True
    assert custom["plugins"][0]["official"] is False


def test_source_failure_is_isolated(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / "config.toml").write_text(
        f'[[plugins.custom_sources]]\nurl = "{CUSTOM_URL}"\nname = "我的源"\n',
        encoding="utf-8",
    )
    app = make_app(data, route_handler(custom=index_text(entry())))
    with TestClient(app, base_url=LOCAL) as client:
        body = client.get("/api/plugins/store").json()
    official, custom = body["sources"]
    assert official["error"] is not None and official["plugins"] == []
    assert custom["error"] is None and custom["plugin_count"] == 1


def test_manage_sources_add_toggle_remove_and_validation(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data)
    official_index = index_text(
        entry(),
        schema=2,
        community_sources=[{"name": "社区源", "url": CURATED_URL}],
    )
    curated_index = index_text(entry(id="me.community", version="1.0"))
    custom_index = index_text(entry(id="me.custom", version="1.0"))
    app = make_app(
        data,
        route_handler(official=official_index, curated=curated_index, custom=custom_index),
    )
    with TestClient(app, base_url=LOCAL) as client:
        assert client.get("/api/plugins/store").status_code == 200
        # 添加自定义源会先拉取校验 index.json。
        added = client.post("/api/plugins/sources", json={"url": CUSTOM_URL})
        assert added.status_code == 200, added.text
        added_body = added.json()
        assert added_body["kind"] == "custom" and added_body["enabled"] is True
        custom_id = added_body["id"]
        assert client.post("/api/plugins/sources", json={"url": CUSTOM_URL}).status_code == 400
        assert client.post("/api/plugins/sources", json={"url": OFFICIAL}).status_code == 400
        assert (
            client.post("/api/plugins/sources", json={"url": "ftp://bad/index.json"}).status_code
            == 400
        )

        body = client.get("/api/plugins/store").json()
        custom = next(source for source in body["sources"] if source["kind"] == "custom")
        assert custom["plugin_count"] == 1
        curated = next(source for source in body["sources"] if source["kind"] == "curated")

        # 停用再启用自定义源，缓存里的插件数还在。
        off = client.patch(f"/api/plugins/sources/{custom_id}", json={"enabled": False})
        assert off.status_code == 200 and off.json()["enabled"] is False
        body = client.get("/api/plugins/store").json()
        custom = next(source for source in body["sources"] if source["kind"] == "custom")
        assert custom["enabled"] is False and custom["plugins"] == []
        assert custom["plugin_count"] == 1
        on = client.patch(f"/api/plugins/sources/{custom_id}", json={"enabled": True})
        assert on.status_code == 200 and on.json()["enabled"] is True

        # 官方源不能停用/移除，官方收录的社区源不能移除但可以停用。
        assert (
            client.patch("/api/plugins/sources/official", json={"enabled": False}).status_code
            == 400
        )
        assert client.delete("/api/plugins/sources/official").status_code == 400
        assert (
            client.patch(
                f"/api/plugins/sources/{curated['id']}", json={"enabled": False}
            ).status_code
            == 200
        )
        assert client.delete(f"/api/plugins/sources/{curated['id']}").status_code == 400

        # 移除自定义源不卸载已安装插件。
        removed = client.delete(f"/api/plugins/sources/{custom_id}")
        assert removed.status_code == 200, removed.text
        assert client.get("/api/plugins").json()
        body = client.get("/api/plugins/store").json()
        assert all(source["kind"] != "custom" for source in body["sources"])


def test_add_source_rejects_unreachable_or_bad_index(tmp_path: Path) -> None:
    data = tmp_path / "data"
    app = make_app(data, route_handler(custom="not-json"))
    with TestClient(app, base_url=LOCAL) as client:
        bad = client.post("/api/plugins/sources", json={"url": CUSTOM_URL})
        assert bad.status_code == 400 and "无法添加" in bad.text
        missing = client.post(
            "/api/plugins/sources", json={"url": "http://missing.test/index.json"}
        )
        assert missing.status_code == 400
    assert not (data / "config.toml").exists()


def test_preview_install_from_store_downloads_verifies_and_confirms(tmp_path: Path) -> None:
    data = tmp_path / "data"
    package = make_zip(version="2.0")
    digest = hashlib.sha256(package).hexdigest()
    handler = route_handler(
        official=index_text(entry(version="2.0", sha256=digest)),
        packages={f"/dist/{PID}-2.0.zip": package},
    )
    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.post(
            f"/api/plugins/store/{PID}/preview?source=official"
        )
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["id"] == PID and preview["version"] == "2.0"
        assert preview["existing"] is None
        done = client.post(
            "/api/plugins/import/confirm",
            json={"token": preview["token"], "trust": True},
        )
        assert done.status_code == 200, done.text
        assert done.json()["replaced"] is False
        installed = client.get("/api/plugins").json()
        assert next(item for item in installed if item["id"] == PID)["version"] == "2.0"
        assert 'version = "2.0"' in (data / "plugins" / PID / "plugin.toml").read_text(
            encoding="utf-8"
        )


def test_preview_update_downloads_verifies_and_confirms(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data, "1.0")
    package = make_zip(version="2.0")
    digest = hashlib.sha256(package).hexdigest()
    handler = route_handler(
        official=index_text(entry(version="2.0", sha256=digest)),
        packages={f"/dist/{PID}-2.0.zip": package},
    )
    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.post(f"/api/plugins/store/{PID}/preview?source=official")
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["existing"]["version"] == "1.0"
        assert preview["needs_restart"] is True
        done = client.post(
            "/api/plugins/import/confirm",
            json={"token": preview["token"], "trust": True},
        )
        assert done.status_code == 200, done.text
        assert done.json()["replaced"] is True and done.json()["needs_restart"] is True
    assert 'version = "2.0"' in (data / "plugins" / PID / "plugin.toml").read_text(
        encoding="utf-8"
    )


def test_preview_rejects_bad_sha_and_keeps_old_plugin(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data, "1.0")
    package = make_zip(version="2.0")
    handler = route_handler(
        official=index_text(entry(version="2.0", sha256="b" * 64)),
        packages={f"/dist/{PID}-2.0.zip": package},
    )
    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.post(f"/api/plugins/store/{PID}/preview?source=official")
        assert response.status_code == 422
        assert "SHA-256" in response.text
        installed = client.get("/api/plugins").json()
        assert next(item for item in installed if item["id"] == PID)["version"] == "1.0"


def test_preview_rejects_id_or_version_mismatch(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data, "1.0")
    package = make_zip(version="2.0")
    digest = hashlib.sha256(package).hexdigest()
    handler = route_handler(
        official=index_text(entry(version="2.1", sha256=digest)),
        packages={f"/dist/{PID}-2.1.zip": package},
    )
    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.post(f"/api/plugins/store/{PID}/preview?source=official")
        assert response.status_code == 422
        assert "版本" in response.text
        assert 'version = "1.0"' in (data / "plugins" / PID / "plugin.toml").read_text(
            encoding="utf-8"
        )


def test_preview_refuses_latest_incompatible_and_missing(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data, "2.0")
    handler = route_handler(
        official=index_text(
            entry(version="2.0"),
            entry(id="me.missing", version="2.0"),
            entry(id="me.future", version="3.0", min_mortis_version="99.0"),
        )
    )
    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        latest = client.post(f"/api/plugins/store/{PID}/preview?source=official")
        assert latest.status_code == 400 and "最新版本" in latest.text
        missing = client.post("/api/plugins/store/me.nope/preview?source=official")
        assert missing.status_code == 404
        future = client.post("/api/plugins/store/me.future/preview?source=official")
        assert future.status_code == 400 and "需要新版莫提斯" in future.text
        bad_source = client.post(f"/api/plugins/store/{PID}/preview?source=nope")
        assert bad_source.status_code == 404


def test_preview_compatible_reported_in_store(tmp_path: Path) -> None:
    data = tmp_path / "data"
    handler = route_handler(
        official=index_text(
            entry(id="me.future", version="1.0", min_mortis_version="99.0"),
        )
    )
    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        plugin = client.get("/api/plugins/store").json()["sources"][0]["plugins"][0]
        assert plugin["compatible"] is False
        assert "需要新版莫提斯" in (plugin["reason"] or "")


def test_download_to_upload_respects_zip_limit(tmp_path: Path) -> None:
    package = make_zip(version="2.0") + b"0" * 100
    user_dir = tmp_path / "data" / "plugins"
    registry = PluginRegistry()
    installer = PluginInstaller(
        user_dir, registry, KeyedLocks(), lambda: None, limits=Limits(max_zip_bytes=10)
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=package)

    upload = installer.begin_upload()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UserError, match="压缩包太大"):
            store.download_to_upload(client, "http://index.test/a.zip", upload, SHA)
    assert not upload.path.exists()


def test_plugins_config_validates_sources() -> None:
    with pytest.raises(ValidationError):
        PluginsConfig(custom_sources=[{"url": "ftp://example.com/index.json"}])
    with pytest.raises(ValidationError):
        PluginsConfig(
            custom_sources=[
                {"url": "http://a.test/index.json"},
                {"url": "http://a.test/index.json"},
            ]
        )
    with pytest.raises(ValidationError):
        PluginsConfig(disabled_sources=["not-a-url"])
    config = PluginsConfig(
        custom_sources=[{"url": "  http://a.test/index.json ", "name": " 我的源 "}],
        disabled_sources=["http://a.test/index.json", "http://a.test/index.json"],
    )
    assert config.custom_sources[0].url == "http://a.test/index.json"
    assert config.custom_sources[0].name == "我的源"
    assert config.disabled_sources == ["http://a.test/index.json"]