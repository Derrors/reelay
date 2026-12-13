"""115 混合写操作：优先 OAuth 开放平台接口，确定未发出时才安全回退 Cookie webapi。"""
from __future__ import annotations

import logging
from typing import Any, Callable

from ....core.contracts import StorageBusy
from .errors import OPEN_AUTH_CODES, _not_sent, _rejected, _still_busy, is_auth_error

log = logging.getLogger("reelay.115auth")


class _WritesMixin:
    """mkdir / rename / move / delete 的混合鉴权写入封装。"""

    def _open_write(self, what: str, call: Callable[[Any], Any]) -> tuple[bool, Any]:
        """用 OAuth 发一次写请求，返回 (是否已执行, 响应)。

        没有 OAuth、令牌失效或连接没建立（请求确定没有发出）时返回 (False, None)，调用方改走 cookie；
        115 明确拒绝时抛出原因；结果不明（如超时）时原样抛出，由调用方读回核验后再决定，不能换条路再发一次。
        """
        client = self._try_open_client()
        if client is None:
            return False, None
        try:
            resp = call(client)
        except StorageBusy:
            raise
        except Exception as exc:  # noqa: BLE001
            busy = _still_busy(what, str(exc))
            if busy:
                raise busy from None
            if is_auth_error(str(exc), OPEN_AUTH_CODES) or _not_sent(exc):
                log.warning("OAuth %s没有发出（%s），改走 cookie", what, type(exc).__name__)
                return False, None
            raise
        reason = _rejected(resp)
        busy = _still_busy(what, reason or "")
        if busy:
            raise busy
        if reason and is_auth_error(str(resp), OPEN_AUTH_CODES):
            log.warning("OAuth 令牌失效，%s改走 cookie：%s", what, reason)
            return False, None
        if reason:
            raise RuntimeError(f"115 拒绝{what}：{reason}")
        return True, resp

    def _cookie_write(self, what: str, call: Callable[[Any], Any]) -> Any:
        client = self.cookie_client()
        if client is None:
            raise RuntimeError(f"{what}失败：OAuth 与 cookie 均不可用")
        try:
            resp = call(client)
        except StorageBusy:
            raise
        except Exception as exc:  # noqa: BLE001
            busy = _still_busy(what, str(exc))
            if busy:
                raise busy from None
            raise
        reason = _rejected(resp)
        busy = _still_busy(what, reason or "")
        if busy:
            raise busy
        if reason:
            raise RuntimeError(f"115 拒绝{what}：{reason}")
        return resp

    def mkdir(self, parent: int, name: str) -> dict[str, Any]:
        """在 parent 下建目录，返回 {"id": int, "name": str}。幂等由调用方保证（先找同名目录）。"""
        done, resp = self._open_write("建目录", lambda c: c.fs_mkdir_open({"file_name": name, "pid": int(parent)}))
        if done:
            fid = self._extract_id(resp)
            if not fid:
                raise RuntimeError(f"OAuth 建目录没有返回目录 ID：{str(resp)[:120]}")
            return {"id": int(fid), "name": name}
        return self._cookie_mkdir(parent, name)

    def rename(self, fid: int, name: str) -> None:
        done, _ = self._open_write("重命名", lambda c: c.fs_rename_open({"file_id": int(fid), "file_name": name}))
        if not done:
            self._cookie_write("重命名", lambda c: c.fs_rename((int(fid), name)))

    def move(self, fid: int, pid: int) -> None:
        done, _ = self._open_write("移动", lambda c: c.fs_move_open({"file_ids": int(fid), "to_cid": int(pid)}))
        if not done:
            self._cookie_write("移动", lambda c: c.fs_move(int(fid), pid=int(pid)))

    def delete(self, fids: list[int]) -> None:
        ids = [int(x) for x in fids]
        done, _ = self._open_write("删除", lambda c: c.fs_delete_open(ids))
        if not done:
            self._cookie_write("删除", lambda c: c.fs_delete(ids))

    def _try_open_client(self):
        """返回可用 open client；构造失败（如刷新失败）不致命，回退 cookie。"""
        if not self.has_oauth:
            return None
        try:
            return self.open_client()
        except Exception as exc:  # noqa: BLE001
            log.warning("OAuth 客户端不可用，本次写操作回退 cookie：%s", exc)
            return None

    @staticmethod
    def _extract_id(resp: Any) -> int | None:
        if isinstance(resp, (int, str)) and str(resp).isdecimal():
            return int(resp)
        if not isinstance(resp, dict):
            return None
        for key in ("file_id", "cid", "id"):
            value = resp.get(key)
            if value is not None and str(value).isdecimal():
                return int(value)
        data = resp.get("data")
        if isinstance(data, dict):
            for key in ("file_id", "cid", "id", "category_id"):
                value = data.get(key)
                if value is not None and str(value).isdecimal():
                    return int(value)
        return None

    def _cookie_mkdir(self, parent: int, name: str) -> dict[str, Any]:
        """cookie 建目录：先 webapi /files/add；它明确拒绝或请求没发出时再用 SDK 的 app 接口，结果不明时直接报错。"""
        client = self.cookie_client()
        if client is None:
            raise RuntimeError("建目录失败：OAuth 与 cookie 均不可用")
        try:
            resp = client.fs_mkdir({"cname": name, "pid": int(parent)})
        except Exception as exc:  # noqa: BLE001
            if not _not_sent(exc):
                raise
            log.warning("webapi 建目录没有发出（%s），改用 app 接口", type(exc).__name__)
            resp = None
        if isinstance(resp, dict) and resp.get("state", True) is not False:
            fid = resp.get("file_id") or resp.get("cid") or (resp.get("data") or {}).get("category_id")
            if fid:
                return {"id": int(fid), "name": name}
        from p115client import P115FileSystem
        made = P115FileSystem(client).mkdir(int(parent), name=name)
        return {"id": int(made["id"] if isinstance(made, dict) else made),
                "name": name}
