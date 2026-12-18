"""AI 调用健壮性：空 choices 归类、Retry-After 与抖动退避（B3-3）。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from reelay.core import ai
from reelay.core.ai import AIError, _backoff_seconds, _retry_after_seconds, complete_json, request


class _Headers(dict):
    pass


class _RetryError(Exception):
    status_code = 429

    def __init__(self, retry_after=None):
        super().__init__("rate limited")
        self.response = type("_Resp", (), {"headers": _Headers({"retry-after": retry_after}) if retry_after else {}})()


class _ChoicesResponse:
    def __init__(self, choices):
        self.choices = choices
        self.usage = None


class _FakeChat:
    def __init__(self, create):
        self.completions = type("_Comp", (), {"create": staticmethod(create)})()


class _FakeClient:
    def __init__(self, create):
        self.chat = _FakeChat(create)


class TestBackoff(unittest.TestCase):
    def test_retry_after_numeric_parsed(self):
        self.assertEqual(_retry_after_seconds(_RetryError("12")), 12.0)

    def test_retry_after_http_date_ignored(self):
        self.assertIsNone(_retry_after_seconds(_RetryError("Wed, 21 Oct 2099 07:28:00 GMT")))

    def test_retry_after_non_finite_ignored(self):
        self.assertIsNone(_retry_after_seconds(_RetryError("nan")))
        self.assertIsNone(_retry_after_seconds(_RetryError("inf")))

    def test_retry_after_capped_at_60(self):
        self.assertEqual(_backoff_seconds(_RetryError("300"), 10, 0), 60.0)

    def test_exponential_jitter_without_header(self):
        delays = {_backoff_seconds(RuntimeError("x"), 10.0, 0) for _ in range(20)}
        # 10 * 2^0 * uniform(0.8,1.2)
        self.assertTrue(all(8.0 <= d <= 12.0 for d in delays))


class TestCompleteJsonEmptyChoices(unittest.IsolatedAsyncioTestCase):
    async def test_empty_choices_raises_invalid_not_index_error(self):
        async def create(**_params):
            return _ChoicesResponse([])

        with self.assertRaises(AIError) as caught:
            await complete_json(
                _FakeClient(create), model="m", purpose="parse", messages=[],
                schema={"type": "object"}, name="n", validate=lambda x: x, invalid_retries=0)
        self.assertEqual(caught.exception.category, "invalid")


class TestRequestRetryAfter(unittest.IsolatedAsyncioTestCase):
    async def test_sleep_uses_retry_after(self):
        calls = {"n": 0}
        delays: list[float] = []

        async def create(**_params):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _RetryError("5")
            return _ChoicesResponse([type("_M", (), {"message": type("_M2", (), {"content": "{}", "refusal": None})()})()])

        async def fake_sleep(seconds):
            delays.append(seconds)

        with patch.object(ai.asyncio, "sleep", fake_sleep):
            response, _started = await request(_FakeClient(create), purpose="test", model="m")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(delays, [5.0])  # 优先服务端 Retry-After，不做指数抖动
        self.assertTrue(response.choices)


if __name__ == "__main__":
    unittest.main()
