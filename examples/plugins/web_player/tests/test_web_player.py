"""网页播放器插件自己的测试。加载插件时跳过 tests 目录，不会进莫提斯。"""

import importlib.util
import sys
from pathlib import Path

import pytest

from mortis.plugin_api import PlayerError, StreamPlan
from mortis.plugin_api.testing import FakePlayerHost

FOLDER = Path(__file__).resolve().parents[1]


def load_plugin():
    """把插件目录当成一个包加载（和宿主的做法一样，包内可以用相对导入）。"""
    name = "example_web_player_under_test"
    spec = importlib.util.spec_from_file_location(
        name, FOLDER / "__init__.py", submodule_search_locations=[str(FOLDER)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


MODULE = load_plugin()
WebPlayer = MODULE.WebPlayer


def _host(**values) -> FakePlayerHost:
    settings = WebPlayer.Settings(**values)
    return FakePlayerHost(settings=settings)


def test_mp4_and_webm_are_sent_as_is() -> None:
    plugin = WebPlayer()
    host = _host()
    assert plugin.stream(host, r"D:\电影\a.mp4") == StreamPlan(mode="direct")
    assert plugin.stream(host, r"D:\电影\a.WEBM") == StreamPlan(mode="direct")


def test_other_containers_are_remuxed() -> None:
    plugin = WebPlayer()
    plan = plugin.stream(_host(), r"D:\电影\a.mkv")
    assert plan is not None and plan.mode == "remux"
    assert plan.note == "换成 MP4 容器，画面和声音不变"


def test_remux_can_be_turned_off() -> None:
    plugin = WebPlayer()
    assert plugin.stream(_host(remux_others=False), r"D:\电影\a.mkv") is None


def test_it_never_launches_a_local_player() -> None:
    plugin = WebPlayer()
    host = _host()
    with pytest.raises(PlayerError):
        plugin.play(host, r"D:\电影\a.mp4")
    assert host.launched == [] and host.opened == []
