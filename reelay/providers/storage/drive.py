"""115 网盘底层只读列举（目录、分享）、分享状态查询、建目录、目录浏览器与整理用 Drive 适配。"""
from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from .auth115.errors import (
    OPEN_AUTH_CODES,
    cooldown_text,
    exception_chain,
    failed,
    http_status,
    is_auth_error,
    raise_if_expired,
    rejected,
    rejection,
    response_message,
)
from .auth115.writes import MkdirUnresolved
from ...core.contracts import StorageBrowseError, StorageBusy
from ...core.io import wait_cancel
from .selection import SHARE_GONE, drive_entry

# 列目录（webapi /files）：单页上限、单次请求超时、超时最多试几次。
DIR_PAGE_SIZE = 1150
DIR_TIMEOUT = 30
DIR_ATTEMPTS = 3
# 列分享（webapi /share/snap）的单页上限：115 可能把一页截得更短，按它回报的总数翻页并核对是否列全。
SHARE_PAGE_SIZE = 1000
SHARE_ROOT_LIMIT = 20  # 查询分享状态时顺带列出的根目录项数


class DirectoryMissing(FileNotFoundError):
    """要列的 115 目录已不存在（被移走、删除，或这个 ID 不是目录）。"""


class ListingIncomplete(RuntimeError):
    """目录或分享没能列全（115 没回报总数、翻页期间总数变了、拿到的条目数与总数对不上）：不能据此选集、核验或判断不存在。"""


def _int_or_none(value: Any) -> int | None:
    if type(value) is int:
        return value
    return int(value) if isinstance(value, str) and value.isdecimal() else None


def _dir_item(raw: dict, cid: int) -> dict[str, Any]:
    """webapi 目录项 → 统一结构。文件有 fid（cid 是所在目录）；目录没有 fid，cid 是它自己、pid 是所在目录。"""
    name = str(raw.get('n') or '')
    if raw.get('fid'):
        item: dict[str, Any] = {
            'id': int(raw['fid']), 'parent_id': int(raw.get('cid') or cid), 'name': name, 'is_dir': False,
            'size': _int_or_none(raw.get('s')), 'sha1': raw.get('sha') or None,
        }
        vdi = _int_or_none(raw.get('vdi'))
        if vdi is not None:
            item['vdi'] = vdi
        return item
    return {'id': int(raw['cid']), 'parent_id': int(raw.get('pid') or cid), 'name': name, 'is_dir': True,
            'size': None, 'sha1': None}


def _is_timeout(exc: BaseException) -> bool:
    """请求超时（含 urllib3 把 ReadTimeoutError 包在 MaxRetryError 里、或以它为起因再抛出的情况）。"""
    return any('Timeout' in kind.__name__ for e in exception_chain(exc) for kind in type(e).__mro__)


def _fetch(method, payload: Any) -> dict:
    """发一次只读列举请求并检查业务状态；超时最多试 DIR_ATTEMPTS 次，其余错误（包括 StorageBusy）直接抛出。

    两次尝试之间短暂退避（可被停机取消），避免网络持续故障时连续猛打；urllib3 库内重试已在托管客户端关闭，
    这里是唯一的重试层。
    """
    from p115client import check_response
    attempt = 1
    while True:
        try:
            return check_response(method(payload, timeout=DIR_TIMEOUT))
        except Exception as exc:
            if attempt >= DIR_ATTEMPTS or not _is_timeout(exc):
                raise
            if wait_cancel(float(attempt)):  # 停机取消：不再重试，立即把取消交回上层
                raise
            attempt += 1


