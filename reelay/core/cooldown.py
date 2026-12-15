"""存储风控冷却的跨进程同步：Web 与 Worker 两个进程各自持有存储 Provider，谁触发了冷却谁写库，另一方读到后一起暂停请求。

冷却的结束时间存在扩展状态里（``state_key``）：主进程重启后接着冷却，Web 进程触发的冷却 Worker 也能实时同步过来。
Worker（``core/worker.py``）、管理台的存储接口（``web/storage.py``）与存储 Provider 自带的路由共用这里。
``services`` 是 ``runtime.Services``。
"""
from __future__ import annotations

from typing import Any


def state_key(storage: Any) -> tuple[str, str]:
    """存储 Provider 的冷却记录存在哪个扩展状态键里：Provider 的 ``cooldown_state_key``，没有时按「<存储名>_cooldown」。"""
    custom = getattr(storage, "cooldown_state_key", None)
    return tuple(custom) if custom else ("kernel", f"{getattr(storage, 'name', 'storage')}_cooldown")


def supported(storage: Any) -> bool:
    return storage is not None and hasattr(storage, "cooldown")


def saved(services, storage: Any) -> dict[str, Any]:
    """库里记下的冷却：{until, reason}；没有时为空字典。"""
    plugin, key = state_key(storage)
    return services.state(plugin).get(key) or {}


def pull(services, storage: Any) -> None:
    """把库里的冷却同步给这个进程的 Provider，避免冷却期继续发请求。"""
    if hasattr(storage, "sync_cooldown"):
        storage.sync_cooldown(saved(services, storage))


def push(services, storage: Any) -> tuple[float, str] | None:
    """Provider 正在冷却且比库里记的更晚结束时写回库，让另一个进程也立即暂停；返回当前冷却 (until, reason)。"""
    cooling = storage.cooldown() if supported(storage) else None
    if cooling and cooling[0] > float(saved(services, storage).get("until") or 0):
        plugin, key = state_key(storage)
        services.state(plugin).set(key, {"until": cooling[0], "reason": cooling[1]})
    return cooling
