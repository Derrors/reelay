"""115 云下载（电驴链接）任务查询、清理与结果解析。"""
from __future__ import annotations

CLOUD_WAIT = 60.0      # 加任务后等多久看文件到没到（115 已有这个文件时几秒内就到）
CLOUD_EXISTS = 10008   # 云下载里已有同一个链接的任务：115 不会再下一份，文件也不会放进新目录
CLOUD_DONE = 2         # 任务状态：已完成；小于 0 为失败，其余为等待或下载中
CLOUD_PAGES = 10       # 找任务时最多翻几页


def _cloud_tasks(client, hashes: set[str]) -> dict[str, dict]:
    """115 云下载里这些链接（按哈希）的任务。"""
    found: dict[str, dict] = {}
    for page in range(1, CLOUD_PAGES + 1):
        resp = client.clouddownload_task_list({'page': page})
        tasks = resp.get('tasks') or []
        for task in tasks:
            digest = str(task.get('info_hash') or '').lower()
            if digest in hashes:
                found[digest] = task
        if not tasks or found.keys() >= hashes or page >= int(resp.get('page_count') or 1):
            break
    return found


def _cloud_drop(client, hashes: list[str]) -> None:
    """删掉云下载里的任务记录，不删已下载的文件（flag=0）。同一个链接的旧记录在，就没法再下一份。"""
    if hashes:
        client.clouddownload_task_del({**{f'hash[{i}]': h for i, h in enumerate(hashes)}, 'flag': 0})


def _cloud_results(resp: dict, files: list[dict]) -> dict[str, dict]:
    """批量添加的回应 → 每个链接（按哈希）的结果；回应里没有逐条结果时按整体结果算。"""
    data = resp.get('data') if isinstance(resp.get('data'), dict) else resp
    results = data.get('result') if isinstance(data.get('result'), list) else None
    if results is None:
        return {f['id']: data for f in files}
    out = {str(r.get('info_hash') or '').lower(): r for r in results if isinstance(r, dict)}
    by_url = {r.get('url'): r for r in results if isinstance(r, dict)}
    return {f['id']: out.get(f['id']) or by_url.get(f['url']) or {'state': False, 'error_msg': '115 没有返回结果'}
            for f in files}
