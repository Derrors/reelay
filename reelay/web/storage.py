"""通用存储接口：按当前默认存储 Provider 列出网盘子目录（不绑定 115 数字 CID 或凭证实现）。"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from ..core.contracts import StorageBrowseError


def _cooldown_key(storage) -> tuple[str, str]:
    custom = getattr(storage, "cooldown_state_key", None)
    if custom:
        return tuple(custom)
    name = getattr(storage, "name", "p115")
    return ("kernel", "p115_cooldown" if name == "p115" else f"{name}_cooldown")


def _sync_from_db(db, storage) -> None:
    if hasattr(storage, "sync_cooldown"):
        storage.sync_cooldown(db.state_get(*_cooldown_key(storage)))


def _sync_to_db(db, storage) -> None:
    cooling = storage.cooldown() if hasattr(storage, "cooldown") else None
    if not cooling:
        return
    key = _cooldown_key(storage)
    saved = db.state_get(*key) or {}
    if cooling[0] > float(saved.get("until") or 0):
        db.state_set(*key, {"until": cooling[0], "reason": cooling[1]})


def router(service) -> APIRouter:
    api = APIRouter()

    @api.get("/api/storage/dirs")
    async def storage_dirs(cid: str | None = Query(default=None), offset: int = Query(default=0, ge=0),
                           limit: int = Query(default=100, ge=1, le=1000)):
        """选目录：列出 cid 下的子目录（当前默认存储 Provider 的网盘）；错误不伪装成空目录。"""
        cfg = service.pipeline.cfg
        storage = service.pipeline.reg.get_provider("storage", cfg["defaults"]["storage"])
        if not hasattr(storage, "browse"):
            raise HTTPException(status_code=409, detail=f"存储 {storage.name} 不支持浏览目录")
        target = getattr(storage, "root_dir_id", "0") if cid is None else cid
        if not target or target != target.strip() or any(ord(ch) < 32 for ch in target) or ":" in target:
            raise HTTPException(status_code=422, detail="目录 ID 格式无效")
        if hasattr(storage, "validate_dir_id"):
            try:
                target = storage.validate_dir_id(target)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        _sync_from_db(service.store, storage)
        try:
            return await asyncio.to_thread(storage.browse, target, offset, limit)
        except StorageBrowseError as exc:
            return JSONResponse(status_code=exc.status, content={"detail": str(exc), "code": exc.code})
        finally:
            _sync_to_db(service.store, storage)

    return api
