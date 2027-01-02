"""分享视频筛选、只读描述、电驴清单与落地文件核验（选集与核验规则与具体网盘无关）。"""
from __future__ import annotations

import logging
import re
from typing import Any

from ...core import ai, assist, release, runtime
from ...core.contracts import AlreadyStored, NeedsManual, PipelineContext, TransferUncertain, UpgradeReview
from ...core.media import (
    episode_of,
    file_resolution_rank,
    is_episodic,
    is_extra,
    is_subtitle,
    is_subtitle_entry,
    is_video,
    pairs_text,
    parse_episodes_in_filename,
    resolution_label,
    resolution_rank,
    strip_ext,
    summarize_pairs,
)

log = logging.getLogger('reelay.storage')

# 电影分享中小于最大文件该比例的视频视为花絮/样片。
MOVIE_EXTRA_RATIO = 0.15
# 预告、样片、花絮不会有这么大：电影分享按文件名全像花絮时，至少这么大的仍当作正片候选。
MOVIE_MIN_SIZE = 1 << 30
# 分段电影（CD1/CD2、上下部）：只能整体转存，不能只选一段。
_MULTIPART_RE = re.compile(r'(?i)(?<![a-z])(?:cd|disc|disk|part|pt)[ ._\-]*\d|[上下]部|[上下]集')
_MULTIPART_TAG_RE = re.compile(r'(?i)(?<![a-z0-9])(cd|disc|disk|part|pt)[ ._\-]*0*(\d+)(?![0-9])|([上下][部集])')
# 视频所在目录的直接字幕子目录名（大小写不敏感）
SUBTITLE_DIR_NAMES = frozenset({'subs', 'subtitles', 'sub', 'subtitle', '字幕', '外挂字幕', '字幕文件'})
_STEM_BOUNDARY = frozenset({'.', '_', '-', ' ', '[', '('})
_TRANSIENT_KEYS = ('_parent_id', '_dir_name', '_sub_dir_parent_id')

# 只读描述分享时最多列出的目录数：逐集一个目录的大合集要几百次请求，容易触发 115 风控。
DESCRIBE_MAX_DIRS = 20
# 115 表示分享本身不可用（而非临时网络错误、登录失效）的提示语。
SHARE_GONE = ('访问码', '提取码', '取消', '不存在', '过期', '失效', '删除', '违规', '禁止')

# 115 识别的视频清晰度（分享列表的 vdi）：只认核对过的两档（对照文件名里写明 2160p、1080p 的分享）
VDI_RESOLUTION = {5: '2160p', 4: '1080p'}


def _movie_choice_problem(videos: list[dict], chosen: str, parsed) -> str | None:
    if any(_MULTIPART_RE.search(x.get('name', '')) for x in videos):
        return '电影分享疑似分段（CD1/CD2、上下部），不能只选一个文件'
    rank = resolution_rank(chosen)
    if rank < max(resolution_rank(x.get('name', '')) for x in videos) and rank != resolution_rank(parsed.resolution):
        return f'方案选择的「{chosen}」不是清晰度最高的版本，也不是消息所写的清晰度'
    return None


