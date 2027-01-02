"""确定性的季集、花絮与画质解析：分享选择、整理计划、规则识别、修正识别与通知共用这一份。"""
from __future__ import annotations
import re

VIDEO_EXT = {'.mp4', '.mkv', '.ts', '.avi', '.mov', '.flv', '.wmv', '.webm',
             '.m2ts', '.mpg', '.mpeg', '.rmvb', '.iso'}
SUBTITLE_EXT = {'.ass', '.ssa', '.srt', '.sup', '.vtt', '.sub', '.idx'}
_EXT_RE = re.compile(r'\.[A-Za-z0-9]{1,5}$')


def is_video(name: str) -> bool:
    return any((name or '').lower().endswith(ext) for ext in VIDEO_EXT)


def is_subtitle(name: str) -> bool:
    return any((name or '').lower().endswith(ext) for ext in SUBTITLE_EXT)


def is_subtitle_entry(entry: dict | None) -> bool:
    """判断清单、落地或整理计划条目是否为外挂字幕。"""
    if not isinstance(entry, dict):
        return False
    if entry.get('kind') == 'subtitle':
        return True
    name = entry.get('name') or entry.get('src_name') or entry.get('target_name') or ''
    return is_subtitle(str(name))


def size_text(size: int) -> str:
    """字节数 → 「2.6 GB」「650 MB」。按四舍五入后的 MB 判断，略小于 1 GB 时不会显示成「1024 MB」。"""
    mb = int(size / 1024 ** 2 + 0.5)
    return f"{size / 1024 ** 3:.1f} GB" if mb >= 1024 else f"{mb} MB"


def strip_ext(name: str) -> str:
    """去掉文件扩展名：「繁花.S01E01.mkv」→「繁花.S01E01」。"""
    return _EXT_RE.sub('', name or '')


# --------------------------------------------------------------------------- #
# 中文数字与季号
# --------------------------------------------------------------------------- #
_CN_DIGITS = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
CN_NUMBER = r'[0-9零〇一二两三四五六七八九十]+'


def cn_number(text: str) -> int | None:
    """「12」「十二」「二十三」「两」→ 整数（0–99）；认不出为 None。"""
    text = (text or '').strip()
    if text.isdigit():
        return int(text)
    if not text or any(ch not in _CN_DIGITS and ch != '十' for ch in text):
        return None
    if '十' not in text:
        return _CN_DIGITS[text] if len(text) == 1 else None
    tens, _, ones = text.partition('十')
    if len(tens) > 1 or len(ones) > 1:
        return None
    return (_CN_DIGITS[tens] if tens else 1) * 10 + (_CN_DIGITS[ones] if ones else 0)


_SEASON_RE = re.compile(rf'(?i)第\s*({CN_NUMBER})\s*季|(?<![a-z0-9])S(\d{{1,2}})(?![0-9])|Season[ ._\-]*(\d{{1,2}})(?!\d)')


def season_of(text: str) -> int | None:
    """正文或文件名里写明的季号：「第二季」「第 2 季」「S02」「Season 2」；没写为 None。"""
    match = _SEASON_RE.search(text or '')
    if not match:
        return None
    return cn_number(match.group(1)) if match.group(1) else int(match.group(2) or match.group(3))


# --------------------------------------------------------------------------- #
# 文件名里的季与集
# --------------------------------------------------------------------------- #
# S01E05、S01.EP05、S01 E05
_SE_RE = re.compile(r'(?i)(?<![0-9])S(\d{1,2})[ ._\-]*EP?(\d{1,4})(?!\d)')
# 第2季 第05集 / 第二季第5话
_CN_SE_RE = re.compile(rf'第\s*({CN_NUMBER})\s*季.*?第\s*(\d{{1,4}})\s*[集话話]')
# 只写集号：E05、EP05（前面不能紧挨字母或数字，避免把「House」里的 e 或「2021E05」当成集号）、第05集
_EP_RE = re.compile(r'(?i)(?<![a-z0-9])EP?[ ._\-]?(\d{1,4})(?![0-9])|第\s*(\d{1,4})\s*[集话話]')
# 动画常见写法：「[字幕组] 片名 - 05 [1080p]」「[05]」
_ANIME_EP_RE = re.compile(r'(?i)[\s_]-[\s_]*(\d{1,3})(?:v\d)?(?=[\s_\[(.]|$)|\[(\d{1,3})(?:v\d)?\]')
# 年份与分辨率不会是集号
_NOT_EPISODE = {480, 576, 720, 1080, 2160}


