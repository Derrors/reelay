"""媒体库与统计。"""
from __future__ import annotations

from fastapi import APIRouter, Query


def router(service) -> APIRouter:
    api = APIRouter()

    @api.get("/api/library")
    async def library(q: str | None = None, media_type: str | None = None, sort: str = "recent",
                      limit: int | None = Query(default=None, ge=1, le=1000), offset: int = Query(default=0, ge=0)):
        """已入库作品，按作品汇总后返回，与 MCP 的 search_library 同一套汇总。不带 limit 时返回全部；
        管理台带 limit/offset 分页读取（total_groups 是全部匹配的作品数）。"""
        return service.library(query=q, media_type=media_type, sort=sort, limit=limit, offset=offset)

    @api.get("/api/stats")
    async def stats(days: int = Query(default=30, ge=1, le=365)):
        return service.stats(days)

    return api
