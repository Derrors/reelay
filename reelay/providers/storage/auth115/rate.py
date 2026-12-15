"""115 请求治理：分级限流、全局风控冷却与跨进程刷新锁。"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import nullcontext
from typing import Any, Callable, TypeVar
from urllib.parse import urlsplit

from ....core import filelock, runtime
from ....core.contracts import StorageBusy
from ..settings import MIN_QPS, P115_DEFAULTS
from .errors import RiskRefused, cooldown_text, risk_cooldown_sec, risk_reason

log = logging.getLogger("reelay.115auth")

LANES = ("open", "cookie", "share")  # 开放平台接口、cookie 文件接口、分享接口，各自限流

T = TypeVar("T")


class _RateGate:
    """线程安全的最小间隔限流器：每次取号时按当时配置的速率排队。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next = 0.0

    def acquire(self, qps: float) -> None:
        """按 qps 排到下一个发送时刻并等到那时；不合理的 0 或负数按最慢处理，不当作不限速。"""
        interval = 1.0 / max(qps, MIN_QPS)
        with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next - now)
            self._next = max(now, self._next) + interval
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
    def _qps(lane: str) -> float:
        key = f"{lane}_qps"
        return float(runtime.get(f"p115.{key}", P115_DEFAULTS[key]))

    def cooldown(self) -> tuple[float, str] | None:
        """风控冷却中时返回（结束时间, 原因）；没有冷却时为 None。"""
        with self._cooldown_lock:
            if self._cooldown_until > time.time():
                return self._cooldown_until, self._cooldown_reason
        return None

    def _refuse_if_cooling(self) -> None:
        cooling = self.cooldown()
        if cooling:
            raise StorageBusy(cooldown_text(*cooling), cooling[0])

    def _wait_for_request(self, lane: str) -> None:
        """限流；风控冷却期间不发请求，立即抛 StorageBusy。排队等待期间别的请求触发了风控时，醒来后同样不发。"""
        self._refuse_if_cooling()
        self._gates[lane].acquire(self._qps(lane))
        self._refuse_if_cooling()

    def _governed(self, lane: str, call: Callable[[], T]) -> T:
        """经过请求治理发一次请求：按通道限流，风控冷却期间不发（StorageBusy）。回应或异常是风控时进入全局冷却并抛
        RiskRefused（也是 StorageBusy）：触发冷却的这一次与冷却期间被挡下的请求一样，调用方都按 StorageBusy 处理。"""
        self._wait_for_request(lane)
        try:
            result = call()
        except StorageBusy:
            raise  # 嵌套的治理请求（如 SDK 续期令牌）已经处理过
        except Exception as exc:
            self._observe(exc)
            raise
        self._observe(result)
        return result

    def sync_cooldown(self, saved: dict[str, Any] | None) -> tuple[float, str] | None:
        """采用库里记下的风控冷却 {until, reason}（另一个进程触发的，或主进程重启前没结束的）：
        比本进程的冷却结束得晚就接着它冷却；返回同步后的冷却状态。"""
        if isinstance(saved, dict):
            until = float(saved.get("until") or 0)
            with self._cooldown_lock:
                if until > max(self._cooldown_until, time.time()):
                    self._cooldown_until = until
                    self._cooldown_reason = str(saved.get("reason") or "")[:200]
        return self.cooldown()

    def _enter_cooldown(self, reason: str) -> float:
        """进入全局风控冷却，返回冷却结束的时间。"""
        seconds = risk_cooldown_sec()
        with self._cooldown_lock:
            self._cooldown_until = max(self._cooldown_until, time.time() + seconds)
            self._cooldown_reason = reason[:200]
            until = self._cooldown_until
        log.warning("115 触发风控，所有接口冷却 %s 秒：%s", seconds, reason[:120])
        return until

    def _refresh_file_lock(self):
        """跨进程互斥刷新，避免两个进程同时消费同一个 refresh_token（锁文件 <凭证文件>.refresh.lock）。"""
        if self.path is None:
            return nullcontext()
        return filelock.exclusive(self.path.with_name(self.path.name + ".refresh"))

    def _observe(self, outcome: Any) -> None:
        """回应或异常是风控时进入全局冷却并抛 RiskRefused（异常时以它为起因）。"""
        reason = risk_reason(outcome)
        if reason:
            refused = RiskRefused(reason, self._enter_cooldown(reason), outcome)
            if isinstance(outcome, BaseException):
                raise refused from outcome
            raise refused

    def _managed_client_class(self, base_cls):
        store = self

        class ManagedClient(base_cls):
            def request(self, /, url, method="GET", payload=None, *, async_=False, **kwargs):
                if async_:
                    raise NotImplementedError("Reelay 只使用同步的 115 客户端（在线程里调用）")
                parent = super(ManagedClient, self)
                return store._governed(store._request_lane(url),
                                       lambda: parent.request(url, method, payload, async_=False, **kwargs))

        return ManagedClient
