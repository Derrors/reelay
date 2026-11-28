"""115 扫码登录流程：Cookie 独立设备扫码与开放平台 OAuth 扫码授权。"""
from __future__ import annotations

import time
from typing import Any

from .errors import COOKIE_QR_APP, QR_TTL


class _QrMixin:
    """Cookie 与开放平台扫码会话管理。"""

    # ------------------------------------------------------------------ #
    # Cookie 扫码登录：绑定独立设备会话，自动换取并保存 UID/CID/SEID/KID
    # ------------------------------------------------------------------ #
    def cookie_qr_start(self, app: str | None = None) -> dict[str, Any]:
        from p115client import P115Client

        # 默认绑定独立 TV 会话，降低与网页端/手机端既有会话互踢概率。
        device = (app or COOKIE_QR_APP).strip() or COOKIE_QR_APP
        # 二维码 token 固定从 web 入口申请；确认后再绑定到独立 device 会话。
        # 这与 p115client.login_with_qrcode 的实现一致。
        resp = P115Client.login_qrcode_token()
        data = (resp or {}).get("data") or {}
        uid = data.get("uid")
        if not uid:
            raise RuntimeError(f"申请 115 Cookie 二维码失败：{resp}")
        qrcode_url = data.get("qrcode") or f"https://115.com/scan/dg-{uid}"
        with self._lock:
            self._gc_cookie_qr()
            self._cookie_qr_pending[uid] = {
                "sign": data.get("sign"), "time": data.get("time"),
                "app": device, "qrcode_url": qrcode_url,
                "created_at": time.time(),
            }
        return {"uid": uid, "qrcode_url": qrcode_url, "app": device,
                "expires_at": int(time.time()) + QR_TTL}

    def cookie_qr_session(self, uid: str) -> dict[str, Any]:
        with self._lock:
            self._gc_cookie_qr()
            session = self._cookie_qr_pending.get(uid)
        if not session:
            raise KeyError("Cookie 扫码会话不存在或已过期，请重新生成二维码")
        return session

    def cookie_qr_status(self, uid: str) -> dict[str, Any]:
        from p115client import P115Client

        session = self.cookie_qr_session(uid)
        resp = P115Client.login_qrcode_scan_status({
            "uid": uid, "time": session["time"], "sign": session["sign"]})
        data = (resp or {}).get("data") or {}
        status = data.get("status")
        if status is None:
            raise RuntimeError(f"115 未返回 Cookie 扫码状态：{resp}")
        if status == 2:
            result = P115Client.login_qrcode_scan_result(uid, app=session["app"])
            cookies = ((result or {}).get("data") or {}).get("cookie")
            if isinstance(cookies, dict):
                cookies = "; ".join(f"{key}={value}" for key, value in cookies.items())
            if not isinstance(cookies, str) or "UID=" not in cookies.upper() or "CID=" not in cookies.upper():
                raise RuntimeError("扫码已确认但未返回完整 Cookie")
            self.set_cookies(cookies)
            with self._lock:
                self._cookie_qr_pending.pop(uid, None)
            state = self.ping_cookie(force=True)
            return {"status": 2, "message": "Cookie 已自动保存并验证",
                    "authenticated": True, "state": state}
        messages = {0: "等待扫码", 1: "已扫码，等待在手机上确认",
                    -1: "二维码已过期", -2: "已取消登录"}
        if status in (-1, -2):
            with self._lock:
                self._cookie_qr_pending.pop(uid, None)
        return {"status": status, "message": messages.get(status, "未知状态"),
                "authenticated": False}

    def _gc_cookie_qr(self) -> None:
        now = time.time()
        expired = [uid for uid, s in self._cookie_qr_pending.items()
                   if now - float(s.get("created_at", 0)) > QR_TTL]
        for uid in expired:
            self._cookie_qr_pending.pop(uid, None)

    # ------------------------------------------------------------------ #
    # 开放平台扫码授权（authDeviceCode / PKCE）
    # ------------------------------------------------------------------ #
    def qr_start(self, app_id: int | None = None) -> dict[str, Any]:
        """申请开放平台登录二维码，返回 {uid, qrcode_url, app_id, expires_at}。"""
        from p115client import P115OpenClient

        aid = int(app_id or self.app_id)
        resp = P115OpenClient.login_qrcode_token_open(aid)
        if not isinstance(resp, dict) or resp.get("code"):
            raise RuntimeError(f"申请 115 授权二维码失败：{resp}")
        data = resp.get("data") or {}
        uid = data.get("uid")
        if not uid:
            raise RuntimeError(f"授权二维码响应缺少 uid：{resp}")
        qrcode_url = data.get("qrcode") or f"https://115.com/scan/dg-{uid}"
        with self._lock:
            self._gc_qr()
            self._qr_pending[uid] = {
                "sign": data.get("sign"),
                "time": data.get("time"),
                "app_id": aid,
                "qrcode_url": qrcode_url,
                "created_at": time.time(),
            }
        return {"uid": uid, "qrcode_url": qrcode_url, "app_id": aid,
                "expires_at": int(time.time()) + QR_TTL}

    def qr_session(self, uid: str) -> dict[str, Any]:
        """返回未过期的扫码会话；不存在/已过期抛 KeyError（供图片接口校验）。"""
        with self._lock:
            self._gc_qr()
            session = self._qr_pending.get(uid)
        if not session:
            raise KeyError("扫码会话不存在或已过期，请重新生成二维码")
        return session

    def qr_status(self, uid: str) -> dict[str, Any]:
        """轮询扫码状态；用户确认登录(status=2)后换取并保存 token。

        返回 {status: 0|1|2|-1|-2, message, authenticated?}。
        """
        from p115client import P115OpenClient

        with self._lock:
            self._gc_qr()
            session = self._qr_pending.get(uid)
        if not session:
            raise KeyError("扫码会话不存在或已过期，请重新生成二维码")
        resp = P115OpenClient.login_qrcode_scan_status({
            "uid": uid, "time": session["time"], "sign": session["sign"]})
        data = (resp or {}).get("data") or {}
        status = data.get("status", 0)  # 还没扫码时 115 返回空的 data
        if status == 2:
            token_resp = P115OpenClient.login_qrcode_access_token_open(uid)
            tokens = (token_resp or {}).get("data") or {}
            access = tokens.get("access_token")
            refresh = tokens.get("refresh_token")
            if not access or not refresh:
                raise RuntimeError(f"扫码已确认但换取令牌失败：{token_resp}")
            self.save_tokens(access, refresh, session["app_id"])
            with self._lock:
                self._qr_pending.pop(uid, None)
            return {"status": 2, "message": "已授权", "authenticated": True}
        messages = {0: "等待扫码", 1: "已扫码，等待在手机上确认",
                    -1: "二维码已过期", -2: "已取消授权"}
        if status in (-1, -2):
            with self._lock:
                self._qr_pending.pop(uid, None)
        return {"status": status, "message": messages.get(status, "未知状态"),
                "authenticated": False}

    def _gc_qr(self) -> None:
        now = time.time()
        expired = [uid for uid, s in self._qr_pending.items()
                   if now - float(s.get("created_at", 0)) > QR_TTL]
        for uid in expired:
            self._qr_pending.pop(uid, None)