def list_dir(client, cid: int) -> list[dict[str, Any]]:
    """逐页只读列出 115 目录，返回 id / name / is_dir / size / sha1 / parent_id（ID 为 int），按 ID 去重。

    不用 SDK 的 ``P115FileSystem.iterdir``，它有三个问题：
    - 目录不存在时，SDK 把这个错误当成可以重试的，于是一直重试、永不返回；
    - 它会多线程预取后面的页。请求超过末尾时，115 会退回第一页，于是同一个文件被算两次；
    - 风控冷却抛出的 StorageBusy 也被 SDK 当成可以重试的。
    115 对不存在的目录不报错，而是返回根目录的列表，所以这里要核对返回的 cid。
    列不全时（115 没回报总数、翻页期间总数变了、提前给了空页或退回第一页、去重后的条数与总数对不上）抛 ListingIncomplete，不返回半份列表：
    调用方据列表判断文件到没到、目录还在不在，半份列表会让它得出错误的结论。
    """
    cid = int(cid)
    entries: list[dict[str, Any]] = []
    seen: set[int] = set()
    offset = 0
    total: int | None = None
    while True:
        resp = _fetch(client.fs_files, {'cid': cid, 'offset': offset, 'limit': DIR_PAGE_SIZE, 'show_dir': 1, 'asc': 1,
                                        'o': 'user_ptime', 'fc_mix': 1, 'cur': 1, 'record_open_time': 0})
        if _int_or_none(resp.get('cid')) != cid:
            raise DirectoryMissing(f'115 目录 {cid} 不存在（可能已被移走或删除）')
        count = _int_or_none(resp.get('count'))
        if count is None:
            raise ListingIncomplete(f'115 没有回报目录 {cid} 的条目总数，不能确认列全')
        if total is not None and count != total:
            raise ListingIncomplete(f'列目录 {cid} 期间条目总数从 {total} 变成了 {count}，请稍后重试')
        total = count
        if _int_or_none(resp.get('offset')) != offset:
            # 115 只在请求超过末尾时退回第一页；按总数翻页不会越过末尾，到这里说明列表不可信
            raise ListingIncomplete(f'列目录 {cid} 时第 {offset} 项之后 115 退回了第一页，不能确认列全')
        data = [x for x in resp.get('data') or [] if isinstance(x, dict)]
        for raw in data:
            entry = _dir_item(raw, cid)
            if entry['id'] not in seen:
                seen.add(entry['id'])
                entries.append(entry)
        offset += len(data)
        if offset >= count:
            if len(entries) != count:
                # 翻页期间一个删一个增，总数不变、条目却挪了位：有的被列了两次，有的一次也没列到
                raise ListingIncomplete(f'目录 {cid} 列出 {len(entries)}/{count} 项（翻页期间有增删），不能确认列全')
            return entries
        if not data:
            raise ListingIncomplete(f'目录 {cid} 只列出 {offset}/{count} 项，115 就不再返回条目，不能确认列全')


def list_share(client, share_code: str, receive_code: str, cid: int = 0) -> list[dict[str, Any]]:
    """逐页只读列出分享里的一个目录，返回与 list_dir 相同结构的条目（ID 为 int），并核对列全了。

    不用 SDK 的 ``share_iterdir``：它按「这一页回报的总数与上一页相同」判断结束、默认一页 1 万条，
    115 把一页截短时会悄悄少列，后面的核验拿着不全的清单比对，会把不完整的转存当成成功。
    这里按实际拿到的条数翻页，最后拿到的条目数必须等于 115 回报的总数，否则抛 ListingIncomplete。
    """
    cid = int(cid)
    entries: list[dict[str, Any]] = []
    seen: set[int] = set()
    total: int | None = None
    while total is None or len(entries) < total:
        payload = {'share_code': share_code, 'receive_code': receive_code, 'cid': cid, 'offset': len(entries),
                   'limit': SHARE_PAGE_SIZE, 'asc': 1, 'o': 'user_ptime'}
        data = _fetch(client.share_snap, payload).get('data') or {}
        count = _int_or_none(data.get('count'))
        if count is None:
            raise ListingIncomplete(f'115 没有回报分享目录 {cid} 的条目总数，不能确认列全')
        if total is not None and count != total:
            raise ListingIncomplete(f'列分享目录 {cid} 期间条目总数从 {total} 变成了 {count}，请稍后重试')
        total = count
        fresh = 0
        for raw in data.get('list') or []:
            if isinstance(raw, dict):
                entry = _dir_item(raw, cid)
                if entry['id'] not in seen:
                    seen.add(entry['id'])
                    entries.append(entry)
                    fresh += 1
        if not fresh:
            break  # 这一页没有新条目：再翻也不会有，下面按总数判断是否列全
    if len(entries) != total:
        raise ListingIncomplete(f'分享目录 {cid} 只列出 {len(entries)}/{total} 项，不能确认分享内容完整')
    return entries


