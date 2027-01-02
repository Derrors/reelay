"""运行概况：健康检查、检查更新、检片台概况、实时推送、运行日志与通知投递。"""
from __future__ import annotations

import asyncio
import os
from collections import deque
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from .auth import is_authenticated
from .realtime import event_stream

_TAIL_INITIAL_CHUNK = 64 * 1024  # 尾部读取初始块大小（64 KiB），行数不足时翻倍扩大


def _read_log_lines(log_file: Path, *, limit: int, query: str | None) -> tuple[bool, list[str]]:
    """同步读取当前日志文件：带关键字时流式全文件检索，无关键字时从文件尾按块对齐行边界读取。"""
    if not log_file.is_file():
        return False, []
    try:
        if query:
            needle = query.lower()
            matched: deque[str] = deque(maxlen=limit)
            with log_file.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    stripped = line.rstrip("\r\n")
                    if needle in stripped.lower():
                        matched.append(stripped)
            return True, list(matched)

        with log_file.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size == 0:
                return True, []
            read_size = min(size, _TAIL_INITIAL_CHUNK)
            while True:
                offset = size - read_size
                fh.seek(offset)
                raw = fh.read(read_size)
                if offset > 0:
                    # 丢弃块首首个换行前的残缺字节，防止切在多字节 UTF-8 字符中间导致首行乱码
                    nl = raw.find(b"\n")
                    if nl == -1:
                        read_size = min(size, read_size * 2)
                        continue
                    raw = raw[nl + 1:]
                    approx_lines = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
                    if approx_lines < limit:
                        read_size = min(size, read_size * 2)
                        continue
                lines = raw.decode("utf-8", errors="replace").splitlines()
                if len(lines) >= limit or offset == 0:
                    return True, lines[-limit:]
                read_size = min(size, read_size * 2)
    except FileNotFoundError:
        return False, []


def router(service, store, bus, *, log_file: Path) -> APIRouter:
    api = APIRouter()

    @api.get("/api/health")
    async def health(request: Request):
        # 容器健康检查无需登录；运行细节（含错误摘要）只给已登录用户。
        if not is_authenticated(request, store):
            return {"ok": True, "service": "reelay"}
        return {"ok": True, "service": "reelay", "runtime": store.health_status(),
                "deliveries": store.delivery_counts()}

    @api.get("/api/update")
    async def update_status():
        """当前版本与 GitHub 上的最新正式版；结果缓存 6 小时。"""
        return await service.update_status()

    @api.post("/api/update/check")
    async def check_update():
        return await service.update_status(force=True)

    @api.post("/api/update/apply")
    async def apply_update():
        """源码部署：升级到最新正式版并重启（后台执行，进度见 /api/update）；Docker 部署返回 409。"""
        return await service.start_upgrade()

    @api.get("/api/dashboard")
    async def dashboard():
        return service.dashboard()

    @api.get("/api/events")
    async def events(request: Request):
        """SSE：状态变化时推送 {type:'state', changed:[...]}；退出登录后推送流随之结束。

        反向代理需要关闭这个路径的缓冲（响应已带 X-Accel-Buffering: no）。
        """
        headers = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}
        return StreamingResponse(event_stream(bus, lambda: is_authenticated(request, store)),
                                 media_type="text/event-stream", headers=headers)

    @api.get("/api/logs")
    async def logs(limit: int = Query(default=400, ge=1, le=5000), q: str | None = None):
        exists, lines = await asyncio.to_thread(_read_log_lines, log_file, limit=limit, query=q)
        return {"lines": lines, "path": str(log_file), "exists": exists}

    @api.post("/api/logs/clear")
    async def clear_logs():
        """清空运行日志：当前文件截断为空，删除轮转留下的 reelay.log.1 … .N。

        主进程以追加方式写日志，截断后从文件开头接着写，不需要重启。
        """
        freed = 0
        if log_file.is_file():
            freed += log_file.stat().st_size
            with log_file.open("r+b") as fh:
                fh.truncate(0)
        for old in log_file.parent.glob(f"{log_file.name}.*"):
            if old.suffix[1:].isdecimal() and old.is_file():
                freed += old.stat().st_size
                old.unlink()
        return {"ok": True, "freed": freed}

    @api.get("/api/deliveries")
    async def deliveries(status: str = "failed", limit: int = Query(default=100, ge=1, le=500)):
        return {"items": store.list_deliveries(status=status, limit=limit)}

    @api.post("/api/deliveries/{delivery_id}/retry")
    async def retry_delivery(delivery_id: int):
        if not store.retry_delivery(delivery_id):
            raise HTTPException(status_code=409, detail="只有投递失败项可以重试")
        return {"ok": True}

    return api
