"""消息源 Provider（SourceProvider）。

- ``TelegramUserbotSource``（name="telegram"）：用你自己的账号（Telethon）监听多个 bot。
  未配 API ID / Hash、会话还没登录或被 Telegram 拒绝时都不退出：health 报告原因并定时重试（见 _connect），
  ``listen`` 只会被取消，不会自己结束。
  与 Telegram 断开后在进程里重新连接，并补拉断开期间的消息（见 listen 与 ``providers/telegram/client.py``）。

模拟源 ``dryrun`` 在 ``providers/dryrun.py``。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from ...core import paths, proxy, runtime, secret_store
from ...core.contracts import RawMessage
from ...core.registry import register
from . import client as telegram


EmitFn = Callable[[RawMessage], Awaitable[None]]
log = logging.getLogger("reelay.source")
RETRY_SECONDS = 30  # 还没配置 / 没登录 / 连不上时多久重新检查一次；被拒绝时从这里起逐次加倍
LOGIN_HINT = ("监听会话还没有登录：请在管理台「设置 → Telegram」扫码或验证码登录"
              "（或在终端执行 python -m reelay.login），登录后自动接上，不用重启")


# --------------------------------------------------------------------------- #
# Telegram userbot 源
# --------------------------------------------------------------------------- #
@register(kind="provider", ptype="source")
class TelegramUserbotSource:
    name = "telegram"

    def __init__(self) -> None:
        self._client = None
        self._authorized = False
        self._account: dict[str, str] | None = None
        self._problem: tuple[str, str] | None = None  # (状态, 说明)：还没配置、没登录或连不上
        self._targets: list[str] = []
        self._session = str(paths.USERBOT_SESSION)
        self._connected_session: Path | None = None
        self._connected_target: tuple[str, int | None] | None = None
        self._watermark: Callable[[str], int | None] | None = None
        self._store: Any = None
        self.backfilled = 0
        self.backfill_done = False  # 本次监听的启动补拉已结束（含失败），日报据此决定何时发送
        self._down_at: float | None = None  # 与 Telegram 断开的时刻（单调时钟），重新连上后清空
        self._connected_with: tuple | None = None  # 当前（上一次）连接用的设置，断开后的等待据此察觉设置改动

    def configure(self, targets: list[str]) -> None:
        self._targets = [target.strip().lower() for target in targets]

    def bind_watermark(self, lookup: Callable[[str], int | None]) -> None:
        """注入「来源 → 已接收最大消息 ID」查询；未注入则不补拉。"""
        self._watermark = lookup

    def bind_store(self, store: Any) -> None:
        """注入内核 Store，用于响应管理台发起的个人号登出握手与状态清理。"""
        self._store = store

    def _active_store(self) -> Any:
        if self._store is not None:
            return self._store
        try:
            return runtime.services().store
        except RuntimeError:
            return None

    def _pending_logout(self) -> dict[str, Any] | None:
        store = self._active_store()
        if store is None:
            return None
        req = store.state_get("telegram", "logout_request")
        return req if isinstance(req, dict) and req.get("nonce") else None

    def matches(self, event: Any) -> bool:
        identities = {_peer_name(event).lower(), str(getattr(event, "sender_id", "")),
                      str(getattr(event, "chat_id", ""))}
        return bool(set(self._targets) & identities)

    def health(self) -> dict:
        """连接状态；断开后重连期间带 down_for（已断开的秒数），告警与恢复提醒据此计时。"""
        connected = bool(self._client and self._client.is_connected())
        if self._problem:
            status, error = self._problem
            out = {"status": status, "error": error}
        elif connected and self._authorized:
            return {"status": "connected", **({"account": self._account} if self._account else {})}
        else:
            out = {"status": "connecting" if connected else "disconnected"}
        if self._down_at is not None and out["status"] in ("connecting", "disconnected"):
            out["down_for"] = round(time.monotonic() - self._down_at)
        return out

    async def close(self) -> None:
        """断开并丢弃当前客户端；重复调用不会重复断开。"""
        client, self._client, self._authorized, self._account = self._client, None, False, None
        self._connected_session = None
        self._connected_target = None
        await telegram.disconnect(client)

    async def listen(self, emit: EmitFn) -> None:
        from telethon import events  # 延迟导入

        self.backfill_done = False
        ready = asyncio.Event()

        # 过滤在回调中读取当前目标列表，热更新无需重建会话；空列表不监听任何来源。
        async def _handler(event):
            await ready.wait()
            if not self._authorized:
                return
            if _peer_name(event) == "unknown" and hasattr(event, "get_chat"):
                try:
                    await event.get_chat()  # 少数短更新没有实体缓存时，补取来源标识。
                except Exception as exc:
                    if not telegram.transient(exc):
                        raise
                    log.warning("补取消息来源失败（%s），跳过本次更新，重连后将自动补拉", telegram.describe(exc))
                    return
            if not self.matches(event):
                return
            msg = event.message
            urls = _extract_urls(msg)
            await emit(RawMessage(
                source=_peer_name(event),
                msg_id=str(msg.id),
                text=msg.raw_text or "",
                urls=urls,
            ))

        backoff = telegram.Backoff()
        try:
            while True:  # 只会被取消：没配置、没登录、被拒绝与断开都在这里等着再连，不让进程退出
                ready.clear()
                self._client = await self._connect(
                    lambda client: client.add_event_handler(_handler, events.NewMessage()))
                backoff.connected()
                if self._down_at is not None:
                    log.info("Telegram 监听已重新连上")
                    self._down_at = None
                # 断开（连接被重置、心跳没有回应、处理更新出错、管理台切换会话或请求登出）后用新的客户端重新连接
                error = None
                event_kind, event_payload = "disconnected", None
                # 优先使用 _connect 实际打开的会话目标，避免连接完成到开始监听之间发生指针切换时漏检
                connected_target = self._connected_target or _session_target(self._session)
                try:
                    # 放行实时消息之前记下各来源的水位：实时消息会推高水位，之后再读会漏掉停机或断开期间的消息
                    marks = await self._watermarks()
                    self._authorized = True
                    ready.set()
                    try:
                        await self.backfill(emit, marks)
                    except Exception as exc:  # 补拉失败不影响实时监听
                        log.warning("历史消息补拉失败：%s", exc)
                    finally:
                        self.backfill_done = True
                    event_kind, event_payload = await self._wait_disconnected_or_replaced(connected_target)
                    reason = {"replaced": "会话文件已更新", "logout": "收到登出请求"}.get(event_kind, "连接已断开")
                except Exception as exc:
                    error, reason = exc, f"{type(exc).__name__}：{telegram.describe(exc)}"
                if event_kind == "logout":
                    log.info("收到管理台 Telegram 登出请求，正在注销并清理当前监听会话")
                    await self._handle_logout(event_payload)
                    continue
                if event_kind == "replaced":
                    log.info("Telegram 监听会话文件已更新，正在切换到新会话")
                    await self.close()
                    telegram.cleanup_stale_sessions(Path(self._session))
                    continue
                self._down_at = time.monotonic()
                delay = telegram.retry_delay(error, backoff.next_delay())  # 连上又断开时逐次拉长；被限流时遵守它要求的时间
                log.info("Telegram 监听断开（%s），%.0f 秒后重新连接", reason, delay)
                await self.close()
                # 与 _connect 一样：等待期间在管理台改了 API ID / Hash 或代理、或切换了会话文件就不再等
                fingerprint = telegram.session_fingerprint(self._session)
                await telegram.wait_unless_changed(
                    delay, lambda: (_settings(), telegram.session_fingerprint(self._session)),
                    (self._connected_with, fingerprint),
                )
        finally:
            ready.set()
            await self.close()

    async def _connect(self, setup: Callable[[Any], None]) -> Any:
        """连上 Telegram 并确认会话登录的是个人账号，返回客户端。

        API ID / Hash 在管理台「设置 → Telegram」填写，会话用 ``python -m reelay.login`` 建立（需要交互输入，
        不能在这里做）；做不到时记下原因交给 health 并稍后再试，只会被取消、不会抛出：还没配置、没登录与连不上时
        每 RETRY_SECONDS 秒（被限流时等够它要求的时间），API ID / Hash 被拒绝等重试多半没用的问题逐次加倍、
        最长 RECONNECT_MAX_SEC 秒。每次都重新读取 API ID / Hash 与网络代理，等待期间它们有改动就立即再试：
        在管理台改好后自动接上，不用重启。
        """
        from telethon import TelegramClient  # 延迟导入

        reported, rejections = None, 0
        while True:
            wait = RETRY_SECONDS
            settings = api_id, api_hash, via = _settings()
            if not (api_id and api_hash):
                problem = ("not_configured", "未配置 Telegram API ID / API Hash：在管理台「设置 → Telegram」中填写")
            else:
                client = None
                base_session = Path(self._session)
                active_path = telegram.active_session_path(base_session)
                telegram.cleanup_stale_sessions(base_session, keep=active_path)
                existed_before = active_path.exists()
                created_ino: int | None = None
                try:
                    client = TelegramClient(str(active_path), int(api_id), api_hash, catch_up=True, proxy=via,
                                            **telegram.CLIENT_OPTIONS)
                    if not existed_before:
                        created_ino = _path_inode(active_path)
                    setup(client)
                    problem = await asyncio.wait_for(self._login_problem(client), telegram.CONNECT_TIMEOUT)
                except Exception as exc:
                    if telegram.transient(exc):
                        hint = "，请检查代理是否可用" if via else "；国内网络需要在「设置 → 网络代理」中配置代理"
                        problem = ("disconnected", f"连不上 Telegram：{telegram.describe(exc)}{hint}")
                        wait = telegram.retry_delay(exc, RETRY_SECONDS)  # 被限流时等够它要求的时间
                    else:
                        problem = ("error", _rejected(exc))
                        rejections += 1
                        wait = telegram.rejected_delay(rejections, RETRY_SECONDS)
                except BaseException:
                    await telegram.disconnect(client)
                    raise
                if problem is None:
                    self._problem, self._connected_with, self._connected_session = None, settings, active_path
                    self._connected_target = (str(active_path), _path_inode(active_path))
                    return client
                await telegram.disconnect(client)
                # 未登录状态下 Telethon 会原地创建空的 SQLite 会话文件：清理它以免管理台误判为已存在会话
                if (
                    not existed_before
                    and created_ino is not None
                    and problem[0] == "not_logged_in"
                    and telegram.active_session_path(base_session) == active_path
                    and _path_inode(active_path) == created_ino
                ):
                    await telegram.reset_session(None, active_path)
            if problem[0] != "error":
                rejections = 0
            self._problem = problem
            if problem != reported:
                log.warning("Telegram 监听没有连上：%s", problem[1])
                reported = problem
            fingerprint = telegram.session_fingerprint(self._session)
            if await telegram.wait_unless_changed(
                wait, lambda: (_settings(), telegram.session_fingerprint(self._session)), (settings, fingerprint)
            ):
                rejections = 0

    async def _handle_logout(self, request: dict[str, Any]) -> None:
        """响应管理台登出：优先用当前在线连接执行服务端 log_out，释放句柄后再彻底清理本地会话并写回确认。"""
        nonce = str(request.get("nonce") or "")
        store = self._active_store()
        if store is not None and nonce:
            store.state_set("telegram", "logout_request", {**request, "claimed_at": time.time()})
        server_logged_out = False
        if self._client is not None:
            try:
                server_logged_out = bool(await asyncio.wait_for(self._client.log_out(), timeout=5))
            except Exception as exc:
                log.warning("Telegram 监听会话服务端登出失败（已降级清理本地会话）：%s", exc)
        base_session = Path(self._session)
        active_path = self._connected_session or telegram.active_session_path(base_session)
        await self.close()
        await telegram.reset_session(None, active_path)
        if active_path != base_session:
            await telegram.reset_session(None, base_session)
        telegram.clear_session_pointer(base_session)
        telegram.cleanup_stale_sessions(base_session)
        if store is not None:
            store.state_delete("telegram", "account")
            store.state_delete("telegram", "logout_request")
            store.state_set("telegram", "logout_ack", {
                "nonce": nonce,
                "server_logged_out": server_logged_out,
                "at": time.time(),
            })
        self._down_at = None
        self._problem = ("not_logged_in", LOGIN_HINT)

    async def _wait_disconnected_or_replaced(
        self, connected_target: tuple[str, int | None]
    ) -> tuple[str, Any]:
        """等客户端断开；期间若活跃会话切换、文件被替换/删除，或收到登出请求，主动结束并立即处理。"""
        poll_sec = min(telegram.SETTINGS_POLL_SEC, 0.25)

        async def _watch() -> tuple[str, Any]:
            while True:
                if (req := self._pending_logout()) is not None:
                    return "logout", req
                if _session_target(self._session) != connected_target:
                    return "replaced", None
                await asyncio.sleep(poll_sec)

        run_task = asyncio.create_task(self._client.run_until_disconnected())
        watch_task = asyncio.create_task(_watch())
        try:
            done, _ = await asyncio.wait({run_task, watch_task}, return_when=asyncio.FIRST_COMPLETED)
            if watch_task in done and run_task not in done:
                run_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await run_task
                return watch_task.result()
            run_task.result()  # 重新抛出 run_until_disconnected 的异常
            return "disconnected", None
        finally:
            for task in (watch_task, run_task):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    async def _login_problem(self, client) -> tuple[str, str] | None:
        """连上并确认会话登录的是个人账号；有问题时返回 (状态, 说明)。"""
        await client.connect()
        if not await client.is_user_authorized():
            return "not_logged_in", LOGIN_HINT
        me = await client.get_me()
        if getattr(me, "bot", True):
            return "not_logged_in", ("监听会话登录的是 Bot，需要个人账号："
                                     f"删除 {paths.USERBOT_SESSION.name} 后重新登录（管理台「设置 → Telegram」或 python -m reelay.login）")
        self._account = telegram.account_info(me)
        return None

    async def _watermarks(self) -> list[tuple[Any, str, int]]:
        """每个来源的（实体, 来源标识, 水位）。首次监听（无水位）的来源不补拉；找不到的来源跳过，不影响其余来源。"""
        if not self._watermark:
            return []
        marks = []
        for target in list(self._targets):
            try:
                entity = await self._client.get_entity(telegram.peer(target))
            except Exception as exc:
                log.warning("补拉：找不到来源 %s（%s），跳过", target, exc)
                continue
            source = _entity_name(entity)
            mark = self._watermark(source)
            if mark is not None:
                marks.append((entity, source, mark))
        return marks

    async def backfill(self, emit: EmitFn, marks: list[tuple[Any, str, int]] | None = None) -> int:
        """补拉每个来源水位之后、最近 max_days 天内最新的 limit 条消息，按时间顺序入库。

        marks 是监听开始时记下的水位（见 _watermarks），省略时现在读取。从最新往旧读取：停机很久时
        优先补最近的消息（较早的分享大多已失效），遇到超过 max_days 的消息即停止，上限只计入需要补拉的消息。
        一个来源读取失败只跳过这个来源。
        """
        limit = int(runtime.get("telegram.backfill_limit", 200))
        max_age = float(runtime.get("telegram.backfill_max_days", 7)) * 86400
        if limit <= 0:
            return 0
        total = 0
        for entity, source, mark in (await self._watermarks() if marks is None else marks):
            recent, truncated = [], False
            try:
                async for msg in self._client.iter_messages(entity, min_id=mark):
                    date = getattr(msg, "date", None)
                    if date is not None and time.time() - date.timestamp() > max_age:
                        break  # 消息按时间倒序，之后的都更旧
                    if getattr(msg, "action", None):
                        continue  # 服务消息（置顶、入群等）
                    if len(recent) >= limit:
                        truncated = True
                        break
                    recent.append(msg)
            except Exception as exc:  # 一个来源读不到不影响其余来源
                log.warning("补拉 %s 失败：%s", source, exc)
                continue
            for msg in reversed(recent):
                await emit(RawMessage(source=source, msg_id=str(msg.id), text=msg.raw_text or "",
                                      urls=_extract_urls(msg), extra={"backfill": True}))
            if recent:
                log.info("补拉 %s 水位 %s 之后的 %d 条消息", source, mark, len(recent))
            if truncated:
                log.warning("%s 停机期间的消息超过补拉上限 %d 条，更早的消息未补拉", source, limit)
            total += len(recent)
        self.backfilled += total
        return total


    async def recent(self, target: str, limit: int = 10) -> list[dict]:
        """来源最近的消息（新的在前，跳过服务消息与空消息），供管理台生成识别规则。"""
        if not (self._client and self._authorized):
            raise RuntimeError("监听会话还没有连上 Telegram")
        target = target.strip()
        entity = await self._client.get_entity(telegram.peer(target))
        out = []
        async for msg in self._client.iter_messages(entity, limit=limit * 3):
            if getattr(msg, "action", None) or not (msg.raw_text or "").strip():
                continue
            out.append({"text": msg.raw_text, "urls": _extract_urls(msg)})
            if len(out) >= limit:
                break
        return out

    def web_router(self, service: Any):
        """管理台个人 Telegram 账号登录与状态接口（/api/telegram/auth/*），同时登记关闭钩子与 app.state。"""
        from .auth import TelegramAuthManager
        from .telegram_routes import router

        config_path = getattr(getattr(service, "pipeline", None), "config_path", None)
        store_path = getattr(getattr(service, "store", None), "path", None)
        if config_path is not None:
            base_dir = Path(config_path).parent
        elif (configured := paths.configured_data_dir()) is not None:
            base_dir = configured
        elif store_path and str(store_path) != ":memory:":
            base_dir = Path(store_path).parent
        else:
            base_dir = paths.DATA
        manager = TelegramAuthManager(service, session_path=base_dir / paths.USERBOT_SESSION.name)

        async def _close() -> None:
            await manager.close_all()

        return router(manager), _close, {"telegram_auth": manager}


def _settings() -> tuple[str, str, dict | None]:
    """连接用到的设置：API ID / Hash 与 Telegram 的网络代理，都在管理台填写。"""
    return ((secret_store.get("telegram_api_id") or "").strip(), secret_store.get("telegram_api_hash") or "",
            proxy.telethon())


def _path_inode(path: Path) -> int | None:
    try:
        return path.stat().st_ino
    except OSError:
        return None


def _session_target(path: str | Path) -> tuple[str, int | None]:
    """当前活跃会话目标及文件 inode：活跃指针切换、原子替换或删除时变化，SQLite 正常写缓存不变。"""
    active, stat = telegram.session_fingerprint(path)
    return active, (stat[0] if stat is not None else None)


def _rejected(exc: Exception) -> str:
    """Telegram 拒绝了连接或登录（不是网络问题）时给 health 的说明：哪项设置不对、去哪里改。"""
    if (api := telegram.api_credentials_rejected(exc)) is not None:
        return api
    if telegram.session_invalidated(exc):
        return (f"Telegram 监听会话已失效（{type(exc).__name__}：{telegram.describe(exc)}）："
                "若使用代理请先固定 Telegram 出口节点并确认未重复运行实例，"
                "再在管理台「设置 → Telegram」重新登录（或执行 python -m reelay.login）")
    return (f"Telegram 拒绝了监听会话的连接（{type(exc).__name__}：{telegram.describe(exc)}）："
            "检查「设置 → Telegram」中的 API ID / API Hash；仍不行时请在「设置 → Telegram」重新登录（或执行 python -m reelay.login）")


def _entity_name(entity: Any) -> str:
    """与实时事件的来源标识一致：有用户名用 @username，否则用数字 ID。"""
    uname = getattr(entity, "username", None)
    return f"@{uname}" if uname else str(getattr(entity, "id", "unknown"))


def _extract_urls(msg: Any) -> list[str]:
    """从消息 entity 里取超链接真实 URL（"点击跳转"这种藏在 text_link 里），以及消息下方按钮里的链接
    （链接按钮的地址、「点击复制」按钮要复制的内容，如完整的电驴链接）。"""
    urls: list[str] = []
    try:
        from telethon.tl.types import MessageEntityTextUrl
        for ent in (msg.entities or []):
            if isinstance(ent, MessageEntityTextUrl) and ent.url:
                urls.append(ent.url)
    except Exception:
        pass
    urls += _button_links(getattr(msg, "reply_markup", None))
    # 兜底：正文里的明文链接
    import re
    urls += re.findall(r"https?://[^\s]+", msg.raw_text or "")
    return list(dict.fromkeys(urls))


def _button_links(markup: Any) -> list[str]:
    """内联按钮里的链接与复制内容。新版按钮把种类放在 type 里（InlineButtonTypeUrl、InlineButtonTypeCopy），
    旧版直接是 KeyboardButtonUrl、KeyboardButtonCopy：两种都按属性读。"""
    out = []
    for row in getattr(markup, "rows", None) or []:
        for button in getattr(row, "buttons", None) or []:
            for part in (getattr(button, "type", None), button):
                for attr in ("url", "copy_text"):
                    value = getattr(part, attr, None)
                    if isinstance(value, str) and value.strip():
                        out.append(value.strip())
    return out


def _peer_name(event: Any) -> str:
    try:
        return _entity_name(event.chat) if event.chat is not None else "unknown"
    except Exception:
        return "unknown"
