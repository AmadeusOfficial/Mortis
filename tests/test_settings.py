import os
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from mortis.settings import Settings, default_data_dir


@pytest.fixture(autouse=True)
def clean_mortis_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.upper().startswith("MORTIS_"):
            monkeypatch.delenv(key)


def test_default_data_dir_uses_localappdata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert default_data_dir() == tmp_path / "Mortis"


def test_default_data_dir_without_localappdata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert default_data_dir() == Path.home() / ".mortis"


def test_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in ("MORTIS_DATA_DIR", "MORTIS_HOST", "MORTIS_PORT", "MORTIS_WEB_DIST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    settings = Settings()
    assert settings.data_dir == tmp_path / "Mortis"
    assert settings.host == "127.0.0.1"
    assert settings.port == 8100
    assert settings.web_dist is None


@pytest.mark.parametrize(
    ("key", "value", "field", "expected"),
    [
        ("MORTIS_DATA_DIR", r"E:\tools\Mortis\data", "data_dir", Path(r"E:\tools\Mortis\data")),
        ("MORTIS_HOST", "0.0.0.0", "host", "0.0.0.0"),
        ("MORTIS_PORT", "18100", "port", 18100),
        ("MORTIS_WEB_DIST", r"D:\web\dist", "web_dist", Path(r"D:\web\dist")),
    ],
)
def test_env_overrides(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str, field: str, expected: object
) -> None:
    monkeypatch.setenv(key, value)
    assert getattr(Settings(), field) == expected


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_web_dist_is_unset(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("MORTIS_WEB_DIST", value)
    assert Settings().web_dist is None


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_data_dir_uses_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("MORTIS_DATA_DIR", value)
    assert Settings().data_dir == tmp_path / "Mortis"


def test_frozen_paths_are_next_to_onedir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "Mortis"
    (root / "onedir").mkdir(parents=True)
    (root / "web" / "dist").mkdir(parents=True)
    (root / "web" / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.delenv("MORTIS_PLUGINS_DIR", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(root / "onedir" / "Mortis.Server.exe"))
    settings = Settings()
    assert settings.plugins_dir is None
    assert settings.web_dist == root / "web" / "dist"
    monkeypatch.setenv("MORTIS_PLUGINS_DIR", str(root / "plugins"))
    assert Settings().plugins_dir == root / "plugins"
    monkeypatch.setenv("MORTIS_WEB_DIST", r"D:\别处\dist")
    assert Settings().web_dist == Path(r"D:\别处\dist")


def test_frozen_data_dir_is_inside_app_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "Mortis"
    (root / "onedir").mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(root / "onedir" / "Mortis.Server.exe"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert default_data_dir() == root / "data"
    assert Settings().data_dir == root / "data"
    assert list(root.iterdir()) == [root / "onedir"]


def test_frozen_read_only_root_falls_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "Mortis"
    (root / "onedir").mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(root / "onedir" / "Mortis.Server.exe"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr("mortis.settings._writable", lambda folder: False)
    assert default_data_dir() == tmp_path / "local" / "Mortis"


def test_frozen_without_web_dist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "Mortis" / "onedir").mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Mortis" / "onedir" / "x.exe"))
    settings = Settings()
    assert settings.web_dist is None and settings.plugins_dir is None


@pytest.mark.parametrize("value", ["abc", "0", "65536", "-1"])
def test_invalid_port_is_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("MORTIS_PORT", value)
    with pytest.raises(ValidationError) as info:
        Settings()
    assert "port" in str(info.value)