def episode_of(filename: str) -> tuple[int | None, int | None]:
    """文件名 →（季, 集）；没写季时季为 None，认不出集号时集为 None。年份与分辨率数字不当成集号。"""
    name = filename or ''
    match = _SE_RE.search(name)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _CN_SE_RE.search(name)
    if match:
        return cn_number(match.group(1)), int(match.group(2))
    season = season_of(name)
    for pattern in (_EP_RE, _ANIME_EP_RE):
        for found in pattern.finditer(name):
            episode = int(next(group for group in found.groups() if group))
            if episode and episode not in _NOT_EPISODE:
                return season, episode
    stem = strip_ext(name).strip()
    if stem.isdigit() and len(stem) <= 4:
        episode = int(stem)
        if episode and episode not in _NOT_EPISODE and not 1900 <= episode <= 2099:
            return season, episode
    return season, None


# --------------------------------------------------------------------------- #
# 单文件多集识别（本地库扫描与分享选集唯一共用实现，含多声道后缀误判防护与完整链式解析）
# --------------------------------------------------------------------------- #
_SE_START_RE = re.compile(
    r'(?i)(?<![A-Za-z0-9])S(\d{1,2})[ ._\-]*EP?(\d{1,4})(?=(?:EP?\d)|[^A-Za-z0-9]|$)'
)
_CONT_EXPLICIT_RE = re.compile(
    r'^(?:\s*([-~～+&_., ]?)\s*)EP?(\d{1,4})(?=(?:EP?\d)|[^A-Za-z0-9]|$)', re.I
)
_CONT_SHORTHAND_RE = re.compile(r'^\s*([-~～])\s*(\d{1,4})(?![A-Za-z0-9])')
_EP_START_RE = re.compile(r'(?i)(?<![A-Za-z0-9])EP?(\d{1,4})(?=(?:EP?\d)|[^A-Za-z0-9]|$)')
_MULTI_CN_RANGE_RE = re.compile(r'第\s*(\d{1,4})\s*[-~～到至]\s*(\d{1,4})\s*[集话話]')
_CN_SINGLE_RE = re.compile(r'第\s*(\d{1,4})\s*[集话話]')
# 多声道音轨前缀（如 5.1 / 7.1 / 7.1.4 / 5.1.2 / 7.1ch / 2.0）
_AUDIO_CHANNEL_PREFIX_RE = re.compile(r'^[1-9]\.[01](?:\.[246])?(?:ch)?(?![A-Za-z0-9])', re.I)
# 紧跟在合法末集之后的独立音轨后缀（如 S01E01-03.5.1.mkv / S01E01-03.7.1.4.mkv）
_TRAILING_AUDIO_RE = re.compile(r'^\.(?:[2567]\.[01](?:\.[246])?(?:ch)?)(?![A-Za-z0-9])', re.I)
_AMBIGUOUS_DECIMAL_TAIL_RE = re.compile(r'^\.\d(?![A-Za-z0-9])')
_MAX_MULTI_FILE_SPAN = 50


def _ambiguous_shorthand_tail(end_raw: str, tail: str) -> bool:
    """拦截 S01E01-4K / S01E01-10bit / S01E01-5.1 / S01E01-7.1.4 / S01E01-5.1.2160p 等假集号，
    同时允许合法末集后紧跟独立音轨或画质后缀（如 S01E01-03.5.1.mkv / S01E01-03.7.1.4.mkv / S01E01-03.1080p.mkv）。"""
    if _AUDIO_CHANNEL_PREFIX_RE.match(end_raw + tail):
        return True
    if not tail:
        return False
    if tail[0].isalnum():
        return True
    if tail.startswith('.') and not _TRAILING_AUDIO_RE.match(tail) and _AMBIGUOUS_DECIMAL_TAIL_RE.match(tail):
        return True
    return False