def _select_video_items(video_items: list[dict], parsed, *, stored=(), scope: str = 'share',
                        hints: dict | None = None, tmdb_ns: dict | None = None,
                        upgrade_check: dict[str, int] | None = None) -> dict:
    """确定本次转存的文件。分享清单是集数的事实来源，消息/LLM 给出的集数只作提示。

    返回 ``{'files', 'episodes', 'season', 'pairs'}``：每个文件带自己的季与集，``pairs`` 为
    本次转存的 ``[季, 集]``。消息指定了季时只取该季；没指定而分享跨多季时按文件名中的季号逐季
    转存，此时 ``season`` 为 None、``episodes`` 为各季集号的并集。无法确定时抛 NeedsManual（转存前
    停止），内容全部已入库时抛 AlreadyStored。``stored`` 为已入库的 ``[季, 集]``。
    电影不带季集，``season`` 为 None，``episodes`` 与 ``pairs`` 均为空列表。

    ``hints`` 是 AI 在转人工前给出的方案（见 ``core/assist.py``），按同一套规则校验：只能补上文件名
    识别不出的季集、在跨多季又不能逐季转存时按消息选一季、丢掉同一季同一集清晰度不更高的多余版本、
    在电影多个正片候选中选清晰度最高（或与消息一致）的一个；与文件名冲突或校验不过照样转人工。
    """
    hints = hints or {}
    video_items = [x for x in video_items if not is_subtitle_entry(x)]
    episodic = is_episodic(parsed, tmdb_ns)
    videos = [x for x in video_items if not is_extra(x.get('name', ''))]
    if not videos and not episodic:
        # 原盘、合集的文件名常列出附带内容（如「花絮中字」）：分享里总有正片，按文件名全像花絮时改按大小判断
        videos = [x for x in video_items if type(x.get('size')) is int and x['size'] >= MOVIE_MIN_SIZE]
    if not videos:
        raise NeedsManual('分享内未找到正片视频文件')
    names = {x.get('name', '') for x in videos}
    for name in [*hints.get('episodes', {}), *hints.get('drop', []), *filter(None, [hints.get('movie_file')])]:
        if name not in names:
            raise NeedsManual(f'方案引用了分享里没有的正片文件：{name}')
    if not episodic:
        sizes = [x.get('size') for x in videos]
        if all(type(size) is int and size > 0 for size in sizes):
            largest = max(sizes)
            videos = [x for x in videos if x['size'] >= largest * MOVIE_EXTRA_RATIO]
        if len(videos) > 1:
            chosen = hints.get('movie_file')
            if not chosen:
                names = '、'.join(x.get('name', '') for x in videos[:5])
                raise NeedsManual(f'电影分享包含 {len(videos)} 个正片候选，需人工选择：{names}')
            problem = _movie_choice_problem(videos, chosen, parsed)
            if problem:
                raise NeedsManual(problem)
            videos = [x for x in videos if x.get('name') == chosen]
            if not videos:
                raise NeedsManual(f'方案选择的「{chosen}」不是正片候选')
        return {'files': videos, 'episodes': [], 'season': None, 'pairs': []}

    detected: list[tuple[dict, list[tuple[int | None, int]], bool]] = []
    for x in videos:
        name = x.get('name', '')
        multi, has_unparsed = parse_episodes_in_filename(name)
        if has_unparsed:
            raise NeedsManual(f'文件名包含未能完整解析的季集标记「{name}」，需人工确认')
        if len(multi) > 1:
            detected.append((x, multi, True))
            continue
        file_season, ep = episode_of(name)
        if name in hints.get('episodes', {}):
            hint_season, hint_ep = hints['episodes'][name]
            if ep is not None and ep != hint_ep:
                raise NeedsManual(f'方案的集号与文件名不一致：{name}')
            if None not in (file_season, hint_season) and file_season != hint_season:
                raise NeedsManual(f'方案的季号与文件名不一致：{name}')
            file_season = file_season if file_season is not None else hint_season
            ep = hint_ep
        detected.append((x, [(file_season, ep)] if ep is not None else [], False))
    unknown = [x.get('name', '') for x, ps, _ in detected if not ps]
    if unknown:
        raise NeedsManual(f'无法从文件名识别集号：{"、".join(unknown[:5])}')
    marked = {s for _, ps, _ in detected for s, _ in ps if s is not None}
    chosen = hints.get('season') if hints.get('season') in marked else None
    groups: dict[tuple[int, int], list[dict]] = {}
    multi_items: list[tuple[dict, list[tuple[int, int]]]] = []
    if parsed.season is not None or len(marked) <= 1 or chosen is not None:
        # 单季：消息指定的季、分享里唯一的季，或 AI 按消息选出的那一季；文件名不带季号的视为该季
        season = parsed.season if parsed.season is not None else (
            chosen if chosen is not None else (marked.pop() if marked else 1))
        for item, ps, is_multi in detected:
            matched_ps = [(season, ep) for s, ep in ps if s in (None, season)]
            if not matched_ps:
                continue
            if is_multi:
                multi_items.append((item, matched_ps))
            else:
                groups.setdefault(matched_ps[0], []).append(item)
    else:
        # 跨多季的合集：按文件名中的季号逐季转存；不带季号的文件无法判断属于哪一季
        bare = [item.get('name', '') for item, ps, _ in detected if any(s is None for s, _ in ps)]
        if bare:
            raise NeedsManual(f'分享包含多季 {sorted(marked)}，但有文件名不带季号：{"、".join(bare[:5])}')
        if scope == 'message' and parsed.episodes:
            raise NeedsManual(f'分享包含多季 {sorted(marked)}，消息只写了集数，需先指定季号')
        season = None
        for item, ps, is_multi in detected:
            resolved_ps = [(int(s), ep) for s, ep in ps if s is not None]
            if is_multi:
                multi_items.append((item, resolved_ps))
            else:
                groups.setdefault(resolved_ps[0], []).append(item)
    all_pairs = set(groups) | {pair for _, ps in multi_items for pair in ps}
    if not all_pairs:
        raise NeedsManual(f'分享内没有第 {season} 季的视频')
    target_pairs: set[tuple[int, int]] | None = None
    if scope == 'message' and parsed.episodes:
        target_pairs = {(season, ep) for ep in parsed.episodes}
        missing = set(parsed.episodes) - {ep for _, ep in all_pairs}
        if missing:
            raise NeedsManual(f'分享内未找到消息声明的集数 {sorted(missing)}')
        groups = {pair: items for pair, items in groups.items() if pair in target_pairs}
        multi_items = [(item, ps) for item, ps in multi_items if set(ps) & target_pairs]
    # 先剔除已入库或超出选择范围的单文件多集：仅当确实需要接收（含缺集或潜在洗版）该合并文件时才转人工
    stored_set = {(int(s), int(ep)) for s, ep in stored}
    for item, ps in multi_items:
        relevant = [p for p in ps if target_pairs is None or p in target_pairs]
        needed_in_item = [p for p in relevant if p not in stored_set]
        upgradable_in_item = [
            p for p in relevant
            if p in stored_set and upgrade_check
            and (base_r := int(upgrade_check.get(f'{p[0]}:{p[1]}') or 0)) > 0
            and file_resolution_rank(item) > base_r
        ]
        if needed_in_item or upgradable_in_item:
            span = pairs_text(ps, with_season=True)
            raise NeedsManual(f'分享内存在单文件多集「{item.get("name", "")}」（覆盖 {span}），需人工确认')
    # 开启剧集洗版时，先对已入库的重叠集按实际文件清晰度检查是否可升级，再执行普通去重
    if upgrade_check:
        upgrade_hits: list[tuple[int, int]] = []
        up_file_ranks: dict[str, int] = {}
        for pair in sorted(set(groups) & stored_set):
            base_r = int(upgrade_check.get(f'{pair[0]}:{pair[1]}') or 0)
            if base_r <= 0:
                continue
            best_r = max((file_resolution_rank(x) for x in groups[pair]), default=0)
            if best_r > base_r:
                upgrade_hits.append(pair)
                up_file_ranks[f'{pair[0]}:{pair[1]}'] = best_r
        if upgrade_hits:
            all_single = sorted(groups)
            share_pair_ranks = {
                f'{s}:{e}': max((file_resolution_rank(x) for x in groups[(s, e)]), default=0)
                for s, e in all_single
            }
            missing_after_stored = sorted(set(groups) - stored_set)
            raise UpgradeReview(
                '准备阶段发现已入库集存在更高画质文件，需人工确认洗版',
                upgrade_pairs=upgrade_hits,
                file_ranks=up_file_ranks,
                share_pairs=[[s, e] for s, e in all_single],
                share_pair_ranks=share_pair_ranks,
                missing_pairs=missing_after_stored,
            )
    wanted = sorted(set(groups) - stored_set)
    if not wanted:
        covered = set(groups) | {p for _, ps in multi_items for p in ps if target_pairs is None or p in target_pairs}
        raise AlreadyStored(f'分享内第 {season} 季的 {len(covered)} 集均已入库' if season is not None
                            else f'分享内 {len({s for s, _ in covered})} 季共 {len(covered)} 集均已入库')
    dropped = set(hints.get('drop', []))
    by_pair: dict[tuple[int, int], dict] = {}
    for s, ep in wanted:
        items = groups[(s, ep)]
        label = f'第 {ep} 集' if season is not None else f'第 {s} 季第 {ep} 集'
        kept = [x for x in items if x.get('name') not in dropped]
        if not kept:
            raise NeedsManual(f'方案丢弃了{label}的全部文件')
        if len(kept) > 1:
            raise NeedsManual(f'分享内{label}有多个文件，需人工选择')
        rank = resolution_rank(kept[0].get('name'))
        if any(resolution_rank(x.get('name')) > rank for x in items if x is not kept[0]):
            raise NeedsManual(f'方案保留的{label}版本清晰度低于被丢弃的版本')
        by_pair[(s, ep)] = kept[0]
    files = [{**by_pair[pair], 'season': pair[0], 'episode': pair[1]} for pair in wanted]
    season, episodes = summarize_pairs(wanted)
    return {'files': files, 'episodes': episodes, 'season': season, 'pairs': [list(pair) for pair in wanted]}


