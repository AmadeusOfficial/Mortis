"""插件索引：解析、缓存、兼容性、检查更新和下载校验后覆盖预览。"""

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
INDEX_URL = "http://index.test/index.json"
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
        "official": True,
        "download": f"dist/{PID}-{version}.zip",
        "sha256": SHA,
        "changelog": "修复问题",
    }
    value.update(changes)
    return value


def index_text(*entries: dict[str, object]) -> str:
    return json.dumps({"schema": 1, "plugins": list(entries)}, ensure_ascii=False)


def install_fixture(data_dir: Path, version: str = "1.0") -> None:
    folder = data_dir / "plugins" / PID
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.toml").write_text(TOML.format(pid=PID, version=version), encoding="utf-8")
    (folder / "__init__.py").write_text(CODE.format(pid=PID), encoding="utf-8")


def make_app(data_dir: Path, handler):  # noqa: ANN001, ANN202
    return create_app(
        Settings(data_dir=data_dir),
        http_transport=httpx.MockTransport(handler),
        start_worker=False,
    )


def test_parse_valid_index_and_resolve_relative_download() -> None:
    parsed = store.parse_index(index_text(entry()))
    assert [item.id for item in parsed.plugins] == [PID]
    assert store.resolve_download(parsed.plugins[0], INDEX_URL) == (
        f"http://index.test/dist/{PID}-2.0.zip"
    )


def test_parse_index_rejects_bad_schema_missing_field_and_bad_hash() -> None:
    with pytest.raises(UserError, match="schema"):
        store.parse_index(json.dumps({"schema": 2, "plugins": []}))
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


def test_load_index_cache_ttl_and_fallback(tmp_path: Path) -> None:
    calls: list[str] = []
    fail = False

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if fail:
            return httpx.Response(503)
        return httpx.Response(200, text=index_text(entry()))

    path = store.cache_path(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = store.load_index(client, INDEX_URL, path, now=1000.0)
        assert not first.from_cache and first.warning is None
        second = store.load_index(client, INDEX_URL, path, now=1100.0)
        assert second.from_cache and len(calls) == 1
        fail = True
        stale = store.load_index(client, INDEX_URL, path, now=5000.0)
        assert stale.from_cache and stale.warning and "上次缓存" in stale.warning
        assert [item.id for item in stale.index.plugins] == [PID]


def test_updates_without_index_url_returns_hint(tmp_path: Path) -> None:
    app = make_app(tmp_path / "data", lambda request: httpx.Response(404))
    with TestClient(app, base_url=LOCAL) as client:
        response = client.get("/api/plugins/updates")
    assert response.status_code == 200
    body = response.json()
    assert body["plugins"] == [] and body["warning"]


def test_updates_lists_installed_version_and_available_update(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data)
    config = data / "config.toml"
    config.write_text(f'[plugins]\nindex_url = "{INDEX_URL}"\n', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == INDEX_URL
        return httpx.Response(200, text=index_text(entry(), entry(id="me.other", version="1.0")))

    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.get("/api/plugins/updates")
    assert response.status_code == 200, response.text
    body = response.json()
    hello = next(item for item in body["plugins"] if item["id"] == PID)
    assert hello["installed"] is True and hello["installed_version"] == "1.0"
    assert hello["version"] == "2.0" and hello["update_available"] is True
    assert hello["compatible"] is True and hello["reason"] is None
    other = next(item for item in body["plugins"] if item["id"] == "me.other")
    assert other["installed"] is False and other["update_available"] is False


def test_preview_update_downloads_verifies_and_confirms(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data, "1.0")
    package = make_zip(version="2.0")
    digest = hashlib.sha256(package).hexdigest()
    config = data / "config.toml"
    config.write_text(f'[plugins]\nindex_url = "{INDEX_URL}"\n', encoding="utf-8")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url) == INDEX_URL:
            return httpx.Response(200, text=index_text(entry(version="2.0", sha256=digest)))
        if str(request.url) == f"http://index.test/dist/{PID}-2.0.zip":
            return httpx.Response(200, content=package)
        return httpx.Response(404)

    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.post(f"/api/plugins/updates/{PID}/preview")
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["id"] == PID and preview["version"] == "2.0"
        assert preview["existing"]["version"] == "1.0"
        assert preview["needs_restart"] is True
        done = client.post(
            "/api/plugins/import/confirm",
            json={"token": preview["token"], "trust": True},
        )
        assert done.status_code == 200, done.text
        assert done.json()["replaced"] is True and done.json()["needs_restart"] is True
    assert 'version = "2.0"' in (data / "plugins" / PID / "plugin.toml").read_text(encoding="utf-8")
    assert f"http://index.test/dist/{PID}-2.0.zip" in calls


def test_preview_update_rejects_bad_sha_and_keeps_old_plugin(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data, "1.0")
    package = make_zip(version="2.0")
    config = data / "config.toml"
    config.write_text(f'[plugins]\nindex_url = "{INDEX_URL}"\n', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == INDEX_URL:
            return httpx.Response(200, text=index_text(entry(version="2.0", sha256="b" * 64)))
        return httpx.Response(200, content=package)

    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.post(f"/api/plugins/updates/{PID}/preview")
        assert response.status_code == 422
        assert "SHA-256" in response.text
        installed = client.get("/api/plugins").json()
        assert next(item for item in installed if item["id"] == PID)["version"] == "1.0"


def test_preview_update_rejects_id_or_version_mismatch(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data, "1.0")
    package = make_zip(version="2.0")
    digest = hashlib.sha256(package).hexdigest()
    config = data / "config.toml"
    config.write_text(f'[plugins]\nindex_url = "{INDEX_URL}"\n', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == INDEX_URL:
            return httpx.Response(200, text=index_text(entry(version="2.1", sha256=digest)))
        return httpx.Response(200, content=package)

    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        response = client.post(f"/api/plugins/updates/{PID}/preview")
        assert response.status_code == 422
        assert "版本" in response.text
        assert 'version = "1.0"' in (data / "plugins" / PID / "plugin.toml").read_text(
            encoding="utf-8"
        )


def test_preview_update_refuses_not_installed_latest_and_incompatible(tmp_path: Path) -> None:
    data = tmp_path / "data"
    install_fixture(data, "2.0")
    config = data / "config.toml"
    config.write_text(f'[plugins]\nindex_url = "{INDEX_URL}"\n', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == INDEX_URL:
            return httpx.Response(
                200,
                text=index_text(
                    entry(version="2.0"),
                    entry(id="me.missing", version="2.0"),
                    entry(id="me.future", version="2.0", min_mortis_version="99.0"),
                ),
            )
        return httpx.Response(404)

    app = make_app(data, handler)
    with TestClient(app, base_url=LOCAL) as client:
        latest = client.post(f"/api/plugins/updates/{PID}/preview")
        assert latest.status_code == 400 and "最新版本" in latest.text
        missing = client.post("/api/plugins/updates/me.missing/preview")
        assert missing.status_code == 400 and "已经安装" in missing.text
        future = client.post("/api/plugins/updates/me.future/preview")
        assert future.status_code == 400 and "已经安装" in future.text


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


def test_plugins_config_rejects_bad_index_url() -> None:
    with pytest.raises(ValidationError):
        PluginsConfig(index_url="ftp://example.com/index.json")
    assert PluginsConfig(index_url="  http://example.com/index.json ").index_url == (
        "http://example.com/index.json"
    )