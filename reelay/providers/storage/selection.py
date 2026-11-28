"""分享视频筛选、只读描述、电驴清单与落地文件核验（选集与核验规则与具体网盘无关）。"""
from __future__ import annotations

import re
import time
from typing import Any

from ...core import ai, assist, release, runtime
from ...core.contracts import AlreadyStored, NeedsManual, PipelineContext, TransferUncertain
from ...core.media import episode_of, is_extra, is_video, resolution_label, resolution_rank, summarize_pairs

# 电影分享中小于最大文件该比例的视频视为花絮/样片。
MOVIE_EXTRA_RATIO = 0.15
# 预告、样片、花絮不会有这么大：电影分享按文件名全像花絮时，至少这么大的仍当作正片候选。
MOVIE_MIN_SIZE = 1 << 30
# 分段电影（CD1/CD2、上下部）：只能整体转存，不能只选一段。
_MULTIPART_RE = re.compile(r'(?i)(?<![a-z])(?:cd|disc|disk|part|pt)[ ._\-]*\d|[上下]部|[上下]集')

# 只读描述分享时最多列出的目录数：逐集一个目录的大合集要几百次请求，容易触发 115 风控。
DESCRIBE_MAX_DIRS = 20
# 115 表示分享本身不可用（而非临时网络错误）的提示语。
_SHARE_GONE = ('访问码', '提取码', '取消', '不存在', '过期', '失效', '删除', '违规', '禁止')

SHARE_ROOT_LIMIT = 20  # 查询分享状态时顺带列出的根目录项数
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
                        hints: dict | None = None) -> dict:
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
    episodic = parsed.media_type in ('tv', 'anime') or bool(parsed.episodes)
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

    detected = []
    for x in videos:
        name = x.get('name', '')
        file_season, ep = episode_of(name)
        if name in hints.get('episodes', {}):
            hint_season, hint_ep = hints['episodes'][name]
            if ep is not None and ep != hint_ep:
                raise NeedsManual(f'方案的集号与文件名不一致：{name}')
            if None not in (file_season, hint_season) and file_season != hint_season:
                raise NeedsManual(f'方案的季号与文件名不一致：{name}')
            file_season = file_season if file_season is not None else hint_season
            ep = hint_ep
        detected.append((x, file_season, ep))
    unknown = [x.get('name', '') for x, _, ep in detected if ep is None]
    if unknown:
        raise NeedsManual(f'无法从文件名识别集号：{"、".join(unknown[:5])}')
    marked = {s for _, s, _ in detected if s is not None}
    chosen = hints.get('season') if hints.get('season') in marked else None
    if parsed.season is not None or len(marked) <= 1 or chosen is not None:
        # 单季：消息指定的季、分享里唯一的季，或 AI 按消息选出的那一季；文件名不带季号的视为该季
        season = parsed.season if parsed.season is not None else (
            chosen if chosen is not None else (marked.pop() if marked else 1))
        picked = [(item, season, ep) for item, s, ep in detected if s in (None, season)]
    else:
        # 跨多季的合集：按文件名中的季号逐季转存；不带季号的文件无法判断属于哪一季
        bare = [item.get('name', '') for item, s, _ in detected if s is None]
        if bare:
            raise NeedsManual(f'分享包含多季 {sorted(marked)}，但有文件名不带季号：{"、".join(bare[:5])}')
        if scope == 'message' and parsed.episodes:
            raise NeedsManual(f'分享包含多季 {sorted(marked)}，消息只写了集数，需先指定季号')
        season, picked = None, detected
    groups: dict[tuple[int, int], list[dict]] = {}
    for item, s, ep in picked:
        groups.setdefault((s, ep), []).append(item)
    dropped = set(hints.get('drop', []))
    by_pair: dict[tuple[int, int], dict] = {}
    for (s, ep), items in groups.items():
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
    if not by_pair:
        raise NeedsManual(f'分享内没有第 {season} 季的视频')
    if scope == 'message' and parsed.episodes:
        missing = set(parsed.episodes) - {ep for _, ep in by_pair}
        if missing:
            raise NeedsManual(f'分享内未找到消息声明的集数 {sorted(missing)}')
        by_pair = {(season, ep): by_pair[(season, ep)] for ep in parsed.episodes}
    wanted = sorted(set(by_pair) - {(s, ep) for s, ep in stored})
    if not wanted:
        raise AlreadyStored(f'分享内第 {season} 季的 {len(by_pair)} 集均已入库' if season is not None
                            else f'分享内 {len({s for s, _ in by_pair})} 季共 {len(by_pair)} 集均已入库')
    files = [{**by_pair[pair], 'season': pair[0], 'episode': pair[1]} for pair in wanted]
    season, episodes = summarize_pairs(wanted)
    return {'files': files, 'episodes': episodes, 'season': season, 'pairs': [list(pair) for pair in wanted]}


def _file_record(item: dict) -> dict:
    return {'id': str(item['id']), 'name': item.get('name', ''),
            'size': item.get('size'), 'sha1': item.get('sha1') or None,
            'is_dir': bool(item.get('is_directory') or item.get('is_dir'))}


