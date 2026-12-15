"""115 网盘的管理台接口：登录状态、cookie 录入与扫码、开放平台授权、探活（/api/auth115/*）。

由 ``P115Storage.web_router`` 在管理服务启动时挂载，所以才在这里导入 fastapi：Worker 进程不会加载本模块，
没装 web 依赖也能运行。读写状态只经过 ``service.services``（runtime.Services），不直接碰 Store。
"""
from __future__ import annotations

import asyncio
import io
from contextlib import contextmanager

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

from ...core import cooldown
from ...core.contracts import AUTH_CHECK_SEC
from .auth115 import AuthState


def _record_observations(services, credentials, *, cookie: str | None = None, oauth: str | None = None) -> None:
    """把 Web 这次探活探出的结果（cookie / oauth 是探活返回的状态）写入组件心跳，管理台的连接状态与多进程状态立即一致。

    只写这次真的探出结果的一方：没有探活（None），或风控冷却期间探活没有发出（UNKNOWN）时，凭证中心里还是上次的结果，
    带着新的时间戳写进心跳会让旧结果冒充最新的观察。

    """
    if cookie not in (None, AuthState.UNKNOWN):
        _probe_heartbeat(services, "p115_cookie", status=cookie, error=credentials.cookie_error)
    if oauth not in (None, AuthState.UNKNOWN):
        _probe_heartbeat(services, "p115_oauth", status=oauth, error=credentials.oauth_error,
                         configured=credentials.has_oauth)


def _probe_heartbeat(services, component: str, **payload) -> None:
    """写一条凭证探活心跳。它是定时探活的结果，要带上探活周期（check_interval，见 store.health_status）：
    写心跳会整条覆盖，不带就抹掉 Worker 写的周期，30 秒后显示过期。沿用 Worker 最近一次写的周期（暂停期间更短），
    Worker 还没探活过时按它的常规周期。"""
    previous = services.health_status().get(component) or {}
    services.heartbeat(component, **payload, check_interval=previous.get("check_interval") or AUTH_CHECK_SEC)


class CookiePayload(BaseModel):
    cookies: str


def _qr_svg(url: str) -> bytes:
    import qrcode
    from qrcode.image.svg import SvgPathImage
    output = io.BytesIO()
    qrcode.make(url, image_factory=SvgPathImage).save(output)
    return output.getvalue()


def _qr_response(session_of, uid: str) -> Response:
    """扫码会话的二维码（按 115 返回的链接在本地生成）；会话不存在或过期时 404。"""
    try:
        session = session_of(uid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=_qr_svg(session.get("qrcode_url") or f"https://115.com/scan/dg-{uid}"),
                    media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


async def _call(function, *args, failure: str):
    """在线程里调用 115（会阻塞）；扫码会话过期为 404，其余失败为 502 并说明原因。"""
    try:
        return await asyncio.to_thread(function, *args)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 115 侧的失败原样告诉用户
        raise HTTPException(status_code=502, detail=f"{failure}：{exc}") from exc


def router(service, storage) -> APIRouter:
    """storage 是挂载这些接口的 P115Storage：凭证用它的凭证中心，风控冷却按它的状态键与 Worker 同步。"""
    api = APIRouter()
    services = service.services
    credentials = storage.credentials

    def status() -> dict:
        return credentials.status(health=services.health_status(), cooldown=cooldown.saved(services, storage))

    @contextmanager
    def shared_cooldown():
        """会向 115 发请求的接口：先采用库里的风控冷却（Worker 触发的），结束后把这里新触发的写回库里，两个进程一致。"""
        cooldown.pull(services, storage)
        try:
            yield
        finally:
            cooldown.push(services, storage)

    @api.get("/api/auth115/status")
    async def get_status():
        return status()

    @api.post("/api/auth115/ping")
    async def ping():
        with shared_cooldown():
            cookie_state, oauth_state = await asyncio.gather(asyncio.to_thread(credentials.ping_cookie, True),
                                                             asyncio.to_thread(credentials.ping_oauth, True))
        _record_observations(services, credentials, cookie=cookie_state, oauth=oauth_state)
        return {"cookie": cookie_state, "oauth": oauth_state, "status": status()}

    @api.put("/api/auth115/cookie")
    async def set_cookie(payload: CookiePayload):
        """先用这组 cookie 探活，确认能用才保存，失效的 cookie 不会顶掉原来能用的那组。"""
        cookies = (payload.cookies or "").strip()
        if not cookies:
            raise HTTPException(status_code=422, detail="cookie 不能为空")
        if "UID" not in cookies.upper() or "CID" not in cookies.upper():
            raise HTTPException(status_code=422, detail="不像有效的 115 cookie（需包含 UID/CID）")
        with shared_cooldown():
            state, error = await asyncio.to_thread(credentials.probe_cookies, cookies)
            if state == AuthState.EXPIRED:
                raise HTTPException(status_code=409, detail="这组 cookie 已失效，没有保存，请重新获取")
            if state != AuthState.ACTIVE:
                raise HTTPException(status_code=409, detail=f"连不上 115 验证这组 cookie，没有保存：{error[:100]}")
            await asyncio.to_thread(credentials.set_cookies, cookies)
            final_state = await asyncio.to_thread(credentials.ping_cookie, True)
        _record_observations(services, credentials, cookie=final_state)
        return {"ok": True, "state": final_state}

    @api.post("/api/auth115/cookie/qr")
    async def cookie_qr_start():
        return await _call(credentials.cookie_qr_start, failure="申请 Cookie 登录二维码失败")

    @api.get("/api/auth115/cookie/qr")
    async def cookie_qr_status(uid: str = Query(...)):
        with shared_cooldown():  # 确认后会保存 cookie 并探活一次
            result = await _call(credentials.cookie_qr_status, uid, failure="查询 Cookie 扫码状态失败")
        if result.get("authenticated"):
            _record_observations(services, credentials, cookie=result.get("state"))
        return result

    @api.get("/api/auth115/cookie/qr/image")
    async def cookie_qr_image(uid: str = Query(...)):
        return _qr_response(credentials.cookie_qr_session, uid)

    @api.post("/api/auth115/oauth/qr")
    async def oauth_qr_start():
        return await _call(credentials.qr_start, failure="申请授权二维码失败")

    @api.get("/api/auth115/oauth/qr")
    async def oauth_qr_status(uid: str = Query(...)):
        with shared_cooldown():
            return await _call(credentials.qr_status, uid, failure="查询扫码状态失败")

    @api.get("/api/auth115/oauth/qr/image")
    async def oauth_qr_image(uid: str = Query(...)):
        """授权二维码按开放平台返回的链接在本地生成；不能用网页登录的二维码图片接口，那是另一种登录。"""
        return _qr_response(credentials.qr_session, uid)

    @api.delete("/api/auth115/oauth")
    async def oauth_clear():
        await asyncio.to_thread(credentials.clear_oauth)
        _probe_heartbeat(services, "p115_oauth", status=AuthState.UNKNOWN, error="", configured=False)
        return {"ok": True}

    return api
