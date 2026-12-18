"""115 扫码登录：Cookie 独立设备扫码与开放平台 OAuth 扫码授权共用一套会话流程，只有申请二维码与确认后换取凭证不同。"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .errors import COOKIE_QR_APP, QR_TTL, failed, rejected
from .rate import QR_POLL_TIMEOUT, QR_TIMEOUT, request_timeout

# 错误详情里绝不回显的字段（令牌、Cookie 组件、签名、用户标识）；这些响应可能经 HTTP 502 detail 回到浏览器。
_SENSITIVE_KEY_PARTS = ("token", "cookie", "secret", "password", "sign", "uid", "seid", "kid")


def _redact(value: Any) -> Any:
    """递归把敏感键的值替换为 ***，保留 errno/code/error 等排查字段。"""
    if isinstance(value, dict):
        return {
            key: ("***" if any(part in str(key).lower() for part in _SENSITIVE_KEY_PARTS) else _redact(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _safe_error(resp: Any, limit: int = 160) -> str:
    """把 115 响应转成可进异常文本 / HTTP detail 的短字符串：优先用解析出的错误信息，否则脱敏后序列化。"""
    message = rejected(resp) if isinstance(resp, dict) else ""
    if message:
        return str(message)[:limit]
    if isinstance(resp, dict):
        text = json.dumps(_redact(resp), ensure_ascii=False, default=str)
    else:
        text = str(resp)
    return text[:limit]

_STATUS_TEXT = {0: "等待扫码", 1: "已扫码，等待在手机上确认", -1: "二维码已过期"}


@dataclass(frozen=True)
class _QrKind:
    """一种扫码登录：会话怎么申请、状态怎么查、确认后换到什么凭证。"""
    name: str
    missing: str                                         # 会话不存在或过期时的提示
    cancelled: str                                       # 用户在手机上取消（status -2）时的说明
    request: Callable[[Any, Any], tuple[dict, dict]]     # (凭证中心, 选项) → (115 返回的 data, 会话附带的字段)
    scan_status: Callable[[dict], dict]                  # 查扫码状态的 SDK 调用，返回 115 的回应
    confirm: Callable[[Any, str, dict], dict]            # 用户已确认：换取并保存凭证，返回给前端的结果


def _cookie_request(store, app: str | None) -> tuple[dict, dict]:
    from p115client import P115Client

    # 二维码 token 固定从 web 入口申请，确认后再绑定到独立设备会话（默认 TV，降低与网页端/手机端既有会话互踢概率）；
    # 与 p115client.login_with_qrcode 的实现一致。
    device = (app or COOKIE_QR_APP).strip() or COOKIE_QR_APP
    resp = P115Client.login_qrcode_token(timeout=request_timeout(QR_TIMEOUT), retries=False)
    data = (resp or {}).get("data") or {}
    if not data.get("uid"):
        raise RuntimeError(f"申请 115 Cookie 二维码失败：{_safe_error(resp)}")
    return data, {"app": device}


def _scan_state(resp: Any) -> Any:
    """扫码状态回应里的状态（0 等待扫码、1 已扫码、2 已确认、-1 过期、-2 取消）；还没扫码时 115 可能返回空的 data，
    按等待扫码算。115 回应失败（state 为假，如二维码会话无效、风控）或格式不对时抛 RuntimeError，不当作还在等待。"""
    if not isinstance(resp, dict) or failed(resp):
        raise RuntimeError(f"115 扫码状态查询失败：{_safe_error(resp)}")
    data = resp.get("data") or {}
    return data.get("status", 0) if isinstance(data, dict) else 0


def _cookie_status(payload: dict) -> dict:
    from p115client import P115Client
    # /get/status/ 是约 30s 的服务端长轮询，读超时要留余量；前端把单次报错当作扫码失败并关闭二维码。
    return P115Client.login_qrcode_scan_status(
        payload, timeout=request_timeout(QR_POLL_TIMEOUT), retries=False)


def _cookie_confirm(store, uid: str, session: dict) -> dict:
    from p115client import P115Client
    result = P115Client.login_qrcode_scan_result(
        uid, app=session["app"], timeout=request_timeout(QR_TIMEOUT), retries=False)
    cookies = ((result or {}).get("data") or {}).get("cookie")
    if isinstance(cookies, dict):
        cookies = "; ".join(f"{key}={value}" for key, value in cookies.items())
    if not isinstance(cookies, str) or "UID=" not in cookies.upper() or "CID=" not in cookies.upper():
        raise RuntimeError("扫码已确认但未返回完整 Cookie")
    store.set_cookies(cookies)
    return {"message": "Cookie 已自动保存并验证", "state": store.ping_cookie(force=True)}


def _oauth_request(store, app_id: int | None) -> tuple[dict, dict]:
    from p115client import P115OpenClient
    aid = int(app_id or store.app_id)
    resp = P115OpenClient.login_qrcode_token_open(
        aid, timeout=request_timeout(QR_TIMEOUT), retries=False)
    if not isinstance(resp, dict) or resp.get("code"):
        raise RuntimeError(f"申请 115 授权二维码失败：{_safe_error(resp)}")
    data = resp.get("data") or {}
    if not data.get("uid"):
        raise RuntimeError(f"授权二维码响应缺少 uid：{_safe_error(resp)}")
    return data, {"app_id": aid}


def _oauth_status(payload: dict) -> dict:
    from p115client import P115OpenClient
    # 同 Cookie 扫码：状态接口是约 30s 长轮询，读超时留足余量。
    return P115OpenClient.login_qrcode_scan_status(
        payload, timeout=request_timeout(QR_POLL_TIMEOUT), retries=False)


def _oauth_confirm(store, uid: str, session: dict) -> dict:
    from p115client import P115OpenClient
    token_resp = P115OpenClient.login_qrcode_access_token_open(
        uid, timeout=request_timeout(QR_TIMEOUT), retries=False)
    tokens = (token_resp or {}).get("data") or {}
    access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
    if not access or not refresh:
        # token_resp 含已签发的 access_token/refresh_token，绝不能原样进异常文本或 HTTP detail。
        raise RuntimeError(f"扫码已确认但换取令牌失败：{_safe_error(token_resp)}")
    store.save_tokens(access, refresh, session["app_id"])
    return {"message": "已授权"}


COOKIE_QR = _QrKind("cookie", "Cookie 扫码会话不存在或已过期，请重新生成二维码", "已取消登录",
                    _cookie_request, _cookie_status, _cookie_confirm)
OAUTH_QR = _QrKind("oauth", "扫码会话不存在或已过期，请重新生成二维码", "已取消授权",
                   _oauth_request, _oauth_status, _oauth_confirm)


class _QrMixin:
    """扫码会话管理：申请二维码、查状态、确认后保存凭证。会话只在本进程内存里，按 QR_TTL 过期。

    同一个会话的轮询逐个进行（会话自带的锁）：115 的确认结果只能换取一次，并发的轮询不会重复换取，
    等在后面的轮询直接拿到第一次换取的结果。
    """

    def _qr_sessions(self, kind: _QrKind) -> dict[str, dict[str, Any]]:
        """这种扫码进行中的会话（uid → 会话），顺带清掉过期的；调用方持有 self._lock。"""
        pending = self._qr_pending.setdefault(kind.name, {})
        now = time.time()
        for uid in [uid for uid, s in pending.items() if now - float(s.get("created_at", 0)) > QR_TTL]:
            pending.pop(uid, None)
        return pending

    def _qr_start(self, kind: _QrKind, option: Any) -> dict[str, Any]:
        data, extra = kind.request(self, option)
        uid = data["uid"]
        qrcode_url = data.get("qrcode") or f"https://115.com/scan/dg-{uid}"
        with self._lock:
            self._qr_sessions(kind)[uid] = {"sign": data.get("sign"), "time": data.get("time"),
                                            "qrcode_url": qrcode_url, "created_at": time.time(),
                                            "lock": threading.Lock(), **extra}
        return {"uid": uid, "qrcode_url": qrcode_url, **extra, "expires_at": int(time.time()) + QR_TTL}

    def _qr_session(self, kind: _QrKind, uid: str) -> dict[str, Any]:
        """未过期的扫码会话；不存在或已过期抛 KeyError（二维码图片接口据此返回 404）。"""
        with self._lock:
            session = self._qr_sessions(kind).get(uid)
        if not session:
            raise KeyError(kind.missing)
        return session

    def _qr_status(self, kind: _QrKind, uid: str) -> dict[str, Any]:
        """轮询扫码状态，返回 {status: 0|1|2|-1|-2, message, authenticated}；确认（2）后换取并保存凭证（只换取一次）。
        换取失败时会话保留，下次轮询再试。"""
        session = self._qr_session(kind, uid)
        with session["lock"]:
            if "result" in session:  # 并发的轮询已经换取过
                return session["result"]
            with self._lock:
                if self._qr_sessions(kind).get(uid) is not session:
                    raise KeyError(kind.missing)  # 等锁期间会话过期或结束了
            status = _scan_state(kind.scan_status({"uid": uid, "time": session["time"], "sign": session["sign"]}))
            if status == 2:
                session["result"] = {"status": 2, "authenticated": True, **kind.confirm(self, uid, session)}
            if status in (2, -1, -2):
                with self._lock:
                    self._qr_sessions(kind).pop(uid, None)
            if status == 2:
                return session["result"]
        text = kind.cancelled if status == -2 else _STATUS_TEXT.get(status, "未知状态")
        return {"status": status, "message": text, "authenticated": False}

    # Cookie 扫码登录：绑定独立设备会话，自动换取并保存 UID/CID/SEID/KID
    def cookie_qr_start(self, app: str | None = None) -> dict[str, Any]:
        return self._qr_start(COOKIE_QR, app)

    def cookie_qr_session(self, uid: str) -> dict[str, Any]:
        return self._qr_session(COOKIE_QR, uid)

    def cookie_qr_status(self, uid: str) -> dict[str, Any]:
        return self._qr_status(COOKIE_QR, uid)

    # 开放平台扫码授权：确认后换取 access_token / refresh_token
    def qr_start(self, app_id: int | None = None) -> dict[str, Any]:
        return self._qr_start(OAUTH_QR, app_id)

    def qr_session(self, uid: str) -> dict[str, Any]:
        return self._qr_session(OAUTH_QR, uid)

    def qr_status(self, uid: str) -> dict[str, Any]:
        return self._qr_status(OAUTH_QR, uid)