def describe_share(share_fs, parsed, *, max_dirs: int = DESCRIBE_MAX_DIRS) -> dict[str, Any]:
    """只读描述分享内容，供待审批展示：视频数、总大小、季与集，以及转存时会转人工的原因。

    status：``ok`` 已确定季与集；``issue`` 能读取但转存时需人工（note 为原因）；``unavailable``
    分享失效或访问码错误；``incomplete`` 目录太多未读完。临时错误直接抛出，由调用方稍后重试。
    与转存使用同一套选集规则，但不改识别结果：转存时仍以那时的分享清单为准。
    """
    videos: list[dict] = []
    queue, listed = [(0, 0)], 0
    while queue:
        cid, depth = queue.pop(0)
        if listed >= max_dirs:
            return {'status': 'incomplete', 'videos': len(videos),
                    'note': f'分享内容较多，只读取了前 {max_dirs} 个目录'}
        try:
            entries = list(share_fs.iterdir(cid))
        except Exception as exc:
            detail = next((a.get('error') or a.get('message') for a in getattr(exc, 'args', ())
                           if isinstance(a, dict)), None) or str(exc)
            if listed == 0 and any(word in detail for word in _SHARE_GONE):
                return {'status': 'unavailable', 'note': f'分享无法访问：{detail[:60]}'}
            raise
        listed += 1
        for item in entries:
            if item.get('is_directory') or item.get('is_dir'):
                if depth >= 3:
                    return {'status': 'issue', 'videos': len(videos), 'note': '分享目录过深，不能完整核验视频清单'}
                queue.append((item['id'], depth + 1))
            elif is_video(item.get('name', '')):
                videos.append(_file_record(item))
    return _describe_videos(videos, parsed)


def _describe_videos(videos: list[dict], parsed) -> dict[str, Any]:
    """视频清单 → 视频数、总大小、季与集（与转存同一套选集规则），选不出时 status 为 issue。"""
    result: dict[str, Any] = {'status': 'ok', 'videos': len(videos),
                              'size': sum(x['size'] for x in videos if type(x.get('size')) is int)}
    try:
        selection = _select_video_items(videos, parsed, scope='share')
        result.update(season=selection['season'], episodes=selection['episodes'], pairs=selection['pairs'])
    except NeedsManual as exc:
        result.update(status='issue', note=str(exc))
    return result


def business_error(exc: Exception) -> str | None:
    """115 明确拒绝请求时（响应 state 为 false）返回错误信息；网络错误、超时等结果不明的返回 None。"""
    for arg in getattr(exc, 'args', ()):
        if isinstance(arg, dict) and arg.get('state') is False:
            return str(arg.get('error') or arg.get('msg') or f"errno {arg.get('errno')}")[:100]
    return None


def share_check(client, share_code: str, receive_code: str | None) -> tuple[str | None, list[dict], bool]:
    """（不可用的原因或 None, 分享根目录的条目, 根目录是否列全）。同一次请求顺带列出根目录前 20 项，不多调 115。

    条目是 ``{name, size, vdi}``：size 是文件大小，vdi 是 115 识别的视频清晰度（见 VDI_RESOLUTION），没有时为 None。
    """
    try:
        resp = client.share_snap({'share_code': share_code, 'receive_code': receive_code or '', 'cid': 0,
                                  'limit': SHARE_ROOT_LIMIT})
    except Exception as exc:
        reason = business_error(exc)
        if reason is None:
            raise
        return reason, [], False
    if not resp.get('state'):
        return str(resp.get('error') or resp.get('msg') or '分享无法访问')[:100], [], False
    data = resp.get('data') or {}
    info = data.get('shareinfo') or {}
    if info.get('forbid_reason'):
        return str(info['forbid_reason'])[:100], [], False
    expire = str(info.get('expire_time') or '')
    if expire.isdigit() and 0 < int(expire) < time.time():
        return '链接已过期', [], False
    listed = [item for item in data.get('list') or [] if isinstance(item, dict)]
    entries = [{'name': str(item.get('n') or item.get('name') or ''),
                'size': item.get('s') if type(item.get('s')) is int else None,
                'vdi': item.get('vdi') if type(item.get('vdi')) is int else None} for item in listed]
    return None, [entry for entry in entries if entry['name']], len(listed) < SHARE_ROOT_LIMIT


def share_problem(client, share_code: str, receive_code: str | None) -> str | None:
    """分享不可用时返回 115 给出的原因（如「链接已过期」），可用返回 None。只读，一次请求。

    列出分享内容不能说明分享可用：过期的分享仍能列出文件，转存时才被拒绝。
    """
    return share_check(client, share_code, receive_code)[0]


