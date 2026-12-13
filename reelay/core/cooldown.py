"""风控冷却在 Web 与 Worker 两个进程之间通过数据库同步：谁触发了冷却谁写库，另一方读到后一起暂停请求。

管理台的存储接口（``web/storage.py``）与存储 Provider 自带的路由共用。
"""
from __future__ import annotations

from typing import Any


def storage_key(storage: Any) -> tuple[str, str]:
    """存储 Provider 的冷却状态存在 plugin_state 的哪个键里；Provider 没指定时按「<存储名>_cooldown」。"""
    custom = getattr(storage, "cooldown_state_key", None)
    return tuple(custom) if custom else ("kernel", f"{getattr(storage, 'name', 'storage')}_cooldown")


def sync_from_db(db, target: Any, key: tuple[str, str]) -> None:
    """把 Worker 持久化的冷却同步到当前 Web 进程，避免冷却期继续发请求。"""
    if hasattr(target, "sync_cooldown"):
        target.sync_cooldown(db.state_get(*key))


def sync_to_db(db, target: Any, key: tuple[str, str]) -> None:
    """如果 Web 进程新触发了冷却，写回数据库让 Worker 也立即暂停转存。"""
    cooling = target.cooldown() if hasattr(target, "cooldown") else None
    if not cooling:
        return
    saved = db.state_get(*key) or {}
    if cooling[0] > float(saved.get("until") or 0):
        db.state_set(*key, {"until": cooling[0], "reason": cooling[1]})
