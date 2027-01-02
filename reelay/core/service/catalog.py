"""媒体库：已入库作品的汇总（管理台媒体库页、MCP 与对话助手共用同一套汇总）、缺集情况与统计。"""
from __future__ import annotations

import threading
import time
from typing import Any

from .. import library, release
from .base import ServiceBase

# 管理台媒体库页每部作品需要的字段
_WEB_FIELDS = ("title", "media_type", "tmdb_kind", "year", "tmdbid", "episodes", "episode_pairs", "tasks", "bytes",
               "poster_path", "backdrop_path", "rating", "rating_source", "overview", "save_dir_alias", "files",
               "updated_at", "resolution", "release", "origin_country", "genre_ids", "source", "storage_kind")

_LIST_FIELDS = ("aliases", "genre_ids", "origin_country", "release", "episodes", "files")


def _clone_value(key: str, value: Any) -> Any:
    if value is None:
        return None
    if key in _LIST_FIELDS and isinstance(value, list):
        return list(value)
    if key == "episode_pairs" and isinstance(value, list):
        return [list(pair) if isinstance(pair, list) else pair for pair in value]
    if key == "seasons" and isinstance(value, dict):
        return {k: list(v) if isinstance(v, list) else v for k, v in value.items()}
    return value


def _clone_group(group: dict[str, Any]) -> dict[str, Any]:
    return {key: _clone_value(key, val) for key, val in group.items()}


def _web_group(group: dict[str, Any]) -> dict[str, Any]:
    return {key: _clone_value(key, group.get(key)) for key in _WEB_FIELDS}


def _filter_cached(groups: list[dict[str, Any]], *, query: str | None, media_type: str | None) -> list[dict[str, Any]]:
    if not query and not media_type:
        return groups
    return [g for g in groups if library._matches_query(g, query) and library._matches_media_type(g, media_type)]


class CatalogMixin(ServiceBase):
    """媒体库查询与统计。"""

    def _catalog_cache_state(self) -> tuple[threading.RLock, dict[str, Any]]:
        lock = getattr(self, "_catalog_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._catalog_lock = lock
        cache = getattr(self, "_catalog_cache", None)
        if cache is None:
            cache = {}
            self._catalog_cache = cache
        return lock, cache

    def _reelay_groups_cached(self) -> tuple[int | None, list[dict[str, Any]]]:
        """按 SQLite ``library`` 代次缓存 ``library.group_library(...)`` 汇总结果（只读模板，调用方不得修改）。"""
        gen_fn = getattr(self.store, "library_generation", None)
        lib_gen = gen_fn() if callable(gen_fn) else None
        lock, cache = self._catalog_cache_state()
        if lib_gen is not None:
            with lock:
                hit = cache.get("reelay")
                if hit is not None and hit[0] == lib_gen:
                    return lib_gen, hit[1]
        groups = library.group_library(self.store.done_snapshots(), self.store.replaced_file_keys())
        if lib_gen is not None:
            with lock:
                cur = cache.get("reelay")
                if cur is None or lib_gen >= cur[0]:
                    cache["reelay"] = (lib_gen, groups)
        return lib_gen, groups

    def _external_groups_with_sig(self) -> tuple[tuple[Any, ...] | None, list[dict[str, Any]]]:
        """读取外部影视库分组及版本签名；若测试直接覆写了 ``pipeline.external_library_groups`` 则回退不缓存合并结果。"""
        if "external_library_groups" in vars(self.pipeline) or not hasattr(
            self.pipeline, "external_library_groups_with_signature"
        ):
            return None, self.pipeline.external_library_groups()
        return self.pipeline.external_library_groups_with_signature()

    def _merged_groups_cached(self, source: str = "all") -> tuple[list[dict[str, Any]], bool]:
        """按 ``(library_generation, external_versions_sig)`` 缓存合并后的全量作品列表（只读模板）。"""
        norm_source = source or "all"
        lib_gen, reelay_groups = self._reelay_groups_cached()
        ext_sig, external_groups = self._external_groups_with_sig()
        has_local = bool(external_groups)
        lock, cache = self._catalog_cache_state()
        if lib_gen is not None and ext_sig is not None:
            with lock:
                hit = cache.get("merged")
                if hit is not None and hit[0] == lib_gen and hit[1] == ext_sig and norm_source in hit[2]:
                    return hit[2][norm_source], has_local
        merged = library.merge_library_groups(reelay_groups, external_groups, source=norm_source)
        if lib_gen is not None and ext_sig is not None:
            with lock:
                cur = cache.get("merged")
                if cur is not None and cur[0] == lib_gen and cur[1] == ext_sig:
                    cur[2][norm_source] = merged
                elif cur is None or lib_gen >= cur[0]:
                    cache["merged"] = (lib_gen, ext_sig, {norm_source: merged})
        return merged, has_local

    def _groups(self, query: str | None = None, media_type: str | None = None,
                source: str | None = None) -> list[dict[str, Any]]:
        """全部已入库作品按作品汇总（含启用的外部影视库），先按全量建身份与别名再按来源/查询过滤。"""
        if source is not None and source not in ("all", "reelay", "local"):
            raise ValueError("来源只能是 all、reelay 或 local")
        merged, _ = self._merged_groups_cached(source or "all")
        return [_clone_group(g) for g in _filter_cached(merged, query=query, media_type=media_type)]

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
        all_groups, has_local = self._merged_groups_cached("all")
        all_matched = _filter_cached(all_groups, query=query, media_type=media_type)
        source_counts = {
            "all": len(all_matched),
            "reelay": sum(1 for g in all_matched if g.get("source") in ("reelay", "both")),
            "local": sum(1 for g in all_matched if g.get("source") in ("local", "both")),
        }
        if not source or source == "all":
            found = all_matched
        else:
            src_groups, _ = self._merged_groups_cached(source)
            found = _filter_cached(src_groups, query=query, media_type=media_type)
        if sort == "size":
            found = sorted(found, key=lambda group: -group["bytes"])
        tail = found[max(0, offset):]
        page = tail[:limit] if limit is not None else tail
        return {"groups": [_web_group(group) for group in page],
                "total_groups": len(found), "total_done": sum(group["tasks"] for group in found),
                "estimated_gb": round(sum(group["bytes"] for group in found) / 1024 ** 3, 2),
                "has_local": has_local, "source_counts": source_counts}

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
