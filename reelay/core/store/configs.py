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

    @_locked
    def active_task_configs(self) -> list[dict[str, Any]]:
        """所有尚未终结（含可人工重试的 FAILED）的任务引用的配置快照，供外部影视库 GC 保留对应代次。"""
        rows = self._conn.execute(
            """
            SELECT DISTINCT c.config
            FROM config_snapshots c
            JOIN tasks t ON json_extract(t.snapshot, '$.meta.runtime.revision') = c.revision
            WHERE t.state NOT IN ('done', 'skipped')
            """
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                cfg = json.loads(row["config"])
            except ValueError:
                continue
            if isinstance(cfg, dict):
                out.append(cfg)
        return out

    @_locked
    def active_config_state(self) -> dict[str, Any] | None:
        """存储中最新的权威配置修订状态 ``{"revision": str, "seq": int, "at": float}``。"""
        row = self._conn.execute(
            "SELECT value FROM plugin_state WHERE plugin=? AND key=?",
            ("__config__", "authoritative"),
        ).fetchone()
        if not row or not row["value"]:
            return None
        try:
            data = json.loads(row["value"])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def record_active_config(self, revision: str) -> int:
        """原子记录最新生效的权威配置修订与单调递增序号，供跨进程识别过时配置回调。"""
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT value FROM plugin_state WHERE plugin=? AND key=?",
                ("__config__", "authoritative"),
            ).fetchone()
            cur_seq = 0
            cur_rev = None
            if row and row["value"]:
                try:
                    prev = json.loads(row["value"])
                    if isinstance(prev, dict):
                        cur_seq = int(prev.get("seq") or 0)
                        cur_rev = prev.get("revision")
                except ValueError:
                    pass
            next_seq = cur_seq if (cur_rev == revision and cur_seq > 0) else (cur_seq + 1)
            payload = json.dumps({"revision": revision, "seq": next_seq, "at": now}, ensure_ascii=False)
            self._conn.execute(
                "INSERT OR REPLACE INTO plugin_state VALUES (?,?,?,?)",
                ("__config__", "authoritative", payload, now),
            )
            return next_seq

    def _cache_config(self, revision: str, config: dict[str, Any]) -> dict[str, Any]:
        """放进最近使用的缓存并按容量淘汰；调用方须已持锁（缓存与连接一样被多个线程共用）。"""
        cache: OrderedDict = self._config_cache
        cache[revision] = config
        cache.move_to_end(revision)
        while len(cache) > _CACHE_SIZE:
            cache.popitem(last=False)
        return config
