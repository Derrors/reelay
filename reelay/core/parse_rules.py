"""确定性的规则识别：通用规则、来源自己的识别规则、115 链接提取与预过滤。

规则识别（RegexParser）、AI 识别的参考结果（rule_hint）、AI 不可用时的兜底、管理台的识别规则试跑都用这里。

每个来源可在 ``sources[].parse_rules`` 里为下列字段各写一条正则（多行模式，``^``/``$`` 匹配每行首尾），
没写或在某条消息上没匹配到的字段沿用通用规则（``regex_fields``）：

- title / year / season / resolution / size：取第一处匹配的第一个捕获组，没有捕获组时取整个匹配；
- episodes：在正文里逐处匹配并合并。这处匹配用上了命名组 ``end`` 时是区间（有 ``start`` 时从 start 起，
  没有时从 1 起，如「更新至 10 集」表示前 10 集都在），否则取第一个匹配到的捕获组为单集；
  可以用 ``|`` 写几种写法，如 ``S\\d+E(\\d+)|第(?P<start>\\d+)-(?P<end>\\d+)集``。

配置示例::

    sources:
      - bot: "@resource_bot"
        parser: regex
        parse_rules:
          title: '^名称：(.+?)\\s*(?:\\(\\d{4}\\))?$'
          episodes: 'S\\d+E(\\d+)'
"""
from __future__ import annotations

import functools
import re
import urllib.parse
from typing import Any

from . import link_text
from .media import (
    CN_NUMBER,
    RESOLUTION_TOKEN,
    episode_of,
    is_video,
    resolution_label,
    resolution_name,
    season_of,
    strip_ext,
)

FIELDS = ("title", "year", "season", "episodes", "resolution", "size")
LABELS = {"title": "片名", "year": "年份", "season": "季", "episodes": "集", "resolution": "分辨率", "size": "大小"}
PATTERN_LIMIT = 500
MAX_EPISODE = 2000


def validate(rules: Any, label: str = "parse_rules") -> None:
    if not isinstance(rules, dict):
        raise ValueError(f"{label} 必须是对象")
    for field, pattern in rules.items():
        if field not in FIELDS:
            raise ValueError(f"{label} 只能包含 {'、'.join(FIELDS)}")
        if type(pattern) is not str or not pattern.strip() or len(pattern) > PATTERN_LIMIT:
            raise ValueError(f"{label}.{field} 必须是不超过 {PATTERN_LIMIT} 字的非空正则")
        try:
            compiled = re.compile(pattern, re.M)
        except re.error as exc:
            raise ValueError(f"{label}.{field}（{LABELS[field]}）不是有效的正则：{exc}") from None
        if field == "episodes" and not compiled.groups:
            raise ValueError(f"{label}.episodes 需要捕获组：单集用一个捕获组，区间用命名组 start 与 end")
        if field == "episodes" and "start" in compiled.groupindex and "end" not in compiled.groupindex:
            raise ValueError(f"{label}.episodes 有命名组 start 时也要有 end")


@functools.lru_cache(maxsize=256)
def _compile(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.M)


def _overlaps(match: re.Match, group: str | int, spans: list[tuple[int, int]]) -> bool:
    start, end = match.span(group)
    return any(start < right and left < end for left, right in spans)


def _number(value: str) -> int | None:
    digits = re.sub(r"\D", "", value or "")
    return int(digits) if digits and len(digits) <= 6 else None


def _episodes(pattern: re.Pattern, text: str, spans: list[tuple[int, int]]) -> list[int]:
    found: set[int] = set()
    named = pattern.groupindex
    for match in pattern.finditer(text):
        if any(_overlaps(match, index, spans) for index in range(1, pattern.groups + 1)):
            continue
        end = _number(match.group("end") or "") if "end" in named else None
        if end:
            if "start" in named:  # 有 start 组却没取到（区间写法只出现了一个数字）时只算这一集
                start = _number(match.group("start") or "") or end
            else:
                start = 1
            if start <= end <= MAX_EPISODE:
                found.update(range(start, end + 1))
            continue
        # 几种写法用 | 连起来时，这处匹配用的是哪个分支，就取那个分支里的捕获组
        ep = next((_number(value) for value in match.groups() if value), None)
        if ep and ep <= MAX_EPISODE:
            found.add(ep)
    return sorted(found)


