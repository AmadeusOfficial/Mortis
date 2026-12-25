"""架构约束：核心业务只依赖接口，不依赖插件加载器。"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "mortis"

# 允许直接接触插件加载器/注册表实现的文件（相对 src/mortis 的路径）。
PLUGIN_LOADER_ALLOWED = {
    "plugins",  # 插件运行时自身
    "api/app.py",  # 组装入口
    "services.py",  # 服务定位，注入实现
    "api/routes/plugins.py",  # 插件管理页接口
    "hooks/runtime.py",  # 插件钩子执行器
}


def _rel(path: Path) -> str:
    return path.relative_to(SRC).as_posix()


def _is_plugin_loader_import(module: str | None) -> bool:
    return bool(module) and (module == "mortis.plugins" or module.startswith("mortis.plugins."))


def _is_allowed(path: Path) -> bool:
    rel = _rel(path)
    return any(rel == prefix or rel.startswith(prefix + "/") for prefix in PLUGIN_LOADER_ALLOWED)


def _plugin_loader_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_plugin_loader_import(alias.name):
                    found.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and _is_plugin_loader_import(node.module):
            found.append(f"from {node.module} import ...")
    return found


def test_core_modules_do_not_import_plugin_loader() -> None:
    violations: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts or _is_allowed(path):
            continue
        for line in _plugin_loader_imports(path):
            violations.append(f"{_rel(path)}: {line}")
    assert not violations, "核心模块不该 import 插件加载器：\n" + "\n".join(violations)


def test_core_modules_do_not_reach_services_plugins() -> None:
    violations: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts or _is_allowed(path):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "services.plugins" in line:
                violations.append(f"{_rel(path)}:{number}: {line.strip()}")
    assert not violations, "核心模块该走 services.extensions：\n" + "\n".join(violations)


def test_playback_only_depends_on_extension_interface() -> None:
    violations: list[str] = []
    for path in sorted((SRC / "playback").rglob("*.py")):
        for line in _plugin_loader_imports(path):
            violations.append(f"{_rel(path)}: {line}")
    assert not violations, (
        "playback 只依赖 mortis.extensions / mortis.plugin_api：\n" + "\n".join(violations)
    )


def test_plugin_testing_is_test_only() -> None:
    violations: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for module in modules:
                if module == "mortis.plugin_api.testing" or module.startswith(
                    "mortis.plugin_api.testing."
                ):
                    violations.append(f"{_rel(path)}: import {module}")
    assert not violations, "plugin_api.testing 只给测试用：\n" + "\n".join(violations)