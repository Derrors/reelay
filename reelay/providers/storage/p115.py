"""115 存储 Provider：独占暂存目录、持久化清单、分享转存、电驴云下载与完整读回核验。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from typing import Any, NoReturn

from . import auth115
from .auth115 import AuthState, is_auth_failure
from .auth115.errors import (
    AUTH_ERRNOS,
    HTTP_UNAUTHORIZED,
    NO_COOKIE,
    AuthExpired,
    RiskRefused,
    http_status,
    is_auth_error,
    rejected,
    rejection,
)
from .auth115.writes import WriteTargetMissing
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
from .cloud import CLOUD_DONE, CLOUD_EXISTS, cloud_drop, cloud_results, cloud_tasks
from .drive import (
    DirectoryMissing,
    P115Drive,
    P115Share,
    browse_dirs,
    list_dir,
    make_dir,
    share_check,
    share_problem,
)
from .selection import (
    ShareStorage,
    collect_share_media,
    describe_ed2k,
    describe_share,
    ed2k_listing,
    ed2k_subtitle_listing,
    file_record,
    share_root_facts,
    verified_files,
)

log = logging.getLogger('reelay.storage')

# 115 接受转存后在后台陆续落地文件（实测 23 集的分享 5 秒后一个都没到），期间目录列表可能不全或不稳定：
# 核验不通过时退避重查，最多等这么久，仍不通过交给只读核验与人工。
LANDING_WAIT = 180.0
CLOUD_WAIT = 60.0  # 电驴链接加进云下载后等多久看文件到没到（115 已有这个文件时几秒内就到）
# 同一 ed2k 已在 115 云下载（可能是别处/手动加的）时的退避：指数递增、封顶 30 分钟；累计超过 24h 交人工。
CLOUD_BUSY_BASE_SEC = 120
CLOUD_BUSY_MAX_SEC = 1800
CLOUD_BUSY_WINDOW_SEC = 86400


def _response_text(response: Any, limit: int = 300) -> str:
    """115 接口回应的原文（JSON，过长时截断），写进任务轨迹。"""
    text = json.dumps(response, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + '…'


def _auth_refusal(exc: BaseException) -> TransferRejected | None:
    """cookie 登录失效或没有配置导致的失败：115 不会替没有登录的请求转存或添加云下载，确定什么都没有发生。

    返回给任务的 TransferRejected（可以重发），消息带 is_auth_failure 认得的字样：Worker 据此暂停存储，
    重新登录后从发送前重来，不消耗重试次数。只认结构化的信号（AuthExpired、HTTP 401、115 回应里的登录失效），
    不在异常文字里猜——转存发出后误判会让任务重发。其余失败返回 None。
    """
    if isinstance(exc, AuthExpired) or NO_COOKIE in str(exc):
        return TransferRejected(str(exc))
    refused = rejection(exc)
    if refused is not None and is_auth_error(refused, AUTH_ERRNOS):
        return TransferRejected(str(AuthExpired(rejected(refused) or '')))
    if http_status(exc) == HTTP_UNAUTHORIZED:
        return TransferRejected(str(AuthExpired(f'HTTP {HTTP_UNAUTHORIZED}')))
    return None


# 115 明确拒绝了这次转存、却没来得及读回暂存目录确认为空时，清单里记下的拒绝（见 _verify_sync）。
# 只在 receiving 期间存在：读回有了结论（为空回到发送前，或已有文件落地）就清掉，回到发送前落库的清单里
# 一定没有它，下一次发送前落库的 receiving 快照也就不会带着上一次的拒绝。
_REFUSAL_KEYS = ('refused', 'refused_busy')


def _remember_refusal(manifest: dict, reason: str, *, busy: bool = False) -> None:
    manifest['refused'] = reason
    if busy:
        manifest['refused_busy'] = True  # 风控不算失败：确认没有转存后直接重发，不消耗重试次数
    else:
        manifest.pop('refused_busy', None)


def _forget_refusal(manifest: dict) -> None:
    for key in _REFUSAL_KEYS:
        manifest.pop(key, None)


def _await_landing(verify, wait: float):
    """反复核验直到通过：115 后台落地期间核验不通过（TransferUncertain）时退避重查，最多等 wait 秒；
    任务被取消时立即停止。"""
    deadline = time.monotonic() + wait
    delay = 2.0
    while True:
        try:
            return verify()
        except TransferUncertain:
            if cancelled() or time.monotonic() + delay > deadline or wait_cancel(delay):
                raise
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

    def __init__(self, auth=None) -> None:
        # 读写都经过凭证中心：分享枚举/转存只能走 cookie，建目录走混合鉴权。不传时用进程级单例。
        self._auth = auth if auth is not None else auth115.get_store()
        self._fs_lock = threading.Lock()
        self._fs: tuple[Any, Any] | None = None  # (cookie 客户端, 它的 P115FileSystem)

    @property
    def credentials(self):
        """这个存储使用的 115 凭证中心（管理台的登录、扫码接口也用它）。"""
        return self._auth

    def _filesystem(self, client):
        """client 对应的 SDK 文件系统对象（取属性、路径用）：按客户端缓存，凭证变了（客户端重建）时跟着换。"""
        with self._fs_lock:
            if self._fs is None or self._fs[0] is not client:
                from p115client import P115FileSystem
                self._fs = (client, P115FileSystem(client))
            return self._fs[1]

    def ready(self) -> bool:
        """转存与读取分享需要的 cookie 已配置。"""
        return self._auth.has_cookie

    @staticmethod
    def validate_dir_id(cid: str) -> str:
        text = str(cid)
        if not re.fullmatch(r'[0-9]+', text):
            raise ValueError('115 目录 CID 必须是十进制非负整数')
        return text

    def web_router(self, service):
        """管理台接口 /api/auth115/*（登录状态、扫码、探活）；管理服务启动时挂载。"""
        from .p115_routes import router
        return router(service, self)

    def connection_info(self, health: dict[str, Any]) -> dict[str, Any]:
        return {'configured': self.ready(), 'label': '115 网盘', 'health_key': 'p115_cookie'}

    def cooldown(self) -> tuple[float, str] | None:
        """当前风控冷却状态（结束时间, 原因），供 Worker 暂停转存/整理。"""
        return self._auth.cooldown()

    def sync_cooldown(self, saved: dict | None) -> None:
        """采用库里记下的风控冷却（另一个进程触发的，或重启前没结束的），见 core/cooldown.py。"""
        self._auth.sync_cooldown(saved)

    @staticmethod
    def task_interval(cfg: dict[str, Any]) -> float:
        """相邻两个任务开始转存/整理至少间隔的秒数（系统配置 p115.task_interval_sec，0 不限制）。"""
        return max(0.0, float((cfg.get('p115') or {}).get('task_interval_sec') or 0))

    @staticmethod
    def is_auth_failure(error: str | None) -> bool:
        """cookie 鉴权失效（见 auth115.is_auth_failure）：与 probe_auth 一样只认 cookie。"""
        return is_auth_failure(error)

    async def probe_auth(self) -> dict[str, Any]:
        """探活 115 cookie 与 OAuth，并按需主动续期 OAuth；返回给 Worker 的状态与告警判断。

        暂停与恢复只看 cookie，与 is_auth_failure 覆盖同一组凭证：读分享、转存、列目录都只能走 cookie，
        OAuth 失效时写请求自动改走 cookie，不会让任务以鉴权失效失败，所以 OAuth 只回报状态、不暂停。
        风控冷却期间不发探活请求：没探出结果的一方不回报心跳，也不恢复（resume 只认这一次探出的 ACTIVE），
        否则会拿暂停前的旧状态解除暂停、发出虚假的恢复通知。
        """
        auth = self._auth
        auth.reload_if_changed()
        try:
            await asyncio.to_thread(auth.refresh_oauth_if_due)
        except StorageBusy:
            log.info('115 风控冷却中，OAuth 冷却结束后再续期')
        except Exception as exc:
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
        heartbeats = []
        if oauth_state != AuthState.UNKNOWN or not auth.has_oauth:
            heartbeats.append(('p115_oauth', {'status': oauth_state, 'error': auth.oauth_error,
                                              'configured': auth.has_oauth, 'with_interval': True}))
        if cookie_state != AuthState.UNKNOWN or not auth.has_cookie:
            heartbeats.append(('p115_cookie', {'status': cookie_state, 'error': auth.cookie_error,
                                               'with_interval': True}))
        return {'pause_reason': pause_reason, 'resume': cookie_state == AuthState.ACTIVE, 'heartbeats': heartbeats}

    def dir_path(self, cid: str) -> str | None:
        """目录在网盘中的完整路径（如 /测试/剧集），供管理台显示真实去向。每次都向 115 读最新的路径：
        文件系统对象按客户端缓存，用缓存会在目录改名、移动后一直显示旧路径。"""
        return self._filesystem(self._require_client()).get_path(int(cid), refresh=True)

    def library(self) -> P115Drive:
        """整理用的网盘接口；没有 cookie 时抛 RuntimeError（读核验需要 cookie，写操作可走 OAuth）。"""
        client = self._require_client()
        return P115Drive(client, self._auth, self._filesystem(client))

    def inspect_share(self, parsed, *, describe: bool, tmdb_ns: dict | None = None) -> dict[str, Any]:
        """只读查询分享：是否过期、取消或违规；describe 时再列出分享，按文件名得到季、集与大小（见 describe_share）。"""
        if not parsed.share_code and parsed.ed2k:
            return describe_ed2k(parsed, tmdb_ns=tmdb_ns) if tmdb_ns else describe_ed2k(parsed)
        client = self._require_client()
        problem, entries, complete = share_check(client, parsed.share_code, parsed.receive_code)
        if problem:
            return {'status': 'unavailable', 'note': f'分享无法访问：{problem}'}
        # 消息没写分辨率、片源、大小时，卡片按分享根目录里的视频补（同一次请求取到，不多调 115）
        extra = share_root_facts(entries, complete)
        bare = not (parsed.title and parsed.title.strip())
        if bare:
            root_videos = [e['name'] for e in entries
                           if not (e.get('is_dir') or e.get('is_directory')) and is_video(e.get('name', ''))]
            root_dirs = [e['name'] for e in entries
                         if (e.get('is_dir') or e.get('is_directory')) and e.get('name')]
            if root_videos:
                extra['sample_videos'] = list(dict.fromkeys(root_videos))[:20]
            if root_dirs:
                extra['root_dirs'] = list(dict.fromkeys(root_dirs))[:20]
        if not describe:
            return {'status': 'available', **extra}
        share_fs = P115Share(client, parsed.share_code, parsed.receive_code)
        described = describe_share(share_fs, parsed, tmdb_ns=tmdb_ns) if tmdb_ns else describe_share(share_fs, parsed)
        merged = {**extra, **described}
        if bare and extra.get('root_dirs') and not merged.get('root_dirs'):
            merged['root_dirs'] = extra['root_dirs']
        return merged

    def browse(self, cid: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """管理台选目录：列出 cid 下的子目录（分页）与面包屑。"""
        return browse_dirs(self._auth, cid, offset, limit)

    def _require_client(self):
        """cookie 客户端；没有 cookie 时抛 RuntimeError（Worker 据 NO_COOKIE 判为鉴权问题并暂停）。"""
        client = self._auth.cookie_client()
        if client is None:
            raise RuntimeError(f'115 客户端不可用：读分享、转存与读回核验{NO_COOKIE}（写操作可走 OAuth）')
        return client

    async def prepare(self, ctx: PipelineContext) -> dict[str, Any]:
        self._require_client()
        if ctx.parsed.share_code:
            videos, subtitles = await run_blocking(self._list_share_media_sync, ctx)
        else:  # 电驴链接：文件名与大小就写在链接里
            videos = ed2k_listing(ctx.parsed)
            if not videos:
                raise NeedsManual('电驴链接里没有视频文件')
            subtitles = ed2k_subtitle_listing(ctx.parsed)
        selection = await self.select(ctx, videos, subtitles=subtitles)
        return await run_blocking(self._stage_sync, ctx, selection)

    async def discard(self, ctx: PipelineContext) -> None:
        """去重跳过时删除尚未使用的空暂存目录；非空绝不删除。"""
        stage = (ctx.ns('storage').get('manifest') or {}).get('staging_cid')
        if not isinstance(stage, int):
            return
        await run_blocking(self._discard_sync, stage)

    def _discard_sync(self, stage: int) -> None:
        try:
            if list_dir(self._require_client(), stage):
                return
            self._auth.delete([stage])
        except FileNotFoundError:
            return  # 已经不在了（列目录时 DirectoryMissing，删除时 WriteTargetMissing）

    async def reconcile_partial(self, ctx: PipelineContext) -> dict[str, Any]:
        """人工选了「按已到的文件继续」：只读核验，暂存目录里的文件都与清单对得上就按这些文件出回执，
        回执的 missing 是没到的文件名。不发任何写请求，没到的文件不会补转存。"""
        manifest = ctx.ns('storage')['manifest']
        return self._partial_receipt(manifest, await run_blocking(self._staged, manifest))

    def _staged(self, manifest: dict) -> list[dict]:
        """暂存目录里现在的文件（与清单同样的记录结构）。"""
        return [file_record(x) for x in list_dir(self._require_client(), manifest['staging_cid'])]

    async def abandon(self, ctx: PipelineContext) -> None:
        """人工选了「放弃这次转存」：把独占暂存目录（连同已到的文件）移进 115 回收站，并读回确认已不在。
        删除可以重复执行：结果不明时再点一次即可。"""
        manifest = ctx.ns('storage')['manifest']
        if not ctx.parsed.share_code:
            await run_blocking(self._cloud_cancel_sync, manifest)
        await run_blocking(self._abandon_sync, int(manifest['staging_cid']), int(manifest['to_cid']))

    def _cloud_cancel_sync(self, manifest: dict) -> None:
        """放弃电驴链接的转存：删掉还在云下载里的任务（已下到暂存目录的文件随目录一起删）。"""
        client = self._require_client()
        cloud_drop(client, sorted(cloud_tasks(client, {f['id'] for f in manifest['files']})))

    def _abandon_sync(self, stage: int, parent: int) -> None:
        client = self._require_client()
        if not any(x['id'] == stage for x in list_dir(client, parent)):
            return  # 上次已删除
        try:
            self._auth.delete([stage])
        except WriteTargetMissing:
            pass  # 列出之后被别处删掉了：下面读回确认
        if any(x['id'] == stage for x in list_dir(client, parent)):
            raise RuntimeError('删除暂存目录后读回仍在，请稍后再试')

    async def save(self, ctx: PipelineContext) -> dict[str, Any]:
        return await run_blocking(self._receive_sync, ctx)

    async def reconcile(self, ctx: PipelineContext) -> dict[str, Any]:
        return await run_blocking(self._verify_sync, ctx)

    def _verify_sync(self, ctx: PipelineContext) -> dict[str, Any]:
        """只读核验。暂存目录为空且 115 明确说分享已不可用时，转存确定没有发生、以后也不会发生，按失败处理；
        登录失效、风控等查不清分享状态的情况照常抛出（见 share_check），不按失败处理。"""
        manifest, p = ctx.ns('storage')['manifest'], ctx.parsed
        if not p.share_code:
            return self._cloud_verify_sync(manifest)
        client = self._require_client()
        if list_dir(client, manifest['staging_cid']):
            _forget_refusal(manifest)  # 已有文件落地：之前的拒绝不再说明什么，只按清单核验
            return self._reconcile_sync(manifest)
        refused, busy = manifest.get('refused'), bool(manifest.get('refused_busy'))
        try:
            problem = share_problem(client, p.share_code, p.receive_code)
        except (StorageBusy, AuthExpired):
            raise  # 冷却结束、重新登录后再核验（拒绝记录留着）
        except Exception:
            if not refused:
                raise
            problem = None  # 查不清分享状态，但 115 已明确拒绝过：按可以重发处理
        if problem:
            _forget_refusal(manifest)
            raise TransferRejected(problem, permanent=True)
        if refused:
            # 115 明确拒绝了上次转存（发送时没来得及读回暂存目录），现在暂存目录仍为空：确定没有转存，回到发送前重发。
            # 先清掉拒绝记录：回到发送前落库的清单里不能有它（见 _REFUSAL_KEYS）
            _forget_refusal(manifest)
            raise TransferRejected(refused, busy=busy)
        return self._reconcile_sync(manifest)

    def _list_share_media_sync(self, ctx: PipelineContext) -> tuple[list[dict], list[dict]]:
        p = ctx.parsed
        client = self._require_client()
        problem = share_problem(client, p.share_code, p.receive_code)
        if problem:
            raise ShareUnavailable(problem)
        return collect_share_media(P115Share(client, p.share_code, p.receive_code))

    def _list_share_sync(self, ctx: PipelineContext) -> list[dict]:
        return self._list_share_media_sync(ctx)[0]

    def _stage_sync(self, ctx: PipelineContext, selection: dict) -> dict[str, Any]:
        files = selection['files']
        if len({x['name'] for x in files}) != len(files):
            raise NeedsManual('分享内视频文件重名，需人工选择后再转存')
        parent = int(ctx.save_dir_cid)
        name = f'.reelay-{ctx.task_id}'
        client = self._require_client()
        matches = [x for x in list_dir(client, parent) if x['name'] == name]
        if len(matches) > 1 or (matches and not matches[0]['is_dir']):
            raise RuntimeError('暂存目录名称冲突，需人工处理')
        stage = matches[0]['id'] if matches else make_dir(self._auth, client, parent, name)
        return {'to_cid': parent, 'staging_cid': int(stage), **selection}

    def _receive_sync(self, ctx: PipelineContext) -> dict[str, Any]:
        """发出一次转存（或云下载）。契约（见 TransferRejected / TransferUncertain / StorageBusy）：
        只有确定请求没有发出时才抛 StorageBusy；115 明确拒绝且读回暂存目录为空时抛 TransferRejected；
        发出后读不回、结果说不清时抛 TransferUncertain 或原样抛出，由内核只读核验，绝不重发。"""
        manifest = ctx.ns('storage')['manifest']
        p = ctx.parsed
        try:  # 发出转存之前：还没有发出任何写请求
            client = self._require_client()
            staged = list_dir(client, manifest['staging_cid'])
        except StorageBusy:
            raise  # 冷却期间被挡下：什么都没发出，到点再来
        except Exception as exc:
            expired = _auth_refusal(exc)
            if expired is not None:
                raise expired from None
            if isinstance(exc, DirectoryMissing):
                # 暂存目录在网盘里被删了：清单指着一个不存在的目录，原地重试只会一直失败。转存还没发出，
                # 让内核丢掉这份清单、下次从准备开始（重新建暂存目录，新清单先落库再发送），不在这里新建目录
                raise TransferRejected(f'暂存目录已不在网盘里（{str(exc)[:80]}），下次重新准备转存',
                                       restage=True) from exc
            # 读不了暂存目录，转存还没发出：确定没有转存，按可重试的拒绝退避后再来（计入重试次数）。
            # 不能当成结果不明转人工：那样会一直复查一个什么都不会出现的空目录
            raise TransferRejected(f'发送前读不了暂存目录：{str(exc)[:120]}') from exc
        if not p.share_code:
            return self._cloud_receive_sync(client, manifest, staged, ctx.ns('storage'))
        # 独占目录非空时只能核验，绝不追加一份转存。
        if staged:
            return self._reconcile_sync(manifest)
        # check_response 检查业务状态；异常结果交给 reconcile，不能自动重发。
        try:
            recv = P115Share(client, p.share_code, p.receive_code).receive(
                [x['id'] for x in manifest['files']], manifest['staging_cid'])
        except RiskRefused as risk:
            # 请求到了 115、被风控拒绝，冷却已经开始：读不回暂存目录，确认不了什么都没转存。冷却结束后只读核验，
            # 暂存目录仍为空时据这条拒绝记录重发（见 _verify_sync）
            reason = f'115 以风控拒绝了转存（{risk.reason[:80]}）'
            _remember_refusal(manifest, reason, busy=True)
            raise TransferUncertain(f'{reason}，冷却结束后读回暂存目录再决定是否重发') from None
        except StorageBusy:
            raise  # 冷却期间被请求治理挡下：请求没有发出
        except Exception as exc:
            self._raise_refusal(client, ctx, manifest, exc)
        try:
            receipt = _await_landing(lambda: self._reconcile_sync(manifest), LANDING_WAIT)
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

    def _raise_refusal(self, client, ctx: PipelineContext, manifest: dict, exc: Exception) -> NoReturn:
        """转存请求抛出异常后据此决定怎么报（总是抛出）。登录失效：没登录的请求不会转存，抛 TransferRejected（Worker
        暂停存储）。115 明确拒绝：读回暂存目录仍为空时抛 TransferRejected（分享不可用时 permanent），已有文件落地时
        原样抛出；读回暂存目录失败（冷却、登录失效、超时、列不全等），或查分享状态被风控冷却、登录失效挡下时，记下拒绝
        并抛 TransferUncertain，保持 receiving，之后由 _verify_sync 读回再决定是否重发（已有文件落地时它清掉拒绝记录）。
        转存请求本身结果不明（超时、连接中断）时原样抛出，交给只读核验。"""
        p = ctx.parsed
        expired = _auth_refusal(exc)
        if expired is not None:
            raise expired from None
        refused = rejection(exc)
        if refused is None:
            raise exc
        reason = rejected(refused) or '115 拒绝了转存'
        try:
            landed = list_dir(client, manifest['staging_cid'])
        except Exception as error:
            # 115 已经明确拒绝，只是这次读不回暂存目录：记下拒绝，之后读回为空时据它重发，不会卡在待人工。
            # 登录失效时内核紧接着只读核验，同样读不了暂存目录，按鉴权失效暂停存储，重新登录后再核验
            _remember_refusal(manifest, reason)
            raise TransferUncertain(f'115 拒绝了转存（{reason}），读回暂存目录时失败：'
                                    f'{type(error).__name__}: {str(error)[:120]}') from None
        if landed:
            raise exc
        try:
            problem = share_problem(client, p.share_code, p.receive_code)
        except (StorageBusy, AuthExpired) as error:
            # 查不了分享状态，说不清是可以重试还是分享已不可用：不在这里猜，冷却结束或重新登录后读回再决定
            _remember_refusal(manifest, reason)
            raise TransferUncertain(f'115 拒绝了转存（{reason}），查询分享状态时 {error}') from None
        except Exception as error:  # 查不清分享状态：按可以重试的拒绝处理，不当作结果不明
            log.warning('转存被拒后查询分享状态失败，按可以重试处理：%s', error)
            problem = None
        raise TransferRejected(problem or reason, permanent=bool(problem)) from None

    def _cloud_receive_sync(self, client, manifest: dict, staged: list[dict], ns: dict) -> dict[str, Any]:
        """把电驴链接交给 115 云下载，下到独占暂存目录。115 已有这个文件时几秒内就到；
        没到时结果不明，交给 reconcile 只读核验（之后后台按云下载的进度复查）。"""
        if staged:
            return self._cloud_verify_sync(manifest)  # 独占目录非空：已经发过，只核验
        resp = self._cloud_add(client, manifest['files'], manifest['staging_cid'], ns)
        try:
            receipt = _await_landing(lambda: self._cloud_verify_sync(manifest, just_added=True), CLOUD_WAIT)
        except StorageBusy as busy:
            uncertain = TransferUncertain(f'云下载任务已添加，核验时 {busy}')
            uncertain.response = _response_text(resp)
            raise uncertain from None
        except TransferUncertain as uncertain:
            uncertain.response = _response_text(resp)
            raise
        receipt['received'] = resp
        return receipt

    def _cloud_add(self, client, files: list[dict], stage: int, ns: dict) -> dict:
        """批量添加云下载任务。同一个链接已有任务时（115 不会再下一份），已完成或失败的旧记录删掉再添加；
        还在下载的不动，按指数退避稍后重试（不消耗任务重试次数），累计超过 24h 转人工。
        一个都没加上时抛 TransferRejected（没有发生下载，可以安全地重新发送）。

        第一次添加已有链接被接受时，后面处理已有任务（查询、删除旧记录、重新添加）的任何失败都抛 TransferUncertain：
        已经有文件在往暂存目录下载，不能当作什么都没发生而回到发送前（StorageBusy、TransferRejected）。
        """
        def add(items):
            payload = {f'url[{i}]': f['url'] for i, f in enumerate(items)}
            return client.clouddownload_task_add_urls({**payload, 'wp_path_id': stage})

        try:
            # 被风控拒绝（RiskRefused）时同样原样抛出：一个都没加上，115 对同一链接不会再下一份，到点重发是安全的
            resp = add(files)
            results = cloud_results(resp, files)
        except Exception as exc:
            expired = _auth_refusal(exc)
            if expired is None:
                raise
            raise expired from None
        accepted = [f['name'] for f in files if results[f['id']].get('state')]
        existing = [f for f in files if int(results[f['id']].get('errcode') or 0) == CLOUD_EXISTS]
        if existing:
            try:
                tasks = cloud_tasks(client, {f['id'] for f in existing})
                busy = [f['name'] for f in existing
                        if f['id'] in tasks and 0 <= int(tasks[f['id']].get('status') or 0) < CLOUD_DONE]
                if busy:
                    if accepted:
                        # 另有链接本次已成功加入、下载已经发生：保留原语义转 TransferUncertain 走只读核验
                        raise TransferRejected(f'「{busy[0]}」已在 115 云下载里下载中，等它下完后自动重试')
                    self._raise_cloud_busy(ns, busy[0])  # 必定抛出 StorageBusy 或超窗的 permanent TransferRejected
                # 旧任务已完成/失败：脱离“别处下载中”状态，删掉记录再添加，并清掉退避计数
                ns.pop('cloud_busy', None)
                cloud_drop(client, [f['id'] for f in existing])
                retried = cloud_results(add(existing), existing)
            except Exception as exc:
                if accepted:
                    uncertain = TransferUncertain(
                        f'已有 {len(accepted)} 个链接加进云下载，处理其余已有任务时失败（{type(exc).__name__}: {exc}）')
                    uncertain.response = _response_text(resp)
                    raise uncertain from exc
                expired = _auth_refusal(exc)
                if expired is None:
                    raise
                raise expired from None
            results.update(retried)
            resp = {'first': resp, 'retried': retried}
        failed = {f['name']: results[f['id']] for f in files if not results[f['id']].get('state')}
        if len(failed) == len(files):
            first = next(iter(failed.values()))
            reason = rejected({**first, 'state': False}) or '115 没有接受云下载任务'
            raise TransferRejected(f'115 云下载没有接受：{reason}')
        ns.pop('cloud_busy', None)  # 本次已成功加入，退避状态不再需要
        return resp

    @staticmethod
    def _raise_cloud_busy(ns: dict, name: str) -> NoReturn:
        """同一链接在别处下载中：记录首次时间与连续次数，按 2/4/8…分钟（封顶 30 分钟）退避；超过 24h 转人工。

        抛 StorageBusy 时请求确定没有被本任务发出，Worker 延迟到点重领且不消耗重试次数；
        超窗抛 permanent TransferRejected，内核不再自动重试，留给用户在 115 确认后手动处理。
        """
        now = time.time()
        record = ns.get('cloud_busy') or {}
        since = float(record.get('since') or now)
        count = int(record.get('count') or 0) + 1
        if now - since > CLOUD_BUSY_WINDOW_SEC:
            ns.pop('cloud_busy', None)
            raise TransferRejected(
                f'「{name}」已在 115 云下载中超过 24 小时仍未完成，请到 115 确认后重试', permanent=True)
        ns['cloud_busy'] = {'since': since, 'count': count}
        delay = min(CLOUD_BUSY_BASE_SEC * 2 ** (count - 1), CLOUD_BUSY_MAX_SEC)
        raise StorageBusy(f'「{name}」已在 115 云下载里下载中，{int(delay)} 秒后自动重试', now + delay)

    def _cloud_verify_sync(self, manifest: dict, *, just_added: bool = False) -> dict[str, Any]:
        """只读核验电驴链接的转存：暂存目录里的文件与清单（文件名、大小）都对得上就通过；没到齐时看云下载任务——
        下载失败且一个都没到时抛 TransferRejected（permanent），任务不见了且一个都没到时可以重新发送，
        还在下载时抛 TransferUncertain 并写明进度。核验通过后删掉云下载里的任务记录（不删文件）。"""
        client = self._require_client()
        actual = self._staged(manifest)
        expected = manifest['files']
        try:
            landed = verified_files(expected, actual)
        except TransferUncertain as uncertain:
            # 只有空目录或严格匹配的部分文件（含仅外挂字幕先落地时的合法子集）才能按下载进度等待；
            # 名称、大小等不符时保留原始核验原因，不能误报成「还在下载」，更不能据任务消失判定可以重发。
            if actual and not (getattr(uncertain, 'valid_subset', False) or getattr(uncertain, 'partial', None)):
                raise
            names = {x['name'] for x in actual}
            missing = [f for f in expected if f['name'] not in names]
            if not missing:
                raise
            tasks = cloud_tasks(client, {f['id'] for f in missing})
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
            error.valid_subset = getattr(uncertain, 'valid_subset', False)
            error.partial = getattr(uncertain, 'partial', None)
            raise error from None
        try:
            cloud_drop(client, [f['id'] for f in expected])
        except Exception as exc:  # 记录删不掉不影响已入库的文件
            log.warning('删除云下载任务记录失败：%s', exc)
        return self._receipt(manifest, landed, via='cloud_download')

    def _reconcile_sync(self, manifest: dict) -> dict[str, Any]:
        return self._full_receipt(manifest, self._staged(manifest))

    @staticmethod
    def _collect_share_videos(share_fs, root: int = 0, max_depth: int = 3) -> list[dict]:
        return collect_share_media(share_fs, root=root, max_depth=max_depth)[0]
