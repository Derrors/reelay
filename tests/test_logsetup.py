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

    def test_setup_replaces_preexisting_root_handlers(self):
        """调用 setup 前根日志器已有 handler 时，force=True 仍须接管并写入日志文件。"""
        logging.getLogger().addHandler(logging.NullHandler())
        logsetup.setup(to_file=True, rotate=False)
        logging.getLogger("reelay.web").error("替换后落盘")
        self.assertIn("替换后落盘", self.log.read_text(encoding="utf-8"))

    def test_config_error_does_not_open_log_file_before_basic_config(self):
        with patch.object(logsetup, "load_config", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                logsetup.setup(to_file=True, rotate=False)
        self.assertFalse(self.log.exists())

    def test_uvicorn_error_propagates_to_log_file_without_access_noise(self):
        """Web 进程使用 _uvicorn_log_config 时，uvicorn.error 写入 reelay.log，uvicorn.access 不刷屏。"""
        import logging.config
        try:
            import uvicorn.config
        except ImportError:
            self.skipTest("未安装 uvicorn")
        from reelay.web.app import _uvicorn_log_config

        saved_loggers = {}
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            saved_loggers[name] = (logger.handlers[:], logger.level, logger.propagate)

        def restore_uvicorn_loggers() -> None:
            for name, (handlers, level, propagate) in saved_loggers.items():
                logger = logging.getLogger(name)
                for handler in logger.handlers:
                    if handler not in handlers:
                        handler.close()
                logger.handlers = handlers
                logger.setLevel(level)
                logger.propagate = propagate

        self.addCleanup(restore_uvicorn_loggers)
        logsetup.setup(to_file=True, rotate=False)
        logging.config.dictConfig(_uvicorn_log_config(uvicorn.config.LOGGING_CONFIG))
        logging.getLogger("uvicorn.error").error("未捕获的 500 堆栈")
        logging.getLogger("uvicorn.access").info("GET /api/health 200")
        content = self.log.read_text(encoding="utf-8")
        self.assertIn("未捕获的 500 堆栈", content)
        self.assertNotIn("GET /api/health 200", content)


class TestQuietThirdPartyLoggers(unittest.TestCase):
    def test_http_sdk_loggers_are_quieted_to_warning(self):
        for name in ("urllib3", "urllib3_future", "p115client"):
            self.assertIn(name, logsetup.QUIET_LOGGERS)
        logsetup.setup(to_file=False)
        for name in ("urllib3", "urllib3_future", "p115client"):
            self.assertEqual(logging.getLogger(name).level, logging.WARNING)


if __name__ == "__main__":
    unittest.main()