def file_record(item: dict) -> dict:
    rec = {'id': str(item['id']), 'name': item.get('name', ''),
           'size': item.get('size'), 'sha1': item.get('sha1') or None,
           'is_dir': bool(item.get('is_directory') or item.get('is_dir'))}
    if item.get('vdi') is not None:
        rec['vdi'] = item['vdi']
    return rec


def _is_subtitle_dir_name(name: str) -> bool:
    return (name or '').strip().lower() in SUBTITLE_DIR_NAMES


def _dir_key(value: Any) -> str:
    return '0' if value is None or value == '' else str(value)


def _item_parent_key(item: dict) -> str:
    raw = item.get('_parent_id') if '_parent_id' in item else item.get('parent_id', 0)
    return _dir_key(raw)


def _sub_eligible_video_dirs(sub: dict) -> tuple[str, str | None]:
    """返回 (字幕自身父目录键, 若在直接字幕子目录中则为视频目录键否则 None)。"""
    own = _item_parent_key(sub)
    sub_parent = sub.get('_sub_dir_parent_id') if '_sub_dir_parent_id' in sub else sub.get('sub_dir_parent_id')
    if sub_parent is not None:
        return own, _dir_key(sub_parent)
    return own, None


def _strip_transient(item: dict) -> dict:
    if any(k in item for k in _TRANSIENT_KEYS):
        return {k: v for k, v in item.items() if k not in _TRANSIENT_KEYS}
    return item


def _multipart_tag(name: str) -> str | None:
    """提取唯一规范化的分段标记（如 cd1、part2、上部）；无标记或多个不同标记时返回 None。"""
    tags: set[str] = set()
    for match in _MULTIPART_TAG_RE.finditer(strip_ext(name or '')):
        if match.group(3):
            tags.add(match.group(3))
        else:
            kind = match.group(1).lower()
            if kind == 'disk':
                kind = 'disc'
            elif kind == 'pt':
                kind = 'part'
            tags.add(f'{kind}{int(match.group(2))}')
    return next(iter(tags)) if len(tags) == 1 else None


def _stem_prefix_match(video_name: str, sub_name: str) -> tuple[bool, str]:
    """字幕去扩展名后是否以视频 stem 开头（忽略大小写），且紧跟结尾或分隔符。"""
    v_stem = strip_ext(video_name or '')
    s_stem = strip_ext(sub_name or '')
    if not v_stem or len(s_stem) < len(v_stem):
        return False, ''
    if not s_stem.casefold().startswith(v_stem.casefold()):
        return False, ''
    tail = s_stem[len(v_stem):]
    if not tail or tail[0] in _STEM_BOUNDARY:
        return True, tail
    return False, ''


def _ext_lower(name: str) -> str:
    _, dot, ext = (name or '').rpartition('.')
    return f'.{ext.lower()}' if dot else ''


