"""Telegram 重新连接的等待：连上又断开时逐次拉长，被限流（FloodWait）时遵守 Telegram 要求的时间。"""
from __future__ import annotations

import asyncio
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from telethon.errors import FloodWaitError

from reelay.providers.telegram import client as telegram


def flood(seconds: int) -> FloodWaitError:
    error = FloodWaitError(request=None)
    error.seconds = seconds
    return error


class TestRetryDelay(unittest.TestCase):
    def test_flood_wait_is_obeyed_with_a_margin(self):
        self.assertEqual(telegram.retry_delay(flood(120), 30), 121)

    def test_short_flood_wait_does_not_shorten_the_normal_interval(self):
        self.assertEqual(telegram.retry_delay(flood(3), 30), 30)

    def test_other_errors_and_no_error_use_the_default(self):
        self.assertEqual(telegram.retry_delay(ConnectionError("reset"), 30), 30)
        self.assertEqual(telegram.retry_delay(None, 5), 5)


class TestTransient(unittest.TestCase):
    def test_proxy_failures_are_network_problems_not_rejections(self):
        from python_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError
        for error in (ProxyError("General SOCKS server failure", 1), ProxyConnectionError("refused"),
                      ProxyTimeoutError("timed out"), ConnectionResetError(), asyncio.IncompleteReadError(b"", 8)):
            with self.subTest(error=type(error).__name__):
                self.assertTrue(telegram.transient(error))
        from telethon.errors import AccessTokenInvalidError
        self.assertFalse(telegram.transient(AccessTokenInvalidError(request=None)))


class TestPeer(unittest.TestCase):
    def test_numeric_ids_written_as_text_become_ints(self):
        self.assertEqual(telegram.peer("-1001234567890"), -1001234567890)
        self.assertEqual(telegram.peer(" 42 "), 42)
        self.assertEqual(telegram.peer(42), 42)
        for ref in ("@example_bot", "example", "--5", "-", "", None):
            with self.subTest(ref=ref):
                self.assertEqual(telegram.peer(ref), ref)


class TestBackoff(unittest.TestCase):
    def drop_after(self, backoff, lived):
        with patch("reelay.providers.telegram.client.time.monotonic", side_effect=[1000.0, 1000.0 + lived]):
            backoff.connected()
            return backoff.next_delay()

    def test_connect_then_drop_loop_slows_down_and_is_capped(self):
        backoff = telegram.Backoff()
        delays = [self.drop_after(backoff, 2) for _ in range(9)]
        base = telegram.RECONNECT_SEC
        self.assertEqual(delays[:4], [base, base * 2, base * 4, base * 8])  # 第一次断开仍然很快，之后翻倍
        self.assertEqual(delays[-1], telegram.RECONNECT_MAX_SEC)
        self.assertEqual(delays, sorted(delays))

    def test_a_stable_connection_resets_the_wait(self):
        backoff = telegram.Backoff()
        for _ in range(4):
            self.drop_after(backoff, 2)
        self.assertEqual(self.drop_after(backoff, telegram.STABLE_SEC + 1), telegram.RECONNECT_SEC)
        self.assertEqual(self.drop_after(backoff, 2), telegram.RECONNECT_SEC)  # 重新从头算

    def test_dropping_before_ever_connecting_counts_as_a_quick_drop(self):
        backoff = telegram.Backoff()
        self.assertEqual(backoff.next_delay(), telegram.RECONNECT_SEC)
        self.assertEqual(backoff.next_delay(), telegram.RECONNECT_SEC * 2)


