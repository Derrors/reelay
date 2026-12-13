"""115 凭证中心主类：原子持久化、跨进程热加载、Cookie/OAuth 客户端管理与探活。"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from ....core.contracts import StorageBusy
from .errors import (
    AUTH_ERRNOS,
    AuthState,
    DEFAULT_APP_ID,
    OAUTH_LIFETIME_SEC,
    OAUTH_REFRESH_ADVANCE_SEC,
    OPEN_AUTH_CODES,
    QPS_DEFAULTS,
    is_auth_error,
)
from .qr import _QrMixin
from .rate import _RateGate, _TrafficMixin
from .writes import _WritesMixin

log = logging.getLogger("reelay.115auth")


class CredentialStore(_TrafficMixin, _QrMixin, _WritesMixin):
    """线程安全地持有并持久化 115 凭证（cookie + OAuth token）。cred_file 为 None 时只在内存中保存（测试、模拟运行）。"""

    def __init__(self, cred_file: str | Path | None = None) -> None:
        self.path = Path(cred_file) if cred_file is not None else None
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        try:
            self._data: dict[str, Any] = self._read_file()
        except RuntimeError as exc:  # 文件坏了：先按未配置运行，修改时不覆盖它（见 _update）
            log.warning("%s", exc)
            self._data = {}
        self._file_mtime = self.path.stat().st_mtime if self.path and self.path.is_file() else 0.0
        # MoviePilot 风格的请求治理：文件 API 与分享 API 分级限流，触发风控后全通道冷却。
        self._gates = {lane: _RateGate(self._qps(lane)) for lane in QPS_DEFAULTS}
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
        # 进行中的开放平台扫码会话：uid -> {sign,time,app_id,created_at}
        self._qr_pending: dict[str, dict[str, Any]] = {}
        # 进行中的 Cookie 扫码会话：uid -> {sign,time,app,created_at}
        self._cookie_qr_pending: dict[str, dict[str, Any]] = {}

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

    @contextmanager
    def _file_lock(self):
        """跨进程互斥修改凭证文件（Web 扫码与 Worker 刷新令牌可能同时写）。"""
        if self.path is None:
            yield
            return
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as fh:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _update(self, change: Callable[[dict[str, Any]], None]) -> None:
        """在文件锁下读取最新内容、修改并原子写回；同时更新进程内的副本。"""
        with self._lock, self._file_lock():
            data = self._read_file()
            change(data)
            self._write_file(data)
            self._data = data

    def _write_file(self, data: dict[str, Any]) -> None:
        """写临时文件（创建即为 600）、fsync 后原子替换，中断不会留下半个文件。"""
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
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)
        self._file_mtime = self.path.stat().st_mtime

    def reload_if_changed(self) -> bool:
        """跨进程热加载：Web 扫码落 token 后，Worker 无需重启即可采用。"""
        if self.path is None:
            return False
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return False
        with self._lock:
            if mtime <= self._file_mtime:
                return False
            try:
                data = self._read_file()
            except RuntimeError as exc:
                log.warning("%s；继续使用已加载的凭证", exc)
                return False
            prev = self._data
            self._data = data
            self._file_mtime = mtime
            if data.get("cookies") != prev.get("cookies"):
                self._cookie_client = None
            if (data.get("access_token"), data.get("refresh_token"), data.get("app_id")) != (
                    prev.get("access_token"), prev.get("refresh_token"), prev.get("app_id")):
                self._open_client = None
            return True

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
        """用最轻量的只读 webapi 探活，更新并返回 cookie 鉴权状态；风控冷却期间不探活，保持上次的结果。"""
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
            return self.cookie_state
        self.cookie_state, self.cookie_error, self.cookie_checked_at = state, error, time.time()
        return self.cookie_state

    def probe_cookies(self, cookies: str) -> tuple[str, str]:
        """不保存，先用这组 cookie 探活一次：返回 (AuthState, 错误说明)。风控冷却中抛 StorageBusy。"""
        from p115client import P115Client
        return self._probe(self._managed_client_class(P115Client)(cookies))

    @staticmethod
    def _probe(client) -> tuple[str, str]:
        try:
            resp = client.fs_files({"cid": 0, "limit": 1, "offset": 0})
            if isinstance(resp, dict) and resp.get("state", True) is False:
                raise RuntimeError(str(resp))
            return AuthState.ACTIVE, ""
        except StorageBusy:
            raise
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            return (AuthState.EXPIRED if is_auth_error(msg, AUTH_ERRNOS) else AuthState.ERROR), msg[:200]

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
            self.oauth_state, self.oauth_error, self.oauth_checked_at = (
                AuthState.UNKNOWN, "", 0.0)

    def open_client(self):
        """返回可用的 P115OpenClient（无 token 返回 None）。

        用子类包装 refresh，token 刷新成功后回写磁盘；构造时禁止命令行
        二维码交互（授权一律走 Web 开放平台扫码流程）。
        """
        if not self.has_oauth:
            return None
        with self._lock:
            if self._open_client is not None:
                return self._open_client
            base_access = str(self._data.get("access_token") or "")
            base_refresh = str(self._data.get("refresh_token") or "")
            app_id = self.app_id
        from p115client import P115OpenClient

        store = self
        ManagedBase = self._managed_client_class(P115OpenClient)

        class _ManagedOpenClient(ManagedBase):
            def refresh_access_token(self, /, async_=False, **kw):  # noqa: ANN001
                if async_:
                    raise NotImplementedError("Reelay 只使用同步的 115 客户端（在线程里调用）")
                # 统一锁顺序：_refresh_lock → _refresh_file_lock → _lock，避免与 open_client 形成 AB-BA 死锁
                with store._refresh_lock:
                    with store._refresh_file_lock():
                        store.reload_if_changed()
                        # 另一个线程/进程已轮换 token 时直接采用最新值，不再重复刷新旧 refresh_token。
                        if store.access_token and store.access_token != self.access_token:
                            self.access_token = store.access_token
                            self.refresh_token = store.refresh_token
                            with store._lock:
                                store._open_client = self
                            return {"access_token": self.access_token,
                                    "refresh_token": self.refresh_token}
                        data = super().refresh_access_token(async_=False, **kw)
                        # 自动续期不销毁正在复用的客户端缓存，也不重置探活状态
                        store.save_tokens(data["access_token"], data["refresh_token"], reset_client=False)
                        log.info("115 OAuth access_token 已自动续期并回写")
                        return data

        # 在锁外构造客户端，避免构造期间触发刷新或网络请求时反向争抢 _refresh_lock
        client = _ManagedOpenClient(base_access, base_refresh, app_id,
                                    console_qrcode=False)
        if client.access_token and client.access_token != base_access:
            self.save_tokens(client.access_token, client.refresh_token, app_id, reset_client=False)
        with self._lock:
            if self._open_client is None:
                self._open_client = client
            return self._open_client

    def refresh_oauth_if_due(self, force: bool = False) -> bool:
        """到期前主动续期；refresh_token 轮换后由 managed client 立即回写。"""
        self.reload_if_changed()
        if not self.has_oauth:
            return False
        expires = float(self._data.get("oauth_expires_at") or 0)
        advance = OAUTH_REFRESH_ADVANCE_SEC
        if not force and expires and time.time() < expires - advance:
            return False
        client = self.open_client()
        if client is None:
            return False
        client.refresh_access_token()
        return True

    def ping_oauth(self, force: bool = False) -> str:
        """对开放平台做一次最轻量探活（列根目录 1 条）。"""
        if not force and time.time() - self.oauth_checked_at < 600 \
                and self.oauth_state != AuthState.UNKNOWN:
            return self.oauth_state
        try:
            client = self.open_client()
            if client is None:
                self.oauth_state, self.oauth_error = AuthState.UNKNOWN, "未配置 OAuth"
                self.oauth_checked_at = 0.0
                return self.oauth_state
            resp = client.fs_files_open({"cid": 0, "limit": 1})
            if isinstance(resp, dict) and resp.get("state", True) is False:
                raise RuntimeError(str(resp))
            self.oauth_state, self.oauth_error = AuthState.ACTIVE, ""
        except StorageBusy:
            return self.oauth_state
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if is_auth_error(msg, OPEN_AUTH_CODES):
                self.oauth_state, self.oauth_error = AuthState.EXPIRED, msg[:200]
            else:
                self.oauth_state, self.oauth_error = AuthState.ERROR, msg[:200]
        self.oauth_checked_at = time.time()
        return self.oauth_state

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