def _valid_multi_range(start: int, end: int, *, explicit: bool = False) -> bool:
    return (
        0 < start <= end <= 5000
        and (end - start) < _MAX_MULTI_FILE_SPAN
        and (explicit or end not in _NOT_EPISODE or (end - start) <= 10)
        and not (1900 <= end <= 2099)
    )


def _valid_ep_num(ep: int, *, explicit: bool = False) -> bool:
    return 0 < ep <= 5000 and (explicit or ep not in _NOT_EPISODE) and not (1900 <= ep <= 2099)


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for i in range(start, end):
            chars[i] = ' '
    return ''.join(chars)


def parse_episodes_in_filename(filename: str) -> tuple[list[tuple[int | None, int]], bool]:
    """解析文件名中的所有季集标记，返回 ``([(season, ep), ...], has_unparsed_markers)``。

    - 支持完整链式多集（如 ``S01E01-E02-E03``、``S01E01-02-03``、``S01E01-E03.E04``、``S01E01-E02.S01E03``、
      ``S01EP01-03.5.1``、``E01-E02-E03``），绝不把前缀截断成全部集数；
    - 当文件名仍残留无法安全展开或解释的季集标记（如超长区间 ``S01E01-E99``、倒序区间 ``S01E05-E01``、
      或独立后置的额外集号标记）时，``has_unparsed_markers`` 为 True，供选集器转人工而不误判全部重复。
    """
    name = filename or ''
    pairs: list[tuple[int | None, int]] = []
    seen: set[tuple[int | None, int]] = set()
    covered: list[tuple[int, int]] = []
    unparsed = False

    def add_pair(s: int | None, ep: int, *, explicit: bool = False) -> None:
        if _valid_ep_num(ep, explicit=explicit) and (s, ep) not in seen:
            seen.add((s, ep))
            pairs.append((s, ep))

    def consume_continuations(pos: int, season: int | None, prev: int) -> int:
        nonlocal unparsed
        while pos < len(name):
            m_exp = _CONT_EXPLICIT_RE.match(name[pos:])
            if m_exp:
                sep = m_exp.group(1) or ''
                val = int(m_exp.group(2))
                if not _valid_ep_num(val, explicit=True):
                    unparsed = True
                    break
                if sep in ('-', '~', '～'):
                    if _valid_multi_range(prev, val, explicit=True):
                        for ep in range(prev, val + 1):
                            add_pair(season, ep, explicit=True)
                    else:
                        unparsed = True
                        break
                else:
                    add_pair(season, val, explicit=True)
                prev = val
                pos += m_exp.end()
                continue
            m_short = _CONT_SHORTHAND_RE.match(name[pos:])
            if m_short:
                raw_num = m_short.group(2)
                tail = name[pos + m_short.end():]
                if _ambiguous_shorthand_tail(raw_num, tail):
                    break
                val = int(raw_num)
                if 1900 <= val <= 2099:
                    break
                if val in _NOT_EPISODE and not (0 < prev < val and (val - prev) <= 10):
                    break
                if _valid_multi_range(prev, val):
                    for ep in range(prev, val + 1):
                        add_pair(season, ep, explicit=True)
                    prev = val
                    pos += m_short.end()
                    continue
                if val > 0:
                    unparsed = True
                break
            break
        return pos

    # 1) 显式 SxxExx 及其后续链式集号（可出现多段，如 S01E01-E02.S01E03 / S01E719-E720 / S01E01.S02E01）
    idx = 0
    while True:
        m = _SE_START_RE.search(name, idx)
        if not m:
            break
        s, a = int(m.group(1)), int(m.group(2))
        if not _valid_ep_num(a, explicit=True):
            unparsed = True
            idx = m.end()
            continue
        add_pair(s, a, explicit=True)
        end_pos = consume_continuations(m.end(), s, a)
        covered.append((m.start(), end_pos))
        idx = end_pos

    if covered:
        tail_rem = _mask_spans(name, covered)[covered[0][0]:]
        known_eps = {ep for _, ep in pairs}
        for m_extra in _EP_START_RE.finditer(tail_rem):
            val = int(m_extra.group(1))
            if not _valid_ep_num(val, explicit=True) or val not in known_eps:
                unparsed = True
                break
        if not unparsed:
            for m_cn in _MULTI_CN_RANGE_RE.finditer(tail_rem):
                a, b = int(m_cn.group(1)), int(m_cn.group(2))
                if not _valid_multi_range(a, b, explicit=True) or any(ep not in known_eps for ep in range(a, b + 1)):
                    unparsed = True
                    break
        if not unparsed:
            for m_cn in _CN_SINGLE_RE.finditer(tail_rem):
                val = int(m_cn.group(1))
                if not _valid_ep_num(val, explicit=True) or val not in known_eps:
                    unparsed = True
                    break
        return pairs, unparsed

    # 2) 无 Sxx 前缀的 Exx 链（如 E01-E02-E03 / EP01-03 / E719-E720 / E01E02）
    file_season = season_of(name)
    idx = 0
    while True:
        m = _EP_START_RE.search(name, idx)
        if not m:
            break
        a = int(m.group(1))
        if not _valid_ep_num(a, explicit=True):
            unparsed = True
            idx = m.end()
            continue
        add_pair(file_season, a, explicit=True)
        end_pos = consume_continuations(m.end(), file_season, a)
        covered.append((m.start(), end_pos))
        idx = end_pos

    if covered:
        tail_rem = _mask_spans(name, covered)[covered[0][0]:]
        known_eps = {ep for _, ep in pairs}
        for m_cn in _MULTI_CN_RANGE_RE.finditer(tail_rem):
            a, b = int(m_cn.group(1)), int(m_cn.group(2))
            if not _valid_multi_range(a, b, explicit=True) or any(ep not in known_eps for ep in range(a, b + 1)):
                unparsed = True
                break
        if not unparsed:
            for m_cn in _CN_SINGLE_RE.finditer(tail_rem):
                val = int(m_cn.group(1))
                if not _valid_ep_num(val, explicit=True) or val not in known_eps:
                    unparsed = True
                    break
        return pairs, unparsed

    # 3) 中文区间（如 第1-3集 / 第01至03话）
    for m in _MULTI_CN_RANGE_RE.finditer(name):
        a, b = int(m.group(1)), int(m.group(2))
        if _valid_multi_range(a, b, explicit=True):
            for ep in range(a, b + 1):
                add_pair(file_season, ep, explicit=True)
            covered.append((m.start(), m.end()))
        else:
            unparsed = True
    if covered and not unparsed:
        tail_rem = _mask_spans(name, covered)[covered[0][0]:]
        known_eps = {ep for _, ep in pairs}
        for m_cn in _CN_SINGLE_RE.finditer(tail_rem):
            val = int(m_cn.group(1))
            if not _valid_ep_num(val, explicit=True) or val not in known_eps:
                unparsed = True
                break
    if pairs or unparsed:
        rem = _mask_spans(name, covered)
        known_eps = {ep for _, ep in pairs}
        for m_cn in _CN_SINGLE_RE.finditer(rem):
            val = int(m_cn.group(1))
            if not _valid_ep_num(val, explicit=True) or val not in known_eps:
                unparsed = True
                break
        return pairs, unparsed

    # 4) 多个中文季集 / 中文单集并列（如 Show.第01集+第02集.mkv / 第1季第01集+第2季第01集.mkv）
    cn_se_matches = list(_CN_SE_RE.finditer(name))
    if len(cn_se_matches) > 1:
        for m_cse in cn_se_matches:
            s_val = cn_number(m_cse.group(1))
            ep_val = int(m_cse.group(2))
            if _valid_ep_num(ep_val, explicit=True):
                add_pair(s_val, ep_val, explicit=True)
                covered.append((m_cse.start(), m_cse.end()))
            else:
                unparsed = True
        rem = _mask_spans(name, covered)
        known_eps = {ep for _, ep in pairs}
        for m_cn in _CN_SINGLE_RE.finditer(rem):
            val = int(m_cn.group(1))
            if not _valid_ep_num(val, explicit=True) or val not in known_eps:
                unparsed = True
                break
        return pairs, unparsed

    cn_single_matches = list(_CN_SINGLE_RE.finditer(name))
    if len(cn_single_matches) > 1:
        for m_cn in cn_single_matches:
            val = int(m_cn.group(1))
            if _valid_ep_num(val, explicit=True):
                add_pair(file_season, val, explicit=True)
            else:
                unparsed = True
        return pairs, unparsed

    # 5) 回退单集识别（中文单集、动画 [05] / - 05、纯数字文件名）
    s, ep = episode_of(name)
    return ([(s, ep)] if ep is not None and ep > 0 else []), False