def share_check(client, share_code: str, receive_code: str | None) -> tuple[str | None, list[dict], bool]:
    """（不可用的原因或 None, 分享根目录的条目, 根目录是否列全）。同一次请求顺带列出根目录前 20 项，不多调 115。

    条目是 ``{name, size, vdi}``：size 是文件大小，vdi 是 115 识别的视频清晰度（见 selection.VDI_RESOLUTION），没有时为 None。
    只有 115 明确说分享本身不可用（过期、取消、违规、访问码错误等）时才返回原因。登录失效抛 AuthExpired、风控抛
    StorageBusy，其他说不清原因的失败抛 RuntimeError：调用方据「分享不可用」判定转存永久失败、不再核验，误判会丢掉
    已持久化的转存清单。
    """
    try:
        resp = client.share_snap({'share_code': share_code, 'receive_code': receive_code or '', 'cid': 0,
                                  'limit': SHARE_ROOT_LIMIT})
    except Exception as exc:
        resp = rejection(exc)
        if resp is None:
            raise
    if not isinstance(resp, Mapping):
        raise RuntimeError(f'115 分享状态回应格式异常：{str(resp)[:120]}')
    if failed(resp):
        raise_if_expired(resp)
        message = response_message(resp)
        if not any(word in message for word in SHARE_GONE):
            raise RuntimeError(f'查询分享状态失败：{rejected(resp)}')
        return message[:100], [], False
    data = resp.get('data') or {}
    info = data.get('shareinfo') or {}
    if info.get('forbid_reason'):
        return str(info['forbid_reason'])[:100], [], False
    expire = str(info.get('expire_time') or '')
    if expire.isdigit() and 0 < int(expire) < time.time():
        return '链接已过期', [], False
    listed = [item for item in data.get('list') or [] if isinstance(item, dict)]
    entries = []
    for item in listed:
        name = str(item.get('n') or item.get('name') or '')
        if not name:
            continue
        entry: dict[str, Any] = {
            'name': name,
            'size': item.get('s') if type(item.get('s')) is int else None,
            'vdi': item.get('vdi') if type(item.get('vdi')) is int else None,
        }
        if item.get('is_dir') or item.get('is_directory') or (not item.get('fid') and item.get('cid') is not None):
            entry['is_dir'] = True
        entries.append(entry)
    return None, entries, len(listed) < SHARE_ROOT_LIMIT


def share_problem(client, share_code: str, receive_code: str | None) -> str | None:
    """分享不可用时返回 115 给出的原因（如「链接已过期」），可用返回 None。只读，一次请求；失败的分类见 share_check。

    列出分享内容不能说明分享可用：过期的分享仍能列出文件，转存时才被拒绝。
    """
    return share_check(client, share_code, receive_code)[0]


class P115Share:
    """一个 115 分享：只读列目录（``iterdir``，供 describe_share 与选集）与转存（``receive``），都走 cookie 客户端。"""

    def __init__(self, client, share_code: str, receive_code: str | None) -> None:
        self._client = client
        self.share_code = share_code
        # 链接没带访问码：免访问码的分享，按空访问码访问（与 share_check 一致）。需要访问码的分享 115 会明确拒绝。
        self.receive_code = receive_code or ''

    def iterdir(self, cid: int = 0) -> list[dict[str, Any]]:
        """列全时返回条目，列不全时抛 ListingIncomplete（见 list_share）。"""
        return list_share(self._client, self.share_code, self.receive_code, cid)

    def receive(self, ids: list, to_pid: int) -> dict:
        """把分享里的这些文件转存到 to_pid；115 明确拒绝时 check_response 抛出带回应的异常。"""
        from p115client import check_response
        return check_response(self._client.share_receive({
            'share_code': self.share_code, 'receive_code': self.receive_code,
            'file_id': ','.join(map(str, ids)), 'cid': int(to_pid)}))


