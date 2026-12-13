"""日志配置：主进程轮转，Web 进程只追加写同一个文件，管理台日志页才看得到 Web 侧的错误。"""
from __future__ import annotations

import logging
import os
import tempfile
import unittest
from logging.handlers import RotatingFileHandler, WatchedFileHandler
from pathlib import Path
from unittest.mock import patch

from reelay.core import logsetup


class TestLogSetup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.log = Path(self.temp.name) / "reelay.log"
        root = logging.getLogger()
        self.saved = (root.handlers[:], root.level)
        root.handlers = []  # basicConfig 在根日志器已有处理器时什么也不做
        for patcher in (patch.object(logsetup.paths, "LOG", self.log),
                        patch.object(logsetup, "load_config", return_value={"runtime": {"log_level": "INFO"}})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        root = logging.getLogger()
        for handler in root.handlers:
            handler.close()
        root.handlers, level = self.saved
        root.setLevel(level)
        self.temp.cleanup()

    def file_handler(self):
        return next(h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler))

    def test_main_process_rotates_and_web_process_only_appends(self):
        logsetup.setup(to_file=True)
        self.assertIsInstance(self.file_handler(), RotatingFileHandler)
        self.file_handler().close()
        logging.getLogger().handlers = []
        logsetup.setup(to_file=True, rotate=False)
        self.assertIsInstance(self.file_handler(), WatchedFileHandler)
        self.assertNotIsInstance(self.file_handler(), RotatingFileHandler)

    def test_web_logs_reach_the_file_and_survive_rotation_by_the_main_process(self):
        logsetup.setup(to_file=True, rotate=False)
        logging.getLogger("reelay.web").warning("第一条")
        os.rename(self.log, f"{self.log}.1")  # 主进程轮转：旧文件改名，新文件由主进程创建
        logging.getLogger("reelay.web").error("轮转之后")
        self.assertIn("第一条", Path(f"{self.log}.1").read_text(encoding="utf-8"))
        self.assertIn("轮转之后", self.log.read_text(encoding="utf-8"))  # 重新打开了新文件，不是继续写旧文件

    def test_dry_run_does_not_touch_the_log_file(self):
        logsetup.setup(to_file=False)
        self.assertFalse(self.log.exists())
        self.assertFalse(any(isinstance(h, logging.FileHandler) for h in logging.getLogger().handlers))

    def test_third_party_info_logs_stay_quiet(self):
        logsetup.setup(to_file=False)
        self.assertEqual(logging.getLogger("telethon").level, logging.WARNING)


if __name__ == "__main__":
    unittest.main()