def collect_share_media(share_fs, root: int | str = 0, max_depth: int = 3) -> tuple[list[dict], list[dict]]:
    """一次遍历分享目录同时收集视频与外挂字幕（零额外 API 请求），并记录父目录与直接字幕子目录关系。"""
    videos: list[dict] = []
    subtitles: list[dict] = []

    def walk(cid, depth: int, dir_name: str = '', parent_cid=None) -> None:
        is_sub_dir = parent_cid is not None and _is_subtitle_dir_name(dir_name)
        for item in share_fs.iterdir(cid):
            if item.get('is_directory') or item.get('is_dir'):
                if depth >= max_depth:
                    raise NeedsManual('分享目录过深，不能完整核验视频清单')
                walk(item['id'], depth + 1, str(item.get('name') or ''), cid)
                continue
            name = item.get('name', '')
            if is_video(name):
                rec = file_record(item)
                rec['_parent_id'] = item.get('parent_id') if item.get('parent_id') is not None else cid
                if dir_name:
                    rec['_dir_name'] = dir_name
                videos.append(rec)
            elif is_subtitle(name):
                rec = file_record(item)
                rec['_parent_id'] = item.get('parent_id') if item.get('parent_id') is not None else cid
                if dir_name:
                    rec['_dir_name'] = dir_name
                if is_sub_dir:
                    rec['_sub_dir_parent_id'] = parent_cid
                subtitles.append(rec)

    walk(root, 0)
    return videos, subtitles


def _video_pair_of(video: dict) -> tuple[int | None, int | None]:
    season = video.get('season') if type(video.get('season')) is int else None
    ep = video.get('episode') if type(video.get('episode')) is int else None
    if ep is not None:
        return season, ep
    return episode_of(video.get('name', ''))


def _build_subtitle_manifest_entry(sub: dict, video: dict, *, vobsub_partner: str | None = None) -> dict:
    entry: dict[str, Any] = {
        'id': str(sub['id']),
        'name': sub.get('name', ''),
        'size': sub.get('size'),
        'sha1': sub.get('sha1') or None,
        'is_dir': False,
        'kind': 'subtitle',
        'paired_video': video.get('name', ''),
    }
    if video.get('id') is not None:
        entry['paired_video_id'] = str(video['id'])
    if vobsub_partner:
        entry['vobsub_partner'] = vobsub_partner
    if sub.get('url'):
        entry['url'] = sub['url']
    return entry