def episodes_in_filename(filename: str) -> list[tuple[int | None, int]]:
    """文件名 → 覆盖的 ``[(season, ep), ...]``（支持单文件多集区间与连写；无法识别时返回空列表）。"""
    pairs, _ = parse_episodes_in_filename(filename)
    return pairs


def episode_list(text: str, *, maximum: int = 2000) -> list[int]:
    """「1-5,7」「E01-E05、E07」→ [1, 2, 3, 4, 5, 7]；写法无效或超出 1–maximum 抛 ValueError。"""
    out: set[int] = set()
    for part in re.split(r'[,，、\s]+', (text or '').strip()):
        if not part:
            continue
        match = re.fullmatch(r'(?i)EP?(\d{1,4})(?:\s*[-~～到至]\s*EP?(\d{1,4}))?|(\d{1,4})(?:\s*[-~～到至]\s*(\d{1,4}))?',
                             part)
        if not match:
            raise ValueError(f'集号写法无效：{part}')
        start = int(match.group(1) or match.group(3))
        end = int(match.group(2) or match.group(4) or start)
        if not 0 < start <= end <= maximum:
            raise ValueError(f'集号无效：{part}')
        out.update(range(start, end + 1))
    return sorted(out)


def format_episodes(episodes: list[int], limit: int = 12) -> str:
    """[1,2,3,5] → E01-E03、E05。"""
    ranges, start, prev = [], None, None
    for ep in sorted(episodes):
        if start is None:
            start = prev = ep
        elif ep == prev + 1:
            prev = ep
        else:
            ranges.append((start, prev))
            start = prev = ep
    if start is not None:
        ranges.append((start, prev))
    parts = [f'E{a:02d}' if a == b else f'E{a:02d}-E{b:02d}' for a, b in ranges]
    return '、'.join(parts[:limit]) + (' 等' if len(parts) > limit else '')


