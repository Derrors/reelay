"""作品身份：两条记录是不是同一部作品（入库去重、已入库集数的汇总用）。

与媒体库、订阅、「不再接收」的约定一致：匹配到 TMDB 时按类型与 TMDB ID，没有时按规范片名，再用年份区分同名作品：

- 两边都有 TMDB ID：ID 相同才是同一部（片名改过也算同一部）；
- 否则规范片名相同，且年份相同或有一边不知道年份。

两边都不知道 TMDB ID 与年份时按同一部处理：宁可转人工确认，也不重复转存。
"""
from __future__ import annotations

import re
from typing import Any

from . import tmdb
from .media import planned_pairs

_TMDB = re.compile(r"(tv|movie):\d+")


def identity(title: str | None, year: Any = None, tmdbid: Any = None, kind: str = "tv") -> dict[str, Any]:
    """{title: 规范片名, year, tmdb: 「tv:123」}；不知道的为 None。"""
    year = int(year) if isinstance(year, int) or (isinstance(year, str) and year.isdigit()) else None
    tmdbid = int(tmdbid) if isinstance(tmdbid, int) or (isinstance(tmdbid, str) and tmdbid.isdigit()) else None
    return {"title": tmdb.normalize(title), "year": year or None,
            "tmdb": f"{kind if kind in ('tv', 'movie') else 'tv'}:{tmdbid}" if tmdbid else None}


def of(parsed, tmdb_ns: dict | None = None) -> dict[str, Any]:
    """识别结果对应的作品；tmdb_ns 是任务的 meta["tmdb"]（TMDB 补全写入的匹配结果）。"""
    tmdb_ns = tmdb_ns or {}
    fields = parsed.raw_fields or {}
    kind = tmdb_ns.get("kind") or ("movie" if parsed.media_type == "movie" and not parsed.episodes else "tv")
    return identity(parsed.title, parsed.year, fields.get("tmdbid") or tmdb_ns.get("tmdbid"), kind)


def same(a: dict, b: dict) -> bool:
    if a.get("tmdb") and b.get("tmdb"):
        return a["tmdb"] == b["tmdb"]
    return a["title"] == b["title"] and (not a.get("year") or not b.get("year") or a["year"] == b["year"])


def key(work: dict) -> str:
    """去重键里的作品部分：「规范片名|年份|TMDB」，不知道的留空。规范片名里没有「|」。"""
    return f"{work['title']}|{work.get('year') or ''}|{work.get('tmdb') or ''}"


def parse_key(text: str) -> dict[str, Any]:
    """key() 的反向；只有片名的旧格式按「年份与 TMDB 都不知道」处理。"""
    parts = text.split("|")
    if len(parts) == 3 and (not parts[1] or parts[1].isdigit()) and (not parts[2] or _TMDB.fullmatch(parts[2])):
        return {"title": parts[0], "year": int(parts[1]) if parts[1] else None, "tmdb": parts[2] or None}
    return {"title": tmdb.normalize(text), "year": None, "tmdb": None}


def claim_key(title: str | None, season: int | None, ep: int) -> str:
    """转存时同一集的资源占位：只按规范片名，同名的不同作品依次转存，身份一时判断不准也不会同时转存同一集。"""
    return f"{tmdb.normalize(title)}|S{season if season is not None else 1:02d}|E{ep:02d}"


def _entry_matches(entry: dict, work: dict) -> bool:
    """判断汇总条目（可含跨库合并保留的 aliases）是否与 work 为同一部作品。"""
    ew = entry["work"]
    if ew.get("tmdb") and work.get("tmdb"):
        return ew["tmdb"] == work["tmdb"]
    if same(ew, work):
        return True
    aliases = entry.get("aliases") or ()
    if work["title"] and work["title"] in aliases:
        return not ew.get("year") or not work.get("year") or ew["year"] == work["year"]
    return False


def episodes(stored: list[dict], work: dict, season: int) -> set[int]:
    """已入库汇总（Store.stored_series 或合并外部库后的 known_series）里属于这部作品这一季的集。"""
    return set().union(*(entry["episodes"] for entry in stored
                         if entry["season"] == season and _entry_matches(entry, work)))


