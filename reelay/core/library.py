"""媒体库问答与来源质量的确定性统计（纯函数，数据由 Store 提供）。

- ``group_library``：已入库任务按作品汇总（清晰度、版本信息、各季已入库的集、类型与地区）；
- ``filter_library``：按类型、最低清晰度、地区、TMDB 类型 ID 与片名筛选，供「我有哪些 4K 日本动画」这类问题；
- ``missing``：缺集追更的巡检结果，没有巡检结果时按已入库的集算断档；
- ``source_quality``：按来源统计广告率、过滤率、重复率、通过率、修正率、TMDB 匹配率与版本质量。
"""
from __future__ import annotations

from typing import Any

from . import media, release, tmdb, works
from .media import RESOLUTION_LABELS, multi_season, resolution_rank
from .rules import MIN_RESOLUTIONS



def _excluded_file_ids(snap: dict, replaced: set[str] | set[tuple[str, str]] | frozenset) -> set[str]:
    """该任务中已不在盘上的文件 ID：仅匹配同一存储 Provider 的全局替换/删除记录（兼容裸 file_id 集合）+ 本任务 skipped_ids 与 skip 冲突入件 ID。"""
    storage = (snap.get("meta") or {}).get("storage") or {}
    snap_provider = str(storage.get("provider") or (storage.get("identity") or {}).get("provider") or "p115")
    excluded: set[str] = set()
    for entry in replaced:
        if isinstance(entry, tuple) and len(entry) == 2:
            if str(entry[0]) == snap_provider:
                excluded.add(str(entry[1]))
        else:
            excluded.add(str(entry))
    organize = (snap.get("meta") or {}).get("organize") or {}
    for sid in organize.get("skipped_ids") or ():
        if sid is not None:
            excluded.add(str(sid))
    conflicts = organize.get("conflicts") or ()
    if conflicts:
        plan_by_target = {
            f"{item['target_dir']}/{item['target_name']}": item.get("src_id")
            for item in (organize.get("plan") or ())
            if isinstance(item, dict) and "target_dir" in item and "target_name" in item
        }
        for c in conflicts:
            if not isinstance(c, dict) or c.get("action") != "skip":
                continue
            if c.get("incoming_id") is not None:
                excluded.add(str(c["incoming_id"]))
            else:
                src_id = plan_by_target.get(c.get("target") or "")
                if src_id is not None:
                    excluded.add(str(src_id))
    return excluded