def make_dir(auth, client, parent: int, name: str) -> int:
    """在 parent 下建名为 name 的目录并返回 ID（一定是 parent 下的子目录，不会是根目录 0 或 parent 本身）。

    凭证中心最多发出一次建目录请求；拿不准 ID（结果不明、回应里的 ID 不可用，或 115 说同名目录已存在）时读回父目录
    按名字找（115 不允许同名目录），恰好一个就用它，否则报错，绝不再发第二次。父目录已不存在时抛 FileNotFoundError。
    """
    parent = int(parent)
    try:
        return int(auth.mkdir(parent, name)['id'])
    except MkdirUnresolved as unresolved:
        found = [x['id'] for x in list_dir(client, parent)
                 if x['is_dir'] and x['name'] == name and x['id'] not in (0, parent)]
        if len(found) == 1:
            return found[0]
        raise RuntimeError(f'{unresolved}；读回父目录{"有多个" if found else "没有找到"}同名目录，请稍后核验') from None


class P115Drive:
    """整理用的 115 网盘接口：读走 cookie 客户端，写走凭证中心的混合鉴权。所有 ID 都是 int。

    要操作的目录或文件已不存在时抛 FileNotFoundError（列目录是 DirectoryMissing，写请求是 WriteTargetMissing）。
    """

    def __init__(self, client, auth, fs) -> None:
        self._client = client
        self._fs = fs  # 同一个 cookie 客户端的 P115FileSystem（P115Storage 按客户端缓存）
        self._auth = auth

    def iterdir(self, cid: int) -> list[dict]:
        """目录不存在时抛 DirectoryMissing。"""
        return list_dir(self._client, cid)

    def get_attr(self, fid: int) -> dict:
        return drive_entry(self._fs.get_attr(int(fid), refresh=True))

    def mkdir(self, parent: int, name: str) -> int:
        return make_dir(self._auth, self._client, parent, name)

    def rename(self, fid: int, name: str) -> None:
        self._auth.rename(int(fid), name)

    def move(self, fid: int, cid: int) -> None:
        self._auth.move(int(fid), int(cid))

    def move_many(self, fids: list[int], cid: int) -> None:
        self._auth.move_many([int(x) for x in fids], int(cid))

    def delete(self, ids: list[int]) -> None:
        self._auth.delete([int(x) for x in ids])


def _node_id(node: Any) -> str | None:
    if not isinstance(node, Mapping):
        return None
    value = node.get('cid', node.get('file_id', node.get('id')))
    return None if value is None else str(value)


