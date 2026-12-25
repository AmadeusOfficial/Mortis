"""插件 SDK（`mortis.plugin_api`）必须自包含：只依赖标准库、pydantic 和包内模块。

它会被原样复制到官方插件仓库当 SDK 用，任何指向核心业务的 import 都会让复制出去的 SDK 失效。
"""

import ast
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import mortis.plugin_api as api
import mortis.plugin_api.testing as testing

SRC = Path(__file__).resolve().parents[1] / "src" / "mortis"
SDK_DIR = SRC / "plugin_api"

# 公开契约快照：增删这里的任何名字都算 SDK 变更，要顺手评估 api_version。
EXPECTED_PUBLIC = [
    "Account",
    "AnyEvent",
    "ArrangeFinished",
    "DataTypePlugin",
    "DataTypeSpec",
    "Event",
    "EventType",
    "FieldSpec",
    "Hit",
    "HookError",
    "HookHost",
    "HookLimitError",
    "HookPermissionError",
    "HookPlugin",
    "Host",
    "ItemCreated",
    "ItemView",
    "NoSecrets",
    "NoSettings",
    "OAuth",
    "PlayerError",
    "PlayerHost",
    "PlayStarted",
    "PlayerPlugin",
    "Plugin",
    "ScanFinished",
    "ScrapeFailed",
    "ScrapeFinished",
    "ScrapeStarted",
    "SourceAuthError",
    "SourceError",
    "SourcePlugin",
    "StreamPlan",
    "TagResult",
    "TaskFailed",
]

EXPECTED_TESTING_PUBLIC = ["FakeHookHost", "FakeHost", "FakePlayerHost", "FakeRequest"]


def _allowed_module(module: str) -> bool:
    if module == "mortis":
        return False
    if module.startswith("mortis."):
        return module == "mortis.plugin_api" or module.startswith("mortis.plugin_api.")
    top = module.split(".", 1)[0]
    return top in sys.stdlib_module_names or top == "pydantic"


def _sdk_findings(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    findings: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _allowed_module(alias.name):
                    findings.append(f"{path.name}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                continue
            module = node.module or ""
            if not _allowed_module(module):
                findings.append(f"{path.name}:{node.lineno}: from {module} import ...")
    return findings


def test_sdk_modules_only_import_stdlib_pydantic_and_self() -> None:
    findings: list[str] = []
    for path in sorted(SDK_DIR.glob("*.py")):
        findings.extend(_sdk_findings(path))
    assert not findings, "plugin_api 只能依赖标准库、pydantic 和包内模块：\n" + "\n".join(findings)


def test_plugin_testing_module_only_uses_sdk() -> None:
    findings = _sdk_findings(SDK_DIR / "testing.py")
    assert not findings, "plugin_api.testing 只能依赖 SDK 自身：\n" + "\n".join(findings)


def test_public_symbols_are_frozen() -> None:
    assert api.__all__ == EXPECTED_PUBLIC
    assert len(set(api.__all__)) == len(api.__all__)
    missing = [name for name in api.__all__ if not hasattr(api, name)]
    assert not missing, f"__all__ 里有不存在的名字：{missing}"
    assert testing.__all__ == EXPECTED_TESTING_PUBLIC
    missing = [name for name in testing.__all__ if not hasattr(testing, name)]
    assert not missing, f"testing.__all__ 里有不存在的名字：{missing}"


def test_sdk_can_be_imported_without_core(tmp_path: Path) -> None:
    shutil.copytree(
        SDK_DIR,
        tmp_path / "mortis" / "plugin_api",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (tmp_path / "mortis" / "__init__.py").write_text("", encoding="utf-8")
    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path

        import mortis.plugin_api as api
        import mortis.plugin_api.spec as spec
        from mortis.plugin_api import (
            DataTypePlugin,
            DataTypeSpec,
            FieldSpec,
            Hit,
            HookPlugin,
            PlayerPlugin,
            Plugin,
            SourcePlugin,
            StreamPlan,
        )
        from mortis.plugin_api.events import EventType
        from mortis.plugin_api.hooks import HookHost
        from mortis.plugin_api.testing import FakeHookHost, FakeHost, FakePlayerHost, FakeRequest

        root = Path(sys.argv[1]).resolve()
        assert Path(api.__file__).resolve().is_relative_to(root), api.__file__
        assert spec.LEVELS["item"] == ("work",)
        for name in ("SourcePlugin", "PlayerPlugin", "DataTypePlugin", "HookPlugin", "Plugin",
                     "Hit", "StreamPlan", "DataTypeSpec", "FieldSpec", "EventType", "HookHost",
                     "FakeHost", "FakePlayerHost", "FakeHookHost", "FakeRequest"):
            assert name in globals()
        """
    )
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "SyntaxWarning" not in result.stderr, result.stderr