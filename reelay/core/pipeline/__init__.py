"""管线编排 —— 内核最核心的部分。

按阶段拆分为 config / hooks / ingest / transfer / schedule 五个职责模块，由 ``Pipeline`` 统一组合
（共享状态与依赖关系见 ``base.py``）：

- 在每个挂载点跑 Hook（失败隔离；返回 ``False`` 则中止后续、当前任务按 skip 处理）
- 在关键时刻发 Event（旁路，监听器异常被吞掉，绝不影响主链路）
- 每次状态变更都落库（可观测 / 可恢复 / 可干预）
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .. import runtime
from ..config import config_revision, normalize_config
from ..registry import Registry
from ..store import Store
from .hooks import (
    DAILY_DELIVERY_TIMEOUT_SEC,
    DELIVERY_TIMEOUT_SEC,
    LATE_ALERT_SEC,
)
from .ingest import _IngestMixin
from .inventory import (
    ExternalLibraryState,
    FileSignature,
    InventoryDecision,
    InventoryGate,
    OrganizeCheckpoint,
    StorageCheckpoint,
    TargetBinding,
)
from .schedule import _ScheduleMixin
from .transfer import _TransferMixin


class Pipeline(_IngestMixin, _TransferMixin, _ScheduleMixin):
    """持久化状态在 Store 中，进程内按目标目录串行整理。"""

    def __init__(self, registry: Registry, store: Store, config: dict[str, Any]):
        self.reg = registry
        self.store = store
        self.cfg = normalize_config(config)
        runtime.set_process_config(self.cfg)
        self.revision = config_revision(self.cfg)
        self.store.put_config_snapshot(self.revision, self.cfg)
        self.config_path: Path | None = None
        self.config_error: str | None = None
        self._config_stamp: tuple[int, int, int] | None = None  # 上次读取时配置文件的 (inode, mtime, 大小)
        self.save_dirs: dict[str, str] = self.cfg["save_dirs"]
        self._organize_locks: dict[str, asyncio.Lock] = {}
        self._inventory_gate: InventoryGate | None = InventoryGate(self)
        self.services = runtime.Services(store, self.notify_targets, registry)
        # 启动补拉期间推迟日报（见 hold_daily）；消息源完成补拉后由主进程置为 True
        self.sources_ready = True
        self._daily_hold_until: float | None = None


__all__ = [
    "DAILY_DELIVERY_TIMEOUT_SEC",
    "DELIVERY_TIMEOUT_SEC",
    "LATE_ALERT_SEC",
    "ExternalLibraryState",
    "FileSignature",
    "InventoryDecision",
    "InventoryGate",
    "OrganizeCheckpoint",
    "Pipeline",
    "StorageCheckpoint",
    "TargetBinding",
]