def pair_subtitles(
    selected_videos: list[dict],
    subtitles: list[dict],
    *,
    parsed=None,
    tmdb_ns: dict | None = None,
    all_videos: list[dict] | None = None,
    log_fn=None,
) -> list[dict]:
    """仅为已选中的正片视频配对伴随外挂字幕，并执行平铺暂存目录重名防护与 .idx/.sub 成对保护。

    配对优先级（仅限同父目录或视频所在目录的直接字幕子目录 Subs/Subtitles/Sub/字幕）：
    1. stem 前缀精确匹配（忽略大小写，后接结尾或分隔符，且后缀不为花絮）；
    2. 剧集次选：非花絮、单集且能唯一匹配已选视频的 (season, episode)；
    3. 电影次选：单文件非分段正片匹配非花絮且不含集号/分段标记的字幕；分段电影仅按 stem 或明确分段标记匹配。
    """
    if not selected_videos or not subtitles:
        return []

    def emit_log(msg: str) -> None:
        log.info('%s', msg)
        if log_fn is not None:
            log_fn(msg)

    episodic = (
        is_episodic(parsed, tmdb_ns)
        if parsed is not None
        else any(type(v.get('episode')) is int for v in selected_videos)
    )
    video_index_map = {id(v): idx for idx, v in enumerate(selected_videos)}
    selected_by_dir: dict[str, list[dict]] = {}
    for v in selected_videos:
        selected_by_dir.setdefault(_item_parent_key(v), []).append(v)

    all_vids = list(all_videos) if all_videos is not None else list(selected_videos)
    all_by_dir: dict[str, list[dict]] = {}
    for v in all_vids:
        all_by_dir.setdefault(_item_parent_key(v), []).append(v)

    # 判断某视频条目是否对应某个已选视频（兼顾 all_videos 是原列表而 selected_videos 是浅拷贝 dict 的情形）
    selected_keys_by_dir: dict[str, dict[tuple[str, str], dict]] = {}
    for dkey, vids in selected_by_dir.items():
        selected_keys_by_dir[dkey] = {(str(v.get('id', '')), v.get('name', '')): v for v in vids}

    # (video_idx, dir_dist, match_priority, sub_idx, video, sub)
    candidates: list[tuple[int, int, int, int, dict, dict]] = []

    for sub_idx, sub in enumerate(subtitles):
        sub_name = sub.get('name', '')
        if not sub_name or not is_subtitle(sub_name):
            continue
        own_dir, sub_parent_dir = _sub_eligible_video_dirs(sub)
        search_dirs: list[tuple[str, int]] = [(own_dir, 0)]
        if sub_parent_dir is not None and sub_parent_dir != own_dir:
            search_dirs.append((sub_parent_dir, 1))

        matched: tuple[int, int, dict] | None = None  # (dir_dist, priority, video)
        for dkey, dist in search_dirs:
            sel_in_dir = selected_by_dir.get(dkey)
            if not sel_in_dir:
                continue
            all_in_dir = all_by_dir.get(dkey) or sel_in_dir
            sel_lookup = selected_keys_by_dir[dkey]

            # 1) 首选：stem 前缀精确匹配（跨同目录全部视频取最长匹配，防止误抢未选视频的字幕）
            best_stem: tuple[int, bool, dict, str] | None = None
            for v in all_in_dir:
                ok, tail = _stem_prefix_match(v.get('name', ''), sub_name)
                if not ok:
                    continue
                v_sel = sel_lookup.get((str(v.get('id', '')), v.get('name', '')))
                score = (len(strip_ext(v.get('name', ''))), v_sel is not None)
                if best_stem is None or score > (best_stem[0], best_stem[1]):
                    best_stem = (score[0], score[1], v_sel if v_sel is not None else v, tail)
            if best_stem is not None:
                _, is_sel, best_v, tail = best_stem
                multi_tail = episodic and bool(tail) and len(parse_episodes_in_filename(sub_name)[0]) > 1
                if is_sel and not is_extra(tail) and not multi_tail:
                    matched = (dist, 1, best_v)
                break  # 无论命中的是已选还是未选视频，都不再回退给同目录其他视频

            # 2) 剧集次选：同目录 / 直接字幕子目录下单集 (season, episode) 唯一匹配
            if episodic:
                if is_extra(sub_name):
                    continue
                multi, has_unparsed = parse_episodes_in_filename(sub_name)
                if has_unparsed or len(multi) > 1:
                    continue
                sub_s, sub_e = episode_of(sub_name)
                if sub_e is None:
                    continue
                if sub_s is not None:
                    hits = [
                        v for v in sel_in_dir
                        if _video_pair_of(v) == (sub_s, sub_e)
                    ]
                else:
                    dir_seasons = {
                        s for v in all_in_dir if not is_extra(v.get('name', ''))
                        for s in (_video_pair_of(v)[0],) if type(s) is int
                    }
                    if len(dir_seasons) > 1:
                        hits = []
                    else:
                        hits = [v for v in sel_in_dir if _video_pair_of(v)[1] == sub_e]
                if len(hits) == 1:
                    matched = (dist, 2, hits[0])
                    break
                continue

            # 3) 电影次选：单文件非分段正片，或分段电影按明确分段标记匹配
            if is_extra(sub_name):
                continue
            sub_multi, sub_unparsed = parse_episodes_in_filename(sub_name)
            if sub_unparsed or sub_multi or episode_of(sub_name)[1] is not None:
                continue
            sub_mp = _multipart_tag(sub_name)
            if sub_mp is not None:
                mp_hits = [v for v in sel_in_dir if _multipart_tag(v.get('name', '')) == sub_mp]
                if len(mp_hits) == 1:
                    matched = (dist, 3, mp_hits[0])
                    break
                continue
            if _MULTIPART_RE.search(sub_name):
                continue
            non_extra_all = [v for v in all_in_dir if not is_extra(v.get('name', ''))]
            if (
                len(sel_in_dir) == 1
                and not _MULTIPART_RE.search(sel_in_dir[0].get('name', ''))
                and not any(_MULTIPART_RE.search(v.get('name', '')) for v in non_extra_all)
            ):
                matched = (dist, 3, sel_in_dir[0])
                break

        if matched is not None:
            dist, prio, video = matched
            candidates.append((video_index_map[id(video)], dist, prio, sub_idx, video, sub))

    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    # 识别同目录同 stem 的 .idx + .sub 图形字幕原子对，避免任一半重名跳过导致残缺落盘
    vobsub_groups: dict[tuple[int, str, str], dict[str, list[int]]] = {}
    for pos, (v_idx, _, _, _, _, sub) in enumerate(candidates):
        ext = _ext_lower(sub.get('name', ''))
        if ext in ('.idx', '.sub'):
            gkey = (v_idx, _item_parent_key(sub), strip_ext(sub.get('name', '')).casefold())
            vobsub_groups.setdefault(gkey, {'.idx': [], '.sub': []})[ext].append(pos)

    atomic_partner: dict[int, int] = {}
    for buckets in vobsub_groups.values():
        if buckets['.idx'] and buckets['.sub']:
            idx_pos, sub_pos = buckets['.idx'][0], buckets['.sub'][0]
            atomic_partner[idx_pos] = sub_pos
            atomic_partner[sub_pos] = idx_pos

    occupied_names: set[str] = {str(v.get('name') or '').casefold() for v in selected_videos}
    handled: set[int] = set()
    accepted_by_pos: dict[int, dict] = {}

    for pos, (_, _, _, _, video, sub) in enumerate(candidates):
        if pos in handled:
            continue
        if pos in atomic_partner:
            other_pos = atomic_partner[pos]
            handled.add(pos)
            handled.add(other_pos)
            other_video, other_sub = candidates[other_pos][4], candidates[other_pos][5]
            name_a = sub.get('name', '')
            name_b = other_sub.get('name', '')
            cf_a, cf_b = name_a.casefold(), name_b.casefold()
            if cf_a in occupied_names or cf_b in occupied_names or cf_a == cf_b:
                emit_log(f'暂存目录存在重名文件，成对跳过残缺图形字幕：{name_a}、{name_b}')
                continue
            occupied_names.add(cf_a)
            occupied_names.add(cf_b)
            accepted_by_pos[pos] = _build_subtitle_manifest_entry(sub, video, vobsub_partner=name_b)
            accepted_by_pos[other_pos] = _build_subtitle_manifest_entry(other_sub, other_video, vobsub_partner=name_a)
            continue

        handled.add(pos)
        sub_name = sub.get('name', '')
        cf = sub_name.casefold()
        if cf in occupied_names:
            emit_log(f'暂存目录存在重名文件，自动跳过伴随字幕：{sub_name}')
            continue
        occupied_names.add(cf)
        accepted_by_pos[pos] = _build_subtitle_manifest_entry(sub, video)

    return [accepted_by_pos[pos] for pos in sorted(accepted_by_pos)]