def extract(rules: dict | None, text: str) -> dict[str, Any]:
    """按来源规则从正文提取字段；只返回匹配到的字段（值已转成 ParsedResource 的类型）。"""
    out: dict[str, Any] = {}
    if not rules:
        return out
    spans = link_text.sensitive_spans(text)
    codes = link_text.credentials(text) if spans else ()
    for field in FIELDS:
        pattern = rules.get(field)
        if not pattern:
            continue
        try:
            compiled = _compile(pattern)
        except re.error:
            continue  # 配置校验会拦下，这里只防手改文件
        if field == "episodes":
            episodes = _episodes(compiled, text, spans)
            if episodes:
                out[field] = episodes
            continue
        group = 1 if compiled.groups else 0
        for match in compiled.finditer(text):
            if _overlaps(match, group, spans):
                continue
            value = " ".join((match[group] or "").split()).strip(" -·•|:：（(")
            if link_text.mask_credentials(value, codes) != value:
                continue
            if field in ("year", "season"):
                number = _number(value)
                if number is not None and (field == "season" or 1900 <= number <= 2100):
                    out[field] = number
            elif value:
                out[field] = value[:200]
            break
    return out


# --------------------------------------------------------------------------- #
# 115 链接解析（确定性代码：AI 抽候选，这里较真）
# --------------------------------------------------------------------------- #
def parse_115_url(text: str, urls: list[str]) -> tuple[str | None, str | None, str | None]:
    """从超链接与正文取第一条 115 分享；只从同分享的 URL 或独立文本取访问码。"""
    matches = (item for content in (*urls, text) for item in link_text.shares(content))
    first = next(matches, None)
    if first is None:
        return None, None, None
    url, share, password = first
    if not password:
        password = next((code for _, other, code in matches if other == share and code), None)
    return url, share, password or link_text.access_code(text)


# 电驴链接：ed2k://|file|文件名|字节数|MD4 哈希|（后面可带 h=、来源等，忽略）
_ED2K_RE = re.compile(r"ed2k://\|file\|([^|\r\n]+)\|(\d{1,15})\|([0-9A-Fa-f]{32})\|")
ED2K_LIMIT = 200  # 一条消息最多认多少个电驴链接


def parse_ed2k(text: str, urls: list[str]) -> list[dict[str, Any]]:
    """从正文、超链接与按钮里提取电驴链接：``{name, size, hash, url}``，按哈希去重，顺序与消息里一致。

    文件名、大小与哈希都写在链接里，不用访问网络就能据此选集、核对落地的文件。
    """
    found: dict[str, dict[str, Any]] = {}
    for content in [text, *urls]:
        for m in _ED2K_RE.finditer(content or ""):
            digest = m.group(3).lower()
            if digest not in found and len(found) < ED2K_LIMIT:
                name = urllib.parse.unquote(m.group(1)).strip()
                found[digest] = {"name": name, "size": int(m.group(2)), "hash": digest,
                                 "url": f"ed2k://|file|{m.group(1)}|{m.group(2)}|{digest}|/"}
    return [item for item in found.values() if item["name"]]


