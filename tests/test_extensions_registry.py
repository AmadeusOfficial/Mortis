import textwrap
from pathlib import Path

from mortis.config.store import ConfigStore
from mortis.extensions.registry import ExtensionStatus
from mortis.plugins.registry import PluginRegistry
from mortis.services import Services

DATA_TYPE = """
from mortis.plugin_api import DataTypePlugin, DataTypeSpec, FieldSpec

PLUGIN = DataTypePlugin(
    spec=DataTypeSpec(
        id="doujin",
        name="同人游戏",
        structure="item",
        fields=[
            FieldSpec(field_key="title", label="名称", value_type="text",
                      stored_in="items_column", column_name="title", detail_section="基本信息"),
        ],
    ),
)
"""


def _write_type(folder: Path) -> None:
    target = folder / "doujin"
    target.mkdir(parents=True, exist_ok=True)
    (target / "plugin.toml").write_text(
        'id = "doujin"\nname = "同人游戏"\nversion = "1.0"\nkind = "data_type"\n'
        "[mortis]\napi_version = 1\n",
        encoding="utf-8",
    )
    (target / "__init__.py").write_text(textwrap.dedent(DATA_TYPE), encoding="utf-8")


def test_empty_registry_satisfies_extension_interface() -> None:
    registry = PluginRegistry()
    assert registry.data_types() == []
    assert registry.sources("doujin") == []
    assert registry.source("alpha") is None
    assert registry.players() == []
    assert registry.player("system_player") is None
    assert registry.hooks() == []
    assert registry.subscribers("scrape.finished", "movie") == []
    assert registry.status("doujin") is None
    assert registry.all_statuses() == []


def test_status_and_all_statuses_follow_enabled_state(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    _write_type(plugins)
    registry = PluginRegistry([(plugins, "user")])

    registry.load()
    status = registry.status("doujin")
    assert status == ExtensionStatus(
        id="doujin",
        name="同人游戏",
        enabled=True,
        active=True,
        capabilities=("data_type",),
        error=None,
        data_type=None,
        parent=None,
        has_package=True,
        self_kind="data_type",
    )
    assert registry.all_statuses() == [status]

    registry.load(disabled=["doujin"])
    disabled = registry.status("doujin")
    assert disabled is not None
    assert disabled.enabled is False
    assert disabled.active is False
    assert registry.all_statuses() == [disabled]


def test_services_extensions_is_plugin_registry(tmp_path: Path) -> None:
    services = Services(data_dir=tmp_path, config_store=ConfigStore(tmp_path))
    assert services.extensions is services.plugins
    assert services.extensions.sources("doujin") == []