"""本地影视库目录名与文件名解析（季集多集连写、特别篇、TMDB 标签、画质与版本）。"""
from __future__ import annotations

import re
from typing import Any

from ...core import media, release

# {tmdbid=12345} / [tmdbid=12345] / {tmdb-12345} / [tmdb-12345]
_TMDB_TAG_RE = re.compile(r"[\[{]\s*tmdb(?:id)?\s*[=:\-]\s*(\d+)\s*[\]}]", re.I)
# 目录/文件名末尾或中间括号里的年份：「庆余年 (2019)」「流浪地球2 (2023) - 2160p」
_PAREN_YEAR_RE = re.compile(r"[\(（]\s*(19\d{2}|20\d{2})\s*[\)）]")
_DOT_YEAR_RE = re.compile(r"(?<=[.\s_\-])(19\d{2}|20\d{2})(?=[.\s_\-\[(]|$)")

# 独立季目录名（整段匹配）：Season 1 / S01 / 第1季 / Specials / 特别篇（避免把「A S01」「B S01」剧名当成季目录）
_SPECIAL_DIR_RE = re.compile(r"(?i)^(?:specials?|sp|特别篇|番外|season[ ._\-]*0+|s0+)$")
_STANDALONE_SEASON_DIR_RE = re.compile(
    rf"(?i)^(?:season[ ._\-]*(\d{{1,2}})|s(\d{{1,2}})|第\s*({media.CN_NUMBER})\s*季)$"
)
# 综艺等无 SxxExx 但以集号开头且在 Season 目录下的文件：「21 - 第11期上：...」
_LEADING_NUM_RE = re.compile(r"^0*(\d{1,3})\s*[-–—.\s]")

MAX_SEASON = 200
MAX_EPISODE = 5000
_NOT_EPISODE = {480, 576, 720, 1080, 2160}


def extract_tmdbid(text: str) -> int | None:
    """从目录名或文件名提取内嵌 TMDB 标签（如 ``{tmdbid=12345}``）。"""
    match = _TMDB_TAG_RE.search(text or "")
    if not match:
        return None
    val = int(match.group(1))
    return val if val > 0 else None


def parse_title_year(name: str) -> tuple[str, int | None]:
    """从目录名或去扩展名后的文件名提取 (片名, 年份)。"""
    cleaned = _TMDB_TAG_RE.sub("", name or "").strip()
    match = _PAREN_YEAR_RE.search(cleaned)
    if match:
        title = cleaned[: match.start()].strip(" .-_")
        return (title or cleaned), int(match.group(1))
    match = _DOT_YEAR_RE.search(cleaned)
    if match:
        title = cleaned[: match.start()].replace(".", " ").strip(" -_")
        if title:
            return title, int(match.group(1))
    # 去掉 MP 电影文件名里的「 - 2160p ...」后缀
    head = re.split(r"\s+-\s+(?:2160p|1080p|720p|480p|4k|uhd|hevc|avc|h\.?26[45])", cleaned, maxsplit=1, flags=re.I)[0]
    return head.strip(" .-_") or cleaned, None


def season_from_dirname(name: str) -> int | None:
    """独立季目录名 → 季号（仅认 ``Season 1`` / ``S01`` / ``第一季`` / ``Specials`` 等整段写法，
    不把含季号的片名如「A S01」误判为季目录）。"""
    stripped = (name or "").strip()
    if not stripped:
        return None
    if _SPECIAL_DIR_RE.fullmatch(stripped):
        return 0
    match = _STANDALONE_SEASON_DIR_RE.fullmatch(stripped)
    if not match:
        return None
    val = int(match.group(1) or match.group(2)) if (match.group(1) or match.group(2)) else media.cn_number(match.group(3))
    return val if val is not None and 0 <= val <= MAX_SEASON else None


def _valid_pair(season: int, ep: int) -> bool:
    return 0 <= season <= MAX_SEASON and 1 <= ep <= MAX_EPISODE


def episodes_from_filename(filename: str, *, dir_season: int | None = None) -> list[tuple[int, int]]:
    """从文件名提取所有 (季, 集) 对：直接复用 core.media.episodes_in_filename，保证与分享选集规则完全一致。"""
    fallback_season = dir_season if dir_season is not None else 1
    out: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for season, ep in media.episodes_in_filename(filename or ""):
        resolved_season = season if season is not None else fallback_season
        pair = (resolved_season, ep)
        if _valid_pair(resolved_season, ep) and pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def leading_episode_from_filename(filename: str, *, dir_season: int | None) -> list[tuple[int, int]]:
    """兜底（无同名 NFO 时）：季目录下以「21 - ...」开头的综艺/番剧文件。"""
    if dir_season is None or not (0 <= dir_season <= MAX_SEASON):
        return []
    stem = media.strip_ext(filename or "").strip()
    match = _LEADING_NUM_RE.match(stem)
    if not match:
        return []
    ep = int(match.group(1))
    if not _valid_pair(dir_season, ep) or ep in _NOT_EPISODE:
        return []
    return [(dir_season, ep)]


def extract_quality(text: str) -> tuple[int, str | None, dict[str, Any]]:
    """从文件名或目录名提取 (画质等级, 规范清晰度, release 字典)。"""
    rank = media.resolution_rank(text)
    res = media.resolution_name(text)
    rel = release.from_text(text)
    return rank, res, rel


def merge_release(base: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    """合并同一作品多个文件的 release 版本信息（列表取并集，单值保留已有或补全）。"""
    out = release.empty()
    for key in ("subtitles", "subtitle_formats", "audio", "hdr"):
        seen: list[str] = []
        for item in [*(base.get(key) or ()), *(other.get(key) or ())]:
            if item not in seen:
                seen.append(item)
        out[key] = seen
    for key in ("source", "codec", "packaging", "group"):
        out[key] = base.get(key) or other.get(key)
    return out