def describe_share(share_fs, parsed, *, max_dirs: int = DESCRIBE_MAX_DIRS,
                   tmdb_ns: dict | None = None) -> dict[str, Any]:
    """只读描述分享内容，供待审批展示：视频数、总大小、季与集，以及转存时会转人工的原因。

    status：``ok`` 已确定季与集；``issue`` 能读取但转存时需人工（note 为原因）；``unavailable``
    分享失效或访问码错误；``incomplete`` 目录太多未读完。临时错误直接抛出，由调用方稍后重试。
    与转存使用同一套选集规则，但不改识别结果：转存时仍以那时的分享清单为准。
    """
    videos: list[dict] = []
    root_dirs: list[str] = []
    queue, listed = [(0, 0)], 0
    while queue:
        cid, depth = queue.pop(0)
        if listed >= max_dirs:
            out: dict[str, Any] = {'status': 'incomplete', 'videos': len(videos),
                                   'note': f'分享内容较多，只读取了前 {max_dirs} 个目录'}
            if not (parsed.title and parsed.title.strip()):
                _attach_sample_names(out, videos, root_dirs)
            return out
        try:
            entries = list(share_fs.iterdir(cid))
        except Exception as exc:
            detail = next((a.get('error') or a.get('message') for a in getattr(exc, 'args', ())
                           if isinstance(a, dict)), None) or str(exc)
            if listed == 0 and any(word in detail for word in SHARE_GONE):
                return {'status': 'unavailable', 'note': f'分享无法访问：{detail[:60]}'}
            raise
        listed += 1
        for item in entries:
            if item.get('is_directory') or item.get('is_dir'):
                if depth == 0 and item.get('name'):
                    root_dirs.append(str(item['name']))
                if depth >= 3:
                    out = {'status': 'issue', 'videos': len(videos), 'note': '分享目录过深，不能完整核验视频清单'}
                    if not (parsed.title and parsed.title.strip()):
                        _attach_sample_names(out, videos, root_dirs)
                    return out
                queue.append((item['id'], depth + 1))
            elif is_video(item.get('name', '')):
                videos.append(file_record(item))
    described = _describe_videos(videos, parsed, tmdb_ns=tmdb_ns)
    if not (parsed.title and parsed.title.strip()):
        _attach_sample_names(described, videos, root_dirs)
    return described


def _attach_sample_names(out: dict[str, Any], videos: list[dict], root_dirs: list[str] = ()) -> None:
    """裸链接无片名时附带已遍历的视频名与根目录名样本，供 share_probe 零额外请求回填元数据。"""
    names = [str(v['name']).strip() for v in videos if v.get('name')]
    main = [name for name in names if not is_extra(name)]
    sample = list(dict.fromkeys(main or names))[:20]
    if sample:
        out['sample_videos'] = sample
    dirs = list(dict.fromkeys(str(d).strip() for d in root_dirs if str(d).strip()))[:20]
    if dirs:
        out['root_dirs'] = dirs


def _describe_videos(videos: list[dict], parsed, *, tmdb_ns: dict | None = None) -> dict[str, Any]:
    """视频清单 → 视频数、总大小、季与集及逐集清晰度（与转存同一套选集规则），选不出时 status 为 issue。"""
    result: dict[str, Any] = {'status': 'ok', 'videos': len(videos),
                              'size': sum(x['size'] for x in videos if type(x.get('size')) is int)}
    try:
        selection = _select_video_items(videos, parsed, scope='share', tmdb_ns=tmdb_ns)
        result.update(season=selection['season'], episodes=selection['episodes'], pairs=selection['pairs'])
        if selection['pairs']:
            result['pair_ranks'] = {
                f"{f['season']}:{f['episode']}": file_resolution_rank(f)
                for f in selection['files']
                if type(f.get('season')) is int and type(f.get('episode')) is int
            }
    except NeedsManual as exc:
        result.update(status='issue', note=str(exc))
    return result


def share_root_facts(entries: list[dict], complete: bool) -> dict[str, Any]:
    """消息没写版本信息时卡片按分享根目录里的视频补：分辨率（文件名，没写时用 115 识别的清晰度）、
    片源等（文件名），以及根目录列全时这些视频的个数与总大小（与这次要转存的对得上时卡片才用）。
    - 根目录只有预告/花絮而没有正片时，不提取预告片清晰度/版本，避免预告污染正片去重；
    - 根目录包含子目录时标记 ``has_dirs=True``，表明根目录视频数不代表整份分享的全部视频。"""
    has_dirs = any(
        e.get('is_dir') or e.get('is_directory')
        or (e.get('size') is None and not is_video(e.get('name', '')) and '.' not in (e.get('name') or ''))
        for e in entries
    )
    videos = [
        entry for entry in entries
        if not entry.get('is_dir') and not entry.get('is_directory') and is_video(entry['name'])
    ]
    if not videos:
        return {}
    main_videos = [v for v in videos if not is_extra(v['name'])]
    if not main_videos:
        return {}
    out: dict[str, Any] = {}
    resolution = next(filter(None, (resolution_label(v['name']) for v in main_videos)), None) or next(
        filter(None, (VDI_RESOLUTION.get(v['vdi']) for v in main_videos)), None)
    if resolution:
        out['resolution'] = resolution
    info = {key: value for key, value in release.from_text(main_videos[0]['name']).items() if value}
    if info:
        out['release'] = info
    if complete and all(v['size'] is not None for v in videos):
        root_info: dict[str, Any] = {'videos': len(videos), 'size': sum(v['size'] for v in videos)}
        if has_dirs:
            root_info['has_dirs'] = True
        out['root'] = root_info
    return out