def group_library(snapshots: list[dict], replaced: set[str] = frozenset()) -> list[dict[str, Any]]:
    """已入库任务按作品汇总，最近入库的作品在前；管理台媒体库、MCP 与对话助手共用。

    同一 tmdbid（没有时同一规范片名）是一部作品。replaced 是被覆盖保存、洗版替换或冲突跳过删除的文件 ID：
    不再计入，全部被移除的任务整条跳过；部分文件被移除的合集仅按仍在盘上的文件计算画质、版本、容量与季集。
    """
    groups: dict[tuple, dict] = {}
    for snap in snapshots:
        p = snap.get("parsed") or {}
        if not p.get("title"):
            continue
        excluded = _excluded_file_ids(snap, replaced)
        meta = snap.get("meta") or {}
        storage = meta.get("storage") or {}
        landed = storage.get("landed") or []
        landed_videos = [f for f in landed if not media.is_subtitle_entry(f)]
        kept = [f for f in landed_videos if str(f.get("id")) not in excluded]
        if bool(landed) and not kept:
            continue
        partial_loss = bool(landed_videos) and len(kept) < len(landed_videos)
        kept_ids = {str(f.get("id")) for f in kept if f.get("id") is not None}
        dropped = [f for f in landed_videos if str(f.get("id")) in excluded]
        raw = p.get("raw_fields") or {}
        episodic = media.is_episodic(p, meta.get("tmdb"))
        # TMDB 的 movie 与 tv 是两套独立的 ID 空间；无 ID 时保留年份防止翻拍混并
        kind = "tv" if episodic else "movie"
        year = p.get("year") or None
        group_key = (
            ("tmdb", kind, int(raw["tmdbid"]))
            if raw.get("tmdbid")
            else ("title", kind, tmdb.normalize(p["title"]), year)
        )
        group = groups.setdefault(group_key, {
            "title": p["title"], "aliases": [p["title"]], "year": year, "media_type": p.get("media_type"),
            "tmdb_kind": kind, "tmdbid": raw.get("tmdbid"),
            "genre_ids": set(), "origin_country": set(), "best_rank": 0, "release": set(), "seasons": {},
            "save_dir_alias": snap.get("save_dir_alias"), "poster_path": None, "backdrop_path": None, "rating": None,
            "overview": None, "tasks": 0, "file_count": 0,
            "bytes": 0, "files": [], "updated_at": snap.get("updated_at") or 0})
        if p["title"] not in group["aliases"]:
            group["aliases"].append(p["title"])
        if not group["year"] and year:
            group["year"] = year
        group["genre_ids"].update(p.get("genre_ids") or [])
        group["origin_country"].update(p.get("origin_country") or [])
        plan = [
            item for item in (meta.get("organize") or {}).get("plan") or []
            if not media.is_subtitle_entry(item) and str(item.get("src_id")) not in excluded
        ]
        manifest = storage.get("manifest") or {}
        manifest_files = manifest.get("files") or []
        kept_names = {f.get("name") for f in kept if f.get("name")}
        kept_manifest = [
            mf for mf in manifest_files
            if isinstance(mf, dict) and not media.is_subtitle_entry(mf) and (
                (mf.get("id") is not None and str(mf["id"]) in kept_ids)
                or (mf.get("id") is None and mf.get("name") and mf.get("name") in kept_names)
            )
        ] if kept else []
        # 优先采用仍在盘上的实际落地/清单文件画质证据，其次整理目标名，最后才回退消息估算（避免虚标消息覆盖实测 720p 或强制确认的未知画质正片）
        force_confirmed = bool((meta.get("external_library") or {}).get("movie_force_approved"))
        kept_file_rank = max(
            [*(media.file_resolution_rank(f) for f in kept),
             *(media.file_resolution_rank(mf) for mf in kept_manifest)],
            default=0,
        )
        if kept_file_rank > 0:
            task_rank = kept_file_rank
        elif force_confirmed:
            task_rank = 0
        else:
            plan_rank = max((resolution_rank(item.get("target_name")) for item in plan), default=0)
            if plan_rank > 0:
                task_rank = plan_rank
            elif partial_loss and any(media.file_resolution_rank(f) > 0 for f in dropped):
                task_rank = 0
            else:
                task_rank = resolution_rank(p.get("resolution"))
        group["best_rank"] = max(group["best_rank"], task_rank)
        if partial_loss or force_confirmed:
            kept_rel: set[str] = set()
            for name in [*(f.get("name") or "" for f in kept), *(item.get("target_name") or "" for item in plan)]:
                kept_rel.update(release.describe(release.from_text(name)))
            group["release"].update(kept_rel if (kept_rel or force_confirmed) else release.describe(p.get("release")))
        else:
            group["release"].update(release.describe(p.get("release")))
        for field in ("poster_path", "backdrop_path", "rating", "overview"):
            group[field] = group[field] or raw.get(field)
        group["tasks"] += 1
        group["file_count"] += len(kept) or 1
        sizes = [f.get("size") for f in kept]
        group["bytes"] += (sum(sizes) if sizes and all(type(x) is int for x in sizes)
                           else release.size_bytes(p.get("size")) or 0)
        group["files"] = (group["files"] + ["/".join(x for x in (item.get("target_dir"), item.get("target_name")) if x)
                                            for item in plan])[:100]
        group["updated_at"] = max(group["updated_at"], snap.get("updated_at") or 0)
        if episodic:
            # 跨多季合集按转存清单的（季, 集）汇总；部分文件被删除时只计入仍在盘上的集
            manifest = storage.get("manifest") or {}
            manifest_files = manifest.get("files") or []
            if partial_loss:
                pairs: list[list[int]] = []
                if manifest_files:
                    kept_names = {f.get("name") for f in kept if f.get("name")}
                    for mf in manifest_files:
                        if media.is_subtitle_entry(mf) or type(mf.get("season")) is not int or type(mf.get("episode")) is not int:
                            continue
                        fid = str(mf["id"]) if mf.get("id") is not None else None
                        if (fid and fid in kept_ids) or (mf.get("name") and mf.get("name") in kept_names):
                            pairs.append([int(mf["season"]), int(mf["episode"])])
                else:
                    skipped_eps = {
                        (int(c["season"]), int(c["episode"]))
                        for c in ((meta.get("organize") or {}).get("conflicts") or ())
                        if isinstance(c, dict) and c.get("action") == "skip"
                        and type(c.get("season")) is int and type(c.get("episode")) is int
                    }
                    raw_pairs = manifest.get("pairs") or [
                        [p.get("season") if p.get("season") is not None else 1, ep] for ep in p.get("episodes") or []
                    ]
                    pairs = [[int(s), int(e)] for s, e in raw_pairs if (int(s), int(e)) not in skipped_eps]
            else:
                pairs = manifest.get("pairs") or [
                    [p.get("season") if p.get("season") is not None else 1, ep] for ep in p.get("episodes") or []]
            if not pairs and not partial_loss and p.get("season") is not None:
                group["seasons"].setdefault(p["season"], set())
            for season, ep in pairs:
                group["seasons"].setdefault(int(season), set()).add(int(ep))
    out = []
    for group in groups.values():
        pairs = sorted((season, ep) for season, eps in group["seasons"].items() for ep in eps)
        out.append({**group, "genre_ids": sorted(group["genre_ids"]), "origin_country": sorted(group["origin_country"]),
                    "resolution": RESOLUTION_LABELS.get(group["best_rank"]), "release": sorted(group["release"]),
                    "episodes": sorted({ep for _, ep in pairs}), "episode_pairs": multi_season(pairs),
                    "seasons": {str(s): sorted(eps) for s, eps in sorted(group["seasons"].items())},
                    "rating_source": "tmdb" if group["rating"] is not None else None,
                    "source": "reelay", "storage_kind": "cloud"})
    return sorted(out, key=lambda g: -g["updated_at"])