class TestSessionInvalidated(unittest.IsolatedAsyncioTestCase):
    def test_identifies_revoked_and_duplicated_session_errors(self):
        from telethon.errors import (
            AccessTokenInvalidError,
            AuthKeyDuplicatedError,
            AuthKeyInvalidError,
            AuthKeyUnregisteredError,
            SessionExpiredError,
            SessionRevokedError,
        )
        for cls in (AuthKeyDuplicatedError, AuthKeyUnregisteredError, AuthKeyInvalidError,
                    SessionRevokedError, SessionExpiredError):
            with self.subTest(error=cls.__name__):
                self.assertTrue(telegram.session_invalidated(cls(request=None)))
        self.assertFalse(telegram.session_invalidated(AccessTokenInvalidError(request=None)))
        self.assertFalse(telegram.session_invalidated(ConnectionError("reset")))

    async def test_reset_session_disconnects_and_removes_sqlite_sidecars(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root) / "controlbot.session"
            sidecars = [Path(f"{base}{s}") for s in ("", "-journal", "-wal", "-shm")]
            for p in sidecars:
                p.write_bytes(b"data")

            class Client:
                disconnects = 0
                session = types.SimpleNamespace(
                    filename=str(base),
                    delete=lambda: base.unlink(missing_ok=True) or True,
                )

                async def disconnect(self):
                    self.disconnects += 1

            client = Client()
            self.assertTrue(await telegram.reset_session(client, base))
            self.assertEqual(client.disconnects, 1)
            self.assertTrue(all(not p.exists() for p in sidecars))


class TestSessionPointerProtocol(unittest.TestCase):
    def test_pointer_activation_fingerprint_and_safe_fallback(self):
        import stat
        with tempfile.TemporaryDirectory() as root:
            base = Path(root) / "userbot.session"
            base.write_bytes(b"legacy")
            self.assertEqual(telegram.active_session_path(base), base)

            # 非法指针内容回退到传统 base_path
            ptr = telegram.session_pointer(base)
            for bad in ("", "../evil.session", "sub/a.session", "sub\\a.session", "a..b.session", ".hidden.session", "noext"):
                ptr.write_text(f"{bad}\n", encoding="utf-8")
                self.assertEqual(telegram.active_session_path(base), base, bad)

            # 生成新代次并原子激活：不删除旧文件，指针权限 0o600
            gen1 = telegram.new_generation_session_path(base)
            gen1.write_bytes(b"gen-1")
            telegram.activate_session(base, gen1)
            self.assertEqual(telegram.active_session_path(base), gen1)
            self.assertEqual(stat.S_IMODE(ptr.stat().st_mode), 0o600)
            self.assertTrue(base.exists())  # 绝不在激活时删旧文件

            fp1 = telegram.session_fingerprint(base)
            self.assertEqual(fp1[0], str(gen1))
            self.assertIsNotNone(fp1[1])

            # 再切换一代次，并放置进行中的 web 临时文件与旧 sidecar
            gen2 = telegram.new_generation_session_path(base)
            gen2.write_bytes(b"gen-2")
            Path(f"{gen1}-journal").write_bytes(b"j1")
            Path(f"{base}-wal").write_bytes(b"w0")
            web_tmp = Path(root) / "userbot.web-inprogress.session"
            web_tmp.write_bytes(b"logging-in")
            telegram.activate_session(base, gen2)
            self.assertNotEqual(telegram.session_fingerprint(base), fp1)

            # keep=gen1 时保留 gen1 与当前活跃 gen2，不碰 web 临时文件
            removed = telegram.cleanup_stale_sessions(base, keep=gen1)
            self.assertEqual(removed, 1)  # 仅清理不再活跃的传统 base
            self.assertTrue(gen1.exists())
            self.assertTrue(gen2.exists())
            self.assertFalse(base.exists())
            self.assertFalse(Path(f"{base}-wal").exists())
            self.assertTrue(web_tmp.exists())

            # 释放 gen1 后再次清理
            removed2 = telegram.cleanup_stale_sessions(base)
            self.assertEqual(removed2, 1)
            self.assertFalse(gen1.exists())
            self.assertFalse(Path(f"{gen1}-journal").exists())
            self.assertTrue(gen2.exists())
            self.assertTrue(web_tmp.exists())

            telegram.clear_session_pointer(base)
            self.assertFalse(ptr.exists())
            self.assertEqual(telegram.active_session_path(base), base)


if __name__ == "__main__":
    unittest.main()
