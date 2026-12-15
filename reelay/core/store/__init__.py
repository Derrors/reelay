"""SQLite 持久层：``Store`` 把各领域的仓储组合在同一个连接上，见 ``base.py``。"""
from __future__ import annotations

from .base import DEDUP_EPISODE, DEDUP_MESSAGE, DEDUP_SHARE, SYSTEM_TASK, _dump_ctx, _load_ctx
from .cards import CardRepository
from .configs import ConfigSnapshotRepository
from .dedup import DedupRepository
from .feedback import FeedbackRepository
from .follow import FollowRepository
from .health import HealthRepository
from .migrations import MIGRATIONS, SCHEMA_VERSION
from .reports import ReportRepository
from .sessions import SessionRepository
from .sources import SourceRepository
from .state import PluginStateRepository

__all__ = ["Store", "DEDUP_EPISODE", "DEDUP_MESSAGE", "DEDUP_SHARE", "MIGRATIONS", "SCHEMA_VERSION", "SYSTEM_TASK",
           "_dump_ctx", "_load_ctx"]


class Store(DedupRepository, ReportRepository, HealthRepository, PluginStateRepository, SessionRepository,
            FeedbackRepository, SourceRepository, FollowRepository, ConfigSnapshotRepository, CardRepository):
    """线程安全的 SQLite 封装：各领域的读写方法来自对应的仓储，连接与锁来自 ``Database``。

    每个仓储都继承 ``Database``；用到其他仓储的方法时继承那个仓储（去重与统计依赖任务表，告警依赖 Outbox）。
    """