def ed2k_listing(parsed) -> list[dict]:
    """电驴链接 → 与分享清单同样的文件记录（id 是链接的哈希，url 是链接本身），只留视频。"""
    return [{'id': item['hash'], 'name': item['name'], 'size': item['size'], 'sha1': None, 'is_dir': False,
             'url': item['url']} for item in parsed.ed2k if is_video(item['name'])]


def ed2k_subtitle_listing(parsed) -> list[dict]:
    """电驴链接中的外挂字幕条目（id 是链接的哈希，url 是链接本身）。"""
    return [{'id': item['hash'], 'name': item['name'], 'size': item['size'], 'sha1': None, 'is_dir': False,
             'url': item['url']} for item in (parsed.ed2k or ()) if is_subtitle(item.get('name', ''))]


def describe_ed2k(parsed, *, tmdb_ns: dict | None = None) -> dict[str, Any]:
    """电驴链接的文件名与大小就写在链接里：不访问 115，按与分享同样的规则得出季、集、大小与版本信息。"""
    videos = ed2k_listing(parsed)
    if not videos:
        return {'status': 'issue', 'videos': 0, 'note': '电驴链接里没有视频文件', 'kind': 'ed2k'}
    entries = [{'name': v['name'], 'size': v['size'], 'vdi': None} for v in videos]
    out = {**_describe_videos(videos, parsed, tmdb_ns=tmdb_ns), **share_root_facts(entries, True), 'kind': 'ed2k'}
    if not (parsed.title and parsed.title.strip()):
        _attach_sample_names(out, videos)
    return out


def _enrich_landed(expected: list[dict], by_name: dict[str, dict]) -> list[dict]:
    """按清单顺序组装已核验的落地文件记录，并把伴随字幕的 kind 与配对视频/VobSub 伴侣信息同步到落地条目。"""
    landed: list[dict] = []
    for source in expected:
        name = source['name']
        if name not in by_name:
            continue
        item = dict(by_name[name])
        if source.get('kind') == 'subtitle':
            item['kind'] = 'subtitle'
            paired_video = source.get('paired_video')
            if paired_video:
                item['paired_video'] = paired_video
                paired_landed = by_name.get(paired_video)
                if paired_landed is not None and paired_landed.get('id') is not None:
                    item['paired_video_id'] = str(paired_landed['id'])
                else:
                    item.pop('paired_video_id', None)
            elif source.get('paired_video_id') is not None:
                item['paired_video_id'] = str(source['paired_video_id'])
            if source.get('vobsub_partner'):
                item['vobsub_partner'] = source['vobsub_partner']
        landed.append(item)
    return landed


def _landing_progress(expected: list[dict], actual: list[dict]) -> dict | None:
    """暂存目录里的文件都能和清单对上（名称、大小、可用 SHA1），只是少了几个时，返回
    ``{"landed": 已到的文件（按清单顺序）, "missing": 缺少的文件名}``；有对不上的文件或目录时返回 None。"""
    by_name = {x['name']: x for x in expected}
    if not actual or len(by_name) != len(expected) or any(x['is_dir'] for x in actual) \
            or len({x['name'] for x in actual}) != len(actual):
        return None
    for landed in actual:
        source = by_name.get(landed['name'])
        if not source or source['size'] != landed['size'] or (
                source.get('sha1') and source['sha1'].upper() != (landed.get('sha1') or '').upper()):
            return None
    arrived = {x['name']: x for x in actual}
    return {'landed': _enrich_landed(expected, arrived),
            'missing': [x['name'] for x in expected if x['name'] not in arrived]}


def verified_files(expected: list[dict], actual: list[dict]) -> list[dict]:
    """独占目录中必须恰好出现清单全部文件，数量、名称、大小和可用 SHA1 一致。

    只到了一部分（到的都对得上）时，异常带上 ``valid_subset = True``；仅当至少已有 1 个正片视频落地时，
    才额外带上 ``partial``（已到几个、缺哪些），管理台据此提供「按已到的文件继续」。
    """
    progress = _landing_progress(expected, actual) if len(actual) < len(expected) else None
    if progress and progress['missing']:
        missing = progress['missing']
        error = TransferUncertain(f'暂存目录已到 {len(actual)}/{len(expected)} 个文件，还差 {len(missing)} 个：'
                                  f'{"、".join(missing[:2])}{" 等" if len(missing) > 2 else ""}，请核验')
        error.valid_subset = True
        if any(not is_subtitle_entry(x) for x in progress['landed']):
            error.partial = {'landed': len(actual), 'expected': len(expected), 'missing': missing}
        raise error
    if not expected or len(expected) != len(actual) or any(x['is_dir'] for x in actual):
        dirs = sum(x['is_dir'] for x in actual)
        raise TransferUncertain(f'暂存目录有 {len(actual)} 项{f"（含 {dirs} 个目录）" if dirs else ""}，'
                                f'与转存清单的 {len(expected)} 个文件不一致，请核验')
    if len({x['name'] for x in expected}) != len(expected):
        raise TransferUncertain('转存清单存在重名文件，无法确定对应关系')
    by_name = {x['name']: x for x in actual}
    if len(by_name) != len(actual):
        raise TransferUncertain('暂存目录存在重名文件，请核验')
    for source in expected:
        landed = by_name.get(source['name'])
        if not landed or landed['size'] != source['size']:
            raise TransferUncertain('落地文件名称或大小与清单不一致，请核验')
        if source.get('sha1') and source['sha1'].upper() != (landed.get('sha1') or '').upper():
            raise TransferUncertain('落地文件 SHA1 与清单不一致，请核验')
    return _enrich_landed(expected, by_name)


