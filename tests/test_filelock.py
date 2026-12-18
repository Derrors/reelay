"""跨进程文件锁：非阻塞竞争、hold 互斥与进程退出后内核自动释放（B3-4）。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from reelay.core import filelock


@unittest.skipUnless(os.name == "posix", "fcntl.flock 仅 POSIX 可用")
class TestFileLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name) / "config.yaml"
        self.target.write_text("x: 1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_exclusive_nonblocking_reports_contention(self):
        with filelock.exclusive(self.target) as acquired:
            self.assertTrue(acquired)
            with filelock.exclusive(self.target, blocking=False) as second:
                self.assertFalse(second)  # 同一进程另一把锁拿不到

    def test_hold_is_mutually_exclusive_and_released_on_close(self):
        handle = filelock.hold(self.target)
        self.assertIsNotNone(handle)
        self.assertIsNone(filelock.hold(self.target))  # 占用中
        handle.close()
        second = filelock.hold(self.target)
        self.assertIsNotNone(second)  # 关闭后可重新获得
        second.close()

    def test_blocking_exclusive_waits_for_release(self):
        handle = filelock.hold(self.target)
        result = {}

        def acquire():
            with filelock.exclusive(self.target) as got:
                result["got"] = got

        import threading

        t = threading.Thread(target=acquire)
        t.start()
        time.sleep(0.2)
        self.assertNotIn("got", result)  # 持锁期间阻塞等待
        handle.close()
        t.join(timeout=3)
        self.assertFalse(t.is_alive())
        self.assertTrue(result.get("got"))

    def test_kernel_releases_when_holder_process_exits(self):
        # 子进程持有锁 1.2s 后退出：期间父进程非阻塞拿不到；退出后自动释放可重获。
        code = (
            "import sys, time; from reelay.core import filelock;"
            "h = filelock.hold(sys.argv[1]); assert h is not None;"
            "time.sleep(1.2)"
        )
        proc = subprocess.Popen([sys.executable, "-c", code, str(self.target)])
        try:
            # 轮询等待子进程持锁：非阻塞 hold 返回 None 即竞争成功；拿到的探测句柄立即关闭。
            contended = False
            deadline = time.time() + 5
            while time.time() < deadline:
                probe = filelock.hold(self.target)
                if probe is None:
                    contended = True
                    break
                probe.close()
                time.sleep(0.1)
            self.assertTrue(contended, "子进程持锁期间父进程应无法获得")
        finally:
            proc.wait(timeout=10)
        self.assertEqual(proc.returncode, 0)
        # 进程退出后内核自动释放，无需显式解锁
        handle = filelock.hold(self.target)
        self.assertIsNotNone(handle)
        handle.close()


if __name__ == "__main__":
    unittest.main()
