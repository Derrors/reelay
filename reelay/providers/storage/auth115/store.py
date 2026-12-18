"""115 凭证中心主类：原子持久化、跨进程热加载、Cookie/OAuth 客户端管理与探活。"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

from ....core import filelock
from ....core.contracts import StorageBusy
from .errors import (
    AUTH_ERRNOS,
    AuthState,
    DEFAULT_APP_ID,
    OAUTH_LIFETIME_SEC,
    OAUTH_REFRESH_ADVANCE_SEC,
    OPEN_AUTH_CODES,
    OPEN_REFRESH_THROTTLED,
    error_codes,
    failed,
    is_auth_error,
    rejected,
)
from .qr import _QrMixin
from .rate import LANES, REFRESH_TIMEOUT, _RateGate, _TrafficMixin, request_timeout
from .writes import _WritesMixin

log = logging.getLogger("reelay.115auth")

# 开放平台说令牌换得太频繁（40140117）后，这么多秒内不再去换：写请求直接改用 cookie，不再每次先撞一次
REFRESH_THROTTLE_SEC = 300


class CredentialStore(_TrafficMixin, _QrMixin, _WritesMixin):
    """线程安全地持有并持久化 115 凭证（cookie + OAuth token）。cred_file 为 None 时只在内存中保存（测试、模拟运行）。"""

    def __init__(self, cred_file: str | Path | None = None) -> None:
        self.path = Path(cred_file) if cred_file is not None else None
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._refresh_throttled_until = 0.0  # 见 REFRESH_THROTTLE_SEC
        self._file_sig = self._signature()  # 先取签名再读：读的期间被替换，下次热加载会再读一遍
        try:
            self._data: dict[str, Any] = self._read_file()
        except RuntimeError as exc:  # 文件坏了：先按未配置运行，修改时不覆盖它（见 _update）
            log.warning("%s", exc)
            self._data = {}
        # MoviePilot 风格的请求治理：文件 API 与分享 API 分级限流，触发风控后全通道冷却。
        self._gates = {lane: _RateGate() for lane in LANES}
        self._cooldown_lock = threading.Lock()
        self._cooldown_until = 0.0
        self._cooldown_reason = ""
        # cookie 探活状态
        self.cookie_state = AuthState.UNKNOWN
        self.cookie_error = ""
        self.cookie_checked_at = 0.0
        # OAuth 探活状态
        self.oauth_state = AuthState.UNKNOWN
        self.oauth_error = ""
        self.oauth_checked_at = 0.0
        self._cookie_client = None
        self._open_client = None
        # 进行中的扫码会话：扫码种类（cookie / oauth）→ uid → 会话（见 qr.py）
        self._qr_pending: dict[str, dict[str, dict[str, Any]]] = {}

    # ------------------------------------------------------------------ #
    # 持久化
    # ------------------------------------------------------------------ #
    def _read_file(self) -> dict[str, Any]:
        """凭证文件的内容；不存在为空，读不出来（损坏）时抛 RuntimeError，调用方不能拿空内容覆盖它。"""
        if self.path is None:
            return dict(getattr(self, "_data", {}))
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"115 凭证文件 {self.path.name} 读取失败（{exc}），请检查或删除后重新扫码") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"115 凭证文件 {self.path.name} 格式无效，请检查或删除后重新扫码")
        return data

    def _file_lock(self):
        """跨进程互斥修改凭证文件（Web 扫码与 Worker 刷新令牌可能同时写），锁文件 <凭证文件>.lock。

        锁顺序：_refresh_lock → 刷新锁（<凭证文件>.refresh.lock）→ _lock → 本锁，各处都按这个顺序拿。
        """
        return filelock.exclusive(self.path) if self.path is not None else nullcontext()

    def _signature(self) -> tuple[int, int, int] | None:
        """凭证文件的变更签名 (mtime_ns, 大小, inode)；文件不存在或没有文件时为 None。

        每次写入都是新文件原子替换旧文件，inode 必然变化：即使 NAS 上 mtime 精度很粗、或另一个进程
        恰好在同一时刻写入，签名也不同。只比较是否相等，不比较新旧。
        """
        if self.path is None:
            return None
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        return st.st_mtime_ns, st.st_size, st.st_ino

    def _update(self, change: Callable[[dict[str, Any]], None]) -> None:
        """在文件锁下读取最新内容、修改并原子写回；同时更新进程内的副本。"""
        with self._lock, self._file_lock():
            data = self._read_file()
            change(data)
            self._write_file(data)
            self._data = data

    def _write_file(self, data: dict[str, Any]) -> None:
        """写临时文件（创建即为 600）、fsync 后原子替换，中断不会留下半个文件。

        签名取自写好的临时文件本身（替换不改变 inode 与 mtime）：替换之后再 stat 的话，另一个进程
        在这两步之间的写入会被当成自己写的，再也不会热加载。
        """
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(data, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
                st = os.fstat(output.fileno())
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)
        self._file_sig = (st.st_mtime_ns, st.st_size, st.st_ino)

    def reload_if_changed(self) -> bool:
        """跨进程热加载：Web 扫码落 token 后，Worker 无需重启即可采用。

        凭证文件被删除时清掉内存里的凭证（按未登录处理），不继续用旧的；哪一种凭证变了，就丢掉它的客户端与探活结果
        （探活结果说的是旧凭证）。文件损坏时继续用已加载的凭证。
        """
        if self.path is None:
            return False
        with self._lock:
            # 签名必须在锁内取：锁外取到「文件不存在」后，另一个线程扫码保存了凭证并记下新签名，
            # 这里再拿旧签名比对，会把刚保存的凭证当成文件被删而清空
            signature = self._signature()
            if signature == self._file_sig:
                return False
            if signature is None:
                data: dict[str, Any] = {}
                log.warning("115 凭证文件 %s 已被删除，按未登录处理", self.path.name)
            else:
                try:
                    data = self._read_file()
                except RuntimeError as exc:
                    log.warning("%s；继续使用已加载的凭证", exc)
                    return False
            prev = self._data
            self._data = data
            self._file_sig = signature
            if data.get("cookies") != prev.get("cookies"):
                self._cookie_client = None
                self.cookie_state, self.cookie_error, self.cookie_checked_at = AuthState.UNKNOWN, "", 0.0
            if self._oauth_identity(data) != self._oauth_identity(prev):
                self._open_client = None
                self.oauth_state, self.oauth_error, self.oauth_checked_at = AuthState.UNKNOWN, "", 0.0
                self._refresh_throttled_until = 0.0  # 换令牌的退避说的是旧令牌
            return True

    @staticmethod
    def _oauth_identity(data: dict[str, Any]) -> tuple:
        return data.get("access_token"), data.get("refresh_token"), data.get("app_id")

    # ------------------------------------------------------------------ #
    # cookie
    # ------------------------------------------------------------------ #
    @property
    def cookies(self) -> str:
        """当前生效 cookie（凭证文件）。"""
        self.reload_if_changed()
        return str(self._data.get("cookies") or "")

    @property
    def has_cookie(self) -> bool:
        return bool(self.cookies)

    def set_cookies(self, cookies: str) -> None:
        """写入新的 cookie（扫码或录入），持久化并热更新运行态。"""
        cookies = (cookies or "").strip()

        def change(data: dict[str, Any]) -> None:
            if cookies:
                data["cookies"] = cookies
                data["cookie_updated_at"] = int(time.time())
            else:
                data.pop("cookies", None)
                data.pop("cookie_updated_at", None)

        with self._lock:
            self._update(change)
            self._cookie_client = None
            self.cookie_state, self.cookie_error, self.cookie_checked_at = (
                AuthState.UNKNOWN, "", 0.0)

    def cookie_client(self):
        """返回 cookie 客户端（未配置返回 None），懒加载、可热重建。"""
        cookies = self.cookies
        if not cookies:
            return None
        with self._lock:
            if self._cookie_client is None:
                from p115client import P115Client
                ManagedCookieClient = self._managed_client_class(P115Client)
                self._cookie_client = ManagedCookieClient(cookies)
            return self._cookie_client

    def ping_cookie(self, force: bool = False) -> str:
        """用最轻量的只读 webapi 探活 cookie，返回这次探出的状态；不强制时 10 分钟内探过就返回上次的结果。

        没有配置 cookie 时为 UNKNOWN。风控冷却期间不发请求：返回 UNKNOWN（这次没有探出结果，调用方不能据此恢复），
        记下的状态保持不变。
        """
        if not force and time.time() - self.cookie_checked_at < 600 \
                and self.cookie_state != AuthState.UNKNOWN:
            return self.cookie_state
        client = self.cookie_client()
        if client is None:
            self.cookie_state, self.cookie_error = AuthState.UNKNOWN, "未配置 cookie"
            self.cookie_checked_at = 0.0
            return self.cookie_state
        try:
            state, error = self._probe(client)
        except StorageBusy:
            return AuthState.UNKNOWN
        self.cookie_state, self.cookie_error, self.cookie_checked_at = state, error, time.time()
        return state

    def probe_cookies(self, cookies: str) -> tuple[str, str]:
        """不保存，先用这组 cookie 探活一次：返回 (AuthState, 错误说明)。风控冷却中抛 StorageBusy。"""
        from p115client import P115Client
        return self._probe(self._managed_client_class(P115Client)(cookies))

    @staticmethod
    def _probe(client) -> tuple[str, str]:
        return CredentialStore._classify(lambda: client.fs_files({"cid": 0, "limit": 1, "offset": 0}), AUTH_ERRNOS)

    @staticmethod
    def _classify(call: Callable[[], Any], codes: set[int]) -> tuple[str, str]:
        """发一次只读探活请求，返回 (AuthState, 错误说明)：codes 里的错误码、HTTP 401 等为 EXPIRED，其余失败为 ERROR。
        风控冷却中（请求没有发出）抛 StorageBusy。"""
        try:
            resp = call()
        except StorageBusy:
            raise
        except Exception as exc:  # noqa: BLE001
            return (AuthState.EXPIRED if is_auth_error(exc, codes) else AuthState.ERROR), str(exc)[:200]
        if not isinstance(resp, Mapping):
            return AuthState.ERROR, f"115 回应格式异常：{str(resp)[:150]}"
        if failed(resp):
            return (AuthState.EXPIRED if is_auth_error(resp, codes) else AuthState.ERROR), rejected(resp) or ""
        return AuthState.ACTIVE, ""

    # ------------------------------------------------------------------ #
    # OAuth token
    # ------------------------------------------------------------------ #
    @property
    def app_id(self) -> int:
        return int(self._data.get("app_id") or DEFAULT_APP_ID)

    @property
    def access_token(self) -> str:
        self.reload_if_changed()
        return str(self._data.get("access_token") or "")

    @property
    def refresh_token(self) -> str:
        self.reload_if_changed()
        return str(self._data.get("refresh_token") or "")

    @property
    def has_oauth(self) -> bool:
        return bool(self.access_token or self.refresh_token)

    def save_tokens(self, access_token: str, refresh_token: str,
                    app_id: int | None = None, *, reset_client: bool = True) -> None:
        app = int(app_id or self.app_id)

        def change(data: dict[str, Any]) -> None:
            now = int(time.time())
            data.update(access_token=access_token, refresh_token=refresh_token, app_id=app,
                        oauth_updated_at=now, oauth_expires_at=now + OAUTH_LIFETIME_SEC)

        with self._lock:
            self._update(change)
            self._refresh_throttled_until = 0.0  # 新令牌（重新授权或续期成功）：之前的换令牌退避作废
            if reset_client:
                self._open_client = None
                self.oauth_state, self.oauth_error, self.oauth_checked_at = (
                    AuthState.UNKNOWN, "", 0.0)

    def clear_oauth(self) -> None:
        def change(data: dict[str, Any]) -> None:
            for key in ("access_token", "refresh_token", "app_id", "oauth_updated_at", "oauth_expires_at"):
                data.pop(key, None)

        with self._lock:
            self._update(change)
            self._open_client = None
            self._refresh_throttled_until = 0.0
            self.oauth_state, self.oauth_error, self.oauth_checked_at = (
                AuthState.UNKNOWN, "", 0.0)

    def open_client(self):
        """返回可用的 P115OpenClient（没有 token 返回 None），懒加载、可热重建。

        只有 refresh_token 时先在刷新锁下换出 access_token（见 _rotate_tokens），再用两个令牌构造客户端：构造时不发请求，
        也不会弹命令行二维码（授权一律走 Web 开放平台扫码）。客户端自动续期（SDK 遇到 access_token 失效时）同样走
        _rotate_tokens：经过请求治理，并在刷新锁下进行。
        """
        if not self.has_oauth:
            return None
        with self._lock:
            if self._open_client is not None:
                return self._open_client
            access = str(self._data.get("access_token") or "")
            refresh = str(self._data.get("refresh_token") or "")
            app_id = self.app_id
        if not access:
            access, refresh = self._rotate_tokens("")
        from p115client import P115OpenClient

        store = self

        class _ManagedOpenClient(self._managed_client_class(P115OpenClient)):
            def refresh_access_token(self, /, async_=False, **request_kwargs):  # noqa: ANN001
                if async_:
                    raise NotImplementedError("Reelay 只使用同步的 115 客户端（在线程里调用）")
                self.access_token, self.refresh_token = store._rotate_tokens(self.access_token, **request_kwargs)
                with store._lock:
                    store._open_client = self  # 这个客户端拿着最新的令牌
                return {"access_token": self.access_token, "refresh_token": self.refresh_token}

        client = _ManagedOpenClient(access, refresh, app_id, console_qrcode=False)
        with self._lock:
            if self._open_client is None:
                self._open_client = client
            return self._open_client

    def _rotate_tokens(self, stale_access: str, **request_kwargs) -> tuple[str, str]:
        """用 refresh_token 换一组新令牌并回写，返回 (access_token, refresh_token)。

        锁顺序 _refresh_lock → 刷新锁（<凭证文件>.refresh.lock）→ _lock → 文件锁：同一时刻只有一个线程、一个进程
        消费 refresh_token。另一个线程或进程已经换过（磁盘上的 access_token 不再是 stale_access）时直接采用最新值，
        不再拿作废的旧 refresh_token 去换。请求经过请求治理：限流，风控冷却期间不发（StorageBusy）。
        """
        from p115client import P115OpenClient, check_response
        with self._refresh_lock, self._refresh_file_lock():
            self.reload_if_changed()
            access, refresh = self.access_token, self.refresh_token
            if access and access != stale_access:
                return access, refresh
            if not refresh:
                raise RuntimeError("115 OAuth 没有 refresh_token，无法续期，请在管理台重新扫码授权")
            wait = self._refresh_throttled_until - time.time()
            if wait > 0:  # 错误码与 115 的一致：调用方照常据此改用 cookie（见 OPEN_FALLBACK_CODES）
                raise RuntimeError(f"115 开放平台令牌换取过于频繁，{int(wait) + 1} 秒内改用 cookie"
                                   f"（errno: {OPEN_REFRESH_THROTTLED}）")
            # 续期是绕过 ManagedClient.request 的类静态调用（SDK 自动续期也不透传外层 request_kwargs），
            # 在这里单独补齐超时与关闭库内隐藏重试，避免 refresh_token 换令牌时无限阻塞并持有刷新锁。
            if request_kwargs.get("timeout") is None:
                request_kwargs["timeout"] = request_timeout(REFRESH_TIMEOUT)
            if request_kwargs.get("retries") is None:
                request_kwargs["retries"] = False
            try:
                resp = self._governed("open", lambda: P115OpenClient.login_refresh_token_open(refresh, **request_kwargs))
                data = check_response(resp)["data"]
            except Exception as exc:
                if OPEN_REFRESH_THROTTLED in error_codes(exc):  # 只认错误码：令牌真失效时不能退避
                    self._refresh_throttled_until = time.time() + REFRESH_THROTTLE_SEC
                raise
            # 自动续期不销毁正在复用的客户端，也不重置探活状态
            self.save_tokens(data["access_token"], data["refresh_token"], reset_client=False)
            log.info("115 OAuth access_token 已续期并回写")
            return data["access_token"], data["refresh_token"]

    def refresh_oauth_if_due(self, force: bool = False) -> bool:
        """到期前主动续期（经过请求治理，风控冷却中抛 StorageBusy）；续期了返回 True。正在复用的客户端换上新令牌。"""
        self.reload_if_changed()
        if not self.has_oauth:
            return False
        expires = float(self._data.get("oauth_expires_at") or 0)
        if not force and expires and time.time() < expires - OAUTH_REFRESH_ADVANCE_SEC:
            return False
        access, refresh = self._rotate_tokens(self.access_token)
        with self._lock:
            if self._open_client is not None:
                self._open_client.access_token, self._open_client.refresh_token = access, refresh
        return True

    def ping_oauth(self, force: bool = False) -> str:
        """对开放平台做一次最轻量探活（列根目录 1 条），返回这次探出的状态；不强制时 10 分钟内探过就返回上次的结果。

        没有配置 OAuth 时为 UNKNOWN；令牌换不出来（刷新失败）按失败原因判 EXPIRED 或 ERROR。风控冷却期间不发请求：
        返回 UNKNOWN，记下的状态保持不变（同 ping_cookie）。
        """
        if not force and time.time() - self.oauth_checked_at < 600 \
                and self.oauth_state != AuthState.UNKNOWN:
            return self.oauth_state
        if not self.has_oauth:
            self.oauth_state, self.oauth_error = AuthState.UNKNOWN, "未配置 OAuth"
            self.oauth_checked_at = 0.0
            return self.oauth_state

        def list_root():
            client = self.open_client()
            if client is None:
                raise RuntimeError("未配置 OAuth")
            return client.fs_files_open({"cid": 0, "limit": 1})

        try:
            state, error = self._classify(list_root, OPEN_AUTH_CODES)
        except StorageBusy:
            return AuthState.UNKNOWN
        self.oauth_state, self.oauth_error, self.oauth_checked_at = state, error, time.time()
        return state

    # ------------------------------------------------------------------ #
    def _observed_side(self, *, configured: bool, local_state: str, local_error: str, local_checked: float,
                       updated_at: Any, obs: dict[str, Any] | None) -> tuple[str, str, float | None]:
        """合并本进程与 Worker 写入数据库的探活状态：凭证未变更且数据库观察更新时采用更新的一方。"""
        state, error, checked = local_state, local_error, local_checked
        if configured and isinstance(obs, dict):
            obs_status = obs.get("status")
            obs_at = float(obs.get("updated_at") or 0)
            cred_at = float(updated_at or 0)
            if (obs_status in (AuthState.ACTIVE, AuthState.EXPIRED, AuthState.ERROR)
                    and obs_at > checked and obs_at >= cred_at):
                state = obs_status
                error = str(obs.get("error") or "")
                checked = obs_at
        return state, error, (checked or None)

    def status(self, *, health: dict[str, dict[str, Any]] | None = None,
               cooldown: dict[str, Any] | None = None) -> dict[str, Any]:
        self.reload_if_changed()
        if cooldown is not None:
            self.sync_cooldown(cooldown)
        has_cookie, has_oauth = self.has_cookie, self.has_oauth
        c_state, c_error, c_checked = self._observed_side(
            configured=has_cookie, local_state=self.cookie_state, local_error=self.cookie_error,
            local_checked=self.cookie_checked_at, updated_at=self._data.get("cookie_updated_at"),
            obs=(health or {}).get("p115_cookie"))
        o_state, o_error, o_checked = self._observed_side(
            configured=has_oauth, local_state=self.oauth_state, local_error=self.oauth_error,
            local_checked=self.oauth_checked_at, updated_at=self._data.get("oauth_updated_at"),
            obs=(health or {}).get("p115_oauth"))
        cooling = self.cooldown()
        until = cooling[0] if cooling else 0.0
        reason = cooling[1] if cooling else ""
        return {
            "cookie": {
                "state": c_state,
                "configured": has_cookie,
                "error": c_error,
                "checked_at": c_checked,
            },
            "oauth": {
                "state": o_state,
                "configured": has_oauth,
                "has_access_token": bool(self.access_token),
                "has_refresh_token": bool(self.refresh_token),
                "app_id": self.app_id if has_oauth else None,
                "updated_at": self._data.get("oauth_updated_at"),
                "expires_at": self._data.get("oauth_expires_at"),
                "expires_in": max(0, int(float(self._data.get("oauth_expires_at") or 0) - time.time())) if self._data.get("oauth_expires_at") else None,
                "error": o_error,
                "checked_at": o_checked,
            },
            "traffic": {
                "cooling_down": cooling is not None,
                "cooldown_until": until or None,
                "cooldown_remaining": max(0, int(until - time.time())) if cooling else 0,
                "cooldown_reason": reason,
                "open_qps": self._qps("open"),
                "cookie_qps": self._qps("cookie"),
                "share_qps": self._qps("share"),
            },
            "ready": has_cookie or has_oauth,
            "writes_via": "oauth" if has_oauth else (
                "cookie" if has_cookie else "none"),
        }
