"""115 存储 Provider：独占暂存目录、持久化清单、分享转存、电驴云下载与完整读回核验。"""
from __future__ import annotations

import json
import logging
import re
import sys
import time
from typing import Any

from .auth115 import AuthState, is_auth_failure
from ...core.contracts import (
    NeedsManual,
    PipelineContext,
    ShareUnavailable,
    StorageBusy,
    TransferRejected,
    TransferUncertain,
)
from ...core.io import cancelled, run_blocking, wait_cancel
from ...core.media import is_video
from ...core.registry import register
from .cloud import CLOUD_DONE, CLOUD_EXISTS, CLOUD_WAIT, _cloud_drop, _cloud_results, _cloud_tasks
from .drive import DirectoryMissing, P115Drive, browse_dirs, list_dir
from .selection import (
    ShareStorage,
    _file_record,
    _landing_progress,
    _verified_files,
    business_error,
    describe_ed2k,
    ed2k_listing,
    share_check,
    share_problem,
    share_root_facts,
)

log = logging.getLogger('reelay.storage')

# 115 接受转存后在后台陆续落地文件（实测 23 集的分享 5 秒后一个都没到），期间目录列表可能不全或不稳定：
# 核验不通过时退避重查，最多等这么久，仍不通过交给只读核验与人工。
LANDING_WAIT = 180.0


