"""插件注册目录：外部扩展的发现与隔离。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from reelay.core.config import normalize_config
from reelay.core.registry import discover


class TestExternalPlugins(unittest.TestCase):
    def test_plugin_dir_is_loaded_and_broken_plugins_are_isolated(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "audit_hook.py").write_text(
                "from reelay.core.registry import register\n"
                "@register(kind='hook', stage='after_parse', order=99)\n"
                "class AuditHook:\n"
                "    name = 'audit_hook'\n"
                "    async def run(self, ctx):\n"
                "        return True\n", encoding="utf-8")
            Path(root, "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
            registry = discover(plugin_dirs=[root])
            again = discover(plugin_dirs=[root])
        names = [registry.extension_name(h) for h in registry.hooks.get("after_parse", [])]
        self.assertIn("audit_hook", names)
        self.assertEqual(sum(1 for h in again.hooks["after_parse"] if h.name == "audit_hook"), 1)
        self.assertTrue(any("broken.py" in e["source"] for e in registry.load_errors))
        plain = discover(plugin_dirs=[])
        self.assertNotIn("audit_hook", [h.name for h in plain.hooks.get("after_parse", [])])



class TestReimportedModules(unittest.TestCase):
    def test_a_builtin_module_imported_again_does_not_register_twice(self):
        """测试替换 sys.modules（patch.dict）后，恢复时会删掉期间才导入的模块，下次 discover 再导入一遍：
        新导入的类替换原来那份声明，不能注册出两个同样的扩展（事件会处理两遍）。"""
        import importlib
        import sys

        from reelay.core import registry as registry_module
        discover(plugin_dirs=[])
        name = "reelay.plugins.tmdb_enrich"
        original, declarations = sys.modules.pop(name), list(registry_module._DECLARATIONS)
        try:
            importlib.import_module(name)
            registry = discover(plugin_dirs=[])
        finally:
            # 模块与声明一起还原：声明里留着这次新导入的类，之后 patch 原模块的测试会对不上
            sys.modules[name] = original
            registry_module._DECLARATIONS[:] = declarations
        enrich = [h for hooks in registry.hooks.values() for h in hooks if h.name == "tmdb_enrich"]
        self.assertEqual(len(enrich), 1)


class TestBuiltinCatalog(unittest.TestCase):
    def test_dry_run_providers_are_not_selectable_in_normal_runs(self):
        # 模拟存储的「转存」只写内存：正式运行的注册目录里没有它，管理台选不到
        registry = discover(plugin_dirs=[])
        self.assertNotIn("dryrun", registry.providers["source"])
        self.assertNotIn("dryrun", registry.providers["storage"])

    def test_catalog_lists_storages_an_extension_cannot_work_with(self):
        class LocalCopy:  # 只会转存、没有整理用的网盘接口（library）
            name = "local"

        registry = discover(plugin_dirs=[])
        registry.add_provider("storage", LocalCopy())
        hooks = registry.catalog(normalize_config({}))["hooks"]
        organizer = next(x for x in hooks if x["name"] == "organizer")
        self.assertEqual(organizer["unsupported_storage"], ["local"])
        with self.assertRaisesRegex(ValueError, "需要存储提供 library"):
            registry.validate_config(normalize_config({"defaults": {"storage": "local"}}))



class TestDeclaredSlots(unittest.TestCase):
    def test_unknown_stage_or_event_is_reported_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "typo_ext.py").write_text(
                "from reelay.core.registry import register\n"
                "@register('hook', stage='after_sav')\n"
                "class TypoHook:\n"
                "    name = 'typo_hook'\n"
                "    async def run(self, ctx):\n"
                "        return True\n"
                "@register('event', event='saved')\n"
                "class TypoEvent:\n"
                "    name = 'typo_event'\n"
                "    async def handle(self, ctx):\n"
                "        pass\n", encoding="utf-8")
            registry = discover(plugin_dirs=[root])
        errors = {e["source"].rsplit(".", 1)[-1]: e["error"] for e in registry.load_errors}
        self.assertIn("after_sav", errors["TypoHook"])
        self.assertIn("saved", errors["TypoEvent"])
        self.assertNotIn("after_sav", registry.hooks)  # 内置扩展照常加载
        self.assertTrue(registry.hooks["after_parse"])


if __name__ == "__main__":
    unittest.main()
