"""115 云下载（电驴链接）任务查询、清理与结果解析。"""
from __future__ import annotations

from .auth115.errors import failed, raise_if_expired, rejected
from .drive import ListingIncomplete

CLOUD_EXISTS = 10008   # 云下载里已有同一个链接的任务：115 不会再下一份，文件也不会放进新目录
CLOUD_DONE = 2         # 任务状态：已完成；小于 0 为失败，其余为等待或下载中
CLOUD_PAGES = 10       # 找任务时最多翻几页


def _checked(resp, what: str) -> dict:
    """云下载接口的回应：失败时抛出（登录失效 AuthExpired，其余 RuntimeError；风控由请求治理抛 StorageBusy），
    不能把失败的回应读成「没有任务」——调用方据此判断任务不见了、可以重新发送。"""
    if not isinstance(resp, dict):
        raise RuntimeError(f'{what}失败：115 回应格式异常（{str(resp)[:120]}）')
    if failed(resp):
        raise_if_expired(resp)
        raise RuntimeError(f'{what}失败：{rejected(resp)}')
    return resp


def cloud_tasks(client, hashes: set[str]) -> dict[str, dict]:
    """115 云下载里这些链接（按哈希）的任务。查询失败时抛出，不返回不全的结果。

    翻到服务端声明的末页或空页仍未找全时，未命中的哈希确实不存在，正常返回（调用方据此判断
    “任务不见了”）；但翻满 CLOUD_PAGES 仍未找全、且服务端可能还有更多页时，抛 ListingIncomplete——
    此时不能把没找到当成“不存在”，否则会误删仍在下载的任务记录或误判需要重新发送。
    """
    found: dict[str, dict] = {}
    for page in range(1, CLOUD_PAGES + 1):
        resp = _checked(client.clouddownload_task_list({'page': page}), '查询 115 云下载任务')
        tasks = resp.get('tasks') or []
        for task in tasks:
            digest = str(task.get('info_hash') or '').lower()
            if digest in hashes:
                found[digest] = task
        if found.keys() >= hashes:
            return found
        if not tasks:
            return found  # 空页：后面没有任务了
        # 只有服务端明确回报了正整数总页数且已到末页，才能断定“未命中即不存在”。
        # page_count 缺失/非法时不能默认成 1（否则第一页就把可能在后续页的任务判成不存在）：继续翻，
        # 靠下一个空页或 CLOUD_PAGES 上限收尾。
        try:
            page_count = int(resp.get('page_count'))
        except (TypeError, ValueError):
            page_count = 0
        if page_count > 0 and page >= page_count:
            return found  # 已到服务端声明的末页：结果完整，未命中即不存在
    if found.keys() < hashes:
        raise ListingIncomplete(
            f'云下载任务超过 {CLOUD_PAGES} 页仍未找全（可能还有更多页），不能据此判断任务不存在或删除')
    return found


def cloud_drop(client, hashes: list[str]) -> None:
    """删掉云下载里的任务记录，不删已下载的文件（flag=0）。同一个链接的旧记录在，就没法再下一份。失败时抛出。"""
    if hashes:
        _checked(client.clouddownload_task_del({**{f'hash[{i}]': h for i, h in enumerate(hashes)}, 'flag': 0}),
                 '删除 115 云下载任务记录')


def cloud_results(resp: dict, files: list[dict]) -> dict[str, dict]:
    """批量添加的回应 → 每个链接（按哈希）的结果；回应里没有逐条结果时按整体结果算。

    整体回应是登录失效时抛 AuthExpired，不当作 115 拒绝了这些链接（风控由请求治理抛 StorageBusy，到不了这里）。
    """
    raise_if_expired(resp)
    data = resp.get('data') if isinstance(resp.get('data'), dict) else resp
    results = data.get('result') if isinstance(data.get('result'), list) else None
    if results is None:
        return {f['id']: data for f in files}
    out = {str(r.get('info_hash') or '').lower(): r for r in results if isinstance(r, dict)}
    by_url = {r.get('url'): r for r in results if isinstance(r, dict)}
    return {f['id']: out.get(f['id']) or by_url.get(f['url']) or {'state': False, 'error_msg': '115 没有返回结果'}
            for f in files}
