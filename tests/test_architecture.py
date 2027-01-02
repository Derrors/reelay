"""分层约束：核心层（reelay/core）不依赖具体的存储、来源、通知 Provider 与插件。

扩展靠注册表与 ``provides`` 能力接入内核；内核反过来 import 某个扩展，就是把它写死在核心里。
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

import reelay

ROOT = Path(reelay.__file__).resolve().parent
FORBIDDEN = ("reelay.providers", "reelay.plugins")


def imported_modules(path: Path) -> set[str]:
    """文件 import 的全部模块（相对导入按所在包还原成绝对名）。"""
    package = ".".join(path.relative_to(ROOT.parent).with_suffix("").parts[:-1])
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                base = ".".join([*parts, *([node.module] if node.module else [])])
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


class TestLayering(unittest.TestCase):
    def test_core_does_not_import_providers_or_plugins(self):
        offenders = {}
        for path in sorted((ROOT / "core").rglob("*.py")):
            bad = sorted(name for name in imported_modules(path) if name.startswith(FORBIDDEN))
            if bad:
                offenders[str(path.relative_to(ROOT))] = bad
        self.assertEqual(offenders, {}, "核心层不能 import 具体的 Provider 或插件，改用注册表与 provides 能力")

    def test_core_does_not_import_telethon(self):
        offenders = {}
        for path in sorted((ROOT / "core").rglob("*.py")):
            bad = sorted(
                name for name in imported_modules(path)
                if name == "telethon" or name.startswith("telethon.")
            )
            if bad:
                offenders[str(path.relative_to(ROOT))] = bad
        self.assertEqual(offenders, {}, "核心层不能 import telethon，Telegram 平台实现必须收敛在 providers/telegram")

    def test_the_checker_resolves_relative_imports(self):
        # 防止检查器自己失效：一个已知的相对导入必须被还原成绝对名
        names = imported_modules(ROOT / "providers" / "storage" / "p115.py")
        self.assertIn("reelay.providers.storage.auth115", names)
        self.assertIn("reelay.core.contracts", names)  # ``from ...core.contracts import``

    def test_workers_and_providers_load_without_the_web_dependencies(self):
        # 路由模块用 fastapi（可选依赖）：只有管理服务调用 web_router 时才导入，Provider 本身不能在导入时依赖它
        offenders = []
        for path in sorted((ROOT / "providers").rglob("*.py")):
            top_level = [node for node in ast.parse(path.read_text(encoding="utf-8")).body
                         if isinstance(node, (ast.Import, ast.ImportFrom))]
            names = {alias.name for node in top_level if isinstance(node, ast.Import) for alias in node.names}
            names |= {node.module or "" for node in top_level if isinstance(node, ast.ImportFrom) and not node.level}
            if any(name.split(".")[0] in ("fastapi", "starlette", "uvicorn") for name in names) \
                    and not path.name.endswith("_routes.py"):
                offenders.append(str(path.relative_to(ROOT)))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
