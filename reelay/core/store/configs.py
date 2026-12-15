"""配置快照：任务接收时记下当时的配置版本号，配置本身按版本号只存一份。"""
from __future__ import annotations

import json
import time
from collections import OrderedDict
from typing import Any

from .base import Database, _locked

# 进程内缓存最近用到的快照：投递与恢复时同一版本会反复读取
_CACHE_SIZE = 32


class ConfigSnapshotRepository(Database):
    """按版本号保存的配置快照。"""

    def put_config_snapshot(self, revision: str, config: dict[str, Any]) -> None:
        """记下这个版本的配置（已有时不变）。"""
        with self._lock, self._conn:
            self._conn.execute("INSERT OR IGNORE INTO config_snapshots VALUES (?,?,?)",
                               (revision, json.dumps(config, ensure_ascii=False, sort_keys=True), time.time()))
            self._cache_config(revision, config)

    def prune_config_snapshots(self, current: str | None, before: float) -> int:
        """删除这之前记下、既不是当前版本、也没有任务或 Outbox 里的投递引用的配置快照。返回删除的行数。"""
        # 送达或跳过的投递快照已清空（见 finish_delivery），不再引用任何版本；空串不是 JSON，不能交给 json_extract
        refs = ("SELECT r FROM (SELECT CASE WHEN snapshot<>'' THEN json_extract(snapshot, '$.meta.runtime.revision') "
                "END r FROM {table}) WHERE r IS NOT NULL")
        with self._lock, self._conn:
            deleted = self._conn.execute(
                "DELETE FROM config_snapshots WHERE revision IS NOT ? AND created_at<? "
                f"AND revision NOT IN ({refs.format(table='tasks')}) "
                f"AND revision NOT IN ({refs.format(table='outbox')}) RETURNING revision",
                (current, before)).fetchall()
            for row in deleted:
                self._config_cache.pop(row[0], None)
        return len(deleted)

    @_locked
    def config_snapshot(self, revision: str | None) -> dict[str, Any] | None:
        """这个版本的配置；没有记录时为 None。"""
        if not revision:
            return None
        cache: OrderedDict = self._config_cache
        if revision in cache:
            cache.move_to_end(revision)
            return cache[revision]
        row = self._conn.execute("SELECT config FROM config_snapshots WHERE revision=?", (revision,)).fetchone()
        if not row:
            return None
        return self._cache_config(revision, json.loads(row["config"]))

    def _cache_config(self, revision: str, config: dict[str, Any]) -> dict[str, Any]:
        """放进最近使用的缓存并按容量淘汰；调用方须已持锁（缓存与连接一样被多个线程共用）。"""
        cache: OrderedDict = self._config_cache
        cache[revision] = config
        cache.move_to_end(revision)
        while len(cache) > _CACHE_SIZE:
            cache.popitem(last=False)
        return config
