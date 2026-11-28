"""115 网盘底层目录列举、目录浏览器与整理用 Drive 适配。"""
from __future__ import annotations

import sys
import time
from typing import Any
from urllib.error import HTTPError

from ...core.auth115 import AUTH_ERRNOS, OPEN_AUTH_CODES, is_auth_error
from ...core.contracts import StorageBrowseError, StorageBusy
from .selection import drive_entry

# 列目录（webapi /files）：单页上限、单次请求超时、超时最多试几次。
DIR_PAGE_SIZE = 1150
DIR_TIMEOUT = 30
DIR_ATTEMPTS = 3


class DirectoryMissing(FileNotFoundError):
    """要列的 115 目录已不存在（被移走、删除，或这个 ID 不是目录）。"""


def _int_or_none(value: Any) -> int | None:
    if type(value) is int:
        return value
    return int(value) if isinstance(value, str) and value.isdecimal() else None


def _dir_item(raw: dict, cid: int) -> dict[str, Any]:
    """webapi 目录项 → 统一结构。文件有 fid（cid 是所在目录）；目录没有 fid，cid 是它自己、pid 是所在目录。"""
    name = str(raw.get('n') or '')
    if raw.get('fid'):
        return {'id': int(raw['fid']), 'parent_id': int(raw.get('cid') or cid), 'name': name, 'is_dir': False,
                'size': _int_or_none(raw.get('s')), 'sha1': raw.get('sha') or None}
    return {'id': int(raw['cid']), 'parent_id': int(raw.get('pid') or cid), 'name': name, 'is_dir': True,
            'size': None, 'sha1': None}


def _is_timeout(exc: BaseException) -> bool:
    return any('Timeout' in kind.__name__ for kind in type(exc).__mro__)


def list_dir(client, cid: int) -> list[dict[str, Any]]:
    """逐页只读列出 115 目录，返回 id / name / is_dir / size / sha1 / parent_id（ID 为 int），按 ID 去重。

    不用 SDK 的 ``P115FileSystem.iterdir``，它有三个问题：
    - 目录不存在时，SDK 把这个错误当成可以重试的，于是一直重试、永不返回；
    - 它会多线程预取后面的页。请求超过末尾时，115 会退回第一页，于是同一个文件被算两次；
    - 风控冷却抛出的 StorageBusy 也被 SDK 当成可以重试的。
    115 对不存在的目录不报错，而是返回根目录的列表，所以这里要核对返回的 cid。
    超时最多重试 DIR_ATTEMPTS 次，其余错误（包括 StorageBusy）直接抛出。
    """
    from p115client import check_response
    pkg = sys.modules[__package__]
    page_size = getattr(pkg, 'DIR_PAGE_SIZE', DIR_PAGE_SIZE)
    cid = int(cid)
    entries: list[dict[str, Any]] = []
    seen: set[int] = set()
    offset = 0
    while True:
        payload = {'cid': cid, 'offset': offset, 'limit': page_size, 'show_dir': 1, 'asc': 1,
                   'o': 'user_ptime', 'fc_mix': 1, 'cur': 1, 'record_open_time': 0}
        for attempt in range(1, DIR_ATTEMPTS + 1):
            try:
                resp = check_response(client.fs_files(payload, timeout=DIR_TIMEOUT))
                break
            except Exception as exc:
                if attempt == DIR_ATTEMPTS or not _is_timeout(exc):
                    raise
        if _int_or_none(resp.get('cid')) != cid:
            raise DirectoryMissing(f'115 目录 {cid} 不存在（可能已被移走或删除）')
        if _int_or_none(resp.get('offset')) != offset:
            break  # 已超过末尾：115 退回了第一页
        data = [x for x in resp.get('data') or [] if isinstance(x, dict)]
        for raw in data:
            entry = _dir_item(raw, cid)
            if entry['id'] not in seen:
                seen.add(entry['id'])
                entries.append(entry)
        offset += len(data)
        if not data or offset >= (_int_or_none(resp.get('count')) or 0):
            break
    return entries


