"""跨进程文件锁：主进程、管理服务与 MCP 进程共用同一个数据目录，改同一个文件（配置、凭证、冷却记录）时互斥。

只支持 POSIX（``fcntl.flock``），与项目支持的平台一致（Linux / Docker）。锁文件是目标文件旁的 ``<名>.lock``，
进程退出时内核自动释放，不会留下死锁。
"""
from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def lock_path(target: str | Path) -> Path:
    """target 对应的锁文件路径。"""
    path = Path(target)
    return path.with_name(path.name + ".lock")


@contextmanager
def exclusive(target: str | Path, *, blocking: bool = True) -> Iterator[bool]:
    """持有 target 的跨进程独占锁。

    blocking=False 时拿不到锁立即返回，产出 False（调用方自行决定跳过还是稍后再试）；拿到时产出 True。
    """
    path = lock_path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def hold(target: str | Path):
    """长期持有 target 的独占锁（如单实例 Worker）：拿到时返回打开的锁文件，关闭它即释放；已被占用时返回 None。"""
    path = lock_path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    except BaseException:
        handle.close()
        raise
    return handle