# --------------------------------------------------------------------------- #
# 规则解析（兜底 / 降级）
# --------------------------------------------------------------------------- #
# 只在同一行内匹配：「年份：2023」下一行的「集数：…」不能拼成「2023 集」
_SP = r"[ \t]*"
_RANGE = rf"{_SP}[-~～到至]{_SP}"
_YEAR_RE = re.compile(r"[(（]((?:19|20)\d{2})[)）]|年份" + _SP + r"[:：]" + _SP + r"((?:19|20)\d{2})")
_BARE_YEAR_RE = re.compile(r"(?<![\d.])((?:19|20)\d{2})(?![\d.]|[pPiIkK])")
# 点分文件名中的年份，后面需是季集、清晰度或常见版本标记，避免把普通小数当作年份。
_FILE_YEAR_RE = re.compile(
    rf"[._]((?:19|20)\d{{2}})(?=[._-](?:{RESOLUTION_TOKEN}|s\d{{1,2}}(?:ep?\d{{1,4}})?|ep?\d{{1,4}}"
    rf"|web[._-]?(?:dl|rip)|blu[._-]?ray|remux|hdtv|dvdrip|hevc|[hx]26[45])(?:$|[^a-z0-9]))", re.I)
# 「更新至第 8 集」「全 36 集」「共 12 集」「12 集全」：从第 1 集到这一集
_UPTO_RE = re.compile(rf"(?:更新至|更至|更新到|更到){_SP}第?{_SP}(\d{{1,4}})|(?:全|共){_SP}(\d{{1,4}}){_SP}[集话話]"
                      rf"|(\d{{1,4}}){_SP}[集话話]全")
# 写明的集与区间：S01E05、S01E01-E05、E05、EP01-EP03、第 5 集、第 1-3 集
_EPISODES_RE = re.compile(
    rf"(?i)(?<![0-9])S\d{{1,2}}[ \t._-]*EP?(\d{{1,4}})(?:{_RANGE}(?:S\d{{1,2}})?EP?(\d{{1,4}}))?(?!\d)"
    rf"|第{_SP}(\d{{1,4}})(?:{_RANGE}第?{_SP}(\d{{1,4}}))?{_SP}[集话話]"
    rf"|(?<![a-z0-9])EP?(\d{{1,4}})(?:{_RANGE}EP?(\d{{1,4}}))?(?![0-9a-z])")
# 剧集的其他写法（只用来判断是剧集，不取集数）：S01、全集、合集
_SERIES_RE = re.compile(rf"(?i)(?<![a-z0-9])S\d{{1,2}}(?![0-9])|全{_SP}\d*{_SP}集|第{_SP}{CN_NUMBER}{_SP}季")
# 「62GB」「15.12 GB」「800 MB」「1.5G」；单独的 K、M 不算（「4K」是清晰度）
_SIZE_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)" + _SP + r"(?:([KMGT])i?B|([GT]))(?![a-zA-Z])", re.I)
# 片名前的字段名：「名称：」「片名：」「资源名称：」「影视：」「电影：」……
_LABEL_RE = re.compile(rf"^(?:(?:资源|影视|影片|电影|剧集|电视剧|动漫|番剧|综艺|纪录片)(?:名称|名字|名)?|名称|片名|剧名|标题){_SP}[:：]{_SP}")
# 第一行里片名在这些标记前结束：年份、季集、更新进度、清晰度、分隔符
_TITLE_END_RE = re.compile(
    rf"(?i)[(（](?:19|20)\d{{2}}[)）]|(?<![\d.])(?:19|20)\d{{2}}(?![\d.]|[pik])|第{_SP}{CN_NUMBER}{_SP}[季集话話]"
    rf"|(?<![a-z0-9])S\d{{1,2}}(?![0-9])|(?<![a-z0-9])EP?\d{{1,4}}(?![0-9a-z])|更新至|更至|更新到|[全共]{_SP}\d+{_SP}集"
    rf"|(?<![a-z0-9])(?:{RESOLUTION_TOKEN})(?![a-z0-9])|[|｜]")
AD_KEYWORDS = ("招商", "广告", "投稿", "点击进群", "更多资源关注", "推广")