class P115Drive:
    """整理用的 115 网盘接口：读走 cookie 客户端，写走凭证中心的混合鉴权。所有 ID 都是 int。"""

    def __init__(self, client, auth) -> None:
        from p115client import P115FileSystem
        self._client = client
        self._fs = P115FileSystem(client)
        self._auth = auth

    def iterdir(self, cid: int) -> list[dict]:
        """目录不存在时抛 DirectoryMissing。"""
        return list_dir(self._client, cid)

    def get_attr(self, fid: int) -> dict:
        return drive_entry(self._fs.get_attr(int(fid), refresh=True))

    def mkdir(self, parent: int, name: str) -> int:
        return int(self._auth.mkdir(int(parent), name)['id'])

    def rename(self, fid: int, name: str) -> None:
        self._auth.rename(int(fid), name)

    def move(self, fid: int, cid: int) -> None:
        self._auth.move(int(fid), int(cid))

    def delete(self, ids: list[int]) -> None:
        self._auth.delete([int(x) for x in ids])


def browse_dirs(credentials, cid: str, offset: int = 0, limit: int = 100) -> dict:
    """只读列出 cid 下的子目录：保留长 ID、显式分页，错误不伪装成空目录。"""
    cooling = credentials.cooldown() if hasattr(credentials, 'cooldown') else None
    if cooling:
        until, reason = cooling
        minutes = max(1, round((until - time.time()) / 60))
        raise StorageBrowseError(
            'upstream_restricted',
            f'115 触发风控，冷却中，约 {minutes} 分钟后恢复（{reason[:60]}）',
            503,
        )
    from p115client import check_response
    mode = 'oauth' if credentials.has_oauth else 'cookie'
    try:
        client = credentials.open_client() if mode == 'oauth' else credentials.cookie_client()
        if client is None:
            raise StorageBrowseError('credentials_missing', '尚未配置 115 凭证，请在「设置 → 115 网盘」扫码登录。', 409)
        method = client.fs_files_open if mode == 'oauth' else client.fs_files
        result = check_response(method({'cid': cid, 'offset': offset, 'limit': limit,
                                        'cur': 1, 'show_dir': 1, 'record_open_time': 0}, timeout=15))
        data = result.get('data')
        if not isinstance(data, list):
            raise StorageBrowseError('invalid_response', '115 返回的目录数据格式异常，请稍后重试。', 502)
        path = result.get('path') or []
        if path and str(path[-1].get('cid', path[-1].get('file_id', path[-1].get('id', cid)))) != cid:
            raise StorageBrowseError('directory_missing', '目标目录不存在或无权访问，未回退到根目录。', 404)
        breadcrumbs = []
        for node in path:
            node_id = node.get('cid', node.get('file_id', node.get('id')))
            if node_id is None or not str(node_id).isascii() or not str(node_id).isdecimal():
                continue
            node_name = node.get('name', node.get('file_name', node.get('n')))
            breadcrumbs.append({'id': str(node_id), 'name': str(node_name or ('根目录' if str(node_id) == '0' else ''))})
        if cid == '0' and not breadcrumbs:
            breadcrumbs = [{'id': '0', 'name': '根目录'}]
        items = []
        for item in data:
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
        total = int(result.get('count', offset + len(data)))
        next_offset = offset + len(data) if offset + len(data) < total and data else None
        return {'items': sorted(items, key=lambda x: x['name']), 'cid': cid, 'path': breadcrumbs,
                'next_offset': next_offset, 'total_entries': total, 'via': mode}
    except StorageBrowseError:
        raise
    except StorageBusy as exc:
        raise StorageBrowseError('upstream_restricted', str(exc), 503) from exc
    except Exception as exc:
        msg = str(exc)
        status = getattr(exc, 'code', None) if isinstance(exc, HTTPError) else getattr(
            getattr(exc, 'response', None), 'status_code', None)
        if is_auth_error(msg, AUTH_ERRNOS | OPEN_AUTH_CODES):
            raise StorageBrowseError('credentials_expired', '115 登录已失效，请在「设置 → 115 网盘」重新扫码。', 409) from exc
        if status in (403, 405, 429):
            raise StorageBrowseError(
                'upstream_restricted',
                f'115 拒绝了请求（HTTP {status}），不是空目录。请稍后重试，或在「设置 → 115 网盘」检查登录；不会自动重试绕过限制。'
            ) from exc
        if isinstance(exc, TimeoutError) or 'timed out' in msg.lower():
            raise StorageBrowseError('upstream_timeout', '115 目录查询超时，请稍后重试。', 504) from exc
        raise StorageBrowseError('upstream_unavailable', '115 目录服务暂不可用，请检查网络与登录后重试。', 502) from exc
