import sys
import time
from pathlib import Path

import pytest

from mortis.config.store import ConfigStore
from mortis.playback.ffmpeg import Ffmpeg
from mortis.playback.sessions import IDLE_SECONDS, MAX_SESSIONS, PlaybackSessions
from mortis.plugin_api import StreamPlan

FAKE = Path(__file__).parent / "fixtures" / "fake_ffmpeg.py"


@pytest.fixture
def store(tmp_path: Path) -> ConfigStore:
    """设置文件，`playback.ffmpeg` 留空；测试靠 tool_factory 注入假的 ffmpeg。"""
    return ConfigStore(tmp_path / "data")


def _sessions(tmp_path: Path, store: ConfigStore, tool: Ffmpeg | None) -> PlaybackSessions:
    return PlaybackSessions(tmp_path / "cache", store, tool_factory=lambda _configured: tool)


def _media(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.write_bytes(b"not really a video")
    return path


def test_direct_session_is_ready_at_once(tmp_path: Path, store: ConfigStore) -> None:
    sessions = _sessions(tmp_path, store, None)
    media = _media(tmp_path, "电影.mp4")
    session = sessions.open(
        item_id=1, file_id=2, path=str(media), player_id="web", plan=StreamPlan(mode="direct")
    )
    assert session.state == "ready" and session.mode == "direct"
    assert session.folder is None
    assert sessions.get(session.id) is session


def test_remux_session_is_ready_immediately_with_duration(
    tmp_path: Path, store: ConfigStore
) -> None:
    tool = Ffmpeg(sys.executable, (str(FAKE),), "fake")
    sessions = _sessions(tmp_path, store, tool)
    session = sessions.open(
        item_id=1,
        file_id=2,
        path=str(_media(tmp_path, "电影.mkv")),
        player_id="web",
        plan=StreamPlan(mode="remux"),
    )
    assert session.state == "ready", session.error
    assert session.progress == pytest.approx(1.0)
    assert session.duration == pytest.approx(10.5)
    assert session.folder is None


def test_remux_without_ffmpeg_fails_with_reason(tmp_path: Path, store: ConfigStore) -> None:
    sessions = _sessions(tmp_path, store, None)
    session = sessions.open(
        item_id=1,
        file_id=2,
        path=str(_media(tmp_path, "电影.mkv")),
        player_id="web",
        plan=StreamPlan(mode="remux"),
    )
    assert session.state == "failed"
    assert "ffmpeg" in (session.error or "")


def test_remux_rejects_codec_the_browser_cannot_decode(tmp_path: Path, store: ConfigStore) -> None:
    tool = Ffmpeg(sys.executable, (str(FAKE),), "fake")
    sessions = _sessions(tmp_path, store, tool)
    session = sessions.open(
        item_id=1,
        file_id=2,
        path=str(_media(tmp_path, "老片.badcodec.mkv")),
        player_id="web",
        plan=StreamPlan(mode="remux"),
    )
    for _ in range(100):
        current = sessions.get(session.id)
        assert current is not None
        if current.state != "preparing":
            break
        time.sleep(0.05)
    final = sessions.get(session.id)
    assert final is not None and final.state == "failed"
    assert "mpeg2video" in (final.error or "")


def test_close_removes_session_and_optional_folder(tmp_path: Path, store: ConfigStore) -> None:
    tool = Ffmpeg(sys.executable, (str(FAKE),), "fake")
    sessions = _sessions(tmp_path, store, tool)
    session = sessions.open(
        item_id=1,
        file_id=2,
        path=str(_media(tmp_path, "电影.mkv")),
        player_id="web",
        plan=StreamPlan(mode="remux"),
    )
    extra = tmp_path / "cache" / session.id
    extra.mkdir(parents=True)
    session.folder = extra
    sessions.close(session.id)
    assert sessions.get(session.id) is None
    assert not extra.exists()


def test_too_many_sessions_raises(tmp_path: Path, store: ConfigStore) -> None:
    sessions = _sessions(tmp_path, store, None)
    media = _media(tmp_path, "电影.mp4")
    for index in range(MAX_SESSIONS):
        sessions.open(
            item_id=index,
            file_id=index,
            path=str(media),
            player_id="web",
            plan=StreamPlan(mode="direct"),
        )
    with pytest.raises(Exception, match="先关掉"):
        sessions.open(
            item_id=99, file_id=99, path=str(media), player_id="web", plan=StreamPlan(mode="direct")
        )


def test_init_clears_leftover_cache_and_sweep_removes_idle_sessions(
    tmp_path: Path, store: ConfigStore
) -> None:
    leftover = tmp_path / "cache" / "old"
    leftover.mkdir(parents=True)
    (leftover / "seg.m4s").write_bytes(b"old")

    tool = Ffmpeg(sys.executable, (str(FAKE),), "fake")
    sessions = _sessions(tmp_path, store, tool)
    assert not leftover.exists()

    session = sessions.open(
        item_id=1,
        file_id=2,
        path=str(_media(tmp_path, "电影.mkv")),
        player_id="web",
        plan=StreamPlan(mode="remux"),
    )
    assert session.state == "ready"

    session.touched_at = time.monotonic() - IDLE_SECONDS - 10
    sessions.sweep()
    assert sessions.get(session.id) is None


def test_external_vtt_subtitle_discovery_and_offset_shift(
    tmp_path: Path, store: ConfigStore
) -> None:
    media = _media(tmp_path, "海贼王.mp4")
    (tmp_path / "海贼王.zh.vtt").write_text(
        "WEBVTT\n\n00:00:05.000 --> 00:00:08.000\n第一句\n\n"
        "00:00:15.000 --> 00:00:18.500\n第二句\n",
        encoding="utf-8",
    )
    sessions = _sessions(tmp_path, store, None)
    session = sessions.open(
        item_id=1, file_id=1, path=str(media), player_id="web", plan=StreamPlan(mode="direct")
    )
    assert len(session.subtitles) == 1
    assert session.subtitles[0].label == "中文"
    shifted, complete = sessions.get_subtitle_vtt(session, session.subtitles[0].id, offset=10.0)
    assert complete is True
    assert "第一句" not in shifted
    assert "00:00:05.000 --> 00:00:08.500" in shifted
    assert "第二句" in shifted


def test_close_all_clears_all_sessions(tmp_path: Path, store: ConfigStore) -> None:
    sessions = _sessions(tmp_path, store, None)
    media = _media(tmp_path, "电影.mp4")
    s1 = sessions.open(
        item_id=1, file_id=1, path=str(media), player_id="web", plan=StreamPlan(mode="direct")
    )
    s2 = sessions.open(
        item_id=2, file_id=2, path=str(media), player_id="web", plan=StreamPlan(mode="direct")
    )
    sessions.close_all()
    assert sessions.get(s1.id) is None
    assert sessions.get(s2.id) is None