def summarize_pairs(pairs) -> tuple[int | None, list[int]]:
    """（季, 集）列表 →（唯一的季，跨多季时为 None；去重排序的集号）。"""
    seasons = {season for season, _ in pairs}
    return (seasons.pop() if len(seasons) == 1 else None), sorted({ep for _, ep in pairs})


def multi_season(pairs) -> list[list[int]] | None:
    """只在跨多季时返回（季, 集）列表，供界面显示「S01–S03 · 30 集」；单季返回 None，沿用季与集。"""
    pairs = [list(pair) for pair in pairs or []]
    return pairs if len({season for season, _ in pairs}) > 1 else None


def is_episodic(parsed, tmdb_ns: dict | None = None, *, pairs=()) -> bool:
    """按可信 TMDB 类型与实际季集统一判定资源是否为剧集（覆盖解析为 anime 但 TMDB 确认为 movie 的动画电影）。"""
    if not parsed:
        return False
    episodes = parsed.get("episodes") if isinstance(parsed, dict) else getattr(parsed, "episodes", None)
    if episodes or pairs:
        return True
    tmdb_kind = tmdb_ns.get("kind") if isinstance(tmdb_ns, dict) else None
    if tmdb_kind == "movie":
        return False
    if tmdb_kind == "tv":
        return True
    media_type = parsed.get("media_type") if isinstance(parsed, dict) else getattr(parsed, "media_type", None)
    return media_type in ("tv", "anime")


_VDI_RANK = {5: 4, 4: 3}  # 与 RESOLUTION_LABELS 对齐：4=2160p，3=1080p


