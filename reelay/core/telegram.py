"""Telethon 客户端的共用约定：断线后由 Reelay 自己重新连接，不交给 Telethon 自动重连。

Telethon 自动重连时，经透明代理（TUN）的连接在代理上游不通时也能「连上」，随即被重置，于是无休止地重连：
期间 ``is_connected()`` 一直为真，看不出已经断了；每次重连后它还会排一个请求，网络恢复时这些请求一齐发出，
被 Telegram 限流（HTTP 429），处理更新的循环随之出错。关掉自动重连后，连接被重置、或 Telethon 自己的心跳
ping 没有回应时，``run_until_disconnected()`` 立即结束，由监听与控制 Bot 用新的客户端重新连接。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

CLIENT_OPTIONS = {"auto_reconnect": False}  # 监听与控制 Bot 的 TelegramClient 都带上
CONNECT_TIMEOUT = 60  # 一次连接（含确认登录）最多等多久
RECONNECT_SEC = 5     # 断线后过多久重新连接；还连不上时按各自的重试间隔再试
RECONNECT_MAX_SEC = 300  # 连上又很快断开时，重新连接的等待逐次翻倍，最长等这么久
STABLE_SEC = 60       # 连上后撑过这么久才算稳定：之后再断开，等待从 RECONNECT_SEC 重新算起


def transient(exc: BaseException) -> bool:
    """网络或 Telegram 那边的临时问题（连不上、超时、连接被重置、限流、服务端出错）：稍后重试即可。"""
    if isinstance(exc, (OSError, EOFError)):  # 含 ConnectionError、TimeoutError 与连接被关闭时的 IncompleteReadError
        return True
    from telethon.errors import FloodError, InvalidBufferError, ServerError  # 延迟导入
    return isinstance(exc, (FloodError, InvalidBufferError, ServerError))


def retry_delay(exc: BaseException | None, default: float) -> float:
    """连不上之后等多久再试：被 Telegram 限流（FloodWait）时至少等它要求的秒数，再留 1 秒余量；其他情况用 default。"""
    if exc is not None:
        from telethon.errors import FloodWaitError  # 延迟导入
        if isinstance(exc, FloodWaitError):
            return max(default, exc.seconds + 1)
    return default


class Backoff:
    """断线后重新连接的等待时间：连接撑不到 STABLE_SEC 就又断开（连上又被重置）时逐次翻倍，最长 RECONNECT_MAX_SEC。

    连上又断开的循环里，每次重连都要新建客户端、核对来源并补拉历史消息，固定几秒一次很容易触发 Telegram 限流。
    """

    def __init__(self) -> None:
        self._connected_at: float | None = None
        self._quick_drops = 0

    def connected(self) -> None:
        self._connected_at = time.monotonic()

    def next_delay(self) -> float:
        """刚断开：返回重新连接前要等多久。"""
        lived = time.monotonic() - self._connected_at if self._connected_at is not None else 0.0
        self._connected_at = None
        self._quick_drops = 0 if lived >= STABLE_SEC else self._quick_drops + 1
        return min(RECONNECT_SEC * 2 ** max(0, self._quick_drops - 1), max(RECONNECT_SEC, RECONNECT_MAX_SEC))


def describe(exc: BaseException) -> str:
    """连不上的原因（给 health 与日志）。"""
    return str(exc) or ("连接超时" if isinstance(exc, TimeoutError) else type(exc).__name__)


async def disconnect(client: Any) -> None:
    """断开 Telethon 客户端并消费 ``client.disconnected`` 里残留的异常。

    关掉自动重连后，连接在握手阶段断开时 Telethon 会把同一异常同时写入请求 Future 与
    ``client.disconnected``；若客户端尚未进入 ``run_until_disconnected()`` 就失败并被丢弃，
    后者无人读取，GC 回收时会由 asyncio 刷出 ``Future exception was never retrieved``。
    """
    if client is None:
        return
    await client.disconnect()
    disconnected = getattr(client, "disconnected", None)
    if isinstance(disconnected, asyncio.Future) and disconnected.done() and not disconnected.cancelled():
        disconnected.exception()


class _OwnReconnect(logging.Filter):
    """关掉自动重连后，Telethon 每次断线都以 ERROR 记一条「自动重连失败 0 次」；重连由 Reelay 负责，不记这条。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.msg == "Automatic reconnection failed %d time(s)" and record.args == (0,))


logging.getLogger("telethon.network.mtprotosender").addFilter(_OwnReconnect())
