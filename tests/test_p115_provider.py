"""115 存储 Provider：鉴权暂停与探活一致、分享自己翻页并核对列全、建目录读回、文件系统对象缓存、请求治理配置。

假的 115 客户端按真实依赖的形状回应：业务失败用 115 的回应（webapi 的 state false、开放平台的 state 0），
HTTP 失败抛 urllib 的 HTTPError，连不上抛 urllib3 的 MaxRetryError；回应检查用真实的 p115client.check_response，
请求像托管客户端一样经过凭证中心的请求治理（限流、风控冷却）。
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from typing import Any, ClassVar

from p115client import check_response
from urllib3_future.exceptions import MaxRetryError, NewConnectionError

from reelay.core.contracts import StorageBusy
from reelay.providers.storage import drive
from reelay.providers.storage.auth115 import AuthState, CredentialStore
from reelay.providers.storage.auth115.errors import AuthExpired
from reelay.providers.storage.drive import ListingIncomplete, list_share, make_dir, share_check
from reelay.providers.storage.p115 import P115Storage

EXPIRED = {"state": False, "errno": 99, "error": "请重新登录"}


def http_error(status: int, url: str = "https://webapi.115.com/files") -> HTTPError:
    return HTTPError(url, status, {401: "Unauthorized", 405: "Not Allowed"}.get(status, ""), {}, None)


def sdk_error(resp):
    """真实 SDK 对这份失败回应抛出的异常。"""
    try:
        check_response(dict(resp))
    except Exception as exc:
        return exc
    raise AssertionError(f"不是失败的回应：{resp}")


def fake_sdk(**extra):
    module = types.ModuleType("p115client")
    module.check_response = check_response
    for name, value in extra.items():
        setattr(module, name, value)
    return patch.dict("sys.modules", {"p115client": module})


class Governed:
    """像托管客户端（rate._TrafficMixin._managed_client_class）一样，每个请求都经过凭证中心的请求治理。"""

    store: CredentialStore | None = None
    lane = "cookie"

    def _send(self, answer):
        """answer 是回应（dict）或要抛出的异常。"""
        def call():
            if isinstance(answer, BaseException):
                raise answer
            return answer
        return self.store._governed(self.lane, call) if self.store is not None else call()


class CookieSide(Governed):
    """cookie 客户端：expired 不为 None 时所有 webapi 都按它失败（失效的回应，或 HTTP 401 等异常）。"""

    def __init__(self):
        self.expired = None
        self.mkdirs = []

    def _answer(self, resp):
        return self._send(self.expired if self.expired is not None else resp)

    def fs_files(self, payload, **kwargs):
        return self._answer({"state": True, "cid": payload["cid"], "offset": payload.get("offset", 0),
                             "count": 0, "data": []})

    def share_snap(self, payload, **kwargs):
        return self._answer({"state": True, "data": {"shareinfo": {"forbid_reason": ""}, "count": 1,
                                                     "list": [{"fid": "1", "cid": "0", "n": "Show.S01E01.mkv",
                                                               "s": 10, "sha": ""}]}})

    def fs_mkdir(self, payload):
        self.mkdirs.append(payload)
        made = 900 + len(self.mkdirs)
        return self._answer({"state": True, "error": "", "errno": "", "aid": 1, "cid": str(made),
                             "cname": payload["cname"], "file_id": str(made), "file_name": payload["cname"]})


class OpenSide(Governed):
    """开放平台客户端：failure 不为 None 时写请求与探活都按它失败（state 0 的回应，或异常）；
    unavailable 不为 None 时连客户端都拿不到（如刷新令牌失败，SDK 抛出）。"""

    lane = "open"

    def __init__(self):
        self.failure = None
        self.unavailable: Exception | None = None
        self.mkdirs = []

    def _call(self, resp):
        return self._send(self.failure if self.failure is not None else resp)

    def fs_mkdir_open(self, payload):
        self.mkdirs.append(payload)
        return self._call({"state": 1, "code": 0, "message": "", "data": {"file_id": "800", "file_name": payload["file_name"]}})

    def fs_files_open(self, payload, **kwargs):
        return self._call({"state": 1, "code": 0, "message": "", "data": [], "count": 0})


class NoWaitGate:
    """限流器只记次数、不真的等（风控冷却照常检查，见 rate._TrafficMixin._wait_for_request）。"""

    def __init__(self):
        self.calls = 0

    def acquire(self, qps):
        self.calls += 1


class Credentials(CredentialStore):
    """真实的凭证中心（探活、混合写入、错误分类、请求治理），只把 SDK 客户端换成上面两个假的。"""

    def __init__(self, cookie: CookieSide | None, open_side: OpenSide | None):
        super().__init__(None)
        self._gates = {lane: NoWaitGate() for lane in self._gates}
        self.cookie_side, self.open_side = cookie, open_side
        for side in (cookie, open_side):
            if side is not None:
                side.store = self
        if cookie is not None:
            self.set_cookies("UID=1;CID=2;SEID=3")
        if open_side is not None:
            self.save_tokens("a", "r", 100195125)

    def cookie_client(self):
        return self.cookie_side if self.has_cookie else None

    def open_client(self):
        if not self.has_oauth:
            return None
        if self.open_side.unavailable is not None:
            raise self.open_side.unavailable
        return self.open_side


OAUTH_FAILURES = {
    "access_token 失效（state 0 的回应）": {"state": 0, "code": 40140125,
                                       "message": "access_token 无效（已过期或者已解除授权）", "data": []},
    "access_token 失效（SDK 抛出）": sdk_error({"state": 0, "code": 40140125, "message": "access_token 无效"}),
    "开放平台回「请重新登录」": {"state": 0, "code": 99, "message": "请重新登录"},
    "HTTP 401": http_error(401, "https://proapi.115.com/open/folder/add"),
    "连接没建立": MaxRetryError(None, "/open/folder/add", NewConnectionError(None, "Connection refused")),
    # SDK 遇到 access_token 过期先换令牌，换不出来时写请求没有执行
    "换令牌太频繁（40140117）": sdk_error({"state": 0, "code": 40140117, "message": "access_token 刷新太频繁"}),
    "换令牌失败（40140121）": sdk_error({"state": 0, "code": 40140121, "message": "access_token 刷新失败"}),
}
OAUTH_TRANSIENT = {"连接没建立", "换令牌太频繁（40140117）"}  # 令牌本身没有失效：探活回报 ERROR 而不是 EXPIRED
COOKIE_EXPIRIES = {
    "请重新登录": EXPIRED,
    "没有说明的 errno 99": {"state": False, "errno": 99},
    "被下线（990001）": {"state": False, "errno": 990001, "error": "登陆超时，请重新登陆。"},
    "HTTP 401": http_error(401),
}


class TestAuthPauseMatchesProbe(unittest.TestCase):
    """Worker 在任务报鉴权失效（is_auth_failure）时暂停、探活（probe_auth）通过时恢复：两者必须看同一组凭证，
    否则 OAuth 失效、cookie 正常时会「暂停 → 探活通过恢复 → 又失败暂停」反复告警。"""

    def worker_cycles(self, storage, operations, cycles=3):
        """按 Worker 的规则跑几轮：任务报鉴权失效就暂停并立即探活，探活说能恢复就恢复、接着跑；暂停着就不再执行任务。
        返回 (暂停次数, 恢复次数, 错误)。"""
        pauses = resumes = 0
        errors = []
        for _ in range(cycles):
            for operation in operations:
                try:
                    operation()
                except Exception as exc:  # 与 Worker 一样只看错误文字
                    errors.append(str(exc))
                    if not storage.is_auth_failure(str(exc)):
                        continue
                    pauses += 1
                    if not asyncio.run(storage.probe_auth())["resume"]:
                        return pauses, resumes, errors
                    resumes += 1
        return pauses, resumes, errors

    @staticmethod
    def operations(storage):
        """一次写（建目录，OAuth 优先）与一次只能走 cookie 的读（列目录）。"""
        return [lambda: storage.library().mkdir(1, "Season 01"), lambda: storage.library().iterdir(1)]

    def run_scenario(self, cookie, open_side):
        storage = P115Storage(auth=Credentials(cookie, open_side))
        with fake_sdk(P115FileSystem=lambda client: object()):
            return storage, self.worker_cycles(storage, self.operations(storage))

    def test_oauth_failures_fall_back_to_cookie_and_never_pause(self):
        failures = {**OAUTH_FAILURES, "刷新令牌失败（refresh_token 过期）": None}
        for label, failure in failures.items():
            with self.subTest(label):
                cookie, open_side = CookieSide(), OpenSide()
                if failure is None:
                    open_side.unavailable = sdk_error({"state": 0, "code": 40140119, "message": "refresh_token 已过期"})
                else:
                    open_side.failure = failure
                storage, (pauses, resumes, errors) = self.run_scenario(cookie, open_side)
                self.assertEqual((pauses, resumes, errors), (0, 0, []))
                self.assertEqual(len(cookie.mkdirs), 3)  # 每轮都改走 cookie 建成了
                probe = asyncio.run(storage.probe_auth())
                self.assertTrue(probe["resume"])
                expected = AuthState.ERROR if label in OAUTH_TRANSIENT else AuthState.EXPIRED
                self.assertEqual(dict(probe["heartbeats"])["p115_oauth"]["status"], expected)  # 只回报
                # 两种凭证都是定时探活：Worker 据 with_interval 写上探活周期，否则 30 秒后就显示过期
                self.assertEqual({c: b.get("with_interval") for c, b in probe["heartbeats"]},
                                 {"p115_cookie": True, "p115_oauth": True})

    def test_cookie_failures_pause_once_and_stay_paused(self):
        for kind, failure in COOKIE_EXPIRIES.items():
            for label in ("cookie 过期、OAuth 正常", "cookie 过期、OAuth 也过期", "没有 cookie"):
                with self.subTest(kind=kind, case=label):
                    cookie, open_side = CookieSide(), OpenSide()
                    cookie.expired = failure
                    if "也过期" in label:
                        open_side.failure = OAUTH_FAILURES["access_token 失效（state 0 的回应）"]
                    storage, (pauses, resumes, errors) = self.run_scenario(
                        None if label == "没有 cookie" else cookie, open_side)
                    self.assertEqual((pauses, resumes), (1, 0), errors)
                    probe = asyncio.run(storage.probe_auth())
                    self.assertFalse(probe["resume"])
                    self.assertTrue(probe["pause_reason"])

    def test_every_reported_auth_failure_is_seen_by_the_probe(self):
        """契约本身：凡是 is_auth_failure 认作鉴权失效的错误，probe_auth 都探得出来（不会说可以恢复）。"""
        for cookie_failure in (None, *COOKIE_EXPIRIES.values()):
            for oauth_failure in (None, *OAUTH_FAILURES.values()):
                cookie, open_side = CookieSide(), OpenSide()
                cookie.expired, open_side.failure = cookie_failure, oauth_failure
                storage, (_, resumes, errors) = self.run_scenario(cookie, open_side)
                with self.subTest(cookie=cookie_failure, oauth=oauth_failure):
                    self.assertEqual(resumes, 0)
                    self.assertEqual(bool(errors), cookie_failure is not None)

    def test_probe_during_cooldown_does_not_resume_with_the_state_from_before_the_pause(self):
        """任务报 cookie 失效、Worker 暂停时，凭证中心记的还是上次探活的 ACTIVE；紧接着遇上风控冷却，探活发不出去：
        不能拿旧的 ACTIVE 解除暂停、发出虚假的恢复通知，也不回报没探出的心跳。"""
        cookie, open_side = CookieSide(), OpenSide()
        storage = P115Storage(auth=Credentials(cookie, open_side))
        self.assertTrue(asyncio.run(storage.probe_auth())["resume"])
        self.assertEqual(storage.credentials.cookie_state, AuthState.ACTIVE)
        cookie.expired = EXPIRED
        with fake_sdk(P115FileSystem=lambda client: object()), self.assertRaises(Exception) as caught:
            storage.library().iterdir(1)
        self.assertTrue(storage.is_auth_failure(str(caught.exception)))  # Worker 据此暂停
        storage.credentials._enter_cooldown("操作太频繁")
        probe = asyncio.run(storage.probe_auth())
        self.assertFalse(probe["resume"])
        self.assertIsNone(probe["pause_reason"])  # 也说不出新的暂停原因：保持暂停
        self.assertEqual(probe["heartbeats"], [])
        storage.credentials._cooldown_until = 0.0  # 冷却结束后照常探出失效
        probe = asyncio.run(storage.probe_auth())
        self.assertEqual((probe["resume"], bool(probe["pause_reason"])), (False, True))


class ShareClient:
    """分享列表的 115 接口：items 是分享根目录的全部条目；cap 模拟 115 把一页截得更短。"""

    def __init__(self, count, *, cap=None, reported=None, changes=None, no_count=False, wrap=False):
        self.items = [{"fid": str(100 + i), "cid": "0", "n": f"Show.S01E{i + 1:02d}.mkv", "s": i, "sha": ""}
                      for i in range(count)]
        self.cap, self.reported, self.changes, self.no_count, self.wrap = cap, reported, changes, no_count, wrap
        self.requests = []

    def share_snap(self, payload, **kwargs):
        self.requests.append((payload["offset"], payload["limit"]))
        offset, limit = payload["offset"], min(payload["limit"], self.cap or payload["limit"])
        if self.wrap and offset >= len(self.items):
            offset = 0  # 超过末尾时退回第一页
        count = self.reported if self.reported is not None else len(self.items)
        if self.changes and len(self.requests) > 1:
            count = self.changes
        data = {"list": self.items[offset:offset + limit]}
        if not self.no_count:
            data["count"] = count
        return {"state": True, "data": data}

    def share_info(self, share_code, **kwargs):
        raise AssertionError("share_info 只能查自己的分享，不能用来补访问码")


class TestShareListing(unittest.TestCase):
    """分享列表自己翻页：按实际拿到的条数翻页，最后核对与 115 回报的总数一致，不一致就报错，不返回半份清单。"""

    def setUp(self):
        sdk = fake_sdk()
        sdk.start()
        self.addCleanup(sdk.stop)

    def test_multiple_pages_are_listed_completely(self):
        client = ShareClient(5)
        with patch.object(drive, "SHARE_PAGE_SIZE", 2):
            entries = list_share(client, "abc", "x")
        self.assertEqual([x["id"] for x in entries], [100, 101, 102, 103, 104])
        self.assertEqual(client.requests, [(0, 2), (2, 2), (4, 2)])
        self.assertEqual(entries[0], {"id": 100, "parent_id": 0, "name": "Show.S01E01.mkv", "is_dir": False,
                                      "size": 0, "sha1": None})

    def test_pages_truncated_by_115_are_followed_by_actual_count(self):
        """SDK 的写法：请求 1 万条、按页大小翻页，115 一页只给 3 条时后面的就丢了。这里按实际条数继续翻。"""
        client = ShareClient(7, cap=3)
        self.assertEqual(len(list_share(client, "abc", "x")), 7)
        self.assertEqual([offset for offset, _ in client.requests], [0, 3, 6])

    def test_incomplete_listing_raises_instead_of_returning_a_partial_list(self):
        cases = {
            "总数比拿到的多": ShareClient(3, reported=5),
            "翻页期间总数变了": ShareClient(4, cap=2, changes=6),
            "没有回报总数": ShareClient(2, no_count=True),
            "超过末尾退回第一页": ShareClient(3, cap=2, reported=4, wrap=True),
        }
        for label, client in cases.items():
            with self.subTest(label), self.assertRaises(ListingIncomplete):
                list_share(client, "abc", "x")

    def test_empty_share_and_missing_receive_code(self):
        self.assertEqual(list_share(ShareClient(0), "abc", "x"), [])
        for missing in (None, ""):
            with self.subTest(receive_code=missing):
                client = ShareClient(1)
                share = drive.P115Share(client, "abc", missing)
                self.assertEqual(len(share.iterdir(0)), 1)
                # 链接没带访问码：免访问码的分享（他人的也一样），按空访问码访问，不查 share_info、不变成 "None"
                self.assertEqual(share.receive_code, "")


class TestMakeDir(unittest.TestCase):
    """建目录结果不明或同名已存在时读回父目录，按名字找到就用，找不到报错；绝不再发第二次建目录请求。"""

    def setUp(self):
        sdk = fake_sdk()
        sdk.start()
        self.addCleanup(sdk.stop)
        self.children = []
        self.client = types.SimpleNamespace(fs_files=lambda payload, **kw: {
            "state": True, "cid": payload["cid"], "offset": payload["offset"], "count": len(self.children),
            "data": self.children[payload["offset"]:]})

    def make(self, outcome):
        from reelay.providers.storage.auth115.writes import MkdirUnresolved
        calls = []

        def mkdir(parent, name):
            calls.append((parent, name))
            if outcome == "ok":
                return {"id": 42, "name": name}
            raise MkdirUnresolved("结果不明")

        result = make_dir(types.SimpleNamespace(mkdir=mkdir), self.client, 7, "Season 01")
        return result, calls

    def test_known_id_is_used_directly(self):
        self.assertEqual(self.make("ok"), (42, [(7, "Season 01")]))

    def test_unresolved_create_is_read_back_by_name(self):
        self.children = [{"cid": "61", "pid": "7", "n": "Season 01"}, {"fid": "62", "cid": "7", "n": "Season 01.nfo"}]
        self.assertEqual(self.make("unresolved"), (61, [(7, "Season 01")]))

    def test_unresolved_create_not_found_raises_without_retrying(self):
        for children in ([], [{"cid": "61", "pid": "7", "n": "Season 01"}, {"cid": "63", "pid": "7", "n": "Season 01"}]):
            self.children = children
            with self.subTest(found=len(children)), self.assertRaisesRegex(RuntimeError, "请稍后核验"):
                self.make("unresolved")


class TestRiskIsBusyAtOnce(unittest.TestCase):
    """触发风控的那一次请求（911、HTTP 429 / 405）与冷却期间被挡下的请求一样抛 StorageBusy，只读接口也不例外：
    原样抛 115 的错误会让准备转存白白消耗重试次数，让整理、放弃、核验转人工。"""

    RISKS: ClassVar[dict[str, Any]] = {
        "请验证账号（911）": {"state": False, "errno": 911, "error": "请验证账号"},
        "HTTP 429": http_error(429),
        "HTTP 405": http_error(405),
    }

    def test_read_interfaces_raise_storage_busy_on_the_request_that_triggers_the_cooldown(self):
        reads = {
            "列目录": lambda cookie: drive.list_dir(cookie, 0),
            "列分享": lambda cookie: list_share(cookie, "abc", ""),
            "查分享状态": lambda cookie: share_check(cookie, "abc", None),
        }
        for risk_label, risk in self.RISKS.items():
            for read_label, read in reads.items():
                with self.subTest(risk=risk_label, read=read_label):
                    cookie = CookieSide()
                    credentials = Credentials(cookie, None)
                    cookie.expired = risk
                    with fake_sdk(), self.assertRaises(StorageBusy):
                        read(cookie)
                    self.assertIsNotNone(credentials.cooldown())


class TestShareStatus(unittest.TestCase):
    """分享状态：只有 115 明确说分享本身不可用才算「不可用」；登录失效、风控、说不清的失败照常抛出——
    核验据「不可用」判定转存永久失败并丢掉清单，误判会丢掉还能核验的转存。"""

    def client(self, answer):
        cookie = CookieSide()
        Credentials(cookie, None)  # 请求经过凭证中心的请求治理
        cookie.share_snap = lambda payload, **kw: cookie._send(answer)
        return cookie

    def test_share_gone_is_reported_as_the_reason(self):
        for answer in ({"state": False, "errno": 4100026, "error": "该文件分享链接不存在或已被删除"},
                       {"state": 0, "errno": 4100012, "error": "链接已过期"},
                       sdk_error({"state": False, "errno": 4100010, "error": "分享已取消"})):
            with self.subTest(answer=answer):
                problem, entries, complete = share_check(self.client(answer), "abc", None)
                self.assertTrue(problem)
                self.assertEqual((entries, complete), ([], False))

    def test_session_problems_and_unknown_failures_are_raised(self):
        cases = {
            "cookie 失效": ({"state": False, "errno": 99, "error": "请重新登录"}, AuthExpired),
            "没有说明的 errno 99": ({"state": 0, "errno": 99}, AuthExpired),
            "HTTP 401": (http_error(401, "https://webapi.115.com/share/snap"), HTTPError),
            "风控": ({"state": False, "errno": 990009, "error": "操作太频繁，请稍后再试"}, StorageBusy),
            "说不清的失败": ({"state": 0, "errno": 40110000, "error": "请求异常需要重试"}, RuntimeError),
        }
        for label, (answer, kind) in cases.items():
            with self.subTest(label), self.assertRaises(kind) as caught:
                share_check(self.client(answer), "abc", None)
            if kind in (AuthExpired, HTTPError):
                self.assertTrue(P115Storage.is_auth_failure(str(caught.exception)))  # Worker 暂停，不当作分享失效


class TestProviderPlumbing(unittest.TestCase):
    def test_filesystem_is_cached_per_cookie_client(self):
        made = []

        class FS:
            def __init__(self, client):
                made.append(client)

        clients = [object(), object()]
        auth = types.SimpleNamespace(client=clients[0])
        auth.cookie_client = lambda: auth.client
        storage = P115Storage(auth=auth)
        with fake_sdk(P115FileSystem=FS):
            first, second = storage.library(), storage.library()
            self.assertIs(first._fs, second._fs)
            self.assertEqual(made, [clients[0]])
            auth.client = clients[1]  # 换了 cookie：凭证中心重建了客户端
            self.assertIsNot(storage.library()._fs, first._fs)
            self.assertEqual(made, clients)

    def test_dir_path_reads_the_current_path_not_the_cached_one(self):
        """文件系统对象按客户端缓存；目录改名、移动后要显示新路径，所以每次都让 SDK 重新读（refresh=True）。"""
        paths = {7: "/影视/剧集"}

        class FS:  # 与 p115client 的 P115FileSystem.get_path 签名一致
            def __init__(self, client):
                pass

            def get_path(self, id_or_path="", /, pid=None, refresh=None):
                return paths[id_or_path] if refresh else "/缓存里的旧路径"

        client = object()
        storage = P115Storage(auth=types.SimpleNamespace(cookie_client=lambda: client))
        with fake_sdk(P115FileSystem=FS):
            self.assertEqual(storage.dir_path("7"), "/影视/剧集")
            paths[7] = "/影视/电视剧"  # 在 115 里改了名
            self.assertEqual(storage.dir_path("7"), "/影视/电视剧")

    def test_discarding_without_cookie_reports_the_missing_cookie(self):
        storage = P115Storage(auth=Credentials(None, None))
        with self.assertRaises(RuntimeError) as caught:
            storage._discard_sync(5)
        self.assertTrue(storage.is_auth_failure(str(caught.exception)))  # 不是 AttributeError，Worker 按鉴权问题暂停

    def test_task_interval_comes_from_p115_settings(self):
        self.assertEqual(P115Storage.task_interval({"p115": {"task_interval_sec": 12.5}}), 12.5)
        self.assertEqual(P115Storage.task_interval({"p115": {"task_interval_sec": 0}}), 0.0)
        self.assertEqual(P115Storage.task_interval({}), 0.0)

    def test_sync_cooldown_adopts_a_later_saved_cooldown(self):
        """Worker 只用 cooldown() 与 sync_cooldown(saved)：库里记下的冷却结束得更晚时要接着它冷却。"""
        storage = P115Storage(auth=CredentialStore(None))
        now = time.time()
        storage.sync_cooldown({"until": now + 900, "reason": "重启前触发"})
        self.assertEqual(storage.cooldown(), (now + 900, "重启前触发"))
        storage.sync_cooldown({"until": now + 60, "reason": "更早"})
        self.assertEqual(storage.cooldown(), (now + 900, "重启前触发"))

    def test_credentials_default_to_the_process_store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = CredentialStore(Path(tmp.name) / "creds.json")
        with patch("reelay.providers.storage.auth115.get_store", return_value=store), \
                patch.dict(os.environ, {}, clear=True):
            self.assertIs(P115Storage().credentials, store)


class TestWebProbeHeartbeats(unittest.TestCase):
    """Web 探活写的心跳与 Worker 写的一样带探活周期：心跳整条覆盖，不带就抹掉 Worker 的周期，30 秒后显示过期。"""

    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from reelay.core.runtime import Services
        from reelay.core.store import Store
        from reelay.providers.storage import p115_routes
        from tests.fakes import fast_store_pragmas
        self.enterContext(fast_store_pragmas())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "tasks.db")
        self.addCleanup(self.store.close)
        cookie, open_side = CookieSide(), OpenSide()
        self.credentials = Credentials(cookie, open_side)
        app = FastAPI()
        app.include_router(p115_routes.router(types.SimpleNamespace(services=Services(self.store, list)),
                                              P115Storage(auth=self.credentials)))
        self.client = TestClient(app)

    def health_later(self, seconds):
        now = time.time()
        with patch("reelay.core.store.health.time.time", return_value=now + seconds):
            return self.store.health_status()

    def test_web_probe_results_do_not_go_stale_after_30_seconds(self):
        self.assertEqual(self.client.post("/api/auth115/ping").json()["cookie"], AuthState.ACTIVE)
        later = self.health_later(35)
        for component in ("p115_cookie", "p115_oauth"):
            self.assertFalse(later[component]["stale"], component)
            self.assertEqual(later[component]["check_interval"], 300)  # Worker 还没探活：按它的常规周期

    def test_web_probe_keeps_the_interval_the_worker_wrote(self):
        self.store.heartbeat("p115_cookie", status=AuthState.EXPIRED, error="登录失效", check_interval=30)  # 暂停中
        self.client.post("/api/auth115/ping")
        self.assertEqual(self.store.health_status()["p115_cookie"]["check_interval"], 30)
        self.assertFalse(self.health_later(35)["p115_cookie"]["stale"])

    def test_clearing_oauth_keeps_the_probe_interval(self):
        self.client.delete("/api/auth115/oauth")
        self.assertFalse(self.health_later(35)["p115_oauth"]["stale"])


class TestQrRoutesShareTheCooldown(unittest.TestCase):
    """扫码确认后会保存 cookie 并探活一次：接口要先采用库里的风控冷却（Worker 触发的），结束后把新触发的写回库。"""

    class Services:
        def __init__(self):
            self.saved: dict = {}
            self.beats = []

        def state(self, plugin):
            saved = self.saved
            return types.SimpleNamespace(get=lambda key: saved.get((plugin, key)),
                                         set=lambda key, value: saved.__setitem__((plugin, key), value))

        def health_status(self):
            return {}

        def heartbeat(self, component, **payload):
            self.beats.append((component, payload))

    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from reelay.providers.storage import p115_routes
        self.cookie = CookieSide()
        self.credentials = Credentials(None, None)
        self.cookie.store = self.credentials
        self.credentials.cookie_client = lambda: self.cookie if self.credentials.has_cookie else None
        self.storage = P115Storage(auth=self.credentials)
        self.services = self.Services()
        app = FastAPI()
        app.include_router(p115_routes.router(types.SimpleNamespace(services=self.services), self.storage))
        self.client = TestClient(app)

        class FakeP115Cookie:
            @staticmethod
            def login_qrcode_token(**_kw):
                return {"state": 1, "data": {"uid": "cu1", "time": 1, "sign": "s"}}

            @staticmethod
            def login_qrcode_scan_status(payload, **_kw):
                return {"state": 1, "data": {"status": 2}}

            @staticmethod
            def login_qrcode_scan_result(uid, app, **_kw):
                return {"state": 1, "data": {"cookie": {"UID": "1_A1_2", "CID": "c", "SEID": "s", "KID": "k"}}}

        sdk = fake_sdk(P115Client=FakeP115Cookie)
        sdk.start()
        self.addCleanup(sdk.stop)
        self.key = ("kernel", "p115_cooldown")

    def test_confirming_during_a_worker_cooldown_does_not_probe(self):
        self.services.saved[self.key] = {"until": time.time() + 600, "reason": "Worker 触发"}
        self.client.post("/api/auth115/cookie/qr")
        done = self.client.get("/api/auth115/cookie/qr?uid=cu1").json()
        self.assertTrue(done["authenticated"])
        self.assertEqual(done["state"], AuthState.UNKNOWN)  # 冷却中没有探活，不是 115 说的结果
        self.assertEqual(self.credentials.cooldown()[1], "Worker 触发")

    def test_ping_during_a_cooldown_does_not_record_the_old_state_as_new(self):
        """冷却期间探活没有发出（UNKNOWN）：凭证中心里还是上次的 ACTIVE，不能带着新时间戳写进心跳冒充最新的观察。"""
        self.credentials.set_cookies("UID=1;CID=2;SEID=3")
        self.assertEqual(self.credentials.ping_cookie(True), AuthState.ACTIVE)
        self.services.saved[self.key] = {"until": time.time() + 600, "reason": "Worker 触发"}
        self.assertEqual(self.client.post("/api/auth115/ping").json()["cookie"], AuthState.UNKNOWN)
        self.assertEqual(self.services.beats, [])
        self.services.saved.clear()
        self.credentials._cooldown_until = 0.0
        self.assertEqual(self.client.post("/api/auth115/ping").json()["cookie"], AuthState.ACTIVE)
        self.assertEqual([component for component, _ in self.services.beats], ["p115_cookie"])

    def test_cooldown_triggered_while_confirming_is_written_back(self):
        self.cookie.expired = {"state": False, "errno": 990009, "error": "操作太频繁，请稍后再试"}
        self.client.post("/api/auth115/cookie/qr")
        self.assertTrue(self.client.get("/api/auth115/cookie/qr?uid=cu1").json()["authenticated"])
        self.assertIn("操作太频繁", self.services.saved[self.key]["reason"])  # Worker 也会一起暂停


if __name__ == "__main__":
    unittest.main()