def external_episode_info(stored: list[dict], work: dict, season: int, ep: int) -> tuple[int, bool]:
    """查询绑定到精确 (work, season, ep) 的画质信息：返回 ``(内外综合已知最高画质等级, 持有该集的外部扩展是否允许洗版)``。

    - 只检查真正持有该集的外部库策略（Reelay 自有记录不会把 ``allow_upgrade`` 置为 True）；
    - 若 Reelay 自身已实际落地了更高画质（如刚转存 2160p 而本地外部库尚未重扫），综合最高画质取二者较大值，
      避免对已经落地的新版再次误报洗版。
    """
    best_rank = 0
    allow_upgrade = False
    for entry in stored:
        if entry["season"] != season or not _entry_matches(entry, work):
            continue
        ext_map = entry.get("external_episode_ranks") or {}
        if ep in ext_map:
            rank, up = ext_map[ep]
            if rank > best_rank:
                best_rank = rank
            if up:
                allow_upgrade = True
        int_map = entry.get("internal_episode_ranks") or {}
        if ep in int_map:
            irank = int(int_map[ep] or 0)
            if irank > best_rank:
                best_rank = irank
    return best_rank, allow_upgrade


def episode_upgrade_pairs(
    stored: list[dict],
    work: dict,
    pairs: list[tuple[int, int]],
    incoming_rank: int | Any,
) -> tuple[list[tuple[int, int]], int | None]:
    """在已入库的 ``pairs`` 中找出满足外部库更高画质洗版条件的精确 ``(季, 集)`` 及其中最低已有画质等级。

    ``incoming_rank`` 可为统一画质等级整数，或按 ``(season, ep) -> rank`` 返回单集精确画质的函数。
    """
    if not pairs:
        return [], None
    get_rank = incoming_rank if callable(incoming_rank) else (lambda _s, _e: int(incoming_rank or 0))
    upgrade: list[tuple[int, int]] = []
    ranks: list[int] = []
    for season, ep in pairs:
        inc = int(get_rank(season, ep) or 0)
        if inc <= 0:
            continue
        existing_rank, allow_upgrade = external_episode_info(stored, work, season, ep)
        if allow_upgrade and existing_rank > 0 and inc > existing_rank:
            upgrade.append((season, ep))
            ranks.append(existing_rank)
    return upgrade, (min(ranks) if ranks else None)


