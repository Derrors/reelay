"""115 请求治理：分级限流、全局风控冷却与跨进程刷新锁。"""
from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

from ....core import runtime
from ....core.contracts import StorageBusy
from .errors import MIN_QPS, QPS_DEFAULTS, RISK_CODES, RISK_COOLDOWN_SEC, RISK_MARKERS

log = logging.getLogger("reelay.115auth")


class _RateGate:
    """线程安全的最小间隔限流器。"""

    def __init__(self, qps: float) -> None:
        self._lock = threading.Lock()
        self._next = 0.0
        self.set_qps(qps)

    def set_qps(self, qps: float) -> None:
        self.qps = qps
        self.interval = 1.0 / max(qps, MIN_QPS)  # 不合理的 0 或负数按最慢处理，不当作不限速

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next - now)
            self._next = max(now, self._next) + self.interval
        if wait:
            time.sleep(wait)


class _TrafficMixin:
    """分级限流、风控冷却与托管客户端包装。"""

    @staticmethod
    def _request_lane(url: str) -> str:
        path = urlsplit(str(url)).path.lower()
        if path.startswith("/open/"):
            return "open"
        if "/share/" in path or path.startswith("/share"):
            return "share"
        return "cookie"

    @staticmethod
    def _risk_reason(value: Any) -> str:
        if isinstance(value, dict):
            code = value.get("code", value.get("errno", value.get("status")))
            message = str(value.get("message") or value.get("msg") or value.get("error") or "")
            try:
                numeric_code = int(code) if code is not None else None
            except (TypeError, ValueError):
                numeric_code = None
            if numeric_code in RISK_CODES or any(mark in message for mark in RISK_MARKERS):
                return f"code={code}; {message}"[:200]
            return ""
        text = str(value or "")
        code_hit = any(re.search(rf"(?<!\d){code}(?!\d)", text) for code in RISK_CODES)
        if code_hit or any(mark in text for mark in RISK_MARKERS):
            return text[:200]
        return ""

    @staticmethod
    def _qps(lane: str) -> float:
        value = runtime.get(f"p115.{lane}_qps")
        return float(QPS_DEFAULTS[lane] if value is None else value)

    @property
    def _cooldown_sec(self) -> int:
        value = runtime.get("p115.risk_cooldown_sec")
        return max(1, int(RISK_COOLDOWN_SEC if value is None else value))

    def cooldown(self) -> tuple[float, str] | None:
        """风控冷却中时返回（结束时间, 原因）；没有冷却时为 None。"""
        with self._cooldown_lock:
            if self._cooldown_until > time.time():
                return self._cooldown_until, self._cooldown_reason
        return None

    def _wait_for_request(self, lane: str) -> None:
        """限流；风控冷却期间不发请求，立即抛 StorageBusy。"""
        cooling = self.cooldown()
        if cooling:
            until, reason = cooling
            minutes = max(1, round((until - time.time()) / 60))
            raise StorageBusy(f"115 触发风控，冷却中，约 {minutes} 分钟后恢复（{reason[:60]}）", until)
        gate = self._gates[lane]
        if gate.qps != self._qps(lane):
            gate.set_qps(self._qps(lane))
        gate.acquire()

    def restore_cooldown(self, until: float, reason: str) -> None:
        """接着上次没结束的风控冷却（主进程重启或跨进程同步，见 Worker.check_cooldown / web.storage）。"""
        with self._cooldown_lock:
            self._cooldown_until = max(self._cooldown_until, until)
            self._cooldown_reason = reason[:200]

    def sync_cooldown(self, saved: dict[str, Any] | None) -> tuple[float, str] | None:
        """从持久化记录同步风控冷却（跨进程共享冷却窗口），返回当前是否处于冷却中。"""
        if isinstance(saved, dict):
            until = float(saved.get("until") or 0)
            if until > time.time():
                self.restore_cooldown(until, str(saved.get("reason") or ""))
        return self.cooldown()

    def _enter_cooldown(self, reason: str) -> None:
        until = time.time() + self._cooldown_sec
        with self._cooldown_lock:
            self._cooldown_until = max(self._cooldown_until, until)
            self._cooldown_reason = reason[:200]
        log.warning("115 触发风控，所有接口冷却 %s 秒：%s", self._cooldown_sec, reason[:120])

    @contextmanager
    def _refresh_file_lock(self):
        """跨进程互斥刷新，避免两个进程同时消费同一个 refresh_token。"""
        if self.path is None:
            yield
            return
        lock_path = self.path.with_suffix(self.path.suffix + ".refresh.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as fh:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except ImportError:
                pass
            try:
                yield
            finally:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except ImportError:
                    pass

    def _after_request(self, result: Any) -> Any:
        reason = self._risk_reason(result)
        if reason:
            self._enter_cooldown(reason)
        return result

    def _managed_client_class(self, base_cls):
        store = self

        class ManagedClient(base_cls):
            def request(self, /, url, method="GET", payload=None, *, async_=False, **kwargs):
                if async_:
                    raise NotImplementedError("Reelay 只使用同步的 115 客户端（在线程里调用）")
                lane = store._request_lane(url)
                store._wait_for_request(lane)
                try:
                    return store._after_request(super().request(
                        url, method, payload, async_=False, **kwargs))
                except Exception as exc:
                    reason = store._risk_reason(exc)
                    if reason:
                        store._enter_cooldown(reason)
                    raise

        return ManagedClient