def file_resolution_rank(item: dict | None) -> int:
    """从单个分享/清单文件条目提取清晰度等级（优先文件名，其次 115 vdi）；外挂字幕不参与画质判定。"""
    if not isinstance(item, dict) or is_subtitle_entry(item):
        return 0
    rank = resolution_rank(item.get("name"))
    if rank > 0:
        return rank
    vdi = item.get("vdi")
    return _VDI_RANK.get(vdi, 0) if type(vdi) is int else 0


def incoming_pair_rank(
    ctx,
    season: int,
    ep: int,
    *,
    file_ranks: dict[tuple[int, int], int] | None = None,
    strict_file: bool = False,
) -> int:
    """获取某具体 (季, 集) 的画质证据：优先具体选中文件，其次分享按集 pair_ranks，再其次消息解析清晰度；
    绝不把多视频分享中其他集的根级分辨率授权给本集。

    ``strict_file=True`` 用于最终发送前复核：若已选文件自身（文件名与 115 vdi）无法确认清晰度，
    直接返回 0（绝不回退消息文案中的清晰度），避免虚假宣传文案放行低画质或未知画质文件洗版。
    """
    if file_ranks is not None and (season, ep) in file_ranks:
        rank = int(file_ranks[(season, ep)] or 0)
        if rank > 0 or strict_file:
            return rank
        return resolution_rank(ctx.parsed.resolution) if ctx.parsed else 0
    manifest = (ctx.meta.get("storage") or {}).get("manifest") or {}
    for f in manifest.get("files") or ():
        if is_subtitle_entry(f):
            continue
        if f.get("season") == season and f.get("episode") == ep:
            rank = file_resolution_rank(f)
            if rank > 0 or strict_file:
                return rank
            return resolution_rank(ctx.parsed.resolution) if ctx.parsed else 0
    if strict_file:
        return 0
    share = ctx.meta.get("share") or {}
    pair_ranks = share.get("pair_ranks")
    key = f"{season}:{ep}"
    if isinstance(pair_ranks, dict) and key in pair_ranks:
        rank = int(pair_ranks[key] or 0)
        if rank > 0:
            return rank
        return resolution_rank(ctx.parsed.resolution) if ctx.parsed else 0
    if ctx.parsed and ctx.parsed.resolution:
        rank = resolution_rank(ctx.parsed.resolution)
        if rank > 0:
            return rank
    # 仅在确认整份分享只有 1 个正片视频（无子目录、非仅预告/花絮）时，才允许回落到 share.resolution
    video_count = share.get("videos")
    root = share.get("root") or {}
    if video_count is None and not root.get("has_dirs") and not root.get("only_extras"):
        video_count = root.get("videos")
    if video_count is None and share.get("status") == "ok" and isinstance(share.get("pairs"), list):
        video_count = len(share["pairs"])
    if video_count == 1 and share.get("resolution"):
        return resolution_rank(share.get("resolution"))
    return 0


def incoming_movie_rank(ctx, *, strict_file: bool = False) -> int:
    """电影清晰度等级：优先已选中正片文件名/vdi；``strict_file=True`` 时仅认实际选中文件，绝不回退消息文案。
    非严格模式下仅在确认整份分享只有 1 个正片视频（无子目录且非仅花絮）时才回落到 share.resolution。"""
    manifest = (ctx.meta.get("storage") or {}).get("manifest") or {}
    files = [f for f in (manifest.get("files") or []) if not is_subtitle_entry(f)]
    if len(files) == 1:
        rank = file_resolution_rank(files[0])
        if rank > 0 or strict_file:
            return rank
    if strict_file:
        return 0
    if ctx.parsed and ctx.parsed.resolution:
        rank = resolution_rank(ctx.parsed.resolution)
        if rank > 0:
            return rank
    share = ctx.meta.get("share") or {}
    video_count = share.get("videos")
    root = share.get("root") or {}
    if video_count is None and not root.get("has_dirs") and not root.get("only_extras"):
        video_count = root.get("videos")
    if video_count == 1 and share.get("resolution"):
        return resolution_rank(share.get("resolution"))
    return 0


