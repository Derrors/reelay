"""Telegram 个人账号登录与状态接口（/api/telegram/auth/*）：扫码登录、手机号验证码、2FA 密码与会话重置。"""
from __future__ import annotations

import io

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

from ..core.telegram_auth import TelegramAuthManager, TelegramUpstreamError


class PhonePayload(BaseModel):
    phone: str


class CodePayload(BaseModel):
    flow_id: str
    code: str


class PasswordPayload(BaseModel):
    flow_id: str
    password: str


def _qr_svg(url: str) -> bytes:
    import qrcode
    from qrcode.image.svg import SvgPathImage
    output = io.BytesIO()
    qrcode.make(url, image_factory=SvgPathImage).save(output)
    return output.getvalue()


def router(manager: TelegramAuthManager) -> APIRouter:
    api = APIRouter()

    @api.get("/api/telegram/auth/status")
    async def auth_status():
        return manager.status()

    @api.post("/api/telegram/auth/qr")
    async def qr_start():
        try:
            return await manager.start_qr()
        except TelegramUpstreamError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @api.get("/api/telegram/auth/qr/image")
    async def qr_image(flow_id: str = Query(...)):
        url = manager.qr_url(flow_id)
        return Response(content=_qr_svg(url), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    @api.post("/api/telegram/auth/phone")
    async def phone_start(payload: PhonePayload):
        try:
            return await manager.start_phone(payload.phone)
        except TelegramUpstreamError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @api.post("/api/telegram/auth/code")
    async def submit_code(payload: CodePayload):
        try:
            return await manager.submit_code(payload.flow_id, payload.code)
        except TelegramUpstreamError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @api.post("/api/telegram/auth/password")
    async def submit_password(payload: PasswordPayload):
        try:
            return await manager.submit_password(payload.flow_id, payload.password)
        except TelegramUpstreamError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @api.get("/api/telegram/auth/flow/{flow_id}")
    async def flow_status(flow_id: str):
        return await manager.flow_status(flow_id)

    @api.delete("/api/telegram/auth/flow/{flow_id}")
    async def cancel_flow(flow_id: str):
        await manager.cancel_flow(flow_id)
        return {"ok": True}

    @api.post("/api/telegram/auth/logout")
    async def logout():
        return await manager.logout()

    return api
