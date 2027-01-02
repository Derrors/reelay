"""管理台网页登录个人 Telegram 账号：扫码（QR）与手机号验证码（含 2FA 两步验证）。

每次登录都在独立临时 session 文件中进行，确认登录的是个人账号并断开客户端后，重命名为独立代次会话文件
（``userbot.gen-<hex>.session``）再经 ``userbot.session.active`` 指针原子切换：
既不会与正在运行的 Worker 争抢 SQLite 文件锁或把 ``-journal`` 写到新库，也不会因共用旧 auth_key
触发 ``AuthKeyDuplicatedError``。Worker 监测到活跃指针切换后会先彻底释放旧句柄再清理旧代次并热切换。
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...core import proxy, secret_store
from ...core.service.base import ConflictError, NotFoundError
from . import client as telegram

log = logging.getLogger("reelay.telegram_auth")

FLOW_TTL = 300.0  # 单次登录流程最长保留 5 分钟，超时自动断开并清理临时文件
QR_REFRESH_DEFAULT = 25.0
QR_REFRESH_MIN = 5.0
QR_REFRESH_MAX = 60.0
LOGOUT_WAIT_TIMEOUT = 4.0  # 等待在线 Worker 完成服务端登出的超时时间（秒）
LOGOUT_POLL_INTERVAL = 0.1
LOGOUT_REMOTE_TIMEOUT = 5.0  # Web 兜底临时连接执行服务端 log_out 的短超时（秒）
_PHONE_RE = re.compile(r"^\+?[0-9]{6,20}$")


class TelegramUpstreamError(RuntimeError):
    """Telegram 侧或网络代理侧的临时错误，Web 层映射为 HTTP 502。"""


@dataclass
class _AuthFlow:
    flow_id: str
    mode: str  # "qr" | "phone"
    tmp_path: Path
    client: Any
    status: str  # "waiting" | "need_code" | "need_password" | "done" | "expired" | "error"
    message: str
    expires_at: float
    via_proxy: bool = False
    qr: Any = None
    qr_url: str = ""
    qr_version: int = 0
    phone: str = ""
    phone_code_hash: str = ""
    account: dict[str, str] | None = None
    owner_id_filled: bool = False
    error: str = ""
    task: asyncio.Task | None = None


def _remove_session_files(path: Path) -> None:
    """清理 session 主文件及可能残留的 SQLite 附属文件。"""
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            Path(f"{path}{suffix}").unlink()
        except OSError:
            pass


def _remove_sidecars(path: Path) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            Path(f"{path}{suffix}").unlink()
        except OSError:
            pass


def _session_file_of(client: Any, fallback: Path) -> Path:
    """Telethon SQLiteSession 实际落盘的会话文件路径（未以 .session 结尾时 Telethon 会自动补后缀）。"""
    filename = getattr(getattr(client, "session", None), "filename", None)
    if isinstance(filename, str) and filename and filename != ":memory:":
        return Path(filename)
    return fallback


def _sent_code_message(sent: Any) -> str:
    kind = type(getattr(sent, "type", None)).__name__
    if "App" in kind:
        return "验证码已发送到你的 Telegram 客户端，请在下方输入"
    if "Sms" in kind:
        return "验证码已通过短信发送，请在下方输入"
    if "Call" in kind:
        return "Telegram 正在通过语音电话播报验证码，请在下方输入"
    return "验证码已发送，请查收 Telegram 消息或短信"


def _qr_wait_timeout(qr: Any, remaining: float) -> float:
    expires = getattr(qr, "expires", None)
    token_ttl = QR_REFRESH_DEFAULT
    if isinstance(expires, datetime.datetime):
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=datetime.timezone.utc)
        token_ttl = max(QR_REFRESH_MIN, min(QR_REFRESH_MAX, (expires - now).total_seconds()))
    return max(1.0, min(token_ttl, remaining))


def _friendly_error(exc: BaseException, *, via_proxy: bool = False) -> str:
    if (api := telegram.api_credentials_rejected(exc)) is not None:
        return api
    from telethon.errors import (  # 延迟导入
        FloodWaitError,
        PasswordHashInvalidError,
        PhoneCodeExpiredError,
        PhoneCodeInvalidError,
        PhoneNumberBannedError,
        PhoneNumberFloodError,
        PhoneNumberInvalidError,
    )
    if isinstance(exc, PhoneNumberInvalidError):
        return "手机号格式无效，请带上国家区号（例如 +8613800138000）"
    if isinstance(exc, PhoneNumberBannedError):
        return "该手机号已被 Telegram 限制登录"
    if isinstance(exc, FloodWaitError):
        return f"Telegram 限流，请等待 {getattr(exc, 'seconds', 60)} 秒后再试"
    if isinstance(exc, PhoneNumberFloodError):
        return "该手机号请求验证码过于频繁，请稍后再试"
    if isinstance(exc, PhoneCodeInvalidError):
        return "验证码不正确，请核对后重试"
    if isinstance(exc, PhoneCodeExpiredError):
        return "验证码已过期，请重新发送验证码"
    if isinstance(exc, PasswordHashInvalidError):
        return "两步验证密码不正确，请重新输入"
    if telegram.transient(exc):
        hint = "，请检查代理是否可用" if via_proxy else "；国内网络请先在「设置 → 网络代理」中配置代理"
        return f"连不上 Telegram：{telegram.describe(exc)}{hint}"
    return f"Telegram 登录失败（{type(exc).__name__}：{telegram.describe(exc)}）"


class TelegramAuthManager:
    """管理台 Telegram 个人账号登录流程（只存在于 Web 进程内存，按 FLOW_TTL 自动过期清理）。"""

    def __init__(self, service: Any, *, session_path: Path) -> None:
        self.service = service
        self.session_path = Path(session_path)
        self._flows: dict[str, _AuthFlow] = {}
        self._lock = asyncio.Lock()
        self._purge_stale_temp_files()

    def _purge_stale_temp_files(self) -> None:
        """清理上次进程异常退出可能留下的临时登录会话文件。"""
        parent = self.session_path.parent
        if not parent.is_dir():
            return
        prefixes = (f"{self.session_path.stem}.web-", f"{self.session_path.name}.web-")
        for entry in parent.iterdir():
            if entry.name.startswith(prefixes):
                try:
                    entry.unlink()
                except OSError:
                    pass

    def _credentials(self) -> tuple[int, str, dict | None]:
        raw_id = (secret_store.get("telegram_api_id") or "").strip()
        api_hash = (secret_store.get("telegram_api_hash") or "").strip()
        if not raw_id or not api_hash:
            raise ValueError("请先在下方填写并保存 Telegram API ID 与 API Hash")
        if not raw_id.isdigit():
            raise ValueError("Telegram API ID 必须是纯数字，请检查后重新保存")
        via = proxy.telethon(self.service.get_config())
        return int(raw_id), api_hash, via

    def _flow_payload(self, flow: _AuthFlow) -> dict[str, Any]:
        return {
            "flow_id": flow.flow_id,
            "mode": flow.mode,
            "status": flow.status,
            "message": flow.message,
            "error": flow.error or None,
            "qr_version": flow.qr_version,
            "account": flow.account,
            "owner_id_filled": flow.owner_id_filled,
            "expires_at": round(time.time() + max(0.0, flow.expires_at - time.monotonic())),
        }

    def status(self) -> dict[str, Any]:
        """汇总个人账号登录态、监听连接状态与控制 Bot 状态，供「设置 → Telegram」页展示。"""
        cfg = self.service.get_config()
        connections = self.service.connection_status()
        health = self.service.store.health_status()
        source_obs = health.get("source") or {}
        session_exists = telegram.active_session_path(self.session_path).is_file()
        live_account = source_obs.get("account") if not source_obs.get("stale", True) else None
        saved_account = self.service.store.state_get("telegram", "account") if session_exists else None
        account = live_account or saved_account
        api_id = (secret_store.get("telegram_api_id") or "").strip()
        api_hash = (secret_store.get("telegram_api_hash") or "").strip()
        return {
            "api_configured": bool(api_id and api_hash),
            "session_exists": session_exists,
            "owner_id": str((cfg.get("telegram") or {}).get("owner_id") or ""),
            "account": account,
            "listener": connections.get("telegram") or {"configured": False, "status": "not_configured"},
            "control_bot": connections.get("control_bot") or {"configured": False, "status": "not_configured"},
        }

    async def _cleanup_flow(self, flow: _AuthFlow, *, cancel_task: bool = True) -> None:
        task, flow.task = flow.task, None
        if cancel_task and task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        client, flow.client = flow.client, None
        actual = _session_file_of(client, flow.tmp_path)
        await telegram.disconnect(client)
        _remove_session_files(flow.tmp_path)
        if actual != flow.tmp_path:
            _remove_session_files(actual)

    def _pop_flows(self, *, drop_all: bool = False) -> list[_AuthFlow]:
        now = time.monotonic()
        stale: list[_AuthFlow] = []
        for fid, flow in list(self._flows.items()):
            if drop_all or flow.expires_at <= now:
                stale.append(self._flows.pop(fid))
        return stale

    async def close_all(self) -> None:
        """服务关闭时断开所有进行中的登录客户端并清理临时会话文件。"""
        async with self._lock:
            flows = list(self._flows.values())
            self._flows.clear()
        for flow in flows:
            await self._cleanup_flow(flow)

    async def _open_temp_client(self, flow_id: str, api_id: int, api_hash: str, via: dict | None) -> tuple[Any, Path]:
        from telethon import TelegramClient  # 延迟导入
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        # 必须以 .session 结尾，否则 Telethon SQLiteSession 会自动追加第二个 .session 后缀
        tmp_path = self.session_path.parent / f"{self.session_path.stem}.web-{flow_id}.session"
        client = TelegramClient(str(tmp_path), api_id, api_hash, proxy=via, **telegram.CLIENT_OPTIONS)
        try:
            await asyncio.wait_for(client.connect(), telegram.CONNECT_TIMEOUT)
        except BaseException:
            actual = _session_file_of(client, tmp_path)
            await telegram.disconnect(client)
            _remove_session_files(tmp_path)
            if actual != tmp_path:
                _remove_session_files(actual)
            raise
        return client, _session_file_of(client, tmp_path)

    async def _finish(self, flow: _AuthFlow, user: Any = None) -> None:
        account_obj = user or await asyncio.wait_for(flow.client.get_me(), telegram.CONNECT_TIMEOUT)
        if not account_obj or getattr(account_obj, "bot", False):
            flow.status = "error"
            flow.error = "不能用 Bot 登录监听会话，请使用个人 Telegram 账号"
            flow.message = flow.error
            await self._cleanup_flow(flow, cancel_task=False)
            return
        account = telegram.account_info(account_obj)
        client, flow.client = flow.client, None
        actual = _session_file_of(client, flow.tmp_path)
        await telegram.disconnect(client)
        _remove_sidecars(actual)
        if not actual.exists():
            flow.status = "error"
            flow.error = "登录已完成，但临时会话文件缺失，请重新登录"
            flow.message = flow.error
            return
        os.chmod(actual, 0o600)
        gen_path = telegram.new_generation_session_path(self.session_path)
        os.replace(actual, gen_path)
        _remove_sidecars(actual)
        telegram.activate_session(self.session_path, gen_path)
        # 清理可能残留的旧登出握手标记，避免新登录完成后被误当作登出
        self.service.store.state_delete("telegram", "logout_request")
        self.service.store.state_delete("telegram", "logout_ack")
        if account:
            self.service.store.state_set("telegram", "account", account)
        owner_id_filled = False
        if account and account.get("id"):
            try:
                cfg = self.service.get_config()
                if not str((cfg.get("telegram") or {}).get("owner_id") or "").strip():
                    await self.service.update_config(
                        lambda c: c["telegram"].__setitem__("owner_id", account["id"])
                    )
                    owner_id_filled = True
            except Exception as exc:  # 回填失败不影响已完成登录
                log.warning("Telegram 个人号登录成功，但自动填入机主 ID 失败：%s", exc)
        flow.account = account
        flow.owner_id_filled = owner_id_filled
        flow.status = "done"
        flow.error = ""
        flow.message = "个人 Telegram 账号已登录，监听将自动连接"

    async def start_qr(self) -> dict[str, Any]:
        api_id, api_hash, via = self._credentials()
        flow_id = secrets.token_urlsafe(12)
        async with self._lock:
            stale = self._pop_flows(drop_all=True)
        for old in stale:
            await self._cleanup_flow(old)
        client, tmp_path = None, None
        try:
            client, tmp_path = await self._open_temp_client(flow_id, api_id, api_hash, via)
            qr = await asyncio.wait_for(client.qr_login(), telegram.CONNECT_TIMEOUT)
        except Exception as exc:
            actual = _session_file_of(client, tmp_path) if tmp_path is not None else None
            await telegram.disconnect(client)
            if tmp_path is not None:
                _remove_session_files(tmp_path)
            if actual is not None and actual != tmp_path:
                _remove_session_files(actual)
            if telegram.api_credentials_rejected(exc):
                raise ValueError(_friendly_error(exc, via_proxy=bool(via))) from None
            raise TelegramUpstreamError(_friendly_error(exc, via_proxy=bool(via))) from exc
        flow = _AuthFlow(
            flow_id=flow_id,
            mode="qr",
            tmp_path=tmp_path,
            client=client,
            status="waiting",
            message="请在手机 Telegram「设置 → 设备 → 关联桌面设备」中扫码",
            expires_at=time.monotonic() + FLOW_TTL,
            via_proxy=bool(via),
            qr=qr,
            qr_url=qr.url,
            qr_version=1,
        )
        async with self._lock:
            more_stale = self._pop_flows(drop_all=True)
            flow.task = asyncio.create_task(self._watch_qr(flow))
            self._flows[flow_id] = flow
        for old in more_stale:
            await self._cleanup_flow(old)
        return self._flow_payload(flow)

    async def _watch_qr(self, flow: _AuthFlow) -> None:
        from telethon.errors import SessionPasswordNeededError  # 延迟导入
        try:
            while flow.status == "waiting" and time.monotonic() < flow.expires_at:
                remaining = flow.expires_at - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    user = await flow.qr.wait(timeout=_qr_wait_timeout(flow.qr, remaining))
                except asyncio.TimeoutError:
                    if flow.status != "waiting" or time.monotonic() >= flow.expires_at:
                        break
                    try:
                        await asyncio.wait_for(flow.qr.recreate(), telegram.CONNECT_TIMEOUT)
                    except Exception as exc:
                        async with self._lock:
                            if self._flows.get(flow.flow_id) is not flow or flow.status != "waiting":
                                return
                            flow.status = "error"
                            flow.error = _friendly_error(exc, via_proxy=flow.via_proxy)
                            flow.message = flow.error
                            await self._cleanup_flow(flow, cancel_task=False)
                        return
                    async with self._lock:
                        if self._flows.get(flow.flow_id) is not flow or flow.status != "waiting":
                            return
                        flow.qr_url = flow.qr.url
                        flow.qr_version += 1
                        flow.message = "二维码已自动刷新，请用手机 Telegram 扫码"
                    continue
                except SessionPasswordNeededError:
                    async with self._lock:
                        if self._flows.get(flow.flow_id) is not flow or flow.status != "waiting":
                            return
                        flow.status = "need_password"
                        flow.message = "账号开启了两步验证，请输入云端密码完成登录"
                    return
                except Exception as exc:
                    async with self._lock:
                        if self._flows.get(flow.flow_id) is not flow or flow.status != "waiting":
                            return
                        flow.status = "error"
                        flow.error = _friendly_error(exc, via_proxy=flow.via_proxy)
                        flow.message = flow.error
                        await self._cleanup_flow(flow, cancel_task=False)
                    return
                async with self._lock:
                    if self._flows.get(flow.flow_id) is not flow or flow.status != "waiting":
                        return
                    await self._finish(flow, user)
                return
            async with self._lock:
                if self._flows.get(flow.flow_id) is flow and flow.status == "waiting":
                    flow.status = "expired"
                    flow.message = "二维码已超时，请重新生成"
                    await self._cleanup_flow(flow, cancel_task=False)
        except asyncio.CancelledError:
            await self._cleanup_flow(flow, cancel_task=False)
            raise

    def qr_url(self, flow_id: str) -> str:
        flow = self._flows.get(flow_id)
        if not flow or flow.mode != "qr" or not flow.qr_url or flow.status != "waiting":
            raise NotFoundError("扫码会话不存在或已失效，请重新生成二维码")
        return flow.qr_url

    async def start_phone(self, phone: str) -> dict[str, Any]:
        cleaned = re.sub(r"[\s\-()]+", "", (phone or "").strip())
        if not cleaned or not _PHONE_RE.fullmatch(cleaned):
            raise ValueError("请填写带国家区号的手机号（例如 +8613800138000）")
        if not cleaned.startswith("+"):
            cleaned = f"+{cleaned}"
        api_id, api_hash, via = self._credentials()
        flow_id = secrets.token_urlsafe(12)
        async with self._lock:
            stale = self._pop_flows(drop_all=True)
        for old in stale:
            await self._cleanup_flow(old)
        client, tmp_path = None, None
        try:
            client, tmp_path = await self._open_temp_client(flow_id, api_id, api_hash, via)
            sent = await asyncio.wait_for(client.send_code_request(cleaned), telegram.CONNECT_TIMEOUT)
        except Exception as exc:
            actual = _session_file_of(client, tmp_path) if tmp_path is not None else None
            await telegram.disconnect(client)
            if tmp_path is not None:
                _remove_session_files(tmp_path)
            if actual is not None and actual != tmp_path:
                _remove_session_files(actual)
            from telethon.errors import PhoneNumberBannedError, PhoneNumberInvalidError  # 延迟导入
            if telegram.api_credentials_rejected(exc) or isinstance(
                exc, (PhoneNumberInvalidError, PhoneNumberBannedError)
            ):
                raise ValueError(_friendly_error(exc, via_proxy=bool(via))) from None
            raise TelegramUpstreamError(_friendly_error(exc, via_proxy=bool(via))) from exc
        flow = _AuthFlow(
            flow_id=flow_id,
            mode="phone",
            tmp_path=tmp_path,
            client=client,
            status="need_code",
            message=_sent_code_message(sent),
            expires_at=time.monotonic() + FLOW_TTL,
            via_proxy=bool(via),
            phone=cleaned,
            phone_code_hash=sent.phone_code_hash,
        )
        async with self._lock:
            more_stale = self._pop_flows(drop_all=True)
            self._flows[flow_id] = flow
        for old in more_stale:
            await self._cleanup_flow(old)
        return self._flow_payload(flow)

    def _require_flow(self, flow_id: str) -> _AuthFlow:
        flow = self._flows.get(flow_id)
        if not flow:
            raise NotFoundError("登录会话不存在或已过期，请重新开始")
        if flow.status not in ("done", "expired", "error") and time.monotonic() >= flow.expires_at:
            flow.status = "expired"
            flow.message = "登录会话已超时，请重新开始"
        return flow

    async def flow_status(self, flow_id: str) -> dict[str, Any]:
        flow = self._require_flow(flow_id)
        if flow.status == "expired" and flow.client is not None:
            await self._cleanup_flow(flow)
        return self._flow_payload(flow)

    async def submit_code(self, flow_id: str, code: str) -> dict[str, Any]:
        from telethon.errors import (  # 延迟导入
            PhoneCodeExpiredError,
            PhoneCodeInvalidError,
            SessionPasswordNeededError,
        )
        cleaned = re.sub(r"[\s\-]+", "", (code or "").strip())
        if not cleaned:
            raise ValueError("请输入收到的验证码")
        async with self._lock:
            flow = self._require_flow(flow_id)
            if flow.status == "expired":
                await self._cleanup_flow(flow)
                raise ConflictError("登录会话已超时，请重新发送验证码")
            if flow.status != "need_code" or flow.client is None:
                raise ConflictError("当前状态不接受验证码，请重新发起登录")
            try:
                user = await asyncio.wait_for(
                    flow.client.sign_in(phone=flow.phone, code=cleaned, phone_code_hash=flow.phone_code_hash),
                    telegram.CONNECT_TIMEOUT,
                )
            except SessionPasswordNeededError:
                flow.status = "need_password"
                flow.error = ""
                flow.message = "账号开启了两步验证，请输入云端密码完成登录"
                return self._flow_payload(flow)
            except PhoneCodeInvalidError:
                raise ValueError("验证码不正确，请核对后重试") from None
            except PhoneCodeExpiredError:
                flow.status = "expired"
                flow.message = "验证码已过期，请重新发送验证码"
                await self._cleanup_flow(flow)
                raise ConflictError(flow.message) from None
            except Exception as exc:
                raise TelegramUpstreamError(_friendly_error(exc, via_proxy=flow.via_proxy)) from exc
            await self._finish(flow, user)
            return self._flow_payload(flow)

    async def submit_password(self, flow_id: str, password: str) -> dict[str, Any]:
        from telethon.errors import PasswordHashInvalidError  # 延迟导入
        if not (password or ""):
            raise ValueError("请输入两步验证密码")
        async with self._lock:
            flow = self._require_flow(flow_id)
            if flow.status == "expired":
                await self._cleanup_flow(flow)
                raise ConflictError("登录会话已超时，请重新发起登录")
            if flow.status != "need_password" or flow.client is None:
                raise ConflictError("当前状态不需要输入两步验证密码")
            try:
                user = await asyncio.wait_for(
                    flow.client.sign_in(password=password), telegram.CONNECT_TIMEOUT
                )
            except PasswordHashInvalidError:
                raise ValueError("两步验证密码不正确，请重新输入") from None
            except Exception as exc:
                raise TelegramUpstreamError(_friendly_error(exc, via_proxy=flow.via_proxy)) from exc
            await self._finish(flow, user)
            return self._flow_payload(flow)

    async def cancel_flow(self, flow_id: str) -> None:
        async with self._lock:
            flow = self._flows.pop(flow_id, None)
        if flow is not None:
            await self._cleanup_flow(flow)

    async def _fallback_remote_logout(self, active_path: Path) -> bool:
        """Worker 未在线时由 Web 临时连接尝试注销远端设备授权，任何凭证/网络/会话错误均降级继续清理本地文件。"""
        raw_id = (secret_store.get("telegram_api_id") or "").strip()
        api_hash = (secret_store.get("telegram_api_hash") or "").strip()
        if not raw_id.isdigit() or not api_hash or not active_path.is_file():
            return False
        client = None
        try:
            from telethon import TelegramClient  # 延迟导入
            via = proxy.telethon(self.service.get_config())
            client = TelegramClient(
                str(active_path), int(raw_id), api_hash, proxy=via, **telegram.CLIENT_OPTIONS
            )
            await asyncio.wait_for(client.connect(), LOGOUT_REMOTE_TIMEOUT)
            if await asyncio.wait_for(client.is_user_authorized(), LOGOUT_REMOTE_TIMEOUT):
                return bool(await asyncio.wait_for(client.log_out(), LOGOUT_REMOTE_TIMEOUT))
            return False
        except Exception as exc:
            log.warning("Web 兜底注销 Telegram 服务端会话失败（已降级清理本地会话）：%s", exc)
            return False
        finally:
            with contextlib.suppress(Exception):
                await telegram.disconnect(client)

    async def logout(self) -> dict[str, Any]:
        """注销个人号会话：优先握手在线 Worker 执行服务端 log_out，超时则由 Web 兜底并清理本地会话与指针。"""
        await self.close_all()
        store = self.service.store
        active = telegram.active_session_path(self.session_path)
        server_logged_out = False
        handled_by = "local"

        if active.is_file():
            nonce = secrets.token_hex(8)
            store.state_set("telegram", "logout_request", {"nonce": nonce, "requested_at": time.time()})
            deadline = time.monotonic() + LOGOUT_WAIT_TIMEOUT
            extended = False
            ack = None
            while True:
                candidate = store.state_get("telegram", "logout_ack")
                if isinstance(candidate, dict) and candidate.get("nonce") == nonce:
                    ack = candidate
                    break
                if not extended:
                    req_state = store.state_get("telegram", "logout_request")
                    if isinstance(req_state, dict) and req_state.get("nonce") == nonce and req_state.get("claimed_at"):
                        deadline = max(deadline, time.monotonic() + LOGOUT_REMOTE_TIMEOUT + 2.0)
                        extended = True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(LOGOUT_POLL_INTERVAL, remaining))

            if ack is not None:
                server_logged_out = bool(ack.get("server_logged_out"))
                handled_by = "worker"
            else:
                store.state_delete("telegram", "logout_request")
                # 兜底前再确认一次：避免超时边界 Worker 恰好完成
                late_ack = store.state_get("telegram", "logout_ack")
                if isinstance(late_ack, dict) and late_ack.get("nonce") == nonce:
                    server_logged_out = bool(late_ack.get("server_logged_out"))
                    handled_by = "worker"
                else:
                    current_active = telegram.active_session_path(self.session_path)
                    if current_active.is_file():
                        server_logged_out = await self._fallback_remote_logout(current_active)
                        handled_by = "web"

        if handled_by != "worker":
            current_active = telegram.active_session_path(self.session_path)
            await telegram.reset_session(None, current_active)
            if current_active != self.session_path:
                await telegram.reset_session(None, self.session_path)
            telegram.clear_session_pointer(self.session_path)
            telegram.cleanup_stale_sessions(self.session_path)
            store.state_delete("telegram", "account")
            store.state_delete("telegram", "logout_request")
        else:
            telegram.cleanup_stale_sessions(self.session_path)
        store.state_delete("telegram", "logout_ack")
        return {"ok": True, "server_logged_out": server_logged_out, "handled_by": handled_by}
