"""Telegram 重新连接的等待：连上又断开时逐次拉长，被限流（FloodWait）时遵守 Telegram 要求的时间。"""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from telethon.errors import FloodWaitError

from reelay.core import telegram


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
        with patch("reelay.core.telegram.time.monotonic", side_effect=[1000.0, 1000.0 + lived]):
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


if __name__ == "__main__":
    unittest.main()