def planned_pairs(ctx) -> list[tuple[int, int]]:
    """任务涉及的（季, 集）：已有转存清单时以清单为准；否则按来源的 ``episodes_from`` 决定优先源——
    默认 ``share`` 时若已探测到分享文件列表，以分享实际包含的季集为准（避免消息只写了旧集却跳过含新集的合集）；
    ``message`` 时以消息识别出的集数为准，消息没写时才回落到分享探测结果。"""
    manifest = (ctx.meta.get("storage") or {}).get("manifest") or {}
    if manifest.get("pairs"):
        return [(int(season), int(ep)) for season, ep in manifest["pairs"]]
    share = ctx.meta.get("share") or {}
    share_pairs = [(int(season), int(ep)) for season, ep in share["pairs"]] if (
        share.get("status") == "ok" and share.get("pairs")
    ) else []
    scope = (ctx.source_rule or {}).get("episodes_from", "share")
    if scope == "share" and share_pairs:
        return share_pairs
    pairs = ctx.episode_pairs()
    if pairs:
        return pairs
    return share_pairs


def pairs_label(pairs) -> str:
    """跨多季的（季, 集）→「S01–S03 共 30 集」；季不连续时用顿号分隔。"""
    seasons = sorted({season for season, _ in pairs})
    if not seasons:
        return ''
    contiguous = seasons == list(range(seasons[0], seasons[-1] + 1))
    head = (f'S{seasons[0]:02d}–S{seasons[-1]:02d}' if contiguous and len(seasons) > 1
            else '、'.join(f'S{s:02d}' for s in seasons))
    return f'{head} 共 {len(set(map(tuple, pairs)))} 集'


def pairs_text(pairs, *, with_season: bool = False) -> str:
    """单季写成「E01-E03」（with_season 时为「S02 E01-E03」），跨多季写成「S01–S03 共 30 集」。"""
    pairs = sorted({tuple(pair) for pair in pairs})
    seasons = {season for season, _ in pairs}
    if len(seasons) > 1:
        return pairs_label(pairs)
    text = format_episodes([ep for _, ep in pairs], limit=4)
    return f'S{seasons.pop():02d} {text}' if with_season and seasons else text


_EXTRA_RE = re.compile(
    r'(?i)(?<![a-z])(sample|trailer|teaser|featurette|preview|extras?|'
    r'behind[ ._-]?the[ ._-]?scenes|making[ ._-]?of)(?![a-z])|预告|花絮|片花|样片|彩蛋|特辑|幕后')


def is_extra(filename: str) -> bool:
    """样片、预告、花絮等非正片文件；不参与转存和整理。"""
    return bool(_EXTRA_RE.search(filename or ''))


# --------------------------------------------------------------------------- #
# 清晰度
# --------------------------------------------------------------------------- #
# （写法, 规范名, 等级）：等级 4=2160p/4K，3=1080p，2=720p，1=标清
_RESOLUTIONS = ((r'(?:u?hd)?2160[pi]|4k|uhd', '2160p', 4), (r'(?:f?hd)?1080[pi]', '1080p', 3),
                (r'(?:hd)?720p', '720p', 2), (r'576p', '576p', 1), (r'480p', '480p', 1))
RESOLUTION_TOKEN = '|'.join(pattern for pattern, _, _ in _RESOLUTIONS)
RESOLUTION_LABELS = {4: '2160p', 3: '1080p', 2: '720p', 1: '标清'}


def _resolution(text: str | None) -> tuple[str, int] | None:
    value = (text or '').lower()
    for pattern, name, rank in _RESOLUTIONS:
        if re.search(rf'(?<![a-z0-9])(?:{pattern})(?![a-z0-9])', value):
            return name, rank
    return None


def resolution_name(text: str | None) -> str | None:
    """文件名或消息里写的清晰度的规范写法：「4K」→「2160p」，「1080i」→「1080p」；认不出为 None。"""
    found = _resolution(text)
    return found[0] if found else None


def resolution_rank(text: str | None) -> int:
    """画质等级：4=2160p/4K，3=1080p，2=720p，1=标清，0=未知。"""
    found = _resolution(text)
    return found[1] if found else 0


def resolution_label(text: str | None) -> str | None:
    """展示用的清晰度，如「2160p」「标清」；认不出为 None。"""
    return RESOLUTION_LABELS.get(resolution_rank(text))