def _title_line(text: str) -> str:
    """片名所在的行：写明「名称：」「片名：」「影视：」的行优先，否则第一个不全是话题标签与符号的行；去掉开头的 emoji 与符号。"""
    lines = [re.sub(r"^[^\w【《(（\[]+", "", line).strip() for line in (text or "").splitlines()
             if re.sub(r"#\S+|[^\w]", "", line)]
    return next((line for line in lines if _LABEL_RE.match(line)), lines[0] if lines else "")


def _title(line: str) -> str | None:
    line = _LABEL_RE.sub("", line)
    quoted = re.match(r"^(?:【([^】]+)】|《([^》]+)》)", line)
    if quoted:
        return (quoted.group(1) or quoted.group(2)).strip() or None
    cut = min((match.start() for match in (_TITLE_END_RE.search(line), _FILE_YEAR_RE.search(line)) if match),
              default=len(line))
    title = line[:cut].strip()
    if " " not in title and re.search(r"[._]", title):
        title = re.sub(r"[._]+", " ", title)  # 文件名式的写法：繁花.S01E05.2160p
    # 「奥本海默 Oppenheimer」这样中英并列时取中文名
    bilingual = re.fullmatch(r"([^\x00-\x7f][^A-Za-z]*?)\s+[A-Za-z][\w :'’.&!,-]*", title)
    if bilingual:
        title = bilingual.group(1)
    return title.strip(" -·•:：/（(【[") or None


def _generic_episodes(text: str) -> list[int]:
    for line in (text or "").splitlines():
        upto = _UPTO_RE.search(line)
        if upto:
            last = int(next(group for group in upto.groups() if group))
            return list(range(1, min(last, 1000) + 1))
    found: set[int] = set()
    for match in _EPISODES_RE.finditer(text or ""):
        groups = [group for group in match.groups()]
        start = next((int(g) for g in groups[0::2] if g), None)
        end = next((int(g) for g in groups[1::2] if g), None) or start
        if start and start <= end <= start + 999 and start not in (480, 576, 720, 1080, 2160):
            found.update(range(start, end + 1))
    return sorted(found)


def regex_fields(text: str, rules: dict | None = None) -> dict:
    """按规则从正文取片名、年份、季、集、分辨率、大小；from_rules 是来源规则匹配到的字段。

    来源自己的识别规则（rules，见 core/parse_rules.py）优先，没写或没匹配到的字段沿用通用规则。
    """
    metadata = link_text.metadata_text(text)
    line = _title_line(metadata)
    year = _YEAR_RE.search(metadata) or _FILE_YEAR_RE.search(line) or _BARE_YEAR_RE.search(line)
    size = _SIZE_RE.search(metadata)
    fields = {
        "title": _title(line),
        "year": int(next(group for group in year.groups() if group)) if year else None,
        "season": season_of(metadata),
        "episodes": _generic_episodes(metadata),
        "resolution": resolution_name(metadata),
        "size": f"{size.group(1)} {(size.group(2) or size.group(3)).upper()}B" if size else None,
    }
    custom = extract(rules, text)
    fields.update(custom)
    # 看不出是剧集时不猜电影：留空，由 TMDB（剧集与电影都搜）和读取分享补上
    fields["media_type"] = "tv" if fields["season"] or fields["episodes"] or _SERIES_RE.search(metadata) else None
    fields["from_rules"] = list(custom)
    return fields


def keyword_filter_reason(ctx, *, has_115_share: bool = False) -> str | None:
    """来源规则的关键词过滤（must_have / block_keywords），与 DefaultDecision 的硬过滤一致；命中时返回原因。

    「消息里有没有可转存的链接」由解析器按存储 Provider 判断，不在这里。
    """
    if getattr(ctx.raw, "source", None) == "manual":
        return None
    filters = (ctx.source_rule or {}).get("filters", {}) or {}
    text = ctx.raw.text or ""
    must = filters.get("must_have") or []
    if must and not any(keyword in content for keyword in must for content in [text, *ctx.raw.urls]):
        if has_115_share:
            return "未命中 must_have（已识别 115 分享，但未满足来源的「消息必须包含」）"
        return "未命中 must_have"
    if any(keyword in text for keyword in filters.get("block_keywords") or []):
        return "命中黑名单关键词"
    return None


