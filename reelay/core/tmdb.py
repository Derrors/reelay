"""TMDB 只读客户端与候选打分（标准库实现，无额外依赖）。

搜索结果不再直接取第一条：按标题相似度（含原名）和年份打分，低于阈值视为未匹配，
保留 AI 标题而不是写入错误的规范名。结果（含未命中）进程内缓存一天。

TMDB 密钥同时支持 v3 API Key 与 v4 Read Access Token（``eyJ`` 开头）。
开了网络代理时改用 httpx2 请求（标准库不支持 SOCKS 代理），见 core/proxy.py。
"""
from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from difflib import SequenceMatcher
from typing import Any

from . import proxy, runtime, secret_store
from .io import read_capped

DEFAULT_BASE = "https://api.themoviedb.org/3"
ACCEPT_SCORE = 0.8          # 年份无冲突时的最低标题相似度
ACCEPT_SCORE_YEAR = 0.6     # 年份精确一致时放宽的标题相似度
# TMDB 响应体上限（海报/详情 JSON 远小于此），防止异常或超大响应全量入内存。
MAX_RESPONSE_BYTES = 2_000_000
_CACHE: OrderedDict[tuple, tuple[float, Any]] = OrderedDict()
_CACHE_LOCK = threading.Lock()  # 查询在工作线程里并发执行（asyncio.to_thread）
_CACHE_TTL = 24 * 3600
_CACHE_SIZE = 512


def api_key() -> str | None:
    return secret_store.get("tmdb_api_key")


def base_url() -> str:
    """系统配置 tmdb.base_url，留空用官方地址；请求时读取，管理台改了立即生效。"""
    return str(runtime.get("tmdb.base_url") or "") or DEFAULT_BASE


def _request(path: str, params: dict[str, Any], *, timeout: float) -> dict:
    key = api_key()
    if not key:
        raise RuntimeError("未配置 TMDB API Key")
    headers = {"Accept": "application/json"}
    query = dict(params)
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    else:
        query["api_key"] = key
    url = f"{base_url()}{path}?" + urllib.parse.urlencode(query)
    via = proxy.url_for("tmdb")
    if via:
        client = proxy.http_client(via)
        with client.stream("GET", url, headers=headers, timeout=timeout) as response:
            if response.is_error:  # 与标准库同样的异常；不用 raise_for_status，它的说明里有带 api_key 的完整地址
                raise urllib.error.HTTPError(path, response.status_code, response.reason_phrase, None, None)
            body = read_capped(response.iter_bytes(), MAX_RESPONSE_BYTES)
        return json.loads(body.decode("utf-8"))
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
        body = read_capped(iter(lambda: resp.read(65536), b""), MAX_RESPONSE_BYTES)
    return json.loads(body.decode("utf-8"))


def _cached(key: tuple, loader):
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and time.monotonic() - item[0] < _CACHE_TTL:
            _CACHE.move_to_end(key)
            return item[1]
    value = loader()  # 请求不持锁：并发查不同的片名互不等待
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), value)
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
    return value


def normalize(title: str | None) -> str:
    text = unicodedata.normalize("NFKC", title or "").lower()
    return re.sub(r"[\W_]+", "", text)


def title_similarity(query: str, candidate: dict) -> float:
    wanted = normalize(query)
    best = 0.0
    for name in (candidate.get("title"), candidate.get("name"),
                 candidate.get("original_title"), candidate.get("original_name")):
        other = normalize(name)
        if not wanted or not other:
            continue
        if wanted == other:
            return 1.0
        ratio = SequenceMatcher(None, wanted, other).ratio()
        # 一方完整包含另一方（如带副标题）给较高分，但不视为完全一致。
        if wanted in other or other in wanted:
            ratio = max(ratio, 0.85 * min(len(wanted), len(other)) / max(len(wanted), len(other)) + 0.15)
        best = max(best, ratio)
    return best


def candidate_year(candidate: dict) -> int | None:
    date = candidate.get("release_date") or candidate.get("first_air_date") or ""
    return int(date[:4]) if date[:4].isdigit() else None


def score(query: str, year: int | None, candidate: dict) -> tuple[float, bool]:
    """返回 (综合分, 是否可接受)。年份差超过 1 年直接不接受。"""
    similarity = title_similarity(query, candidate)
    found = candidate_year(candidate)
    if year and found and abs(year - found) > 1:
        return similarity - 0.5, False
    exact_year = bool(year and found == year)
    accepted = similarity >= ACCEPT_SCORE or (exact_year and similarity >= ACCEPT_SCORE_YEAR)
    return similarity + (0.1 if exact_year else 0.0), accepted


