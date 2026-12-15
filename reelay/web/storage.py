"""通用存储接口：按当前默认存储 Provider 列出网盘子目录（不绑定 115 数字 CID 或凭证实现）。"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from ..core import cooldown, runtime
from ..core.contracts import StorageBrowseError


def router(service) -> APIRouter:
    api = APIRouter()

    @api.get("/api/storage/dirs")
    async def storage_dirs(cid: str | None = Query(default=None), offset: int = Query(default=0, ge=0),
                           limit: int = Query(default=100, ge=1, le=1000)):
        """选目录：列出 cid 下的子目录（当前默认存储 Provider 的网盘）；错误不伪装成空目录。"""
        pipeline = service.pipeline
        pipeline.reload_config()  # 另一个进程刚改了默认存储或代理时，按改后的配置浏览
        cfg = pipeline.cfg
        storage = pipeline.reg.get_provider("storage", runtime.storage_name(None, cfg))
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
        cooldown.pull(service.services, storage)
        try:
            with pipeline.scope(cfg):  # 代理、限流等系统配置在线程里同样可用（to_thread 会带上当前作用域）
                return await asyncio.to_thread(storage.browse, target, offset, limit)
        except StorageBrowseError as exc:
            return JSONResponse(status_code=exc.status, content={"detail": str(exc), "code": exc.code})
        finally:
            cooldown.push(service.services, storage)

    return api