_TEXT_URL_RE = re.compile(
    r"https?://[^\s<>\"'\]）】》]+|ed2k://\|file\|[^|\r\n]+\|\d{1,15}\|[0-9A-Fa-f]{32}\|[^\s<>\"']*",
    re.I,
)
_NAME_YEAR_RE = re.compile(r"(?<![0-9])(19[0-9]{2}|20[0-9]{2})(?![0-9])")
_NAME_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_NAME_CUT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:S\d{1,2}[ ._-]*E\d{1,4}|S\d{1,2}|E\d{1,4}|19\d{2}|20\d{2}|"
    r"2160p|1080p|720p|4k)(?![A-Za-z0-9])|第\s*\d+\s*[集话話季]"
)


def extract_urls(text: str | None, extra_urls: list[str] | None = None) -> list[str]:
    """从正文及附加链接中提取并去重所有 http(s) / ed2k / 裸 115 分享链接，供解析器统一识别。"""
    found: list[str] = []
    for item in extra_urls or ():
        if isinstance(item, str) and item.strip():
            found.append(item.strip())
    body = text or ""
    for match in _TEXT_URL_RE.finditer(body):
        url = match.group().rstrip(".,;!")
        if url:
            found.append(url)
    for url, _, _ in link_text.shares(body):
        if url:
            found.append(url)
    return list(dict.fromkeys(found))


def _name_stem(name: str) -> str:
    """去掉视频文件扩展名；对目录名保留末尾年份（如「电影.2023」不被误切）。"""
    text = (name or "").strip()
    if not text:
        return ""
    if is_video(text):
        return strip_ext(text)
    if re.search(r"\.(?:19|20)\d{2}$", text):
        return text
    return strip_ext(text)


def _guess_title_from_stem(stem: str) -> str:
    bracket = re.match(r"^\s*[\[【]([^\]】]+)[\]】]", stem)
    rest_raw = stem[bracket.end():] if bracket else stem
    cut = _NAME_CUT_RE.search(rest_raw)
    rest = re.sub(r"[._]+", " ", rest_raw[:cut.start()] if cut else rest_raw).strip(" -[]【】")
    if bracket and _NAME_CJK_RE.search(bracket.group(1)) and not _NAME_CJK_RE.search(rest):
        return bracket.group(1).strip()
    return rest


def guess_from_filenames(names: list[str]) -> dict[str, Any]:
    """从视频文件名或目录名猜测片名、年份、媒体类型、季与集、清晰度（不依赖插件层）。"""
    cleaned = [n.strip() for n in names if isinstance(n, str) and n.strip()]
    if not cleaned:
        return {
            "title": "",
            "year": None,
            "media_type": None,
            "season": None,
            "episodes": [],
            "resolution": None,
        }
    stem = _name_stem(cleaned[0])
    year = _NAME_YEAR_RE.search(re.sub(r"(?i)\d{3,4}[pi]", "", stem))
    pairs = [episode_of(name) for name in cleaned]
    episodes = sorted({ep for _, ep in pairs if ep is not None})
    seasons = {season for season, ep in pairs if ep is not None and season is not None}
    resolution = next((resolution_label(name) for name in cleaned if resolution_label(name)), None)
    return {
        "title": _guess_title_from_stem(stem),
        "year": int(year.group(1)) if year else None,
        "media_type": "tv" if episodes else "movie",
        "season": seasons.pop() if len(seasons) == 1 else (1 if episodes and not seasons else None),
        "episodes": episodes,
        "resolution": resolution,
    }