def _browse_listing(result: dict, cid: str, offset: int, limit: int, mode: str) -> dict:
    """目录列表回应 → 管理台的子目录列表与面包屑；目录不存在、回应格式不对时抛 StorageBrowseError。"""
    data = result.get('data')
    path = result.get('path') or []
    if not isinstance(data, list) or not isinstance(path, list):
        raise StorageBrowseError('invalid_response', '115 返回的目录数据格式异常，请稍后重试。', 502)
    # 115 对不存在的目录不报错，而是返回根目录：列出的目录（路径的最后一节、回应的 cid）必须就是要列的目录
    listed = [i for i in (_node_id(path[-1]) if path else None, _node_id(result)) if i is not None]
    if any(i != cid for i in listed) or (cid != '0' and not listed):
        raise StorageBrowseError('directory_missing', '目标目录不存在或无权访问，未回退到根目录。', 404)
    breadcrumbs = []
    for node in path:
        node_id = _node_id(node)
        if node_id is None or not node_id.isascii() or not node_id.isdecimal():
            continue
        node_name = node.get('name', node.get('file_name', node.get('n')))
        breadcrumbs.append({'id': node_id, 'name': str(node_name or ('根目录' if node_id == '0' else ''))})
    if cid == '0' and not breadcrumbs:
        breadcrumbs = [{'id': '0', 'name': '根目录'}]
    items = []
    for item in data:
        if not isinstance(item, Mapping):
            continue
        # web 列表：目录没有 fid，cid 是目录 ID。开放接口列表：fid / fn / fc（fc=0 是目录）；
        # 另一种写法 file_id / file_name / file_category 也认。
        if 'fc' in item:
            is_dir = str(item['fc']) == '0'
            fid, name = item.get('fid'), item.get('fn')
            pid = item.get('pid', cid)
        elif 'file_category' in item:
            is_dir = str(item['file_category']) == '0'
            fid, name = item.get('file_id'), item.get('file_name')
            pid = item.get('parent_id', cid)
        else:
            is_dir = not item.get('fid')
            fid, name = item.get('cid'), item.get('n')
            pid = item.get('pid', cid)
        if is_dir:
            if fid is None or not str(fid).isascii() or not str(fid).isdecimal():
                raise StorageBrowseError('invalid_response', '115 返回了无效的目录 ID。', 502)
            items.append({'id': str(fid), 'name': str(name or ''), 'pid': str(pid)})
    end = offset + len(data)
    count = _int_or_none(result.get('count'))
    if count is not None:
        next_offset = end if data and end < count else None
    else:  # 115 没回报总数：这一页满了就可能还有下一页
        next_offset = end if data and len(data) >= limit else None
    return {'items': sorted(items, key=lambda x: x['name']), 'cid': cid, 'path': breadcrumbs,
            'next_offset': next_offset, 'total_entries': count if count is not None else end, 'via': mode}


def _browse_failure(exc: Exception) -> StorageBrowseError:
    status = http_status(exc)
    if is_auth_error(exc, OPEN_AUTH_CODES):  # cookie 与 OAuth 两种失效都算
        return StorageBrowseError('credentials_expired', '115 登录已失效，请在「设置 → 115 网盘」重新扫码。', 409)
    if status in (403, 405, 429):
        return StorageBrowseError(
            'upstream_restricted',
            f'115 拒绝了请求（HTTP {status}），不是空目录。请稍后重试，或在「设置 → 115 网盘」检查登录；不会自动重试绕过限制。')
    if _is_timeout(exc) or 'timed out' in str(exc).lower():
        return StorageBrowseError('upstream_timeout', '115 目录查询超时，请稍后重试。', 504)
    return StorageBrowseError('upstream_unavailable', '115 目录服务暂不可用，请检查网络与登录后重试。', 502)


def browse_dirs(credentials, cid: str, offset: int = 0, limit: int = 100) -> dict:
    """只读列出 cid 下的子目录：保留长 ID、显式分页，错误不伪装成空目录。

    有 OAuth 时先走开放平台；它不可用（令牌过期、刷新失败、请求失败）而 cookie 可用时改走 cookie——只读请求重发是安全的。
    """
    # 冷却中不建客户端、不发请求（请求本来也会被请求治理挡下，说明文字相同）
    cooling = credentials.cooldown() if hasattr(credentials, 'cooldown') else None
    if cooling:
        raise StorageBrowseError('upstream_restricted', cooldown_text(*cooling), 503)
    from p115client import check_response
    payload = {'cid': cid, 'offset': offset, 'limit': limit, 'cur': 1, 'show_dir': 1, 'record_open_time': 0}
    routes = [('oauth', credentials.open_client, 'fs_files_open')] if credentials.has_oauth else []
    routes.append(('cookie', credentials.cookie_client, 'fs_files'))
    failure: Exception | None = None
    for mode, make_client, method in routes:
        try:
            client = make_client()
            if client is None:
                continue
            result = check_response(getattr(client, method)(dict(payload), timeout=15))
        except StorageBusy as exc:
            raise StorageBrowseError('upstream_restricted', str(exc), 503) from exc
        except Exception as exc:  # OAuth 失败时改走 cookie，最后按最近一次失败报错
            failure = exc
            continue
        return _browse_listing(result, cid, offset, limit, mode)
    if failure is None:
        raise StorageBrowseError('credentials_missing', '尚未配置 115 凭证，请在「设置 → 115 网盘」扫码登录。', 409)
    raise _browse_failure(failure) from failure
