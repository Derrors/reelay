"""reelay.core.jsonlib 测试：验证 orjson 路径与标准库回退路径行为完全一致。"""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from reelay.core import jsonlib


class TestJsonLib(unittest.TestCase):
    def test_orjson_available_in_test_env(self):
        self.assertTrue(jsonlib.HAS_ORJSON)

    def test_orjson_and_stdlib_fallback_parity(self):
        samples = [
            {"标题": "葬送的芙莉莲", "集": [1, 2, 3], "嵌套": {"去重命中": True, "空": None}},
            {"z": 1, "a": "过滤：广告", "m": [True, False, 3.14]},
            {1: "第一季", 2: "第二季", "混合": {10: ["中文", "ok"]}},
        ]
        for sample in samples:
            for sort_keys in (False, True):
                for indent in (False, True):
                    with self.subTest(sample=sample, sort_keys=sort_keys, indent=indent):
                        fast_str = jsonlib.dumps(sample, sort_keys=sort_keys, indent=indent)
                        fast_bytes = jsonlib.dumps_bytes(sample, sort_keys=sort_keys, indent=indent)
                        with patch.object(jsonlib, "_orjson", None):
                            fb_str = jsonlib.dumps(sample, sort_keys=sort_keys, indent=indent)
                            fb_bytes = jsonlib.dumps_bytes(sample, sort_keys=sort_keys, indent=indent)
                        # 中文均不得被转义为 \uXXXX
                        self.assertNotIn("\\u", fast_str)
                        self.assertNotIn("\\u", fb_str)
                        self.assertEqual(fast_bytes, fast_str.encode("utf-8"))
                        self.assertEqual(fb_bytes, fb_str.encode("utf-8"))
                        # sort_keys=True 时两种路径输出字节级一致
                        if sort_keys:
                            self.assertEqual(fast_str, fb_str)
                        # 往返反序列化等价（注意 JSON key 均变为 str）
                        self.assertEqual(jsonlib.loads(fast_str), json.loads(fb_str))
                        with patch.object(jsonlib, "_orjson", None):
                            self.assertEqual(jsonlib.loads(fast_bytes), jsonlib.loads(fb_str))

    def test_loads_accepts_str_bytes_bytearray_memoryview_and_raises_value_error(self):
        raw = '{"片名":"庆余年","季":1}'
        encoded = raw.encode("utf-8")
        for use_orjson in (True, False):
            cm = patch.object(jsonlib, "_orjson", jsonlib._orjson if use_orjson else None)
            with cm:
                for buf in (raw, encoded, bytearray(encoded), memoryview(encoded)):
                    self.assertEqual(jsonlib.loads(buf), {"片名": "庆余年", "季": 1})
                with self.assertRaises(ValueError):
                    jsonlib.loads("{broken json")

    def test_large_int_falls_back_cleanly_and_unserializable_raises(self):
        huge = {"big": 1 << 80, "zh": "大整数"}
        encoded = jsonlib.dumps(huge)
        self.assertIn("大整数", encoded)
        self.assertEqual(jsonlib.loads(encoded), huge)
        self.assertEqual(jsonlib.dumps_bytes(huge), encoded.encode("utf-8"))

        for use_orjson in (True, False):
            with patch.object(jsonlib, "_orjson", jsonlib._orjson if use_orjson else None):
                with self.assertRaises(TypeError):
                    jsonlib.dumps({"bad": object()})


if __name__ == "__main__":
    unittest.main()
