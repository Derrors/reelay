"""各阶段 mixin 共享的状态：由 ``Pipeline.__init__`` 赋值，这里只声明，让每个 mixin 的依赖一目了然。

mixin 之间的方法依赖用继承表达：``_ConfigMixin`` ← ``_DeliveryMixin`` ← ``_IngestMixin`` / ``_TransferMixin`` /
``_ScheduleMixin``，下游阶段只调用上游声明过的方法。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .. import runtime
    from ..registry import Registry
    from ..store import Store
    from .inventory import InventoryGate


class _PipelineState:
    reg: Registry
    store: Store
    services: runtime.Services
    cfg: dict[str, Any]
    revision: str
    save_dirs: dict[str, str]
    config_path: Path | None
    config_error: str | None
    _config_stamp: tuple[int, int, int] | None
    _organize_locks: dict[str, asyncio.Lock]
    _inventory_gate: InventoryGate | None
    sources_ready: bool
    _daily_hold_until: float | None
