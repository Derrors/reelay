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
import os
import re
import secrets
import tempfile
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


def _valid_session_name(name: str) -> bool:
    """活跃指针仅允许指向同目录下的安全 .session 文件名。"""
    return (
        bool(name)
        and not name.startswith(".")
        and name.endswith(".session")
        and "/" not in name
        and "\\" not in name
        and ".." not in name
        and Path(name).name == name
    )


def session_pointer(base_path: Path | str) -> Path:
    """活跃会话指针文件路径（如 data/userbot.session.active）。"""
    base = Path(base_path)
    return base.with_name(f"{base.name}.active")


def active_session_path(base_path: Path | str) -> Path:
    """当前应打开的会话文件路径：存在合法指针时指向对应代次文件，否则回退传统 base_path。"""
    base = Path(base_path)
    ptr = session_pointer(base)
    try:
        lines = ptr.read_text(encoding="utf-8").splitlines()
    except OSError:
        return base
    if not lines:
        return base
    name = lines[0].strip()
    if _valid_session_name(name):
        return base.parent / name
    return base


def new_generation_session_path(base_path: Path | str) -> Path:
    """生成同目录下的独立代次会话路径，避免覆盖运行中 Worker 持有的旧 SQLite 文件。"""
    base = Path(base_path)
    return base.parent / f"{base.stem}.gen-{secrets.token_hex(8)}.session"


def activate_session(base_path: Path | str, target_path: Path | str) -> None:
    """原子切换活跃指针到 target_path；绝不在此删除旧文件，由 Worker 释放句柄后再清理。"""
    base, target = Path(base_path), Path(target_path)
    if target.parent.resolve() != base.parent.resolve():
        raise ValueError("目标会话文件必须与基准会话在同一目录")
    if not _valid_session_name(target.name):
        raise ValueError(f"无效的会话文件名：{target.name}")
    if not target.exists():
        raise FileNotFoundError(f"目标会话文件不存在：{target}")
    ptr = session_pointer(base)
    ptr.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{ptr.name}.", dir=ptr.parent)
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{target.name}\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, ptr)
    finally:
        tmp.unlink(missing_ok=True)


def session_fingerprint(base_path: Path | str) -> tuple[str, tuple[int, int, int] | None]:
    """返回 (当前活跃会话路径, (ino, mtime_ns, size) 或 None)，用于感知指针切换与外部覆写/删除。"""
    active = active_session_path(base_path)
    try:
        st = active.stat()
    except OSError:
        return str(active), None
    return str(active), (st.st_ino, st.st_mtime_ns, st.st_size)


def clear_session_pointer(base_path: Path | str) -> None:
    """安全删除活跃会话指针文件。"""
    session_pointer(base_path).unlink(missing_ok=True)


def _unlink_session_group(path: Path) -> bool:
    """删除单个会话主文件及其 -journal/-wal/-shm 附属文件，返回是否实际删除了任意文件。"""
    removed = False
    for suffix in ("", "-journal", "-wal", "-shm"):
        target = Path(f"{path}{suffix}")
        try:
            target.unlink()
            removed = True
        except OSError:
            pass
    return removed


def cleanup_stale_sessions(base_path: Path | str, *, keep: Path | None = None) -> int:
    """清理不再活跃的旧代次会话文件及附属文件；绝不误删进行中的 *.web-*.session 临时文件。

    仅在 Worker 未持有旧文件句柄时调用。当活跃指针已生效且指向新代次文件时，也会安全清理不再活跃的
    传统 ``base_path``（如 ``userbot.session``）。返回清理的旧会话组数量。
    """
    base = Path(base_path)
    parent = base.parent
    if not parent.is_dir():
        return 0
    active = active_session_path(base)
    protected = {active.name}
    if keep is not None:
        protected.add(Path(keep).name)

    stale_bases: set[Path] = set()
    gen_prefix = f"{base.stem}.gen-"
    for entry in parent.iterdir():
        name = entry.name
        if not name.startswith(gen_prefix):
            continue
        candidate_name = name
        for suffix in ("-journal", "-wal", "-shm"):
            if candidate_name.endswith(suffix):
                candidate_name = candidate_name[:-len(suffix)]
                break
        if candidate_name.endswith(".session") and candidate_name not in protected:
            stale_bases.add(parent / candidate_name)

    removed = 0
    for stale in sorted(stale_bases):
        if _unlink_session_group(stale):
            removed += 1

    # 仅当活跃指针已生效并指向存在的新文件时，才安全清理已退出的传统 base_path
    if (
        session_pointer(base).is_file()
        and active != base
        and active.exists()
        and base.name not in protected
        and _unlink_session_group(base)
    ):
        removed += 1
    return removed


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


async def probe_telegram(proxy_url: str, *, api_id: str | None = None, api_hash: str | None = None) -> None:
    """经代理测试 Telegram 数据中心连通性（不登录），注册到 ``core.proxy`` 供管理台「测试代理」调用。"""
    from telethon import TelegramClient  # 延迟导入
    from telethon.errors import RPCError
    from telethon.sessions import StringSession

    from ...core import proxy

    # 还没填 API ID 时用占位值：Telegram 回了「API ID 无效」也说明经代理连上了
    client = TelegramClient(
        StringSession(),
        int(api_id or 1),
        api_hash or "0" * 32,
        proxy=proxy._telethon_proxy(proxy_url),
        timeout=proxy.PROBE_TIMEOUT,
        connection_retries=0,
        receive_updates=False,
    )
    try:
        await asyncio.wait_for(client.connect(), proxy.PROBE_TIMEOUT * 2)
    except RPCError:
        pass
    except ConnectionError:  # Telethon 只说连接失败，具体原因记在它的日志里
        raise ConnectionError("经代理没能连上 Telegram，检查代理的认证、规则或节点") from None
    finally:
        await disconnect(client)


class _OwnReconnect(logging.Filter):
    """关掉自动重连后，Telethon 每次断线都以 ERROR 记一条「自动重连失败 0 次」；重连由 Reelay 负责，不记这条。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.msg == "Automatic reconnection failed %d time(s)" and record.args == (0,))


logging.getLogger("telethon.network.mtprotosender").addFilter(_OwnReconnect())
