"""配置文件：分组结构、插件设置、首次启动的默认配置、密钥存储。"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from reelay.core import secret_store
from reelay.core.config import (ensure_config, find_source, load_config, normalize_config, render, to_file,
                                without_sources)
from reelay.core.registry import Registry, discover


SAMPLE = {
    "system": {"save_dirs": {"剧集": "2", "默认": "1"}, "defaults": {"save_to": "默认"},
               "tmdb": {"language": "en-US"}, "sources": [{"bot": "@a"}]},
    "plugins": {"organizer": {"conflict": "skip"}, "daily_report": {"enabled": True, "narrative": False}},
}


class TestFileStructure(unittest.TestCase):
    def test_layout_settings_are_validated(self):
        for organizer, message in (({"layout": "flat"}, "layout"),
                                   ({"type_dirs": {"movie": "电影/外语", "tv": "剧集", "anime": ""}}, "单层文件夹名"),
                                   ({"type_dirs": {"movie": "", "tv": "剧集", "anime": ""}}, "非空")):
            with self.subTest(organizer=organizer), self.assertRaisesRegex(ValueError, message):
                normalize_config({"plugins": {"organizer": organizer}})

    def test_file_round_trip_keeps_the_same_config(self):
        cfg = normalize_config(SAMPLE)
        self.assertEqual((cfg["tmdb"]["language"], cfg["plugins"]["organizer"]["conflict"]), ("en-US", "skip"))
        self.assertIn("tv", cfg["plugins"]["organizer"]["naming"])  # 内置插件补齐默认设置
        data = to_file(cfg)
        self.assertEqual(set(data), {"system", "plugins"})
        with self.assertRaisesRegex(ValueError, "无法识别的配置项：audit"):
            normalize_config({**SAMPLE, "audit": {"level": "info"}})
        self.assertIn("sources", data["system"])
        self.assertNotIn("plugins", data["system"])
        text = render(cfg)
        self.assertTrue(text.startswith("# Reelay 配置"))
        self.assertEqual(normalize_config(yaml.safe_load(text)), cfg)

    def test_example_config_is_valid(self):
        cfg = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
        discover().validate_config(cfg)

    def test_new_sections_are_validated(self):
        for bad in ({"llm": {"base_url": "ftp://x"}}, {"llm": {"model": " "}}, {"tmdb": {"timeout": 0}},
                    {"telegram": {"owner_id": "abc"}}, {"runtime": {"concurrency": 0}},
                    {"runtime": {"log_level": "TRACE"}}, {"p115": {"share_qps": 0}},
                    {"plugins": {"organizer": {"enabled": "yes"}}}, {"plugins": {"organizer": True, "x": 1}},
                    {"system": {"defaults": {}}, "defaults": {}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_config(bad)
        cfg = normalize_config({"telegram": {"owner_id": 12345}, "llm": {"base_url": "https://api.example.com/v1/"}})
        self.assertEqual((cfg["telegram"]["owner_id"], cfg["llm"]["base_url"]), ("12345", "https://api.example.com/v1"))

    def test_plugin_switch_and_field_paths(self):
        registry = discover()
        opt_in = types.SimpleNamespace(name="opt_in", default_enabled=False)  # 默认关闭的扩展
        self.assertFalse(Registry.is_enabled(opt_in, normalize_config({})))
        self.assertTrue(Registry.is_enabled(opt_in, normalize_config({"plugins": {"opt_in": {"enabled": True}}})))
        catalog = registry.catalog(normalize_config({}))
        daily = next(x for x in catalog["events"] if x["name"] == "daily_report")
        self.assertEqual((daily["config_section"], daily["fields"][0]["path"]),
                         ("plugins.daily_report", "plugins.daily_report.narrative"))
        with self.assertRaises(ValueError):  # 插件字段按声明的类型校验
            registry.validate_config(normalize_config({"plugins": {"daily_report": {"narrative": "no"}}}))


class TestPluginSettings(unittest.TestCase):
    def test_builtin_plugin_settings_live_in_the_plugin_directory(self):
        # 内置插件的默认设置与校验在 reelay/plugins/<名>/settings.py，core 按目录找到它们
        from reelay.core.registry import builtin_settings
        from reelay.plugins.organizer import settings
        self.assertIs(builtin_settings()["organizer"], settings)
        organizer = normalize_config({})["plugins"]["organizer"]
        self.assertEqual(organizer, settings.DEFAULTS)
        with self.assertRaisesRegex(ValueError, "conflict"):
            normalize_config({"plugins": {"organizer": {"conflict": "keep"}}})
        with self.assertRaisesRegex(ValueError, "naming.movie"):
            normalize_config({"plugins": {"organizer": {"naming": {"movie": "{{ title.__class__ }}{{ fileExt }}"}}}})

    def test_builtin_settings_does_not_import_plugins_without_settings_module(self):
        """读配置调用 builtin_settings 时，不能提前导入没有 settings.py 的内置插件并触发 @register。"""
        import importlib
        from reelay.core import registry
        registry.builtin_settings.cache_clear()
        imported: list[str] = []
        real_import = importlib.import_module

        def spy(name, package=None):
            imported.append(name)
            return real_import(name, package)

        try:
            with patch.object(registry.importlib, "import_module", side_effect=spy):
                found = registry.builtin_settings()
        finally:
            registry.builtin_settings.cache_clear()
        self.assertEqual(set(found), {"organizer", "local_library"})
        self.assertEqual(set(imported), {
            "reelay.plugins",
            "reelay.plugins.organizer.settings",
            "reelay.plugins.local_library.settings",
        })

    def test_extensions_bound_to_a_storage_reject_other_storages(self):
        class LocalStorage:
            name = "local"

        registry = discover()
        registry.add_provider("storage", LocalStorage())
        cfg = normalize_config({"save_dirs": {"默认": "1"}, "sources": [{"bot": "@local", "storage": "local"}]})
        with self.assertRaisesRegex(ValueError, "媒体库整理需要存储提供 library，local 没有"):
            registry.validate_config(cfg)
        catalog = {item["name"]: item for item in registry.catalog(cfg)["hooks"]}
        self.assertEqual(catalog["organizer"]["unsupported_storage"], ["local"])  # 管理台据此提示
        cfg["plugins"]["organizer"]["enabled"] = False
        registry.validate_config(cfg)


class TestEnsureConfig(unittest.TestCase):
    def test_default_config_is_written_once(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "data" / "config.yaml"
            ensure_config(path)
            self.assertEqual(load_config(path), normalize_config({}))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            path.write_text(render(normalize_config(SAMPLE)), encoding="utf-8")
            ensure_config(path)  # 已存在：不覆盖
            self.assertEqual(load_config(path)["tmdb"]["language"], "en-US")


class TestSecretStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "secrets.json"

    def tearDown(self):
        self.temp.cleanup()

    def test_values_are_private_reloaded_and_password_is_hashed(self):
        self.assertEqual(secret_store._PBKDF2_ROUNDS, 200_000)
        store = secret_store.SecretStore(self.path)
        store.update({"llm_api_key": "sk-1", "web_password": "pw"})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        raw = json.loads(self.path.read_text())
        self.assertNotIn("pw", raw["values"]["web_password"])
        self.assertTrue(raw["values"]["web_password"].startswith("pbkdf2_sha256$200000$"))
        self.assertTrue(store.check_password("pw"))
        self.assertFalse(store.check_password("other"))
        # 另一个进程写入后按修改时间重新读取
        other = secret_store.SecretStore(self.path)
        os.utime(self.path, (1, 1))
        other.update({"llm_api_key": None})
        self.assertIsNone(store.get("llm_api_key"))
        self.assertEqual(store.status()["web_password"], True)
        with self.assertRaises(ValueError):
            store.update({"unknown": "x"})
        with self.assertRaises(ValueError):
            store.update({"telegram_api_id": "abc"})

    def test_updates_apply_all_or_nothing(self):
        store = secret_store.SecretStore(self.path)
        store.update({"llm_api_key": "sk-1"})
        with self.assertRaises(ValueError):
            store.update({"llm_api_key": "sk-2", "telegram_api_id": "abc"})
        self.assertEqual(store.get("llm_api_key"), "sk-1")
        with patch.object(store, "_save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            store.update({"llm_api_key": "sk-3"})
        self.assertEqual(store.get("llm_api_key"), "sk-1")  # 写盘失败：内存里也回到原值

    def test_nothing_is_configured_until_an_entry_point_loads_secrets(self):
        with patch.object(secret_store, "_current", None):
            self.assertIsNone(secret_store.get("llm_api_key"))
        with secret_store.override(llm_api_key="k"):
            self.assertEqual(secret_store.get("llm_api_key"), "k")

    def test_reload_detects_same_second_rewrite_and_file_deletion(self):
        store = secret_store.SecretStore(self.path)
        store.update({"llm_api_key": "sk-1111"})
        orig = self.path.stat()

        # 外部原子替换写入同长度新值，并刻意还原相同 mtime_ns：依靠 (ino, mtime_ns, size) 签名仍能热加载
        other = secret_store.SecretStore(self.path)
        other.update({"llm_api_key": "sk-2222"})
        os.utime(self.path, ns=(orig.st_atime_ns, orig.st_mtime_ns))
        self.assertEqual(store.get("llm_api_key"), "sk-2222")

        # 同一文件原地改写且文件长度变化、保持相同 mtime_ns：仍能通过 size 变化热加载
        cur = self.path.stat()
        self.path.write_text(json.dumps({"values": {"llm_api_key": "sk-333333"}}), encoding="utf-8")
        os.utime(self.path, ns=(cur.st_atime_ns, cur.st_mtime_ns))
        self.assertEqual(store.get("llm_api_key"), "sk-333333")

        # 文件被删除后清空缓存并重置签名
        self.path.unlink()
        self.assertIsNone(store.get("llm_api_key"))
        self.assertIsNone(store._sig)

    def test_concurrent_updates_use_filelock_and_do_not_lose_keys(self):
        import concurrent.futures
        import time

        # 内存态 SecretStore(None) 不碰文件锁
        mem = secret_store.SecretStore(None)
        with patch.object(secret_store.filelock, "exclusive") as mock_lock:
            mem.update({"llm_api_key": "mem-key"})
        mock_lock.assert_not_called()

        # 多个独立 SecretStore 实例跨线程/跨句柄并发写不同键，配合延迟放大竞态窗口：不丢任何键
        keys = [
            ("llm_api_key", "sk-concurrent"),
            ("tmdb_api_key", "tmdb-concurrent"),
            ("telegram_api_id", "987654"),
            ("telegram_api_hash", "hash-concurrent"),
            ("control_bot_token", "123:ABC"),
            ("proxy_password", "proxy-pass"),
        ]
        orig_save = secret_store.SecretStore._save

        def slow_save(this):
            time.sleep(0.01)
            orig_save(this)

        def worker(pair):
            name, value = pair
            inst = secret_store.SecretStore(self.path)
            inst.update({name: value})

        with patch.object(secret_store.SecretStore, "_save", slow_save), \
                patch.object(secret_store.filelock, "exclusive", wraps=secret_store.filelock.exclusive) as spy_lock, \
                concurrent.futures.ThreadPoolExecutor(max_workers=len(keys)) as pool:
            list(pool.map(worker, keys))

        self.assertEqual(spy_lock.call_count, len(keys))
        reader = secret_store.SecretStore(self.path)
        for name, value in keys:
            self.assertEqual(reader.get(name), value)


class TestSharedSourceCards(unittest.TestCase):
    """一张来源卡片可以写多个来源，共用这张卡片的设置。"""

    def test_cards_list_several_sources_and_each_source_appears_once(self):
        base = {"save_dirs": {"默认": "1"}}
        cfg = normalize_config({**base, "sources": [{"bot": ["@a", "@B"], "approval_mode": "auto"}, {"bot": ["@c"]}]})
        self.assertEqual(cfg["sources"][1]["bot"], "@c")  # 只有一个时仍写成字符串
        self.assertIs(find_source(cfg["sources"], "@b"), cfg["sources"][0])
        self.assertIsNone(find_source(cfg["sources"], "@d"))
        for bad, message in (([{"bot": ["@a"]}, {"bot": "@A"}], "重复"), ([{"bot": []}], "非空"),
                             ([{"bot": ["@a", " "]}], "非空"), ([{"bot": ["@a", 1]}], "非空")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, message):
                normalize_config({**base, "sources": bad})

    def test_removing_a_source_keeps_the_rest_of_its_card(self):
        sources = [{"bot": ["@a", "@b", "@c"], "save_to": "默认"}, {"bot": "@d"}]
        self.assertEqual(without_sources(sources, ["@B"]), [{"bot": ["@a", "@c"], "save_to": "默认"}, {"bot": "@d"}])
        self.assertEqual(without_sources(sources, ["@a", "@c"]), [{"bot": "@b", "save_to": "默认"}, {"bot": "@d"}])
        self.assertEqual(without_sources(sources, ["@d"]), sources[:1])



class TestTaskRetention(unittest.TestCase):
    def test_zero_or_at_least_thirty_days(self):
        self.assertEqual(normalize_config({})["runtime"]["task_retention_days"], 180)  # 默认保留半年，0 才是一直保留
        for days in (0, 30, 3650):
            self.assertEqual(normalize_config({"runtime": {"task_retention_days": days}})["runtime"]["task_retention_days"], days)
        for days in (1, 29, 3651, -1, "30", 30.5, True):
            with self.subTest(days=days), self.assertRaises(ValueError):
                normalize_config({"runtime": {"task_retention_days": days}})


if __name__ == "__main__":
    unittest.main()
