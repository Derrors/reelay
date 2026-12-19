"""媒体库：已入库作品的汇总（管理台媒体库页、MCP 与对话助手共用同一套汇总）、缺集情况与统计。"""
from __future__ import annotations

import time
from typing import Any

from .. import library, release
from .base import ServiceBase

# 管理台媒体库页每部作品需要的字段
_WEB_FIELDS = ("title", "media_type", "tmdb_kind", "year", "tmdbid", "episodes", "episode_pairs", "tasks", "bytes",
               "poster_path", "backdrop_path", "rating", "rating_source", "overview", "save_dir_alias", "files",
               "updated_at", "resolution", "release", "origin_country", "genre_ids", "source", "storage_kind")


class CatalogMixin(ServiceBase):
    """媒体库查询与统计。"""

    def _groups(self, query: str | None = None, media_type: str | None = None,
                source: str | None = None) -> list[dict[str, Any]]:
        """全部已入库作品按作品汇总（含启用的外部影视库），先按全量建身份与别名再按来源/查询过滤。"""
        reelay_groups = library.group_library(self.store.done_snapshots(), self.store.replaced_file_keys())
        external_groups = self.pipeline.external_library_groups()
        return library.merge_library_groups(reelay_groups, external_groups,
                                            query=query, media_type=media_type, source=source)

    def library(self, *, query: str | None = None, media_type: str | None = None, sort: str = "recent",
                source: str | None = None, limit: int | None = None, offset: int = 0) -> dict[str, Any]:
        """管理台媒体库：每部作品的季集、体积、海报与整理后的文件。

        limit 为空时返回全部（兼容旧调用）；管理台分页读取，``sort`` 为 recent（最近入库）或 size（体积从大到小）。
        total_groups、total_done 与 estimated_gb 始终按全部匹配的作品统计，不随分页变化。
        """
        if sort not in ("recent", "size"):
            raise ValueError("排序只能是 recent 或 size")
        if source is not None and source not in ("all", "reelay", "local"):
            raise ValueError("来源只能是 all、reelay 或 local")
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("limit 必须是非负整数")
        reelay_groups = library.group_library(self.store.done_snapshots(), self.store.replaced_file_keys())
        external_groups = self.pipeline.external_library_groups()
        all_matched = library.merge_library_groups(
            reelay_groups, external_groups, query=query, media_type=media_type, source="all",
        )
        source_counts = {
            "all": len(all_matched),
            "reelay": sum(1 for g in all_matched if g.get("source") in ("reelay", "both")),
            "local": sum(1 for g in all_matched if g.get("source") in ("local", "both")),
        }
        found = (
            all_matched
            if not source or source == "all"
            else library.merge_library_groups(
                reelay_groups, external_groups, query=query, media_type=media_type, source=source,
            )
        )
        if sort == "size":
            found = sorted(found, key=lambda group: -group["bytes"])
        tail = found[max(0, offset):]
        page = tail[:limit] if limit is not None else tail
        return {"groups": [{key: group.get(key) for key in _WEB_FIELDS} for group in page],
                "total_groups": len(found), "total_done": sum(group["tasks"] for group in found),
                "estimated_gb": round(sum(group["bytes"] for group in found) / 1024 ** 3, 2),
                "has_local": bool(external_groups), "source_counts": source_counts}

    def library_query(self, *, query: str | None = None, media_type: str | None = None,
                      min_resolution: str | None = None, origin_country: str | None = None,
                      genre_id: int | None = None, source: str | None = None, limit: int = 30) -> dict[str, Any]:
        """媒体库问答（MCP、对话助手）：按类型（动漫按 TMDB 动画题材判断）、最低清晰度、地区、题材与来源筛选。"""
        found = library.filter_library(self._groups(query, source=source), media_type=media_type,
                                       min_resolution=min_resolution, origin_country=origin_country,
                                       genre_id=genre_id, source=source)
        return {"total": len(found), "items": found[:max(1, min(limit, 100))]}

    def missing_episodes(self, title: str | None = None) -> dict[str, Any]:
        report = self.pipeline.query("episode_report") or {}
        return {"checked_on": report.get("date"),
                "items": library.missing(report, self.pipeline.known_series(), title or None)}

    def stats(self, days: int = 30) -> dict[str, Any]:
        """统计页：各状态任务数与已入库的估算体积（全部），最近 days 天按天的任务数与任务最多的片名。"""
        data = self.store.task_stats(time.time() - days * 86400)
        sizes = [release.size_bytes(value) or 0 for value in data.pop("done_sizes")]
        return {"counts": self.store.counts_by_state(), **data,
                "estimated_done_gb": round(sum(sizes) / 1024 ** 3, 2)}
