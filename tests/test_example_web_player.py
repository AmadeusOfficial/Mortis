"""单独的网页播放器插件：流方式判断、不启动本机播放器、打包与注册表/导入流程。"""

import shutil
from pathlib import Path

import pytest
from scripts.pack_plugin import pack

from mortis.plugin_api import PlayerError, PlayerPlugin, StreamPlan
from mortis.plugin_api.testing import FakePlayerHost
from mortis.plugins.packaging import PluginInstaller
from mortis.plugins.registry import PluginRegistry
from mortis.services import KeyedLocks

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "examples" / "plugins" / "web_player"


def _load_web_player(tmp_path: Path) -> PlayerPlugin:
    user_dir = tmp_path / "plugins"
    shutil.copytree(
        PLUGIN_DIR, user_dir / "web_player", ignore=shutil.ignore_patterns("__pycache__")
    )
    registry = PluginRegistry([(user_dir, "user")])
    registry.load()
    info = registry.get("amadeus.web_player")
    assert info is not None and info.error is None and info.active
    assert info.capabilities == ("player",)
    assert isinstance(info.plugin, PlayerPlugin)
    return info.plugin


def test_direct_extensions_return_direct_plan(tmp_path: Path) -> None:
    plugin = _load_web_player(tmp_path)
    host = FakePlayerHost(settings=plugin.Settings())
    assert plugin.stream(host, r"D:\电影\a.mp4") == StreamPlan(mode="direct")
    assert plugin.stream(host, r"D:\电影\a.m4v") == StreamPlan(mode="direct")
    assert plugin.stream(host, r"D:\电影\a.WEBM") == StreamPlan(mode="direct")


def test_remux_extensions_return_remux_plan(tmp_path: Path) -> None:
    plugin = _load_web_player(tmp_path)
    host = FakePlayerHost(settings=plugin.Settings())
    for path in (r"D:\电影\a.mkv", r"D:\电影\a.AVI", r"D:\电影\a.ts"):
        plan = plugin.stream(host, path)
        assert plan == StreamPlan(mode="remux", note="换成 MP4 容器，画面和声音不变")


def test_unknown_extension_returns_none_when_remux_disabled(tmp_path: Path) -> None:
    plugin = _load_web_player(tmp_path)
    host = FakePlayerHost(settings=plugin.Settings(remux_others=False))
    assert plugin.stream(host, r"D:\电影\a.mp4") == StreamPlan(mode="direct")
    assert plugin.stream(host, r"D:\电影\a.mkv") is None
    assert plugin.stream(host, r"D:\电影\a.unknown") is None


def test_play_never_launches_local_player(tmp_path: Path) -> None:
    plugin = _load_web_player(tmp_path)
    host = FakePlayerHost(settings=plugin.Settings())
    with pytest.raises(PlayerError, match="网页"):
        plugin.play(host, r"D:\电影\a.mp4")
    assert host.launched == [] and host.opened == []


def test_pack_and_import_through_installer_and_registry(tmp_path: Path) -> None:
    result = pack(PLUGIN_DIR, tmp_path / "out")
    assert result.plugin_id == "amadeus.web_player"
    assert result.path.is_file()

    user_dir = tmp_path / "host" / "plugins"
    registry = PluginRegistry([(user_dir, "user")])
    installer = PluginInstaller(user_dir, registry, KeyedLocks(), registry.load)

    preview = installer.inspect([result.path.read_bytes()])
    assert preview.id == "amadeus.web_player"
    assert preview.existing is None

    installed = installer.confirm(preview.token)
    assert installed.id == "amadeus.web_player"
    assert not installed.replaced

    info = registry.get("amadeus.web_player")
    assert info is not None and info.active and info.error is None
    assert info.capabilities == ("player",)
    player = registry.player("amadeus.web_player")
    assert player is not None
    assert player.stream_kinds == ("direct", "remux")
    host = FakePlayerHost(settings=player.Settings())
    assert player.stream(host, r"D:\电影\a.mp4") == StreamPlan(mode="direct")
    assert player.stream(host, r"D:\电影\a.mkv") == StreamPlan(
        mode="remux", note="换成 MP4 容器，画面和声音不变"
    )
