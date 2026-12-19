"""NFO 题材与产地词汇表：将中英文名称映射为 Reelay 通用的 TMDB genre_ids 与 ISO 两位国家代码。

离线确定性映射，不依赖外部网络：供本地影视库合并到「媒体库」页与 AI/MCP 问答筛选使用。
"""
from __future__ import annotations

import re

# NFO <genre> 文本（小写）→ (电影 TMDB genre_id, 剧集 TMDB genre_id)
_GENRE_MAP: dict[str, tuple[int, int]] = {
    "animation": (16, 16), "anime": (16, 16), "动画": (16, 16), "动漫": (16, 16), "番剧": (16, 16),
    "documentary": (99, 99), "纪录": (99, 99), "纪录片": (99, 99), "记录": (99, 99),
    "reality": (10764, 10764), "真人秀": (10764, 10764), "综艺": (10764, 10764),
    "talk": (10767, 10767), "talk show": (10767, 10767), "脱口秀": (10767, 10767),
    "drama": (18, 18), "剧情": (18, 18), "mini-series": (18, 18),
    "comedy": (35, 35), "喜剧": (35, 35),
    "crime": (80, 80), "犯罪": (80, 80),
    "mystery": (9648, 9648), "悬疑": (9648, 9648),
    "action": (28, 10759), "动作": (28, 10759), "martial arts": (28, 10759), "武侠": (28, 10759),
    "adventure": (12, 10759), "冒险": (12, 10759),
    "action & adventure": (28, 10759), "动作冒险": (28, 10759),
    "science fiction": (878, 10765), "sci-fi": (878, 10765), "科幻": (878, 10765),
    "fantasy": (14, 10765), "奇幻": (14, 10765),
    "sci-fi & fantasy": (878, 10765), "科幻奇幻": (878, 10765),
    "horror": (27, 27), "恐怖": (27, 27),
    "thriller": (53, 53), "suspense": (53, 53), "惊悚": (53, 53),
    "romance": (10749, 10749), "爱情": (10749, 10749),
    "history": (36, 36), "历史": (36, 36),
    "war": (10752, 10768), "战争": (10752, 10768),
    "war & politics": (10752, 10768), "战争政治": (10752, 10768),
    "music": (10402, 10402), "musical": (10402, 10402), "音乐": (10402, 10402), "歌舞": (10402, 10402),
    "family": (10751, 10751), "家庭": (10751, 10751),
    "kids": (10762, 10762), "children": (10762, 10762), "儿童": (10762, 10762), "少儿": (10762, 10762),
    "soap": (10766, 10766), "肥皂剧": (10766, 10766),
    "news": (10763, 10763), "新闻": (10763, 10763),
    "tv movie": (10770, 10770), "电视电影": (10770, 10770),
    "western": (37, 37), "西部": (37, 37),
}