def share_root_facts(entries: list[dict], complete: bool) -> dict[str, Any]:
    """消息没写版本信息时卡片按分享根目录里的视频补：分辨率（文件名，没写时用 115 识别的清晰度）、
    片源等（文件名），以及根目录列全时这些视频的个数与总大小（与这次要转存的对得上时卡片才用）。"""
    videos = [entry for entry in entries if is_video(entry['name'])]
    if not videos:
        return {}
    out: dict[str, Any] = {}
    resolution = next(filter(None, (resolution_label(v['name']) for v in videos)), None) or next(
        filter(None, (VDI_RESOLUTION.get(v['vdi']) for v in videos)), None)
    if resolution:
        out['resolution'] = resolution
    info = {key: value for key, value in release.from_text(videos[0]['name']).items() if value}
    if info:
        out['release'] = info
    if complete and all(v['size'] is not None for v in videos):
        out['root'] = {'videos': len(videos), 'size': sum(v['size'] for v in videos)}
    return out


def ed2k_listing(parsed) -> list[dict]:
    """电驴链接 → 与分享清单同样的文件记录（id 是链接的哈希，url 是链接本身），只留视频。"""
    return [{'id': item['hash'], 'name': item['name'], 'size': item['size'], 'sha1': None, 'is_dir': False,
             'url': item['url']} for item in parsed.ed2k if is_video(item['name'])]


def describe_ed2k(parsed) -> dict[str, Any]:
    """电驴链接的文件名与大小就写在链接里：不访问 115，按与分享同样的规则得出季、集、大小与版本信息。"""
    videos = ed2k_listing(parsed)
    if not videos:
        return {'status': 'issue', 'videos': 0, 'note': '电驴链接里没有视频文件', 'kind': 'ed2k'}
    entries = [{'name': v['name'], 'size': v['size'], 'vdi': None} for v in videos]
    return {**_describe_videos(videos, parsed), **share_root_facts(entries, True), 'kind': 'ed2k'}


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
    return {'landed': [arrived[x['name']] for x in expected if x['name'] in arrived],
            'missing': [x['name'] for x in expected if x['name'] not in arrived]}


def _verified_files(expected: list[dict], actual: list[dict]) -> list[dict]:
    """独占目录中必须恰好出现清单全部文件，数量、名称、大小和可用 SHA1 一致。

    只到了一部分（到的都对得上）时，异常带上 ``partial``（已到几个、缺哪些），管理台据此提供
    「按已到的文件继续」。
    """
    progress = _landing_progress(expected, actual) if len(actual) < len(expected) else None
    if progress and progress['missing']:
        missing = progress['missing']
        error = TransferUncertain(f'暂存目录已到 {len(actual)}/{len(expected)} 个文件，还差 {len(missing)} 个：'
                                  f'{"、".join(missing[:2])}{" 等" if len(missing) > 2 else ""}，请核验')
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
    return [by_name[x['name']] for x in expected]


class ShareStorage(ai.UsesAI):  # 转人工前的 AI 兜底
    """按分享清单选定转存文件（与具体网盘无关）：规则无法确定时先让 AI 给方案，方案经同一套规则校验。"""

    @staticmethod
    def _select(ctx: PipelineContext, listing: list[dict], hints: dict | None = None) -> dict:
        return _select_video_items(listing, ctx.parsed,
                                   stored=ctx.ns('storage').get('stored_episodes') or [],
                                   scope=ctx.source_rule.get('episodes_from', 'share'), hints=hints)

    async def select(self, ctx: PipelineContext, listing: list[dict]) -> dict:
        """按规则确定转存文件；规则无法确定时先让 AI 给出方案，方案经同一套规则校验，不过再转人工。"""
        try:
            return self._select(ctx, listing)
        except NeedsManual as exc:
            if self._client is None or not runtime.get('ai.assist', True):
                raise
            problem = str(exc)
        record = ctx.ns('assist')
        record.clear()
        record['problem'] = problem
        try:
            proposal = await assist.propose_selection(self._client, self._model, ctx, listing, problem)
        except ai.AIError as err:
            record['error'] = err.category
            ctx.log(f'AI 未能给出转存方案（{err.category}），转人工')
            raise NeedsManual(problem) from None
        record['proposal'] = assist.describe(proposal)
        try:
            selection = self._select(ctx, listing, proposal)
        except NeedsManual as again:
            record.update(accepted=False, rejected=str(again))
            ctx.log(f'AI 方案未通过规则校验：{again}')
            raise NeedsManual(f'{problem}（AI 方案未通过校验：{again}）') from None
        record['accepted'] = True
        ctx.log(f'规则无法确定转存文件（{problem}），AI 方案已通过校验：{proposal["reason"]}')
        return selection

    @staticmethod
    def _receipt(manifest: dict, landed: list[dict], **extra) -> dict[str, Any]:
        return {'to_cid': manifest['to_cid'], 'staging_cid': manifest['staging_cid'],
                'requested': len(manifest['files']), 'landed': landed,
                'saved_files': [x['name'] for x in landed], 'verified': True,
                'storage_verified': True, **extra}


def drive_entry(item: dict) -> dict[str, Any]:
    """网盘目录项 → 整理用的统一结构：id（int）、name、is_dir、size、sha1、parent_id。"""
    return {'id': int(item['id']), 'name': item.get('name', ''),
            'is_dir': bool(item.get('is_directory') or item.get('is_dir')), 'size': item.get('size'),
            'sha1': item.get('sha1') or None, 'parent_id': int(item.get('parent_id') or 0)}