def search(kind: str, title: str, year: int | None, *, language: str, timeout: float) -> list[dict]:
    def load():
        params = {"query": title, "language": language}
        if year:
            params["year" if kind == "movie" else "first_air_date_year"] = year
        results = _request(f"/search/{kind}", params, timeout=timeout).get("results") or []
        if not results and year:  # 年份可能差一年（跨年首播、地区上映差）：去掉年份再搜一次
            params.pop("year", None)
            params.pop("first_air_date_year", None)
            results = _request(f"/search/{kind}", params, timeout=timeout).get("results") or []
        return results[:10]
    return _cached(("search", kind, normalize(title), year, language), load)


def best_match(kind: str, title: str, year: int | None, *, language: str,
               timeout: float) -> tuple[dict | None, list[dict]]:
    """返回 (可接受的最佳候选或 None, 前 3 个候选摘要)。"""
    ranked = []
    for index, candidate in enumerate(search(kind, title, year, language=language, timeout=timeout)):
        value, accepted = score(title, year, candidate)
        ranked.append((value, -index, accepted, candidate))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    summary = [{"id": c.get("id"), "title": c.get("title") or c.get("name"),
                "year": candidate_year(c), "score": round(v, 2)} for v, _, _, c in ranked[:3]]
    for value, _, accepted, candidate in ranked:
        if accepted:
            return {**candidate, "_kind": kind, "_score": round(value, 2)}, summary
        break  # 只看最高分；最高分不可接受时不退而求其次
    return None, summary


def details(kind: str, tmdb_id: int, *, language: str, timeout: float) -> dict:
    """条目的评分、语言与主演（前 5 位），一次请求（附带演职员）。通知卡片展示用。"""
    from .rules import LANGUAGES

    def load():
        data = _request(f"/{kind}/{int(tmdb_id)}", {"language": language, "append_to_response": "credits"},
                        timeout=timeout)
        codes = [item.get("iso_639_1") for item in data.get("spoken_languages") or [] if isinstance(item, dict)]
        original = data.get("original_language")
        if original and original not in codes:
            codes.insert(0, original)  # 原始语言放最前
        else:
            codes = sorted(codes, key=lambda code: code != original)
        cast = sorted((c for c in (data.get("credits") or {}).get("cast") or [] if isinstance(c, dict) and c.get("name")),
                      key=lambda c: c.get("order", 99))
        rating = data.get("vote_average")
        return {"languages": [LANGUAGES.get(code, code) for code in dict.fromkeys(filter(None, codes))][:3],
                "cast": [c["name"] for c in cast[:5]],
                "rating": round(float(rating), 1) if type(rating) in (int, float) and rating > 0 else None}
    return _cached(("details", kind, int(tmdb_id), language), load)


def tv_details(tv_id: int, *, language: str, timeout: float) -> dict:
    """剧集条目的季列表（季号与集数），供订阅时选择季与填写总集数。"""
    def load():
        data = _request(f"/tv/{int(tv_id)}", {"language": language}, timeout=timeout)
        return {"id": data.get("id"), "name": data.get("name"), "poster_path": data.get("poster_path"),
                "first_air_date": data.get("first_air_date"), "status": data.get("status"),
                "genre_ids": [g["id"] for g in data.get("genres") or [] if isinstance(g, dict) and type(g.get("id")) is int],
                "seasons": [{"season": s.get("season_number"), "episodes": s.get("episode_count"),
                             "air_date": s.get("air_date")}
                            for s in data.get("seasons") or [] if type(s.get("season_number")) is int]}
    return _cached(("tv", int(tv_id), language), load)


def season_episodes(tv_id: int, season: int, *, language: str, timeout: float) -> list[dict]:
    """某季的集列表（含 air_date），供追更检查计算已播集数。"""
    def load():
        data = _request(f"/tv/{int(tv_id)}/season/{int(season)}", {"language": language}, timeout=timeout)
        return [{"episode": e.get("episode_number"), "air_date": e.get("air_date")}
                for e in data.get("episodes") or [] if type(e.get("episode_number")) is int]
    return _cached(("season", int(tv_id), int(season), language), load)
