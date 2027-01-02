"""115 混合写操作：优先 OAuth 开放平台接口，确定未发出时才安全回退 Cookie webapi。"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Callable

from ....core.contracts import StorageBusy
from .errors import (
    NO_COOKIE,
    OPEN_FALLBACK_CODES,
    failed,
    is_auth_error,
    is_missing,
    not_sent,
    rejected,
    rejection,
    response_codes,
    response_message,
    still_busy,
)

log = logging.getLogger("reelay.115auth")

DIR_EXISTS = 20004  # 115 的「该目录名称已存在」：同一目录下不允许同名目录
_ID_KEYS = ("file_id", "cid", "id", "category_id")  # 建目录回应里新目录 ID 可能在的字段
MOVE_BATCH_SIZE = 1000  # 单次批量移动上限，避免 HTTP 请求体过大（115 接口上限 5 万）


class WriteRejected(RuntimeError):
    """115 明确拒绝了写请求（回应 state 为假）：请求没有执行。``response`` 是 115 的回应。"""

    def __init__(self, what: str, reason: str, response: Any) -> None:
        super().__init__(f"115 拒绝{what}：{reason}")
        self.response = response


class WriteTargetMissing(WriteRejected, FileNotFoundError):
    """115 拒绝写请求，因为要操作的文件或目录（含父目录、目标目录）已不存在：请求没有执行。

    是 FileNotFoundError，与 ``library()`` 的契约一致：整理据此重新找或建目录后再试。
    """


class NoWriteCredentials(RuntimeError):
    """OAuth 不可用，也没有 cookie：写请求没有发出。"""


class MkdirUnresolved(RuntimeError):
    """建目录请求已经发出，却拿不到新目录的 ID（回应里没有、给出的 ID 对不上、响应中断，或 115 说同名目录已存在）。

    调用方要读回父目录按名字找（见 ``drive.make_dir``），绝不能再发一次建目录请求，否则会多出同名目录。
    """


def _dir_exists(resp: Any) -> bool:
    if not isinstance(resp, Mapping):
        return False
    return DIR_EXISTS in response_codes(resp) or "已存在" in response_message(resp)


def _created_id(resp: Any, parent: int) -> int | None:
    """建目录回应里的新目录 ID（webapi 在外层的 cid / file_id，开放平台在 data.file_id）；拿不准时为 None。

    回应里出现的 ID 必须一致、是正整数且不是父目录：出现 0（根目录）、父目录或互相矛盾的 ID 都按拿不准算，
    由调用方读回父目录按名字找，绝不会把根目录或父目录当成新目录。
    """
    if not isinstance(resp, Mapping):
        return None
    found = set()
    for source in (resp, resp.get("data")):
        if isinstance(source, Mapping):
            for key in _ID_KEYS:
                value = source.get(key)
                if type(value) is int or (isinstance(value, str) and value.isdecimal()):
                    found.add(int(value))
    if len(found) != 1:
        return None
    fid = found.pop()
    return fid if fid > 0 and fid != parent else None


def _refusal(what: str, resp: Mapping) -> Exception:
    """115 拒绝了写请求（没有执行）时该抛的异常：还在执行上一个操作抛 StorageBusy（到点再试），
    要操作的文件或目录已不存在抛 WriteTargetMissing，其余抛 WriteRejected。
    风控的拒绝到不了这里：请求治理在触发冷却的那一次就抛 RiskRefused（StorageBusy）。"""
    reason = rejected(resp) or ""
    busy = still_busy(what, reason)
    if busy:
        return busy
    if is_missing(resp):
        return WriteTargetMissing(what, reason, resp)
    return WriteRejected(what, reason, resp)


def _unsent_failure(what: str, exc: Exception) -> Exception | None:
    """写请求抛出的异常里能确定请求没有执行的情况（115 的业务拒绝、还在执行上一个操作）；结果不明时为 None。"""
    refused = rejection(exc)
    if refused is not None:
        return _refusal(what, refused)
    return still_busy(what, str(exc))


class _WritesMixin:
    """mkdir / rename / move / delete 的混合鉴权写入封装。"""

    def _open_write(self, what: str, call: Callable[[Any], Any]) -> tuple[bool, Any]:
        """用 OAuth 发一次写请求，返回 (是否已执行, 响应)。

        没有 OAuth、令牌失效、换令牌太频繁或连接没建立（请求确定没有发出或没有执行）时返回 (False, None)，
        调用方改走 cookie；115 明确拒绝时抛 WriteRejected（目标已不存在时是 WriteTargetMissing），风控或还在执行
        上一个操作时抛 StorageBusy；结果不明（如超时）时原样抛出，由调用方读回核验后再决定，不能换条路再发一次。
        """
        client = self._try_open_client()
        if client is None:
            return False, None
        try:
            resp = call(client)
        except StorageBusy:
            raise
        except Exception as exc:
            if is_auth_error(exc, OPEN_FALLBACK_CODES) or not_sent(exc):
                log.warning("OAuth %s没有执行（%s），改走 cookie", what, type(exc).__name__)
                return False, None
            unsent = _unsent_failure(what, exc)
            if unsent is not None:
                raise unsent from None
            raise
        if failed(resp):
            if is_auth_error(resp, OPEN_FALLBACK_CODES):
                log.warning("OAuth 令牌失效，%s改走 cookie：%s", what, rejected(resp))
                return False, None
            raise _refusal(what, resp)
        return True, resp

    def _cookie_write(self, what: str, call: Callable[[Any], Any]) -> Any:
        """用 cookie 发一次写请求：115 明确拒绝时抛 WriteRejected / StorageBusy（同 _open_write），结果不明时原样抛出。"""
        client = self.cookie_client()
        if client is None:
            raise NoWriteCredentials(f"{what}失败：OAuth 不可用，cookie 写入{NO_COOKIE}")
        try:
            resp = call(client)
        except StorageBusy:
            raise
        except Exception as exc:
            unsent = _unsent_failure(what, exc)
            if unsent is not None:
                raise unsent from None
            raise
        if failed(resp):
            raise _refusal(what, resp)
        return resp

    def mkdir(self, parent: int, name: str) -> dict[str, Any]:
        """在 parent 下建目录，返回 {"id": int, "name": str}。幂等由调用方保证（先找同名目录）。

        OAuth 与 cookie 加起来最多发出一次建目录请求：OAuth 确定没执行时才改走 cookie。请求发出后拿不准新目录的 ID
        （回应里没有、对不上、响应中断）或 115 说同名目录已存在时抛 MkdirUnresolved，由调用方读回父目录。
        父目录已不存在时抛 WriteTargetMissing（FileNotFoundError）。
        """
        what = "建目录"
        parent = int(parent)
        try:
            done, resp = self._open_write(what, lambda c: c.fs_mkdir_open({"file_name": name, "pid": parent}))
            if not done:
                resp = self._cookie_write(what, lambda c: c.fs_mkdir({"cname": name, "pid": parent}))
        except WriteRejected as refused:
            if _dir_exists(refused.response):
                raise MkdirUnresolved(f"「{name}」已存在") from None
            raise
        except (StorageBusy, NoWriteCredentials):
            raise  # 风控冷却、115 还在忙、没有可用凭证：请求没有执行
        except Exception as exc:  # 已经发出、结果不明（如超时）
            if not_sent(exc):
                raise
            raise MkdirUnresolved(f"建目录「{name}」的结果不明（{type(exc).__name__}: {str(exc)[:80]}）") from exc
        fid = _created_id(resp, parent)
        if fid is None:
            raise MkdirUnresolved(f"115 接受了建目录「{name}」，但回应里没有可用的目录 ID：{str(resp)[:120]}")
        return {"id": fid, "name": name}

    def rename(self, fid: int, name: str) -> None:
        done, _ = self._open_write("重命名", lambda c: c.fs_rename_open({"file_id": int(fid), "file_name": name}))
        if not done:
            self._cookie_write("重命名", lambda c: c.fs_rename((int(fid), name)))

    def move(self, fid: int, pid: int) -> None:
        done, _ = self._open_write("移动", lambda c: c.fs_move_open({"file_ids": int(fid), "to_cid": int(pid)}))
        if not done:
            self._cookie_write("移动", lambda c: c.fs_move(int(fid), pid=int(pid)))

    def move_many(self, fids: list[int], pid: int) -> None:
        """批量移动多个文件/目录到同一目标目录：去重保序、空列表直接返回、超过上限按批发送。

        每批严格遵守与 ``move`` 相同的混合鉴权铁律：OAuth 优先，确认未发/鉴权失败才回退 Cookie，
        结果不明异常原样抛出，绝不换通道重发。
        """
        ids = list(dict.fromkeys(int(x) for x in fids))
        if not ids:
            return
        to_cid = int(pid)
        for i in range(0, len(ids), MOVE_BATCH_SIZE):
            chunk = ids[i:i + MOVE_BATCH_SIZE]
            file_ids = ",".join(str(x) for x in chunk)
            done, _ = self._open_write("移动", lambda c, f=file_ids: c.fs_move_open({"file_ids": f, "to_cid": to_cid}))
            if not done:
                self._cookie_write("移动", lambda c, ch=chunk: c.fs_move(ch, pid=to_cid))

    def delete(self, fids: list[int]) -> None:
        ids = [int(x) for x in fids]
        done, _ = self._open_write("删除", lambda c: c.fs_delete_open(ids))
        if not done:
            self._cookie_write("删除", lambda c: c.fs_delete(ids))

    def _try_open_client(self):
        """返回可用 open client；构造失败（如刷新令牌失败）不致命，回退 cookie。风控冷却照常抛出。"""
        if not self.has_oauth:
            return None
        try:
            return self.open_client()
        except StorageBusy:
            raise
        except Exception as exc:
            log.warning("OAuth 客户端不可用，本次写操作回退 cookie：%s", exc)
            return None
