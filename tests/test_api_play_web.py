from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mortis.api.app import create_app
from mortis.config.models import PlaybackConfig
from mortis.config.store import ConfigStore
from mortis.db.models import Item, MediaFile, utc_now
from mortis.settings import Settings
from tests.fakes import FakeLauncher, write_system_player

LOCAL = "http://127.0.0.1"

WEB_PLAYER = """
from mortis.plugin_api import PlayerPlugin, StreamPlan


class Web(PlayerPlugin):
    id = "web_player"
    name = "网页播放器"
    stream_kinds = ("direct", "remux")

    def play(self, host, path):
        raise AssertionError("不该调用 play")

    def stream(self, host, path):
        if path.lower().endswith((".mp4", ".webm")):
            return StreamPlan(mode="direct")
        return StreamPlan(mode="remux", note="换成 MP4 容器，画面不变")


PLUGIN = Web()
"""


def _plugin(data: Path, plugin_id: str, name: str, code: str) -> None:
    folder = data / "plugins" / plugin_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.toml").write_text(
        f'id = "{plugin_id}"\nname = "{name}"\nversion = "1.0"\n'
        "[mortis]\napi_version = 1\n",
        encoding="utf-8",
    )
    (folder / "__init__.py").write_text(code, encoding="utf-8")


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    _plugin(data, "web_player", "网页播放器", WEB_PLAYER)
    write_system_player(data / "plugins")
    store = ConfigStore(data)
    store.save_section("playback", PlaybackConfig(web_player="web_player"))
    return data


@pytest.fixture
def app(data_dir: Path) -> FastAPI:
    return create_app(Settings(data_dir=data_dir), start_worker=False, launcher=FakeLauncher())


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url=LOCAL) as opened:
        yield opened


def _library(client: TestClient, tmp_path: Path) -> int:
    root = tmp_path / "电影库"
    root.mkdir(exist_ok=True)
    return client.post(
        "/api/libraries", json={"name": "电影", "data_type_id": "movie", "paths": [str(root)]}
    ).json()["id"]


def _movie_with_video(
    app: FastAPI, library_id: int, path: Path, content: bytes = b"0123456789"
) -> tuple[int, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    with app.state.session_factory() as session:
        now = utc_now()
        item = Item(
            library_id=library_id,
            data_type_id="movie",
            kind="work",
            title="电影",
            created_at=now,
            updated_at=now,
        )
        session.add(item)
        session.flush()
        media = MediaFile(
            library_id=library_id,
            item_id=item.id,
            path=str(path),
            file_kind="video",
            size=len(content),
            created_at=now,
            updated_at=now,
        )
        session.add(media)
        session.commit()
        return item.id, media.id


def test_direct_play_returns_session_and_streams_ranges(
    app: FastAPI, client: TestClient, tmp_path: Path
) -> None:
    library = _library(client, tmp_path)
    item_id, _ = _movie_with_video(app, library, tmp_path / "电影库" / "a.mp4")
    response = client.post(f"/api/items/{item_id}/play-web", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "direct" and body["state"] == "ready"
    assert body["player"] == "web_player" and body["player_name"] == "网页播放器"

    full = client.get(body["url"])
    assert full.status_code == 200 and full.content == b"0123456789"
    assert full.headers["accept-ranges"] == "bytes"

    part = client.get(body["url"], headers={"Range": "bytes=2-5"})
    assert part.status_code == 206
    assert part.content == b"2345"
    assert part.headers["content-range"] == "bytes 2-5/10"

    beyond = client.get(body["url"], headers={"Range": "bytes=99-120"})
    assert beyond.status_code == 416


def test_closing_session_removes_it(app: FastAPI, client: TestClient, tmp_path: Path) -> None:
    library = _library(client, tmp_path)
    item_id, _ = _movie_with_video(app, library, tmp_path / "电影库" / "a.mp4")
    sid = client.post(f"/api/items/{item_id}/play-web", json={}).json()["session_id"]
    assert client.get(f"/api/playback/sessions/{sid}").status_code == 200
    assert client.delete(f"/api/playback/sessions/{sid}").status_code == 204
    assert client.get(f"/api/playback/sessions/{sid}").status_code == 404


def test_remux_without_ffmpeg_says_why(
    app: FastAPI, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mortis.playback.ffmpeg.shutil.which", lambda _: None)
    library = _library(client, tmp_path)
    item_id, _ = _movie_with_video(app, library, tmp_path / "电影库" / "a.mkv")
    body = client.post(f"/api/items/{item_id}/play-web", json={}).json()
    assert body["mode"] == "remux"
    status = client.get(f"/api/playback/sessions/{body['session_id']}").json()
    assert status["state"] == "failed"
    assert "ffmpeg" in status["error"]


def test_several_videos_return_candidates(app: FastAPI, client: TestClient, tmp_path: Path) -> None:
    library = _library(client, tmp_path)
    item_id, _ = _movie_with_video(app, library, tmp_path / "电影库" / "a.mp4")
    with app.state.session_factory() as session:
        now = utc_now()
        session.add(
            MediaFile(
                library_id=library,
                item_id=item_id,
                path=str(tmp_path / "电影库" / "b.mp4"),
                file_kind="video",
                size=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    response = client.post(f"/api/items/{item_id}/play-web", json={})
    assert response.status_code == 409
    assert len(response.json()["candidates"]) == 2


def test_no_web_player_configured_returns_error(
    app: FastAPI, client: TestClient, tmp_path: Path, data_dir: Path
) -> None:
    ConfigStore(data_dir).save_section("playback", PlaybackConfig(web_player=""))
    library = _library(client, tmp_path)
    item_id, _ = _movie_with_video(app, library, tmp_path / "电影库" / "a.mp4")
    response = client.post(f"/api/items/{item_id}/play-web", json={})
    assert response.status_code == 503
    assert "网页播放插件" in response.json()["detail"]


def test_ffmpeg_endpoint_reports_missing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mortis.playback.ffmpeg.shutil.which", lambda _: None)
    body = client.get("/api/playback/ffmpeg").json()
    assert body["found"] is False and body["path"] is None


def test_settings_playback_validates_web_player(client: TestClient) -> None:
    missing = client.put("/api/settings/playback", json={"web_player": "unknown_player"})
    assert missing.status_code == 400
    assert "没有网页播放插件" in missing.json()["detail"]

    not_web = client.put("/api/settings/playback", json={"web_player": "system_player"})
    assert not_web.status_code == 400
    assert "不支持网页播放" in not_web.json()["detail"]

    ok = client.put("/api/settings/playback", json={"web_player": "web_player"})
    assert ok.status_code == 200
    assert ok.json()["playback"]["web_player"] == "web_player"


def test_invalid_segment_name_rejected(app: FastAPI, client: TestClient, tmp_path: Path) -> None:
    library = _library(client, tmp_path)
    item_id, _ = _movie_with_video(app, library, tmp_path / "电影库" / "a.mp4")
    sid = client.post(f"/api/items/{item_id}/play-web", json={}).json()["session_id"]
    assert client.get(f"/api/playback/sessions/{sid}/other.txt").status_code == 404
    assert client.get(f"/api/playback/sessions/{sid}/seg_bad.m4s").status_code == 404


def test_local_play_skips_web_only_player_when_auto_selecting(
    app: FastAPI, client: TestClient, tmp_path: Path
) -> None:
    library = _library(client, tmp_path)
    item_id, _ = _movie_with_video(app, library, tmp_path / "电影库" / "a.mp4")
    response = client.post(f"/api/items/{item_id}/play", json={})
    assert response.status_code == 200
    assert response.json()["player"] == "system_player"
