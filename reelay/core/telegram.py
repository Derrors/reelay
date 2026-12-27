"""Telethon 客户端的共用约定：断线后由 Reelay 自己重新连接，不交给 Telethon 自动重连。

Telethon 自动重连时，经透明代理（TUN）的连接在代理上游不通时也能「连上」，随即被重置，于是无休止地重连：
期间 ``is_connected()`` 一直为真，看不出已经断了；每次重连后它还会排一个请求，网络恢复时这些请求一齐发出，
被 Telegram 限流（HTTP 429），处理更新的循环随之出错。关掉自动重连后，连接被重置、或 Telethon 自己的心跳
ping 没有回应时，``run_until_disconnected()`` 立即结束，由监听与控制 Bot 用新的客户端重新连接。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

CLIENT_OPTIONS = {"auto_reconnect": False}  # 监听与控制 Bot 的 TelegramClient 都带上
CONNECT_TIMEOUT = 60  # 一次连接（含确认登录）最多等多久
RECONNECT_SEC = 5     # 断线后过多久重新连接；还连不上时按各自的重试间隔再试
RECONNECT_MAX_SEC = 300  # 连上又很快断开时，重新连接的等待逐次翻倍，最长等这么久
STABLE_SEC = 60       # 连上后撑过这么久才算稳定：之后再断开，等待从 RECONNECT_SEC 重新算起
SETTINGS_POLL_SEC = 2  # 等待重试期间多久看一次设置：在管理台改好后不用等满重试间隔


def transient(exc: BaseException) -> bool:
    """网络或 Telegram 那边的临时问题（连不上、超时、连接被重置、代理出错、限流、服务端出错）：稍后重试即可。

    代理拒绝转发（SOCKS 握手失败、HTTP 代理返回错误等）时 python-socks 抛 ``ProxyError``，它不是 OSError：
    要单独认出来，否则代理故障会被当成 Telegram 拒绝了凭证。
    """
    if isinstance(exc, (OSError, EOFError)):  # 含 ConnectionError、TimeoutError 与连接被关闭时的 IncompleteReadError
        return True
    from telethon.errors import FloodError, InvalidBufferError, ServerError  # 延迟导入
    try:
        from python_socks import ProxyError
    except ImportError:  # 没装 python-socks 就不会走 SOCKS 代理，也就不会有它的错误
        return isinstance(exc, (FloodError, InvalidBufferError, ServerError))
    return isinstance(exc, (ProxyError, FloodError, InvalidBufferError, ServerError))


def peer(ref: Any) -> Any:
    """Telegram 会话的引用：数字 ID（含频道、群组的 ``-100…``）写成字符串时转成 int，用户名等原样返回。

    Telethon 把数字字符串当作电话号码解析（找不到就抛 ValueError），设置与库里存的会话 ID 都是字符串，
    发消息、改消息、读来源前都要经过这里。
    """
    if isinstance(ref, str) and re.fullmatch(r"-?\d+", ref.strip()):
        return int(ref.strip())
    return ref


def retry_delay(exc: BaseException | None, default: float) -> float:
    """连不上之后等多久再试：被 Telegram 限流（FloodWait）时至少等它要求的秒数，再留 1 秒余量；其他情况用 default。"""
    if exc is not None:
        from telethon.errors import FloodWaitError  # 延迟导入
        if isinstance(exc, FloodWaitError):
            return max(default, exc.seconds + 1)
    return default


def rejected_delay(rejections: int, base: float) -> float:
    """同一组设置连续被 Telegram 拒绝（Token、API ID / Hash 不对）rejections 次后等多久：从 base 起逐次加倍。"""
    return min(base * 2 ** max(0, rejections - 1), max(base, RECONNECT_MAX_SEC))


async def wait_unless_changed(seconds: float, read: Callable[[], Any], tried: Any) -> bool:
    """等 seconds 秒；其间 ``read()`` 读到的设置与 tried 不同了（如在管理台改好了 Token）就不再等。

    返回设置是否已改动：改了的话调用方应把「被拒绝次数」清零后立即重试。
    """
    until = time.monotonic() + seconds
    while (left := until - time.monotonic()) > 0:
        if read() != tried:
            return True
        await asyncio.sleep(min(SETTINGS_POLL_SEC, left))
    return read() != tried


def api_credentials_rejected(exc: BaseException) -> str | None:
    """API ID / API Hash 被 Telegram 拒绝时给 health 的说明；是其他原因时为 None。监听与控制 Bot 共用这份文案。"""
    from telethon.errors import ApiIdInvalidError, ApiIdPublishedFloodError  # 延迟导入
    if not isinstance(exc, (ApiIdInvalidError, ApiIdPublishedFloodError)):
        return None
    return (f"Telegram API ID / API Hash 不可用（{type(exc).__name__}：{describe(exc)}）："
            "在管理台「设置 → Telegram」中检查并重新填写，改好后自动重新连接")


def session_invalidated(exc: BaseException) -> bool:
    """会话本身已作废（多 IP 并发触发 AuthKeyDuplicatedError 或被远端注销）：旧 session 文件不能再用。"""
    from telethon.errors import (  # 延迟导入
        AuthKeyDuplicatedError,
        AuthKeyInvalidError,
        AuthKeyUnregisteredError,
        SessionExpiredError,
        SessionRevokedError,
    )
    return isinstance(exc, (AuthKeyDuplicatedError, AuthKeyUnregisteredError, AuthKeyInvalidError,
                            SessionRevokedError, SessionExpiredError))


async def reset_session(client: Any, path: Path | str | None = None) -> bool:
    """断开客户端并删除已作废的会话文件（含可能残留的 SQLite 附属文件），供重建会话前调用。"""
    await disconnect(client)
    deleted = False
    session = getattr(client, "session", None)
    session_file = getattr(session, "filename", None)
    if session is not None and hasattr(session, "delete"):
        result = session.delete()
        if inspect.isawaitable(result):
            result = await result
        deleted = bool(result)
    elif path is not None:
        session_file = str(path)
    if isinstance(session_file, str) and session_file and session_file != ":memory:":
        for suffix in ("", "-journal", "-wal", "-shm"):
            target = Path(f"{session_file}{suffix}")
            try:
                target.unlink()
                if not suffix:
                    deleted = True
            except OSError:
                pass
    return deleted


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


def account_info(account: Any) -> dict[str, str] | None:
    """把 Telethon User 对象规整为可展示的账号摘要（id / username / name）。"""
    uid = getattr(account, "id", None)
    if uid is None:
        return None
    username = (getattr(account, "username", None) or "").strip()
    first = (getattr(account, "first_name", None) or "").strip()
    last = (getattr(account, "last_name", None) or "").strip()
    name = " ".join(part for part in (first, last) if part) or (f"@{username}" if username else str(uid))
    return {"id": str(uid), "username": username, "name": name}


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
