"""同步网盘调用取消时等线程退出，避免旧线程和恢复 Worker 同时修改网盘。

长等待（如转存后的轮询落地）可通过 ``wait_cancel(seconds)`` 响应取消信号：收到停机信号时立即唤醒并结束等待，
不拖到容器被强制终止，同时仍等待正在进行的单次短请求自然返回。
"""
from __future__ import annotations

import asyncio
import threading
import time
from contextlib import suppress
from contextvars import ContextVar

_CANCEL: ContextVar[threading.Event | None] = ContextVar("reelay_blocking_cancel", default=None)


def cancelled() -> bool:
    """当前同步调用所在的协程是否已被取消（如主进程正在停止）。"""
    event = _CANCEL.get()
    return bool(event and event.is_set())


def wait_cancel(seconds: float) -> bool:
    """在同步线程里等待 seconds 秒；若期间协程被取消则立即唤醒并返回 True。"""
    event = _CANCEL.get()
    if event is not None:
        return event.wait(seconds)
    time.sleep(seconds)
    return False


async def run_blocking(function, *args):
    cancel = threading.Event()
    token = _CANCEL.set(cancel)
    try:
        task = asyncio.create_task(asyncio.to_thread(function, *args))
    finally:
        _CANCEL.reset(token)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel.set()
        with suppress(BaseException):
            await task
        raise