# NFO <country> 文本（小写）→ ISO 3166-1 两位国家/地区代码
_COUNTRY_MAP: dict[str, str] = {
    "china": "CN", "mainland china": "CN", "中国": "CN", "中国大陆": "CN", "大陆": "CN", "内地": "CN",
    "hong kong": "HK", "hong kong sar china": "HK", "香港": "HK", "中国香港": "HK",
    "taiwan": "TW", "台湾": "TW", "中国台湾": "TW",
    "japan": "JP", "日本": "JP",
    "south korea": "KR", "korea": "KR", "republic of korea": "KR", "韩国": "KR",
    "north korea": "KP", "朝鲜": "KP",
    "thailand": "TH", "泰国": "TH",
    "india": "IN", "印度": "IN",
    "singapore": "SG", "新加坡": "SG",
    "united states": "US", "united states of america": "US", "usa": "US", "美国": "US",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB", "england": "GB", "英国": "GB",
    "france": "FR", "法国": "FR",
    "germany": "DE", "west germany": "DE", "德国": "DE",
    "spain": "ES", "西班牙": "ES",
    "italy": "IT", "意大利": "IT",
    "netherlands": "NL", "荷兰": "NL",
    "portugal": "PT", "葡萄牙": "PT",
    "russia": "RU", "soviet union": "RU", "俄罗斯": "RU", "苏联": "RU",
    "canada": "CA", "加拿大": "CA",
    "australia": "AU", "澳大利亚": "AU",
    "new zealand": "NZ", "新西兰": "NZ",
    "ireland": "IE", "爱尔兰": "IE",
    "belgium": "BE", "比利时": "BE",
    "sweden": "SE", "瑞典": "SE",
    "denmark": "DK", "丹麦": "DK",
    "norway": "NO", "挪威": "NO",
    "finland": "FI", "芬兰": "FI",
    "poland": "PL", "波兰": "PL",
    "czech republic": "CZ", "czechia": "CZ", "捷克": "CZ",
    "austria": "AT", "奥地利": "AT",
    "switzerland": "CH", "瑞士": "CH",
    "hungary": "HU", "匈牙利": "HU",
    "iceland": "IS", "冰岛": "IS",
    "romania": "RO", "罗马尼亚": "RO",
    "bulgaria": "BG", "保加利亚": "BG",
    "luxembourg": "LU", "卢森堡": "LU",
    "mexico": "MX", "墨西哥": "MX",
    "brazil": "BR", "巴西": "BR",
    "argentina": "AR", "阿根廷": "AR",
    "peru": "PE", "秘鲁": "PE",
    "turkey": "TR", "土耳其": "TR",
    "malaysia": "MY", "马来西亚": "MY",
    "philippines": "PH", "菲律宾": "PH",
    "vietnam": "VN", "越南": "VN",
    "indonesia": "ID", "印度尼西亚": "ID",
    "south africa": "ZA", "南非": "ZA",
    "iran": "IR", "伊朗": "IR",
    "israel": "IL", "以色列": "IL",
}

_ISO2_RE = re.compile(r"^[A-Za-z]{2}$")


def map_genres(names: list[str] | tuple[str, ...], *, kind: str) -> list[int]:
    """把 NFO 里的中英文题材名映射为 TMDB genre_ids（去重排序）。"""
    idx = 0 if kind == "movie" else 1
    ids: set[int] = set()
    for raw in names or ():
        key = " ".join((raw or "").strip().lower().split())
        if not key:
            continue
        pair = _GENRE_MAP.get(key)
        if pair:
            ids.add(pair[idx])
            if key in ("action & adventure", "动作冒险") and kind == "movie":
                ids.add(12)
            elif key in ("sci-fi & fantasy", "科幻奇幻") and kind == "movie":
                ids.add(14)
    return sorted(ids)


def map_countries(names: list[str] | tuple[str, ...]) -> list[str]:
    """把 NFO 里的国家/地区名映射为 ISO 两位大写代码（去重排序）。"""
    codes: set[str] = set()
    for raw in names or ():
        text = " ".join((raw or "").strip().split())
        if not text:
            continue
        lower = text.lower()
        if lower in _COUNTRY_MAP:
            codes.add(_COUNTRY_MAP[lower])
        elif _ISO2_RE.fullmatch(text):
            codes.add(text.upper())
    return sorted(codes)


def infer_path_hints(rel_parts: tuple[str, ...], *, kind: str) -> dict:
    """从作品的祖先分类目录名（如「动漫/日本番剧」「电影/国产电影」「其他/综艺节目」）提取兜底线索。

    仅作为 NFO 缺少产地或未标动画/综艺/纪录时的补充，不覆盖 NFO 已给出的准确字段。
    """
    joined = "/".join(rel_parts)
    media_type = kind
    extra_genres: set[int] = set()
    fallback_countries: set[str] = set()

    if any(tok in joined for tok in ("动漫", "番剧", "动画", "Anime", "anime")):
        extra_genres.add(16)
        if kind == "tv":
            media_type = "anime"
    if any(tok in joined for tok in ("综艺", "真人秀", "Variety")):
        extra_genres.add(10764)
    if any(tok in joined for tok in ("纪录", "记录", "Documentary")):
        extra_genres.add(99)

    if any(tok in joined for tok in ("国产", "华语", "大陆", "内地")):
        fallback_countries.add("CN")
    if any(tok in joined for tok in ("日本", "日番", "日剧", "日影")):
        fallback_countries.add("JP")
    if any(tok in joined for tok in ("韩国", "韩剧", "韩影")):
        fallback_countries.add("KR")

    return {
        "media_type": media_type,
        "genre_ids": sorted(extra_genres),
        "fallback_countries": sorted(fallback_countries),
    }