def merge_series(internal: list[dict], external: list[dict]) -> list[dict]:
    """合并 Reelay 自身已入库剧集与外部影视库剧集（只读视图，不改写原列表）。

    同一部作品（按 ``same`` 判定）同一季合并集数，并保留：
    - ``aliases``：合并各方出现过的规范片名（防止同 TMDB ID 异名订阅匹配不到）；
    - ``external_episode_ranks``：只记录外部库各集自身的精确画质与该扩展的洗版策略，绝不跨集继承或跨插件串用。
    """
    merged: list[dict[str, Any]] = []
    by_tmdb: dict[tuple[str, int], int] = {}
    by_title: dict[tuple[str, int], list[int]] = {}

    def _add(entry: dict, *, source_flag: str) -> None:
        work = entry["work"]
        season = int(entry["season"])
        eps = {int(e) for e in entry.get("episodes") or ()}
        raw_ranks = entry.get("episode_ranks") or {}
        allow_upgrade = bool(entry.get("upgrade_better_quality", False)) if source_flag == "external" else False

        hit_idx: int | None = None
        if work.get("tmdb"):
            hit_idx = by_tmdb.get((work["tmdb"], season))
        if hit_idx is None:
            for idx in by_title.get((work["title"], season), ()):
                if _entry_matches(merged[idx], work):
                    hit_idx = idx
                    break

        if hit_idx is None:
            idx = len(merged)
            ext_ranks: dict[int, tuple[int, bool]] = {}
            int_ranks: dict[int, int] = {}
            if source_flag == "external":
                for ep in eps:
                    r = int(raw_ranks.get(str(ep), raw_ranks.get(ep, 0)) or 0)
                    ext_ranks[ep] = (r, allow_upgrade)
            else:
                raw_int = entry.get("internal_episode_ranks") or {}
                for ep in eps:
                    r = int(raw_int.get(ep, raw_int.get(str(ep), 0)) or 0)
                    if r > 0:
                        int_ranks[ep] = r
            aliases = {work["title"]}
            if entry.get("name"):
                aliases.add(tmdb.normalize(entry["name"]))
            for raw_alias in entry.get("aliases") or ():
                norm = tmdb.normalize(raw_alias)
                if norm:
                    aliases.add(norm)
            item = {
                "work": dict(work),
                "name": entry.get("name") or work["title"],
                "aliases": aliases,
                "season": season,
                "episodes": eps,
                "external_episode_ranks": ext_ranks,
                "internal_episode_ranks": int_ranks,
                "sources": {source_flag},
            }
            merged.append(item)
            if work.get("tmdb"):
                by_tmdb[(work["tmdb"], season)] = idx
            for alias in aliases:
                by_title.setdefault((alias, season), []).append(idx)
        else:
            item = merged[hit_idx]
            item["episodes"].update(eps)
            item["sources"].add(source_flag)
            new_aliases = {work["title"]}
            if entry.get("name"):
                new_aliases.add(tmdb.normalize(entry["name"]))
            for raw_alias in entry.get("aliases") or ():
                norm = tmdb.normalize(raw_alias)
                if norm:
                    new_aliases.add(norm)
            for alias in new_aliases - item["aliases"]:
                item["aliases"].add(alias)
                by_title.setdefault((alias, season), []).append(hit_idx)
            if source_flag == "external":
                ext_ranks = item["external_episode_ranks"]
                for ep in eps:
                    r = int(raw_ranks.get(str(ep), raw_ranks.get(ep, 0)) or 0)
                    prev_r, prev_up = ext_ranks.get(ep, (0, False))
                    ext_ranks[ep] = (max(prev_r, r), prev_up or allow_upgrade)
            else:
                int_ranks = item.setdefault("internal_episode_ranks", {})
                raw_int = entry.get("internal_episode_ranks") or {}
                for ep in eps:
                    r = int(raw_int.get(ep, raw_int.get(str(ep), 0)) or 0)
                    if r > 0:
                        int_ranks[ep] = max(int_ranks.get(ep, 0), r)
            if not item["work"].get("tmdb") and work.get("tmdb"):
                item["work"]["tmdb"] = work["tmdb"]
                by_tmdb[(work["tmdb"], season)] = hit_idx
            if not item["work"].get("year") and work.get("year"):
                item["work"]["year"] = work["year"]

    for entry in internal:
        _add(entry, source_flag="reelay")
    for entry in external:
        _add(entry, source_flag="external")
    return merged


def match_movie(movies: list[dict], work: dict) -> dict[str, Any] | None:
    """在电影库存里找与 ``work`` 同一部的条目；有多条匹配时返回清晰度最高的一条。"""
    best: dict[str, Any] | None = None
    best_rank = -1
    for entry in movies:
        entry_work = entry.get("work")
        if not entry_work or not same(entry_work, work):
            continue
        rank = int(entry.get("best_rank") or 0)
        if best is None or rank > best_rank:
            best, best_rank = entry, rank
    return best


def already_stored(stored: list[dict], ctx) -> list[tuple[int, int]]:
    """任务涉及的（季, 集）都已入库时返回它们，否则返回空列表；电影等没有集数的不算。

    stored 是 Store.stored_series 或合并外部库后的 known_series 结果。与待审批里「都已入库」的建议一样，按作品与季集核对。
    """
    p = ctx.parsed
    pairs = sorted(set(planned_pairs(ctx))) if p and p.title else []
    work = of(p, ctx.meta.get("tmdb")) if pairs else None
    return pairs if pairs and all(ep in episodes(stored, work, season) for season, ep in pairs) else []