def _group_work(group: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    explicit = group.get("tmdb_kind")
    if explicit in ("tv", "movie"):
        kind = explicit
    else:
        episodic = group.get("media_type") in ("tv", "anime") or bool(group.get("episodes") or group.get("seasons"))
        kind = "tv" if episodic else "movie"
    return kind, works.identity(group.get("title"), group.get("year"), group.get("tmdbid"), kind=kind)


def _matches_query(group: dict[str, Any], query: str | None) -> bool:
    if not query:
        return True
    needle = query.strip().lower()
    if not needle:
        return True
    norm_needle = tmdb.normalize(needle)
    candidates = [group.get("title") or "", *(group.get("aliases") or ())]
    for raw in candidates:
        text = raw.lower()
        if needle in text:
            return True
        if norm_needle and norm_needle in tmdb.normalize(text):
            return True
    return False


def _matches_media_type(group: dict[str, Any], media_type: str | None) -> bool:
    if not media_type:
        return True
    kind = group.get("media_type")
    tmdb_kind = group.get("tmdb_kind")
    if media_type == "anime":
        return kind == "anime" or 16 in (group.get("genre_ids") or ())
    if media_type == "movie":
        return kind == "movie" or tmdb_kind == "movie"
    if media_type == "tv":
        if tmdb_kind == "movie":
            return False
        return kind == "tv" or tmdb_kind == "tv"
    return kind == media_type


def _aggregate_items(
    items: list[dict[str, Any]],
    *,
    source_label: str,
    aliases: list[str],
    reelay_count: int,
    local_count: int,
) -> dict[str, Any]:
    """把同一作品桶内指定来源侧的条目合并为一条展示/查询记录。"""
    first = items[0]
    genre_ids: set[int] = set()
    origin_country: set[str] = set()
    release_tags: set[str] = set()
    seasons: dict[int, set[int]] = {}
    reelay_pairs: set[tuple[int, int]] = set()
    local_pairs: set[tuple[int, int]] = set()
    files: list[str] = []
    seen_files: set[str] = set()
    best_rank = 0
    tasks = 0
    file_count = 0
    reelay_bytes = 0
    local_bytes = 0
    updated_at = 0.0
    title = first["title"]
    year = first.get("year")
    tmdbid = first.get("tmdbid")
    media_type = first.get("media_type")
    save_dir_alias = first.get("save_dir_alias")
    poster_path = None
    backdrop_path = None
    rating = None
    rating_source = None
    overview = None
    storage_kinds: set[str] = set()

    for idx, it in enumerate(items):
        is_reelay = idx < reelay_count
        genre_ids.update(it.get("genre_ids") or ())
        origin_country.update(it.get("origin_country") or ())
        release_tags.update(it.get("release") or ())
        best_rank = max(best_rank, int(it.get("best_rank") or 0))
        if not year and it.get("year"):
            year = it["year"]
        if not tmdbid and it.get("tmdbid"):
            tmdbid = it["tmdbid"]
        if media_type != "anime" and it.get("media_type") == "anime":
            media_type = "anime"
        if not save_dir_alias and it.get("save_dir_alias"):
            save_dir_alias = it["save_dir_alias"]
        poster_path = poster_path or it.get("poster_path")
        backdrop_path = backdrop_path or it.get("backdrop_path")
        if rating is None and it.get("rating") is not None:
            rating = it["rating"]
            rating_source = it.get("rating_source") or ("tmdb" if is_reelay else "nfo")
        overview = overview or it.get("overview")
        tasks += int(it.get("tasks") or 0)
        file_count += int(it.get("file_count") or 0)
        updated_at = max(updated_at, float(it.get("updated_at") or 0))
        sk = it.get("storage_kind") or ("cloud" if is_reelay else "strm")
        storage_kinds.add(sk)
        if is_reelay:
            reelay_bytes += int(it.get("bytes") or 0)
        else:
            local_bytes += int(it.get("bytes") or 0)
        for s, eps in (it.get("seasons") or {}).items():
            si = int(s)
            bucket_s = seasons.setdefault(si, set())
            for ep in eps:
                ei = int(ep)
                bucket_s.add(ei)
                (reelay_pairs if is_reelay else local_pairs).add((si, ei))
        for path in it.get("files") or ():
            if path not in seen_files and len(files) < 100:
                seen_files.add(path)
                files.append(path)

    if reelay_count and local_count:
        if seasons:
            if local_bytes > 0 and local_pairs:
                exclusive = len(local_pairs - reelay_pairs)
                total_bytes = reelay_bytes + int(round(local_bytes * (exclusive / len(local_pairs))))
            else:
                total_bytes = reelay_bytes
        else:
            total_bytes = max(reelay_bytes, local_bytes) if local_bytes > 0 else reelay_bytes
    else:
        total_bytes = reelay_bytes + local_bytes

    if len(storage_kinds) > 1:
        storage_kind = "mixed"
    else:
        storage_kind = next(iter(storage_kinds), "cloud")

    pairs = sorted((season, ep) for season, eps in seasons.items() for ep in eps)
    tmdb_kind = next((it.get("tmdb_kind") for it in items if it.get("tmdb_kind") in ("tv", "movie")),
                     "tv" if (seasons or media_type in ("tv", "anime")) else "movie")
    return {
        "title": title,
        "aliases": aliases,
        "year": year,
        "media_type": media_type,
        "tmdb_kind": tmdb_kind,
        "tmdbid": tmdbid,
        "genre_ids": sorted(genre_ids),
        "origin_country": sorted(origin_country),
        "best_rank": best_rank,
        "resolution": RESOLUTION_LABELS.get(best_rank),
        "release": sorted(release_tags),
        "seasons": {str(s): sorted(eps) for s, eps in sorted(seasons.items())},
        "episodes": sorted({ep for _, ep in pairs}),
        "episode_pairs": multi_season(pairs),
        "save_dir_alias": save_dir_alias,
        "poster_path": poster_path,
        "backdrop_path": backdrop_path,
        "rating": rating,
        "rating_source": rating_source,
        "overview": overview,
        "tasks": tasks,
        "file_count": file_count,
        "bytes": total_bytes,
        "files": files,
        "updated_at": updated_at,
        "source": source_label,
        "storage_kind": storage_kind,
    }


def merge_library_groups(
    reelay_groups: list[dict[str, Any]],
    external_groups: list[dict[str, Any]],
    *,
    query: str | None = None,
    media_type: str | None = None,
    source: str | None = None,
) -> list[dict[str, Any]]:
    """按与 ``works.same`` 一致的作品身份合并 Reelay 与外部影视库，并按来源维度聚合与筛选。

    - 先按全量记录建立身份与别名（防止搜索别名时改变来源或丢集）；
    - 指定 ``source='local'`` / ``'reelay'`` 时，只用该来源侧自身的集数、清晰度、体积与文件聚合，不串入另一侧数据；
    - 仅在 Reelay 与外部库同时存在记录时标记 ``source='both'``（多个外部库命中但 Reelay 无记录仍为 ``'local'``）。
    """
    if source is not None and source not in ("all", "reelay", "local"):
        raise ValueError("来源只能是 all、reelay 或 local")

    buckets: list[dict[str, Any]] = []
    by_tmdb: dict[tuple[str, str], int] = {}
    by_title: dict[tuple[str, str], list[int]] = {}

    def _add(grp: dict[str, Any], *, is_reelay: bool) -> None:
        if not grp.get("title"):
            return
        kind, work = _group_work(grp)
        hit_idx: int | None = None
        if work.get("tmdb"):
            hit_idx = by_tmdb.get((kind, work["tmdb"]))
        if hit_idx is None:
            for idx in by_title.get((kind, work["title"]), ()):
                if buckets[idx]["kind"] == kind and works.same(buckets[idx]["work"], work):
                    hit_idx = idx
                    break
        grp_aliases = [grp["title"]]
        for extra_alias in grp.get("aliases") or ():
            if extra_alias and extra_alias not in grp_aliases:
                grp_aliases.append(extra_alias)
        if hit_idx is None:
            idx = len(buckets)
            bucket = {
                "kind": kind,
                "work": dict(work),
                "reelay": [grp] if is_reelay else [],
                "local": [] if is_reelay else [grp],
                "aliases": grp_aliases,
            }
            buckets.append(bucket)
            if work.get("tmdb"):
                by_tmdb[(kind, work["tmdb"])] = idx
            for a in grp_aliases:
                by_title.setdefault((kind, tmdb.normalize(a)), []).append(idx)
        else:
            bucket = buckets[hit_idx]
            (bucket["reelay"] if is_reelay else bucket["local"]).append(grp)
            for a in grp_aliases:
                if a not in bucket["aliases"]:
                    bucket["aliases"].append(a)
                    by_title.setdefault((kind, tmdb.normalize(a)), []).append(hit_idx)
            if not bucket["work"].get("tmdb") and work.get("tmdb"):
                bucket["work"]["tmdb"] = work["tmdb"]
                by_tmdb[(kind, work["tmdb"])] = hit_idx
            if not bucket["work"].get("year") and work.get("year"):
                bucket["work"]["year"] = work["year"]

    for grp in reelay_groups:
        _add(grp, is_reelay=True)
    for grp in external_groups:
        _add(grp, is_reelay=False)

    out: list[dict[str, Any]] = []
    for bucket in buckets:
        has_r, has_l = bool(bucket["reelay"]), bool(bucket["local"])
        src_label = "both" if (has_r and has_l) else ("reelay" if has_r else "local")
        if source == "reelay":
            if not has_r:
                continue
            item = _aggregate_items(
                bucket["reelay"], source_label=src_label, aliases=bucket["aliases"],
                reelay_count=len(bucket["reelay"]), local_count=0,
            )
        elif source == "local":
            if not has_l:
                continue
            item = _aggregate_items(
                bucket["local"], source_label=src_label, aliases=bucket["aliases"],
                reelay_count=0, local_count=len(bucket["local"]),
            )
        else:
            item = _aggregate_items(
                [*bucket["reelay"], *bucket["local"]], source_label=src_label, aliases=bucket["aliases"],
                reelay_count=len(bucket["reelay"]), local_count=len(bucket["local"]),
            )
        if not _matches_query(item, query) or not _matches_media_type(item, media_type):
            continue
        out.append(item)
    return sorted(out, key=lambda g: -g["updated_at"])


def filter_library(groups: list[dict], *, media_type: str | None = None, min_resolution: str | None = None,
                   origin_country: str | None = None, genre_id: int | None = None,
                   source: str | None = None) -> list[dict]:
    if min_resolution is not None and min_resolution not in MIN_RESOLUTIONS:
        raise ValueError(f"最低清晰度只能是 {'、'.join(MIN_RESOLUTIONS)}")
    if source is not None and source not in ("all", "reelay", "local"):
        raise ValueError("来源只能是 all、reelay 或 local")
    out = []
    for group in groups:
        if source and source != "all" and group.get("source") not in (source, "both"):
            continue
        if not _matches_media_type(group, media_type):
            continue
        if min_resolution and group["best_rank"] < MIN_RESOLUTIONS[min_resolution]:
            continue
        if origin_country and origin_country.upper() not in group["origin_country"]:
            continue
        if genre_id is not None and genre_id not in group["genre_ids"]:
            continue
        out.append(group)
    return sorted(out, key=lambda g: g["title"])


MAX_EPISODE_GAP = 5000


def gaps(episodes: set[int]) -> list[int]:
    """首个已入库集之后的断档（限制在合理集号范围内，防止异常数据放大内存）。"""
    valid = {ep for ep in episodes if 1 <= ep <= MAX_EPISODE_GAP}
    return sorted(set(range(min(valid), max(valid) + 1)) - valid) if valid else []


def missing(report: dict, stored: list[dict], title: str | None = None) -> list[dict]:
    """缺集：有巡检结果时用它；没有时按已入库的集（Store.stored_series）算断档。"""
    wanted = tmdb.normalize(title) if title else None
    items = []
    for key, info in (report.get("series") or {}).items():
        name, _, season = key.rpartition("|S")
        if wanted and wanted not in tmdb.normalize(name):
            continue
        items.append({"title": name, "season": int(season), "have": len(info.get("have") or []),
                      "missing": info.get("missing") or [], "aired": info.get("aired"),
                      "overdue": info.get("overdue") or []})
    if items or not wanted:
        return items
    for entry in stored:  # 没有巡检结果：按已入库的集算断档
        name, season, episodes = entry["name"], entry["season"], entry["episodes"]
        if wanted in tmdb.normalize(name):
            items.append({"title": name, "season": season, "have": len(episodes), "missing": gaps(episodes),
                          "aired": None, "overdue": [], "note": "没有 TMDB 播出信息，只看已入库集之间的断档"})
    return items


def source_quality(snapshots: list[dict], decisions: dict[str, dict]) -> list[dict[str, Any]]:
    by_source: dict[str, dict] = {}
    for snap in snapshots:
        source = (snap.get("source") or "").lower()
        item = by_source.setdefault(source, {"source": snap.get("source"), "received": 0, "ads": 0, "filtered": 0,
                                             "duplicates": 0, "done": 0, "media": 0, "unavailable": 0,
                                             "tmdb_checked": 0, "tmdb_matched": 0, "fallback": 0, "ranks": []})
        item["received"] += 1
        meta, parsed, state = snap.get("meta") or {}, snap.get("parsed") or {}, snap["state"]
        trail = " ".join(snap.get("trail") or [])
        skip_reason = (meta.get("task") or {}).get("skip_reason")
        if state == "rejected" or parsed.get("is_ad"):
            item["ads"] += 1
        elif state == "skipped":
            if skip_reason is not None:
                if skip_reason == "duplicate":
                    item["duplicates"] += 1
                elif skip_reason in ("filtered", "prefilter"):
                    item["filtered"] += 1
            elif "去重命中" in trail:
                item["duplicates"] += 1
            elif (meta.get("parse") or {}).get("prefilter") or "过滤：" in trail:
                item["filtered"] += 1
        if parsed.get("is_media") and not parsed.get("is_ad"):
            item["media"] += 1
            if (meta.get("parse") or {}).get("fallback"):
                item["fallback"] += 1
            if (meta.get("share") or {}).get("status") == "unavailable":
                item["unavailable"] += 1  # 转存前分享已过期或取消，多是确认得太晚
            tmdb_ns = meta.get("tmdb") or {}
            if "matched" in tmdb_ns and not tmdb_ns.get("note") and not tmdb_ns.get("error"):
                item["tmdb_checked"] += 1
                item["tmdb_matched"] += bool(tmdb_ns["matched"])
            if state == "done":
                item["ranks"].append(resolution_rank(parsed.get("resolution")))
        if state == "done":
            item["done"] += 1
    def rate(n, d):
        return round(n / d, 3) if d else None

    out = []
    for key, item in by_source.items():
        human = decisions.get(key, {})
        received, ranks = item.pop("received"), [r for r in item.pop("ranks") if r]
        stats = {**item, "received": received,
                 "ad_rate": rate(item["ads"], received), "filter_rate": rate(item["filtered"], received),
                 "duplicate_rate": rate(item["duplicates"], received),
                 "tmdb_match_rate": rate(item["tmdb_matched"], item["tmdb_checked"]),
                 "fallback_rate": rate(item["fallback"], item["media"]),
                 "unavailable_rate": rate(item["unavailable"], item["media"]),
                 "decisions": human.get("decisions", 0), "approve_rate": rate(human.get("approved", 0), human.get("decisions", 0)),
                 "correct_rate": rate(human.get("corrected", 0), human.get("decisions", 0)),
                 "resolution": RESOLUTION_LABELS.get(round(sum(ranks) / len(ranks))) if ranks else None}
        flags = []
        if received >= 10 and stats["ad_rate"] >= 0.5:
            flags.append("广告占一半以上")
        if received >= 10 and stats["duplicate_rate"] >= 0.3:
            flags.append("重复资源较多")
        if stats["decisions"] >= 10 and stats["approve_rate"] < 0.5:
            flags.append("确认时多半被忽略")
        if stats["tmdb_checked"] >= 10 and stats["tmdb_match_rate"] < 0.7:
            flags.append("TMDB 匹配率低，片名常不规范")
        if stats["media"] >= 10 and stats["fallback_rate"] >= 0.2:
            flags.append("AI 识别经常降级")
        if stats["media"] >= 10 and stats["unavailable_rate"] >= 0.3:
            flags.append("分享常在确认前失效")
        out.append({**stats, "flags": flags})
    return sorted(out, key=lambda item: -item["received"])