class ShareStorage(ai.UsesAI):  # 转人工前的 AI 兜底
    """按分享清单选定转存文件（与具体网盘无关）：规则无法确定时先让 AI 给方案，方案经同一套规则校验。"""

    @staticmethod
    def _select(ctx: PipelineContext, listing: list[dict], hints: dict | None = None) -> dict:
        return _select_video_items(listing, ctx.parsed,
                                   stored=ctx.ns('storage').get('stored_episodes') or [],
                                   scope=ctx.source_rule.get('episodes_from', 'share'),
                                   hints=hints, tmdb_ns=ctx.meta.get('tmdb'),
                                   upgrade_check=ctx.ns('storage').get('upgrade_check'))

    async def select(self, ctx: PipelineContext, listing: list[dict],
                     *, subtitles: list[dict] | None = None) -> dict:
        """按规则确定转存文件；规则无法确定时先让 AI 给出方案，方案经同一套规则校验，不过再转人工。

        先 100% 隔离字幕完成正片视频选集，再按 include_subtitles 开关仅为已选中的正片配对伴随字幕。
        """
        video_listing = [x for x in listing if not is_subtitle_entry(x)]
        sub_listing = list(subtitles) if subtitles is not None else [x for x in listing if is_subtitle_entry(x)]
        try:
            selection = self._select(ctx, video_listing)
        except NeedsManual as exc:
            if self._client is None or not runtime.get('ai.assist', True):
                raise
            problem = str(exc)
            record = ctx.ns('assist')
            record.clear()
            record['problem'] = problem
            try:
                proposal = await assist.propose_selection(self._client, self._model, ctx, video_listing, problem)
            except ai.AIError as err:
                record['error'] = err.category
                ctx.log(f'AI 未能给出转存方案（{err.category}），转人工')
                raise NeedsManual(problem) from None
            record['proposal'] = assist.describe(proposal)
            try:
                selection = self._select(ctx, video_listing, proposal)
            except NeedsManual as again:
                record.update(accepted=False, rejected=str(again))
                ctx.log(f'AI 方案未通过规则校验：{again}')
                raise NeedsManual(f'{problem}（AI 方案未通过校验：{again}）') from None
            record['accepted'] = True
            ctx.log(f'规则无法确定转存文件（{problem}），AI 方案已通过校验：{proposal["reason"]}')

        include_subs = ctx.source_rule.get('include_subtitles', runtime.get('defaults.include_subtitles', True))
        paired_subs: list[dict] = []
        if include_subs and sub_listing:
            paired_subs = pair_subtitles(
                selection['files'],
                sub_listing,
                parsed=ctx.parsed,
                tmdb_ns=ctx.meta.get('tmdb'),
                all_videos=video_listing,
                log_fn=ctx.log,
            )
        clean_videos = [_strip_transient(v) for v in selection['files']]
        return {**selection, 'files': [*clean_videos, *paired_subs]}

    @staticmethod
    def _receipt(manifest: dict, landed: list[dict], **extra) -> dict[str, Any]:
        return {'to_cid': manifest['to_cid'], 'staging_cid': manifest['staging_cid'],
                'requested': len(manifest['files']), 'landed': landed,
                'saved_files': [x['name'] for x in landed], 'verified': True,
                'storage_verified': True, **extra}

    def _full_receipt(self, manifest: dict, staged: list[dict]) -> dict[str, Any]:
        """暂存目录里的文件（file_record 结构）恰好是清单的全部文件时出回执，否则抛 TransferUncertain。"""
        return self._receipt(manifest, verified_files(manifest['files'], staged))

    def _partial_receipt(self, manifest: dict, staged: list[dict]) -> dict[str, Any]:
        """人工选了「按已到的文件继续」：暂存目录里的文件都与清单对得上且至少有 1 个正片视频时出回执，
        回执的 missing 是没到的文件名（都到了时为空）；有对不上的文件、目录或仅有伴随字幕时抛 TransferUncertain。"""
        progress = _landing_progress(manifest['files'], staged)
        if not progress:
            raise TransferUncertain('暂存目录里的文件与转存清单对不上，不能按已到的文件继续，请核验')
        if not any(not is_subtitle_entry(x) for x in progress['landed']):
            raise TransferUncertain('暂存目录中尚未有正片视频落地（仅有伴随字幕），不能按已到的文件继续')
        return {**self._receipt(manifest, progress['landed']), 'missing': progress['missing']}


def _entry_id(value: Any, *, default: int | str = 0) -> int | str:
    """目录项 ID 归一化：整数或纯十进制数字字符串转为 int，非数字字符串原样保留。"""
    if value is None or value == "":
        return default
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value)
    return int(text) if text.isascii() and text.isdecimal() else text


def drive_entry(item: dict) -> dict[str, Any]:
    """网盘目录项 → 整理用的统一结构：id（int | str）、name、is_dir、size、sha1、parent_id。"""
    return {'id': _entry_id(item['id']), 'name': item.get('name', ''),
            'is_dir': bool(item.get('is_directory') or item.get('is_dir')), 'size': item.get('size'),
            'sha1': item.get('sha1') or None, 'parent_id': _entry_id(item.get('parent_id'), default=0)}