def _response_text(response: Any, limit: int = 300) -> str:
    """115 接口回应的原文（JSON，过长时截断），写进任务轨迹。"""
    text = json.dumps(response, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + '…'


def _await_landing(verify, wait: float | None = None):
    pkg = sys.modules[__package__]
    default_wait = getattr(pkg, 'LANDING_WAIT', LANDING_WAIT)
    sleep_fn = getattr(pkg, '_sleep', time.sleep)
    deadline = time.monotonic() + (default_wait if wait is None else wait)
    delay = 2.0
    while True:
        try:
            return verify()
        except TransferUncertain:
            if cancelled():
                raise
            if time.monotonic() + delay > deadline:
                raise
            if sleep_fn is time.sleep:
                if wait_cancel(delay):
                    raise
            else:
                sleep_fn(delay)
            delay = min(delay * 1.5, 20.0)


@register(kind='provider', ptype='storage')
class P115Storage(ShareStorage):
    name = 'p115'
    display_name = '115'
    root_dir_id = '0'
    cooldown_state_key = ('kernel', 'p115_cooldown')
    auth_alert_key = 'p115_auth'
    cooldown_alert_key = 'p115_cooldown'
    relogin_hint = '在管理台「设置 → 115 网盘」重新扫码登录'

    def __init__(self) -> None:
        # 读写都经过凭证中心：分享枚举/转存只能走 cookie，建目录走混合鉴权。
        # 测试替换 ``_auth`` 为伪凭证中心，与生产走同一条代码路径。
        self._auth = sys.modules[__package__].get_store()

    def _cookie_client(self):
        return self._auth.cookie_client()

    def ready(self) -> bool:
        """转存与读取分享需要的 cookie 已配置。"""
        return self._auth.has_cookie

    @staticmethod
    def validate_dir_id(cid: str) -> str:
        text = str(cid)
        if not re.fullmatch(r'[0-9]+', text):
            raise ValueError('115 目录 CID 必须是十进制非负整数')
        return text

    @staticmethod
    def extract_links(text: str, urls: list[str]) -> dict[str, Any] | None:
        from ...core.parse_rules import parse_115_url, parse_ed2k
        share_url, share_code, recv = parse_115_url(text, urls)
        ed2k = [] if share_code else parse_ed2k(text, urls)
        if not share_code and not ed2k:
            return None
        return {'share_url': share_url, 'share_code': share_code, 'receive_code': recv, 'ed2k': ed2k}

    @staticmethod
    def web_router(service):
        """管理台接口 /api/auth115/*（登录状态、扫码、探活）；管理服务启动时挂载。"""
        from .p115_routes import router
        return router(service)

    def connection_info(self, health: dict[str, Any]) -> dict[str, Any]:
        return {'configured': self.ready(), 'label': '115 网盘', 'health_key': 'p115_cookie'}

    def cooldown(self) -> tuple[float, str] | None:
        """当前风控冷却状态（结束时间, 原因），供 Worker 暂停转存/整理。"""
        return self._auth.cooldown()

    def restore_cooldown(self, until: float, reason: str) -> None:
        """恢复持久化的风控冷却窗口（主进程重启或跨进程同步）。"""
        self._auth.restore_cooldown(until, reason)

    def sync_cooldown(self, saved: dict | None) -> None:
        """从数据库同步跨进程风控冷却状态（供 Web 目录浏览与状态接口使用）。"""
        if hasattr(self._auth, 'sync_cooldown'):
            self._auth.sync_cooldown(saved)

    @staticmethod
    def is_auth_failure(error: str | None) -> bool:
        return is_auth_failure(error)

    async def probe_auth(self) -> dict[str, Any]:
        """探活 115 cookie 与 OAuth，并按需主动续期 OAuth；返回给 Worker 的状态与告警判断。"""
        import asyncio
        auth = self._auth
        auth.reload_if_changed()
        try:
            await asyncio.to_thread(auth.refresh_oauth_if_due)
        except Exception as exc:  # noqa: BLE001
            log.warning('115 OAuth 主动续期失败：%s', exc)
        cookie_state, oauth_state = await asyncio.gather(
            asyncio.to_thread(auth.ping_cookie, True),
            asyncio.to_thread(auth.ping_oauth, True),
        )
        pause_reason = None
        if not auth.has_cookie:
            pause_reason = '未配置 115 cookie，转存与整理已暂停；请在管理台「设置 → 115 网盘」扫码登录'
        elif cookie_state == AuthState.EXPIRED:
            pause_reason = (f'115 cookie 已失效（{auth.cookie_error or "需要重新登录"}），转存与整理已暂停；'
                            '请在管理台「设置 → 115 网盘」重新扫码，恢复后自动继续')
        return {
            'pause_reason': pause_reason,
            'resume': cookie_state == AuthState.ACTIVE,
            'heartbeats': [
                ('p115_oauth', {'status': oauth_state, 'error': auth.oauth_error, 'configured': auth.has_oauth}),
                ('p115_cookie', {'status': cookie_state, 'error': auth.cookie_error, 'with_interval': True}),
            ],
        }

    def dir_path(self, cid: str) -> str | None:
        """目录在网盘中的完整路径（如 /测试/剧集），供管理台显示真实去向。"""
        from p115client import P115FileSystem
        return P115FileSystem(self._cookie_client()).get_path(int(cid))

    def library(self) -> P115Drive:
        """整理用的网盘接口；没有 cookie 时抛 RuntimeError（读核验需要 cookie，写操作可走 OAuth）。"""
        client = self._cookie_client()
        if client is None:
            raise RuntimeError('整理需要 115 cookie：读核验走 cookie，写操作可走 OAuth')
        return P115Drive(client, self._auth)

    def inspect_share(self, parsed, *, describe: bool) -> dict[str, Any]:
        """只读查询分享：是否过期、取消或违规；describe 时再列出分享，按文件名得到季、集与大小（见 describe_share）。"""
        if not parsed.share_code and parsed.ed2k:
            return describe_ed2k(parsed)
        from p115client import P115ShareFileSystem
        client = self._cookie_client()
        problem, entries, complete = share_check(client, parsed.share_code, parsed.receive_code)
        if problem:
            return {'status': 'unavailable', 'note': f'分享无法访问：{problem}'}
        # 消息没写分辨率、片源、大小时，卡片按分享根目录里的视频补（同一次请求取到，不多调 115）
        extra = share_root_facts(entries, complete)
        if not describe:
            return {'status': 'available', **extra}
        describer = sys.modules[__package__].describe_share
        return {**describer(P115ShareFileSystem(client, parsed.share_code, parsed.receive_code), parsed), **extra}

    def browse(self, cid: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """管理台选目录：列出 cid 下的子目录（分页）与面包屑。"""
        return browse_dirs(self._auth, cid, offset, limit)

    def _require_client(self) -> None:
        if self._cookie_client() is None:
            raise RuntimeError('115 客户端不可用：分享枚举/转存需要配置 cookie（写操作可走 OAuth）')

    async def prepare(self, ctx: PipelineContext) -> dict[str, Any]:
        self._require_client()
        if ctx.parsed.share_code:
            listing = await run_blocking(self._list_share_sync, ctx)
        else:  # 电驴链接：文件名与大小就写在链接里
            listing = ed2k_listing(ctx.parsed)
            if not listing:
                raise NeedsManual('电驴链接里没有视频文件')
        selection = await self.select(ctx, listing)
        return await run_blocking(self._stage_sync, ctx, selection)

    async def discard(self, ctx: PipelineContext) -> None:
        """去重跳过时删除尚未使用的空暂存目录；非空绝不删除。"""
        stage = (ctx.ns('storage').get('manifest') or {}).get('staging_cid')
        if not isinstance(stage, int):
            return
        await run_blocking(self._discard_sync, stage)

    def _discard_sync(self, stage: int) -> None:
        try:
            if list_dir(self._cookie_client(), stage):
                return
        except DirectoryMissing:
            return  # 已经不在了
        self._auth.delete([stage])

    async def reconcile_partial(self, ctx: PipelineContext) -> dict[str, Any]:
        """人工选了「按已到的文件继续」：只读核验，暂存目录里的文件都与清单对得上就按这些文件出回执，
        回执的 missing 是没到的文件名。不发任何写请求，没到的文件不会补转存。"""
        manifest = ctx.ns('storage')['manifest']
        self._require_client()
        return await run_blocking(self._reconcile_partial_sync, manifest)

    def _reconcile_partial_sync(self, manifest: dict) -> dict[str, Any]:
        actual = [_file_record(x) for x in list_dir(self._cookie_client(), manifest['staging_cid'])]
        if len(actual) == len(manifest['files']):
            return {**self._receipt(manifest, _verified_files(manifest['files'], actual)), 'missing': []}
        progress = _landing_progress(manifest['files'], actual)
        if not progress:
            raise TransferUncertain('暂存目录里的文件与转存清单对不上，不能按已到的文件继续，请核验')
        return {**self._receipt(manifest, progress['landed']), 'missing': progress['missing']}

    async def abandon(self, ctx: PipelineContext) -> None:
        """人工选了「放弃这次转存」：把独占暂存目录（连同已到的文件）移进 115 回收站，并读回确认已不在。
        删除可以重复执行：结果不明时再点一次即可。"""
        manifest = ctx.ns('storage')['manifest']
        self._require_client()
        if not ctx.parsed.share_code:
            await run_blocking(self._cloud_cancel_sync, manifest)
        await run_blocking(self._abandon_sync, int(manifest['staging_cid']), int(manifest['to_cid']))

    def _cloud_cancel_sync(self, manifest: dict) -> None:
        """放弃电驴链接的转存：删掉还在云下载里的任务（已下到暂存目录的文件随目录一起删）。"""
        client = self._cookie_client()
        _cloud_drop(client, sorted(_cloud_tasks(client, {f['id'] for f in manifest['files']})))

    def _abandon_sync(self, stage: int, parent: int) -> None:
        client = self._cookie_client()
        if not any(x['id'] == stage for x in list_dir(client, parent)):
            return  # 上次已删除
        self._auth.delete([stage])
        if any(x['id'] == stage for x in list_dir(client, parent)):
            raise RuntimeError('删除暂存目录后读回仍在，请稍后再试')

    async def save(self, ctx: PipelineContext) -> dict[str, Any]:
        self._require_client()
        return await run_blocking(self._receive_sync, ctx)

    async def reconcile(self, ctx: PipelineContext) -> dict[str, Any]:
        self._require_client()
        return await run_blocking(self._verify_sync, ctx)

    def _verify_sync(self, ctx: PipelineContext) -> dict[str, Any]:
        """只读核验。暂存目录为空且分享已不可用时，转存确定没有发生、以后也不会发生，按失败处理。"""
        manifest, p = ctx.ns('storage')['manifest'], ctx.parsed
        if not p.share_code:
            return self._cloud_verify_sync(manifest)
        client = self._cookie_client()
        if not list_dir(client, manifest['staging_cid']):
            problem = share_problem(client, p.share_code, p.receive_code)
            if problem:
                raise TransferRejected(problem, permanent=True)
        return self._reconcile_sync(manifest)

    def _list_share_sync(self, ctx: PipelineContext) -> list[dict]:
        from p115client import P115ShareFileSystem
        p = ctx.parsed
        client = self._cookie_client()
        problem = share_problem(client, p.share_code, p.receive_code)
        if problem:
            raise ShareUnavailable(problem)
        return self._collect_share_videos(P115ShareFileSystem(client, p.share_code, p.receive_code))

    def _stage_sync(self, ctx: PipelineContext, selection: dict) -> dict[str, Any]:
        files = selection['files']
        if len({x['name'] for x in files}) != len(files):
            raise NeedsManual('分享内视频文件重名，需人工选择后再转存')
        parent = int(ctx.save_dir_cid)
        name = f'.reelay-{ctx.task_id}'
        matches = [x for x in list_dir(self._cookie_client(), parent) if x['name'] == name]
        if matches:
            if len(matches) != 1 or not matches[0]['is_dir']:
                raise RuntimeError('暂存目录名称冲突，需人工处理')
            stage = matches[0]
        else:
            stage = self._auth.mkdir(parent, name)
        return {'to_cid': parent, 'staging_cid': int(stage['id']), **selection}

    def _receive_sync(self, ctx: PipelineContext) -> dict[str, Any]:
        from p115client import P115ShareFileSystem
        client = self._cookie_client()
        manifest = ctx.ns('storage')['manifest']
        p = ctx.parsed
        if not p.share_code:
            return self._cloud_receive_sync(client, manifest)
        # 独占目录非空时只能核验，绝不追加一份转存。
        if list_dir(client, manifest['staging_cid']):
            return self._reconcile_sync(manifest)
        share_fs = P115ShareFileSystem(client, p.share_code, p.receive_code)
        # SDK check_response 检查业务状态；异常结果交给 reconcile，不能自动重发。
        try:
            recv = share_fs.receive([x['id'] for x in manifest['files']],
                                    to_pid=manifest['staging_cid'])
        except StorageBusy:
            raise  # 风控冷却：请求没有发出
        except Exception as exc:
            reason = business_error(exc)
            # 115 明确拒绝且暂存目录仍为空：确定没有转存。其余情况（超时、已有文件落地）交给 reconcile 只读核验。
            if reason is None or list_dir(client, manifest['staging_cid']):
                raise
            problem = share_problem(client, p.share_code, p.receive_code)
            raise TransferRejected(problem or reason, permanent=bool(problem)) from None
        try:
            receipt = _await_landing(lambda: self._reconcile_sync(manifest))
        except StorageBusy as busy:
            # 转存请求已经发出，只是核验被风控冷却挡住了：结果不明，之后只读核验
            uncertain = TransferUncertain(f'转存请求已发出，核验时 {busy}')
            uncertain.response = _response_text(recv)
            raise uncertain from None
        except TransferUncertain as uncertain:
            # 115 接受了请求，文件却迟迟没到：记下 115 当时的回应，供排查
            uncertain.response = _response_text(recv)
            raise
        receipt['received'] = recv
        return receipt

    def _cloud_receive_sync(self, client, manifest: dict) -> dict[str, Any]:
        """把电驴链接交给 115 云下载，下到独占暂存目录。115 已有这个文件时几秒内就到；
        没到时结果不明，交给 reconcile 只读核验（之后后台按云下载的进度复查）。"""
        stage = manifest['staging_cid']
        if list_dir(client, stage):
            return self._cloud_verify_sync(manifest)  # 独占目录非空：已经发过，只核验
        files = manifest['files']
        resp = self._cloud_add(client, files, stage)
        cloud_wait = getattr(sys.modules[__package__], 'CLOUD_WAIT', CLOUD_WAIT)
        try:
            receipt = _await_landing(lambda: self._cloud_verify_sync(manifest, just_added=True), cloud_wait)
        except StorageBusy as busy:
            uncertain = TransferUncertain(f'云下载任务已添加，核验时 {busy}')
            uncertain.response = _response_text(resp)
            raise uncertain from None
        except TransferUncertain as uncertain:
            uncertain.response = _response_text(resp)
            raise
        receipt['received'] = resp
        return receipt

    def _cloud_add(self, client, files: list[dict], stage: int) -> dict:
        """批量添加云下载任务。同一个链接已有任务时（115 不会再下一份），已完成或失败的旧记录删掉再添加；
        还在下载的不动，稍后重试。一个都没加上时抛 TransferRejected（没有发生下载，可以安全地重新发送）。"""
        def add(items):
            payload = {f'url[{i}]': f['url'] for i, f in enumerate(items)}
            return client.clouddownload_task_add_urls({**payload, 'wp_path_id': stage})

        resp = add(files)
        results = _cloud_results(resp, files)
        existing = [f for f in files if int(results[f['id']].get('errcode') or 0) == CLOUD_EXISTS]
        if existing:
            tasks = _cloud_tasks(client, {f['id'] for f in existing})
            busy = [f['name'] for f in existing
                    if f['id'] in tasks and 0 <= int(tasks[f['id']].get('status') or 0) < CLOUD_DONE]
            if busy:
                raise TransferRejected(f'「{busy[0]}」已在 115 云下载里下载中，等它下完后自动重试')
            _cloud_drop(client, [f['id'] for f in existing])
            retried = _cloud_results(add(existing), existing)
            results.update(retried)
            resp = {'first': resp, 'retried': retried}
        failed = {f['name']: results[f['id']] for f in files if not results[f['id']].get('state')}
        if len(failed) == len(files):
            reason = next(iter(failed.values())).get('error_msg') or '115 没有接受云下载任务'
            raise TransferRejected(f'115 云下载没有接受：{reason}')
        return resp

    def _cloud_verify_sync(self, manifest: dict, *, just_added: bool = False) -> dict[str, Any]:
        """只读核验电驴链接的转存：暂存目录里的文件与清单（文件名、大小）都对得上就通过；没到齐时看云下载任务——
        下载失败且一个都没到时抛 TransferRejected（permanent），任务不见了且一个都没到时可以重新发送，
        还在下载时抛 TransferUncertain 并写明进度。核验通过后删掉云下载里的任务记录（不删文件）。"""
        client = self._cookie_client()
        actual = [_file_record(x) for x in list_dir(client, manifest['staging_cid'])]
        expected = manifest['files']
        try:
            landed = _verified_files(expected, actual)
        except TransferUncertain as uncertain:
            # 只有空目录或严格匹配的部分文件才能按下载进度等待；名称、大小等不符时
            # 保留原始核验原因，不能误报成「还在下载」，更不能据任务消失判定可以重发。
            if actual and not getattr(uncertain, 'partial', None):
                raise
            names = {x['name'] for x in actual}
            missing = [f for f in expected if f['name'] not in names]
            if not missing:
                raise
            tasks = _cloud_tasks(client, {f['id'] for f in missing})
            failed = [f['name'] for f in missing if f['id'] in tasks and int(tasks[f['id']].get('status') or 0) < 0]
            absent = [f['name'] for f in missing if f['id'] not in tasks]
            arrived = len(expected) - len(missing)
            if failed and not arrived:
                raise TransferRejected(f'115 云下载失败：{"、".join(failed[:2])}{" 等" if len(failed) > 2 else ""}',
                                       permanent=True) from None
            if absent and not arrived and not just_added:
                raise TransferRejected('115 云下载里没有这次的任务（没加上或已被删除）') from None
            completed = [t for t in tasks.values() if int(t.get('status') or 0) == CLOUD_DONE]
            pending = [t for t in tasks.values() if int(t.get('status') or 0) >= 0
                       and int(t.get('status') or 0) != CLOUD_DONE]
            settling = [t for t in pending if float(t.get('percentDone') or 0) >= 100]
            downloading = [t for t in pending if float(t.get('percentDone') or 0) < 100]
            waiting = [t for t in downloading if t.get('display_status') == 'waiting']
            running = [t for t in downloading if t.get('display_status') != 'waiting']
            parts = [f'已到 {arrived}/{len(expected)} 个文件']
            if completed:
                parts.append(f'{len(completed)} 个已完成，等待暂存目录文件核验')
            if settling:
                parts.append(f'{len(settling)} 个进度已到 100%，等待 115 确认完成')
            for group, label in ((waiting, '在 115 等待下载'), (running, '还在下载')):
                if group:
                    progress = sum(float(t.get('percentDone') or 0) for t in group) / len(group)
                    parts.append(f'{len(group)} 个{label}，进度 {int(progress)}%')
            if failed:
                parts.append(f'{len(failed)} 个下载失败：{"、".join(failed[:2])}')
            if absent:
                parts.append(f'{len(absent)} 个在云下载里找不到')
            status = '等待文件核验' if completed or settling else '还没完成'
            error = TransferUncertain(f'115 云下载{status}：{"，".join(parts)}')
            error.partial = getattr(uncertain, 'partial', None)
            raise error from None
        try:
            _cloud_drop(client, [f['id'] for f in expected])
        except Exception as exc:  # noqa: BLE001 - 记录删不掉不影响已入库的文件
            log.warning('删除云下载任务记录失败：%s', exc)
        return self._receipt(manifest, landed, via='cloud_download')

    def _reconcile_sync(self, manifest: dict) -> dict[str, Any]:
        actual = [_file_record(x) for x in list_dir(self._cookie_client(), manifest['staging_cid'])]
        landed = _verified_files(manifest['files'], actual)
        return self._receipt(manifest, landed)

    @staticmethod
    def _collect_share_videos(share_fs, root: int = 0, max_depth: int = 3) -> list[dict]:
        out = []
        def walk(cid, depth):
            for item in share_fs.iterdir(cid):
                if item.get('is_directory') or item.get('is_dir'):
                    if depth >= max_depth:
                        raise NeedsManual('分享目录过深，不能完整核验视频清单')
                    walk(item['id'], depth + 1)
                elif is_video(item.get('name', '')):
                    out.append(_file_record(item))
        walk(root, 0)
        return out
