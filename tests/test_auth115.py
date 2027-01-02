"""tests for providers.storage.auth115 credential store hybrid auth (no network)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from typing import ClassVar

from urllib.error import HTTPError

from p115client import check_response as sdk_check_response
from urllib3_future.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError, ReadTimeoutError

from reelay.core import filelock, runtime
from reelay.core.contracts import StorageBusy
from reelay.providers.storage import auth115
from reelay.providers.storage.auth115 import errors
from reelay.providers.storage.auth115 import qr as qr_mod
from reelay.providers.storage.auth115.writes import MkdirUnresolved, WriteRejected, WriteTargetMissing
from reelay.providers.storage.settings import P115_DEFAULTS

HTTP_401 = HTTPError("https://webapi.115.com/files", 401, "Unauthorized", {}, None)


def sdk_error(resp):
    """真实 SDK（p115client.check_response）对这份失败回应抛出的异常。"""
    try:
        sdk_check_response(dict(resp))
    except Exception as exc:
        return exc
    raise AssertionError(f"不是失败的回应：{resp}")


def connect_refused():
    """真实 HTTP 库（urllib3_future）连不上时抛出的异常：MaxRetryError 包着 NewConnectionError。"""
    return MaxRetryError(None, "/open/folder/add", NewConnectionError(None, "Connection refused"))


class FakeOpenClient:
    last_instances: ClassVar[list["FakeOpenClient"]] = []
    fail: Exception | None = None
    calls: ClassVar[list[tuple]] = []

    def __init__(self, access_token="", refresh_token="", app_id=0, console_qrcode=True):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.app_id = app_id
        FakeOpenClient.last_instances.append(self)

    def fs_mkdir_open(self, payload):
        FakeOpenClient.calls.append(("mkdir", payload))
        if FakeOpenClient.fail:
            raise FakeOpenClient.fail
        return {"file_id": 777, "file_name": payload["file_name"]}

    def fs_rename_open(self, payload):
        FakeOpenClient.calls.append(("rename", payload))
        if FakeOpenClient.fail:
            raise FakeOpenClient.fail

    def fs_move_open(self, payload, pid=0):
        FakeOpenClient.calls.append(("move", payload))
        if FakeOpenClient.fail:
            raise FakeOpenClient.fail

    def fs_delete_open(self, payload):
        FakeOpenClient.calls.append(("delete", list(payload)))
        if FakeOpenClient.fail:
            raise FakeOpenClient.fail

    def fs_files_open(self, payload, **kwargs):
        if FakeOpenClient.fail:
            raise FakeOpenClient.fail
        return {"data": [{"id": 0}]}

    def refresh_access_token(self, async_=False, **kw):
        return {"access_token": "new-a", "refresh_token": "new-r"}

    refreshes: ClassVar[list[str]] = []

    @staticmethod
    def login_refresh_token_open(refresh_token, **kw):
        """与 SDK 一致：静态方法，直接发请求（不经过实例的 request）。"""
        FakeOpenClient.refreshes.append(refresh_token)
        return {"state": 1, "code": 0, "data": {"access_token": "new-a", "refresh_token": "new-r"}}


class FakeCookieClient:
    def __init__(self, cookies):
        self.cookies = cookies
        self.mkdirs: list[dict] = []
        self.renames: list = []
        self.moves: list = []
        self.deletes: list = []

    def fs_mkdir(self, payload):
        self.mkdirs.append(payload)
        return {"file_id": 999, "state": True}

    def fs_rename(self, payload):
        self.renames.append(payload)

    def fs_move(self, payload, pid=None):
        self.moves.append((payload, pid))

    def fs_delete(self, payload):
        self.deletes.append(list(payload))

    def fs_files(self, payload, **kwargs):
        return {"data": [{"id": 0}]}


def install_fake_p115(store: auth115.CredentialStore) -> tuple[FakeCookieClient, FakeOpenClient]:
    cookie = FakeCookieClient("UID=1;CID=2")
    open_client = FakeOpenClient("a", "r", 100195125)

    from p115client import check_response
    fake_module = type("M", (), {
        "check_response": staticmethod(check_response),
        "P115Client": lambda c: cookie,
        "P115OpenClient": FakeOpenClient,
    })()
    patcher = patch.dict("sys.modules", {"p115client": fake_module})
    patcher.start()
    store._cookie_client_obj = cookie  # type: ignore[attr-defined]
    store._open_client_obj = open_client  # type: ignore[attr-defined]

    orig_cookie = store.cookie_client
    orig_open = store.open_client
    store.cookie_client = lambda: cookie  # type: ignore[assignment]
    store.open_client = lambda: open_client  # type: ignore[assignment]
    store._teardown = patcher.stop  # type: ignore[attr-defined]
    store._orig_cookie = orig_cookie  # type: ignore[attr-defined]
    store._orig_open = orig_open  # type: ignore[attr-defined]
    return cookie, open_client


class TestCredentialStore(unittest.TestCase):
    def setUp(self):
        from tests.fakes import fast_fsync
        self.enterContext(fast_fsync())
        self.tmp = tempfile.TemporaryDirectory()
        self.cred = Path(self.tmp.name) / "creds.json"
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        FakeOpenClient.fail = None
        FakeOpenClient.calls = []
        FakeOpenClient.last_instances = []
        FakeOpenClient.refreshes = []
        self.store = auth115.CredentialStore(self.cred)

    def tearDown(self):
        if hasattr(self.store, "_teardown"):
            self.store.cookie_client = self.store._orig_cookie  # type: ignore[attr-defined]
            self.store.open_client = self.store._orig_open  # type: ignore[attr-defined]
            self.store._teardown()  # type: ignore[attr-defined]
        self.tmp.cleanup()
        self.env.stop()

    def test_empty_store_status(self):
        s = self.store.status()
        self.assertFalse(s["cookie"]["configured"])
        self.assertFalse(s["oauth"]["configured"])
        self.assertEqual(s["writes_via"], "none")

    def test_cookie_persisted_and_loaded(self):
        self.store.set_cookies("UID=1; CID=2; SEID=3; KID=4")
        data = json.loads(self.cred.read_text())
        self.assertIn("UID=1", data["cookies"])
        # 新实例从同一文件读到 cookie
        again = auth115.CredentialStore(self.cred)
        self.assertTrue(again.has_cookie)
        self.assertEqual(again.cookie_state, auth115.AuthState.UNKNOWN)

    def test_env_cookie_is_not_read_at_runtime(self):
        # 115 凭证只在凭证文件里（管理台录入），不读环境变量
        with patch.dict(os.environ, {"REELAY_115_COOKIES": "UID=9;CID=8"}):
            store = auth115.CredentialStore(self.cred)
            self.assertFalse(store.has_cookie)

    def test_oauth_tokens_persisted(self):
        self.store.save_tokens("a1", "r1", 100195125)
        self.assertTrue(self.store.has_oauth)
        again = auth115.CredentialStore(self.cred)
        self.assertEqual(again.access_token, "a1")
        self.assertEqual(again.refresh_token, "r1")
        again.clear_oauth()
        self.assertFalse(auth115.CredentialStore(self.cred).has_oauth)

    def test_ping_states_active_expired_error(self):
        install_fake_p115(self.store)
        self.store.set_cookies("UID=1;CID=2")
        self.assertEqual(self.store.ping_cookie(force=True), auth115.AuthState.ACTIVE)
        # 模拟失效
        client = self.store.cookie_client()
        def boom(_, **kwargs):
            raise RuntimeError("errno: 99 请重新登录")
        client.fs_files = boom
        self.assertEqual(self.store.ping_cookie(force=True), auth115.AuthState.EXPIRED)
        def oops(_, **kwargs):
            raise TimeoutError("network down")
        client.fs_files = oops
        self.assertEqual(self.store.ping_cookie(force=True), auth115.AuthState.ERROR)

    # ---------- 混合写操作：OAuth 优先，失败回退 cookie ---------- #
    def test_mkdir_prefers_oauth(self):
        cookie, open_client = install_fake_p115(self.store)
        self.store.save_tokens("a", "r", 100195125)
        made = self.store.mkdir(1, "x")
        self.assertEqual(made, {"id": 777, "name": "x"})
        self.assertEqual(cookie.mkdirs, [])
        self.assertEqual(FakeOpenClient.calls[0][0], "mkdir")

    def test_writes_fallback_to_cookie_when_oauth_fails(self):
        cookie, _ = install_fake_p115(self.store)
        self.store.save_tokens("a", "r", 100195125)
        FakeOpenClient.fail = RuntimeError("[40140125] token invalid")
        made = self.store.mkdir(1, "x")
        self.assertEqual(made["id"], 999)
        self.assertEqual(cookie.mkdirs, [{"cname": "x", "pid": 1}])

        self.store.rename(5, "n.mkv")
        self.assertEqual(cookie.renames, [(5, "n.mkv")])
        self.store.move(5, 9)
        self.assertEqual(cookie.moves, [(5, 9)])
        self.store.delete([5])
        self.assertEqual(cookie.deletes, [[5]])

    def test_writes_use_cookie_without_oauth(self):
        cookie, _ = install_fake_p115(self.store)
        self.assertFalse(self.store.has_oauth)
        made = self.store.mkdir(1, "y")
        self.assertEqual(made["id"], 999)
        self.store.rename(1, "a.mkv")
        self.store.move(1, 2)
        self.store.delete([1])
        self.assertEqual(len(cookie.mkdirs), 1)
        self.assertEqual(len(cookie.renames), 1)
        self.assertEqual(len(cookie.moves), 1)
        self.assertEqual(len(cookie.deletes), 1)

    def test_auth_error_codes_match_whole_numbers(self):
        codes = errors.OPEN_AUTH_CODES
        self.assertFalse(errors.is_auth_error("{'state': False, 'errno': 990009}", codes))  # 不是 99
        self.assertTrue(errors.is_auth_error("{'state': False, 'errno': 99}", codes))
        self.assertTrue(errors.is_auth_error('{"code": 401, "message": "x"}', codes))
        self.assertTrue(errors.is_auth_error("[40140125] token invalid", codes))
        self.assertTrue(errors.is_auth_error("{'errno': 40140119, 'error': 'refresh_token 已过期'}", codes))
        self.assertFalse(errors.is_auth_error("errno: 200040", codes))
        # 「该目录名称已存在」是业务拒绝，不是令牌失效：不能因此改走 cookie 再建一次
        self.assertFalse(errors.is_auth_error("{'state': False, 'errno': 20004, 'error': '该目录名称已存在。'}", codes))
        # cookie 的失效码都在 OAuth 的回退码里：OAuth 的失效不会以 cookie 失效的面目落到任务上
        self.assertLessEqual(errors.AUTH_ERRNOS, errors.OPEN_AUTH_CODES)

    def test_990009_is_risk_control_only_when_it_says_too_frequent(self):
        self.assertTrue(errors.risk_reason({"errno": 990009, "error": "操作过于频繁，请稍后再试"}))
        self.assertEqual(errors.risk_reason({'state': False, 'errno': 990009, 'code': 990009, 'error': '删除[.reelay-other]操作尚未执行完成，请稍后再试！'}), "")
        self.assertTrue(errors.risk_reason({"code": 429, "message": ""}))

    def test_risk_control_is_detected_only_from_structured_signals(self):
        """文件名、大小、偏移量里碰巧出现的 405 / 429 不是风控；HTTP 状态码、回应的错误码与说明才算。"""
        innocent = [
            RuntimeError("转存「Show.S01E405.mkv」超时"),
            OSError(5, {"state": False, "errno": 4100018, "error": "文件「Show.S01E429.mkv」不存在", "size": 405}),
            TimeoutError("read timed out at offset 4290, size 405"),
            {"state": False, "errno": 20018, "error": "文件不存在", "offset": 429, "count": 405},
            "HTTP 429 Too Many Requests",  # 不是结构化的回应：不认
            ["429"],
        ]
        for value in innocent:
            with self.subTest(value=value):
                self.assertEqual(errors.risk_reason(value), "")
        risky = [
            HTTPError("https://webapi.115.com/files", 405, "Method Not Allowed", {}, None),
            HTTPError("https://webapi.115.com/files", 429, "Too Many Requests", {}, None),
            type("HTTPStatusError", (Exception,), {"response": type("R", (), {"status_code": 429})()})("x"),
            OSError(5, {"state": False, "errno": 990009, "error": "操作太频繁，请稍后再试"}),
            {"state": False, "code": 405, "message": ""},
        ]
        for value in risky:
            with self.subTest(value=value):
                self.assertTrue(errors.risk_reason(value))

    def test_innocent_failure_does_not_trigger_global_cooldown(self):
        class Base:
            def request(self, url, method="GET", payload=None, *, async_=False, **kwargs):
                raise RuntimeError("{'state': False, 'error': '转存失败：Show.S02E405.2160p.mkv 大小 429 字节'}")

        managed = self.store._managed_client_class(Base)()
        with self.assertRaises(RuntimeError):
            managed.request("https://webapi.115.com/share/receive")
        self.assertIsNone(self.store.cooldown())

    def test_write_postponed_by_115_is_retried_later_not_sent_again_via_cookie(self):
        """115 还在执行上一个操作时推迟了这次写请求：抛 StorageBusy 稍后重试，不当令牌失效改走 cookie 再发一次。"""
        cookie, open_client = install_fake_p115(self.store)
        self.store.save_tokens("a", "r", 100195125)
        open_client.fs_delete_open = lambda payload: {'state': False, 'errno': 990009, 'code': 990009, 'error': '删除[.reelay-other]操作尚未执行完成，请稍后再试！'}
        with self.assertRaises(StorageBusy) as caught:
            self.store.delete([5])
        self.assertIn("还在执行上一个操作", str(caught.exception))
        self.assertGreater(caught.exception.until, time.time())
        self.assertEqual(cookie.deletes, [])
        self.assertIsNone(self.store.cooldown())
        self.store.clear_oauth()  # 只有 cookie 时一样
        cookie.fs_delete = lambda payload: {'state': False, 'errno': 990009, 'code': 990009, 'error': '删除[.reelay-other]操作尚未执行完成，请稍后再试！'}
        with self.assertRaises(StorageBusy):
            self.store.delete([5])

    def test_mkdir_never_sends_a_second_create(self):
        """建目录请求发出后拿不到目录 ID（成功却没返回、同名已存在、超时）：抛 MkdirUnresolved 交给调用方读回，
        不换一条路再建一次（以前会用 SDK 的 app 接口再建，多出同名目录）。"""
        cookie, open_client = install_fake_p115(self.store)
        cases = {
            "成功却没有 ID": lambda payload: cookie.mkdirs.append(payload) or {"state": True},
            "同名已存在": lambda payload: cookie.mkdirs.append(payload) or {
                "state": False, "errno": 20004, "error": "该目录名称已存在。"},
            "同名已存在（异常）": lambda payload: cookie.mkdirs.append(payload) or (_ for _ in ()).throw(
                OSError(17, {"state": False, "errno": 20004, "error": "该目录名称已存在。"})),
            "超时": lambda payload: cookie.mkdirs.append(payload) or (_ for _ in ()).throw(TimeoutError("read timed out")),
        }
        for label, mkdir in cases.items():
            with self.subTest(label):
                cookie.mkdirs.clear()
                cookie.fs_mkdir = mkdir
                with self.assertRaises(MkdirUnresolved):
                    self.store.mkdir(1, "x")
                self.assertEqual(cookie.mkdirs, [{"cname": "x", "pid": 1}])
        cookie.fs_mkdir = lambda payload: {"state": False, "errno": 20001, "error": "目录名称不能为空"}
        with self.assertRaisesRegex(RuntimeError, "115 拒绝建目录：目录名称不能为空"):
            self.store.mkdir(1, "")
        cookie.fs_mkdir = lambda payload: {"state": False, "errno": 990009, "error": "建目录操作尚未执行完成，请稍后再试！"}
        with self.assertRaises(StorageBusy):
            self.store.mkdir(1, "x")

    def test_oauth_mkdir_without_id_is_not_repeated_via_cookie(self):
        cookie, open_client = install_fake_p115(self.store)
        self.store.save_tokens("a", "r", 100195125)
        for label, resp in {"没有 ID": {"state": True, "data": {}},
                            "同名已存在": {"state": False, "code": 20004, "message": "该目录名称已存在"}}.items():
            with self.subTest(label):
                FakeOpenClient.calls.clear()
                open_client.fs_mkdir_open = lambda payload, resp=resp: FakeOpenClient.calls.append(payload) or resp
                with self.assertRaises(MkdirUnresolved):
                    self.store.mkdir(1, "x")
                self.assertEqual(len(FakeOpenClient.calls), 1)
                self.assertEqual(cookie.mkdirs, [])
        open_client.fs_mkdir_open = lambda payload: {"state": True, "data": {"file_id": "555", "file_name": "x"}}
        self.assertEqual(self.store.mkdir(1, "x"), {"id": 555, "name": "x"})

    def test_oauth_refresh_failure_falls_back_to_cookie(self):
        """refresh_token 过期（40140119）是令牌失效：改走 cookie，而不是让写请求失败。"""
        cookie, _ = install_fake_p115(self.store)
        self.store.save_tokens("a", "r", 100195125)
        FakeOpenClient.fail = OSError(80, {"state": 0, "errno": 40140119, "error": "refresh_token 已过期"})
        self.assertEqual(self.store.mkdir(1, "x")["id"], 999)
        self.assertEqual(cookie.mkdirs, [{"cname": "x", "pid": 1}])

    def test_write_without_any_credential_raises(self):
        with self.assertRaises(RuntimeError):
            self.store.mkdir(1, "z")
        with self.assertRaises(RuntimeError):
            self.store.rename(1, "z")
        with self.assertRaises(RuntimeError):
            self.store.move(1, 2)
        with self.assertRaises(RuntimeError):
            self.store.delete([1])

    def test_oauth_ping_active_and_expired(self):
        _, open_client = install_fake_p115(self.store)
        self.store.save_tokens("a", "r", 100195125)
        self.assertEqual(self.store.ping_oauth(force=True), auth115.AuthState.ACTIVE)
        FakeOpenClient.fail = RuntimeError("[40140125]")
        self.assertEqual(self.store.ping_oauth(force=True), auth115.AuthState.EXPIRED)

    def test_qr_start_and_status_without_network_using_fakes(self):
        # 用假的开放平台模块驱动 qr_start / qr_status 状态机
        store = self.store

        class FakeP115Open:
            @staticmethod
            def login_qrcode_token_open(app_id, **_kw):
                return {"code": 0, "data": {"uid": "u1", "time": 1, "sign": "s",
                                            "qrcode": "https://115.com/scan/dg-u1"}}

            @staticmethod
            def login_qrcode_scan_status(payload, **_kw):
                return {"data": {"status": 1}}

            @staticmethod
            def login_qrcode_access_token_open(uid, **_kw):
                return {"data": {"access_token": "qa", "refresh_token": "qr"}}

        fake = type("M", (), {"P115OpenClient": FakeP115Open})()
        with patch.dict("sys.modules", {"p115client": fake}):
            info = store.qr_start()
            self.assertEqual(info["uid"], "u1")
            r = store.qr_status("u1")
            self.assertEqual(r["status"], 1)
            self.assertFalse(r["authenticated"])
            # status=2 时落 token
            FakeP115Open.login_qrcode_scan_status = staticmethod(
                lambda payload, **_kw: {"data": {"status": 2}})
            r2 = store.qr_status("u1")
            self.assertTrue(r2["authenticated"])
            self.assertTrue(store.has_oauth)

    def test_cookie_qr_start_and_status_persists_cookie(self):
        store = self.store

        class FakeP115Cookie:
            @staticmethod
            def login_qrcode_token(**_kw):
                return {"state": 1, "data": {"uid": "cu1", "time": 1, "sign": "s"}}

            @staticmethod
            def login_qrcode_scan_status(payload, **_kw):
                return {"state": 1, "data": {"status": 2}}

            @staticmethod
            def login_qrcode_scan_result(uid, app, **_kw):
                self.assertEqual((uid, app), ("cu1", "tv"))
                return {"state": 1, "data": {"cookie": {
                    "UID": "1_A1_2", "CID": "c", "SEID": "s", "KID": "k",
                }}}

        fake = type("M", (), {"P115Client": FakeP115Cookie})()
        with patch.dict("sys.modules", {"p115client": fake}), \
                patch.object(store, "ping_cookie", return_value=auth115.AuthState.ACTIVE):
            info = store.cookie_qr_start()
            self.assertEqual(info["app"], "tv")
            result = store.cookie_qr_status("cu1")
            self.assertTrue(result["authenticated"])
            self.assertIn("UID=1_A1_2", store.cookies)
            self.assertEqual(self.cred.stat().st_mode & 0o777, 0o600)

    def test_managed_client_applies_lane_gate_and_enters_cooldown(self):
        class Gate:
            qps = P115_DEFAULTS["open_qps"]

            def __init__(self):
                self.calls = 0

            def acquire(self, qps):
                self.calls += 1

        class Base:
            def request(self, url, method="GET", payload=None, *, async_=False, **kwargs):
                return {"code": 429, "message": "操作频繁"}

        gate = Gate()
        self.store._gates["open"] = gate
        managed = self.store._managed_client_class(Base)()
        before = time.time()
        with self.assertRaises(errors.RiskRefused) as caught:  # 触发冷却的这一次也按 StorageBusy 处理
            managed.request("https://proapi.115.com/open/ufile/files")
        self.assertEqual(caught.exception.response["code"], 429)
        self.assertEqual(gate.calls, 1)
        self.assertGreaterEqual(self.store._cooldown_until, before + 1)

    def test_rate_limits_follow_system_config_without_restart(self):
        self.assertIsNone(auth115.CredentialStore().path)  # 没指定文件时只在内存里，不读本机的真实凭证
        self.assertEqual(self.store.status()["traffic"]["share_qps"], 1.0)
        with runtime.scope({"p115": {"share_qps": 0.5, "risk_cooldown_sec": 60}}), \
                patch("reelay.providers.storage.auth115.rate.time.sleep") as sleep:
            self.assertEqual(self.store.status()["traffic"]["share_qps"], 0.5)
            self.assertEqual(errors.risk_cooldown_sec(), 60)
            self.store._wait_for_request("share")  # 限流器按新的速率工作：两次请求至少间隔 2 秒
            self.store._wait_for_request("share")
            self.assertAlmostEqual(sleep.call_args.args[0], 2.0, delta=0.1)

    def test_rate_lane_and_risk_cooldown(self):
        self.assertEqual(self.store._request_lane("https://proapi.115.com/open/ufile/files"), "open")
        self.assertEqual(self.store._request_lane("https://webapi.115.com/share/receive"), "share")
        self.assertEqual(self.store._request_lane("https://webapi.115.com/files"), "cookie")
        before = time.time()
        risk = {"code": 429, "message": "操作频繁"}
        with self.assertRaises(errors.RiskRefused) as caught:  # 触发冷却的这一次同样按 StorageBusy 处理
            self.store._governed("cookie", lambda: risk)
        self.assertIs(caught.exception.response, risk)
        self.assertGreaterEqual(self.store._cooldown_until, before + 1)
        self.assertEqual(caught.exception.until, self.store._cooldown_until)
        self.assertTrue(self.store.status()["traffic"]["cooling_down"])

    def test_qr_expired_session_removed(self):
        store = self.store

        class FakeP115Open:
            @staticmethod
            def login_qrcode_token_open(app_id, **_kw):
                return {"code": 0, "data": {"uid": "u2", "time": 1, "sign": "s",
                                            "qrcode": "https://115.com/scan/dg-u2"}}

            @staticmethod
            def login_qrcode_scan_status(payload, **_kw):
                return {"data": {"status": -1}}

        fake = type("M", (), {"P115OpenClient": FakeP115Open})()
        with patch.dict("sys.modules", {"p115client": fake}):
            store.qr_start()
            r = store.qr_status("u2")
            self.assertEqual(r["status"], -1)
            with self.assertRaises(KeyError):
                store.qr_status("u2")

    def test_oauth_auto_refresh_keeps_client_cache_and_active_state(self):
        self.store.save_tokens("old-a", "old-r")
        from p115client import check_response
        fake = type("M", (), {"P115OpenClient": FakeOpenClient, "check_response": staticmethod(check_response)})()
        with patch.dict("sys.modules", {"p115client": fake}):
            client = self.store.open_client()
            self.store.oauth_state = auth115.AuthState.ACTIVE
            self.store.oauth_checked_at = time.time()
            client.refresh_access_token()
            # 自动续期不应销毁当前复用的客户端实例，也不应把已探活的 ACTIVE 状态重置为 UNKNOWN
            self.assertIs(self.store.open_client(), client)
            self.assertEqual(self.store.oauth_state, auth115.AuthState.ACTIVE)
            self.assertEqual(self.store.access_token, "new-a")
            self.assertEqual((client.access_token, client.refresh_token), ("new-a", "new-r"))
            self.assertEqual(FakeOpenClient.refreshes, ["old-r"])

    def test_status_merges_shared_worker_health_and_cooldown(self):
        self.store.set_cookies("UID=1;CID=2;SEID=3")
        now = time.time()
        health = {
            "p115_cookie": {"status": auth115.AuthState.ACTIVE, "error": "", "updated_at": now + 10},
        }
        cooldown = {"until": now + 300, "reason": "操作太频繁"}
        st = self.store.status(health=health, cooldown=cooldown)
        self.assertEqual(st["cookie"]["state"], auth115.AuthState.ACTIVE)
        self.assertEqual(st["cookie"]["checked_at"], now + 10)
        self.assertTrue(st["traffic"]["cooling_down"])
        self.assertEqual(st["traffic"]["cooldown_reason"], "操作太频繁")
        # 重新扫码更新 cookie 后，Worker 之前的旧 EXPIRED 观察不能覆盖新凭证
        stale_health = {
            "p115_cookie": {"status": auth115.AuthState.EXPIRED, "error": "过期", "updated_at": now - 60},
        }
        st_after = self.store.status(health=stale_health)
        self.assertEqual(st_after["cookie"]["state"], auth115.AuthState.UNKNOWN)

    def test_reload_detects_any_other_writer_even_with_same_mtime_and_size(self):
        """另一个进程的写入（哪怕 mtime 与大小都和我们写的一样，如 NAS 上粗粒度的 mtime）也要热加载。"""
        self.store.set_cookies("UID=1;CID=A")
        worker = auth115.CredentialStore(self.cred)
        self.assertEqual(worker.cookies, "UID=1;CID=A")
        mine = self.cred.stat()
        other = self.cred.with_name("other.json")
        other.write_text(self.cred.read_text(encoding="utf-8").replace("CID=A", "CID=B"), encoding="utf-8")
        os.utime(other, ns=(mine.st_atime_ns, mine.st_mtime_ns))
        self.assertEqual(other.stat().st_size, mine.st_size)
        other.replace(self.cred)  # 另一个进程原子替换：inode 变了
        self.assertTrue(self.store.reload_if_changed())
        self.assertEqual(self.store.cookies, "UID=1;CID=B")
        self.assertFalse(self.store.reload_if_changed())
        self.assertEqual(worker.cookies, "UID=1;CID=B")

    def test_write_between_our_replace_and_stat_is_not_mistaken_for_ours(self):
        """签名取自我们写的那个文件：替换之后另一个进程立刻又写了一次，也认得出来。"""
        original_replace = Path.replace

        def replace_then_other_writer(path, target):
            result = original_replace(path, target)
            if Path(target) == self.cred and not getattr(self, "_raced", False):
                self._raced = True
                temp = self.cred.with_name("racer.json")
                temp.write_text(json.dumps({"cookies": "UID=2;CID=RACE"}), encoding="utf-8")
                original_replace(temp, self.cred)
            return result

        with patch.object(Path, "replace", replace_then_other_writer):
            self.store.set_cookies("UID=1;CID=MINE")
        self.assertTrue(self.store.reload_if_changed())
        self.assertEqual(self.store.cookies, "UID=2;CID=RACE")

    def test_lock_files_keep_their_names(self):
        """凭证文件锁 <凭证>.lock 与刷新锁 <凭证>.refresh.lock：与旧版本、其他进程用同一个文件才能互斥。"""
        with self.store._file_lock():
            self.assertTrue(self.cred.with_name("creds.json.lock").exists())
        with self.store._refresh_file_lock():
            self.assertTrue(self.cred.with_name("creds.json.refresh.lock").exists())
            # 刷新锁与文件锁是两把锁：持有刷新锁时仍能保存刷新后的令牌（锁顺序 刷新锁 → 文件锁）
            self.store.save_tokens("a", "r", 100195125)
        with filelock.exclusive(self.cred, blocking=False) as got:
            self.assertTrue(got)

    def test_saved_cooldown_is_adopted_only_when_it_ends_later(self):
        now = time.time()
        self.assertIsNone(self.store.sync_cooldown({"until": now - 5, "reason": "已结束"}))
        until, reason = self.store.sync_cooldown({"until": now + 600, "reason": "另一个进程触发"})
        self.assertEqual((until, reason), (now + 600, "另一个进程触发"))
        self.store.sync_cooldown({"until": now + 60, "reason": "更早结束"})
        self.assertEqual(self.store.cooldown(), (now + 600, "另一个进程触发"))
        self.assertEqual(self.store.sync_cooldown(None), (now + 600, "另一个进程触发"))

    def test_clearing_the_data_dir_restores_in_memory_credential_store(self):
        from reelay.core import paths
        previous = paths.configured_data_dir()
        self.addCleanup(paths.use_data_dir, previous)
        with tempfile.TemporaryDirectory() as tmp:
            paths.use_data_dir(Path(tmp))
            self.assertEqual(auth115.get_store().path, Path(tmp) / auth115.CREDENTIALS_NAME)
            paths.use_data_dir(None)
            self.assertIsNone(paths.configured_data_dir())
            self.assertIsNone(auth115._store)  # 惰性重建：数据目录变了只丢掉旧实例，用到时才按新目录建
            self.assertIsNone(auth115.get_store().path)


class TestFailureClassification(unittest.TestCase):
    """115 回应与请求异常的分类：以真实 SDK 与 HTTP 库的形状为准。"""

    def test_state_zero_is_a_failure_like_in_the_sdk(self):
        for resp in ({"state": 0, "code": 40140123, "message": "access_token 格式错误（防篡改）", "data": []},
                     {"state": False, "errno": 99, "error": "请重新登录"}):
            with self.subTest(resp=resp):
                self.assertTrue(errors.failed(resp))
                self.assertIsNotNone(errors.rejected(resp))
                self.assertIsNotNone(sdk_error(resp))  # SDK 同样当作失败
        for resp in ({"state": 1, "code": 0, "data": {}}, {"state": True}, {"data": []}, None, "x"):
            with self.subTest(resp=resp):
                self.assertFalse(errors.failed(resp))
        self.assertEqual(errors.rejected({"state": 0, "errno": 99}), "errno: 99")
        self.assertEqual(errors.rejected({"state": 0, "errcode": 911, "error_msg": "请验证账号"}), "请验证账号（errno: 911）")
        self.assertIs(errors.rejection(sdk_error({"state": 0, "code": 20009, "message": "父目录不存在。"}))["code"], 20009)

    def test_auth_failures_are_seen_without_text_and_from_http_401(self):
        auth = [
            str(HTTP_401),                                                            # HTTP Error 401: Unauthorized
            f"115 拒绝删除：{errors.rejected({'state': 0, 'errno': 99})}",             # 回应没有说明
            str(sdk_error({"state": False, "errno": 990001, "error": "登陆超时，请重新登陆。"})),
            str(sdk_error({"state": 0, "errno": 40101032, "error": "请重新登录"})),
            str(errors.AuthExpired("请重新登录（errno: 99）")),
            str(sdk_error({"state": False, "errno": "99"})),             # 错误码写成字符串：{'errno': '99'}
            str(sdk_error({"state": 0, "code": "40101032", "message": ""})),
        ]
        for text in auth:
            with self.subTest(text=text):
                self.assertTrue(errors.is_auth_failure(text))
        self.assertTrue(errors.is_auth_error(HTTP_401, errors.AUTH_ERRNOS))
        # httpx 一类的异常：文字里没有「HTTP Error 401」，状态码在响应上
        status_error = type("HTTPStatusError", (Exception,), {"response": type("R", (), {"status_code": 401})()})
        self.assertTrue(errors.is_auth_error(status_error("Client error for url"), errors.AUTH_ERRNOS))
        self.assertFalse(errors.is_auth_error(RuntimeError("列目录失败"), errors.AUTH_ERRNOS))
        wrapped = RuntimeError("列目录失败")
        wrapped.__cause__ = HTTP_401
        self.assertTrue(errors.is_auth_error(wrapped, errors.AUTH_ERRNOS))
        not_auth = [
            "[Errno 99] Cannot assign requested address",  # 本机网络错误，不是 115 的 errno 99
            str(sdk_error({"state": False, "errno": 990009, "error": "删除[x]操作尚未执行完成，请稍后再试！"})),
            str(HTTPError("https://webapi.115.com/files", 403, "Forbidden", {}, None)),
            "S01E401.mkv 转存超时",
            str(sdk_error({"state": False, "errno": "990009", "error": ""})),  # 带引号也按完整数字比，990009 不是 99
        ]
        for text in not_auth:
            with self.subTest(text=text):
                self.assertFalse(errors.is_auth_failure(text))

    def test_risk_is_read_from_structured_fields_but_not_from_file_names(self):
        risky = [
            {"state": False, "errcode": 911, "error_msg": "请验证账号"},
            {"state": False, "errNo": 429},
            {"state": False, "error_msg": "操作太频繁，请稍后再试"},
            {"state": 0, "code": 0, "message": "已达到访问上限"},
            sdk_error({"state": False, "errno": 911, "error": "请验证账号"}),
        ]
        for value in risky:
            with self.subTest(value=value):
                self.assertTrue(errors.risk_reason(value))
        innocent = [
            {"state": False, "errno": 20018, "error": "文件「风控实录.S01E01.mkv」不存在"},
            {"state": False, "error": "移动[风控纪录片]失败"},
            {"state": False, "errno": 20004, "error": "该目录名称已存在。"},
        ]
        for value in innocent:
            with self.subTest(value=value):
                self.assertEqual(errors.risk_reason(value), "")

    def test_connection_failures_from_the_http_library_are_known_not_sent(self):
        for exc in (connect_refused(), ConnectTimeoutError("connect timed out"), NewConnectionError(None, "refused")):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(errors.not_sent(exc))
        sent = [ReadTimeoutError(None, "/x", "read timed out"),
                MaxRetryError(None, "/x", ReadTimeoutError(None, "/x", "read timed out")), TimeoutError("timed out")]
        for exc in sent:
            with self.subTest(exc=repr(exc)):
                self.assertFalse(errors.not_sent(exc))


class TestCredentialStoreFailures(unittest.TestCase):
    """凭证中心在真实失败形状下的行为：state 为 0、HTTP 401、连接没建立、目标不存在、风控、冷却期间探活。"""

    def setUp(self):
        from tests.fakes import fast_fsync
        self.enterContext(fast_fsync())
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cred = Path(self.tmp.name) / "creds.json"
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        FakeOpenClient.fail = None
        FakeOpenClient.calls = []
        FakeOpenClient.refreshes = []
        self.store = auth115.CredentialStore(self.cred)

    def install(self, *, oauth=True):
        cookie, open_client = install_fake_p115(self.store)
        self.addCleanup(self.store._teardown)
        if oauth:
            self.store.save_tokens("a", "r", 100195125)
        return cookie, open_client

    def test_reload_racing_a_save_keeps_the_saved_credentials(self):
        """一开始没有凭证文件，热加载与扫码保存同时进行：热加载不能把刚保存的凭证当成「文件被删」清掉。"""
        original = self.store._signature
        saver = threading.Thread(target=self.store.set_cookies, args=("UID=1;CID=2;SEID=3",))

        def signature():
            sig = original()
            if not saver.is_alive() and saver.ident is None:
                saver.start()
                saver.join(timeout=0.5)  # 签名在锁外取时，保存就在这期间完成
            return sig

        self.store._signature = signature
        self.store.reload_if_changed()
        saver.join()
        self.store._signature = original
        self.assertEqual(self.store._data.get("cookies"), "UID=1;CID=2;SEID=3")  # 不经再次热加载
        self.assertIsNotNone(self.store._file_sig)

    def test_refresh_throttled_falls_back_to_cookie_and_is_not_an_expiry(self):
        """「access_token 刷新太频繁」：换令牌被限，写请求没有执行，改走 cookie；令牌本身没失效，探活不判为失效。
        「access_token 刷新失败」：令牌换不出来，同样改走 cookie，探活判为失效（需要重新授权）。"""
        cookie, open_client = self.install()
        for code, probed in ((40140117, auth115.AuthState.ERROR), (40140121, auth115.AuthState.EXPIRED)):
            with self.subTest(code=code):
                failure = sdk_error({"state": 0, "code": code, "message": "access_token 刷新失败"})

                def refused(payload, failure=failure):
                    raise failure
                open_client.fs_rename_open = refused
                open_client.fs_files_open = refused
                cookie.renames.clear()
                self.store.rename(5, "n.mkv")
                self.assertEqual(cookie.renames, [(5, "n.mkv")])
                self.assertEqual(self.store.ping_oauth(force=True), probed)

    def test_oauth_refusals_with_state_zero(self):
        cookie, open_client = self.install()
        # 令牌失效（开放平台回 state 0）：改走 cookie，只建一次
        open_client.fs_mkdir_open = lambda payload: {"state": 0, "code": 40140123, "message": "access_token 格式错误（防篡改）",
                                                     "data": []}
        self.assertEqual(self.store.mkdir(1, "x"), {"id": 999, "name": "x"})
        self.assertEqual(cookie.mkdirs, [{"cname": "x", "pid": 1}])
        # 115 还在执行上一个删除：到点再试，不改走 cookie 再发一次
        open_client.fs_delete_open = lambda ids: {"state": 0, "code": 990009,
                                                  "message": "删除[x]操作尚未执行完成，请稍后再试！"}
        with self.assertRaises(StorageBusy):
            self.store.delete([5])
        # 风控（请验证账号）：请求治理在这一次就抛 StorageBusy，没有执行，不改走 cookie，冷却结束再试
        open_client.fs_move_open = lambda payload: self.store._governed(
            "open", lambda: {"state": 0, "code": 911, "message": "请验证账号"})
        with self.assertRaises(StorageBusy):
            self.store.move(5, 9)
        self.store._cooldown_until = 0.0
        # 要改名的文件已不存在：FileNotFoundError（整理据此重建目录再试）
        open_client.fs_rename_open = lambda payload: {"state": 0, "code": 20018, "message": "文件不存在或已删除。"}
        with self.assertRaises(WriteTargetMissing) as caught:
            self.store.rename(5, "n.mkv")
        self.assertIsInstance(caught.exception, FileNotFoundError)
        self.assertEqual((cookie.deletes, cookie.moves, cookie.renames), ([], [], []))
        # 其余明确拒绝：WriteRejected，不改走 cookie
        open_client.fs_rename_open = lambda payload: {"state": 0, "code": 20003, "message": "文件名不能包含特殊字符"}
        with self.assertRaises(WriteRejected):
            self.store.rename(5, "n.mkv")
        self.assertEqual(cookie.renames, [])

    def test_oauth_writes_not_executed_fall_back_to_cookie(self):
        cookie, open_client = self.install()
        for failure in (HTTP_401, connect_refused(), ConnectTimeoutError("connect timed out"),
                        sdk_error({"state": 0, "errno": 40140125, "error": "access_token 无效"})):
            with self.subTest(failure=type(failure).__name__):
                cookie.renames.clear()
                FakeOpenClient.fail = failure
                self.store.rename(5, "n.mkv")
                self.assertEqual(cookie.renames, [(5, "n.mkv")])
        FakeOpenClient.fail = ReadTimeoutError(None, "/open/ufile/update", "read timed out")  # 已发出、结果不明
        cookie.renames.clear()
        with self.assertRaises(ReadTimeoutError):
            self.store.rename(5, "n.mkv")
        self.assertEqual(cookie.renames, [])

    def test_missing_parent_or_target_is_file_not_found(self):
        cookie, _ = self.install(oauth=False)
        cookie.fs_mkdir = lambda payload: {"state": False, "errno": 20009, "error": "父目录不存在。"}
        with self.assertRaises(FileNotFoundError):
            self.store.mkdir(1, "Season 01")
        cookie.fs_move = lambda payload, pid=None: (_ for _ in ()).throw(
            sdk_error({"state": False, "errno": 20009, "error": "父目录不存在。"}))
        with self.assertRaises(WriteTargetMissing):
            self.store.move(5, 9)

    def test_mkdir_never_takes_the_root_or_the_parent_as_the_new_directory(self):
        cookie, open_client = self.install()
        unusable = {
            "外层 cid 为 0": {"state": 1, "cid": 0, "data": {"file_id": "123", "file_name": "x"}},
            "file_id 为 \"0\"": {"state": 1, "data": {"file_id": "0", "file_name": "x"}},
            "只有父目录": {"state": 1, "data": {"cid": "7", "file_name": "x"}},
            "ID 互相矛盾": {"state": 1, "cid": "5", "data": {"file_id": "6"}},
        }
        for label, resp in unusable.items():
            with self.subTest(label):
                FakeOpenClient.calls.clear()
                open_client.fs_mkdir_open = lambda payload, resp=resp: FakeOpenClient.calls.append(payload) or resp
                with self.assertRaises(MkdirUnresolved):
                    self.store.mkdir(7, "x")
                self.assertEqual(len(FakeOpenClient.calls), 1)  # 交给调用方读回，不再建
        self.assertEqual(cookie.mkdirs, [])
        open_client.fs_mkdir_open = lambda payload: {"state": 1, "cid": "123", "data": {"file_id": "123"}}
        self.assertEqual(self.store.mkdir(7, "x")["id"], 123)

    def test_probes_read_state_zero_http_401_and_bare_error_codes(self):
        cookie, open_client = self.install()
        expired = {
            "请重新登录": lambda payload, **kw: {"state": False, "errno": 99, "error": "请重新登录"},
            "没有说明的 errno 99": lambda payload, **kw: {"state": False, "errno": 99},
            "被下线（990001）": lambda payload, **kw: {"state": 0, "errno": 990001},
            "HTTP 401": lambda payload, **kw: (_ for _ in ()).throw(HTTP_401),
        }
        for label, answer in expired.items():
            with self.subTest(label):
                cookie.fs_files = answer
                self.assertEqual(self.store.ping_cookie(force=True), auth115.AuthState.EXPIRED)
        cookie.fs_files = lambda payload, **kw: {"state": 0, "errno": 40110000, "error": "请求异常需要重试"}
        self.assertEqual(self.store.ping_cookie(force=True), auth115.AuthState.ERROR)
        open_client.fs_files_open = lambda payload, **kw: {"state": 0, "code": 40140125,
                                                           "message": "access_token 无效（已过期或者已解除授权）"}
        self.assertEqual(self.store.ping_oauth(force=True), auth115.AuthState.EXPIRED)
        open_client.fs_files_open = lambda payload, **kw: (_ for _ in ()).throw(HTTP_401)
        self.assertEqual(self.store.ping_oauth(force=True), auth115.AuthState.EXPIRED)
        open_client.fs_files_open = lambda payload, **kw: {"state": 1, "code": 0, "data": []}
        self.assertEqual(self.store.ping_oauth(force=True), auth115.AuthState.ACTIVE)

    def test_probe_during_cooldown_reports_no_result_and_keeps_the_last_state(self):
        cookie, open_client = self.install()
        # 与托管客户端一样经过请求治理（install_fake_p115 的假客户端没有托管包装）
        cookie.fs_files = lambda payload, **kw: self.store._governed("cookie", lambda: {"state": True, "data": []})
        open_client.fs_files_open = lambda payload, **kw: self.store._governed("open", lambda: {"state": 1, "data": []})
        self.assertEqual(self.store.ping_cookie(force=True), auth115.AuthState.ACTIVE)
        self.assertEqual(self.store.ping_oauth(force=True), auth115.AuthState.ACTIVE)
        checked = self.store.cookie_checked_at
        self.store._enter_cooldown("操作太频繁")
        self.assertEqual(self.store.ping_cookie(force=True), auth115.AuthState.UNKNOWN)
        self.assertEqual(self.store.ping_oauth(force=True), auth115.AuthState.UNKNOWN)
        self.assertEqual((self.store.cookie_state, self.store.cookie_checked_at), (auth115.AuthState.ACTIVE, checked))

    def test_rate_gate_rechecks_the_cooldown_after_waiting_in_line(self):
        """排队等待期间别的请求触发了风控：醒来后不再发出。"""
        with patch("reelay.providers.storage.auth115.rate.time.sleep",
                   side_effect=lambda seconds: self.store._enter_cooldown("排队期间触发风控")):
            self.store._wait_for_request("share")  # 第一个不用等
            with self.assertRaises(StorageBusy):
                self.store._wait_for_request("share")

    def test_reload_resets_probe_state_and_forgets_deleted_credentials(self):
        self.store.set_cookies("UID=1;CID=A")
        self.store.save_tokens("a", "r", 100195125)
        now = time.time()
        self.store.cookie_state, self.store.cookie_checked_at = auth115.AuthState.ACTIVE, now
        self.store.oauth_state, self.store.oauth_checked_at = auth115.AuthState.ACTIVE, now
        other = auth115.CredentialStore(self.cred)  # 另一个进程（如 Web 扫码）
        other.set_cookies("UID=1;CID=B")
        self.assertTrue(self.store.reload_if_changed())
        self.assertEqual((self.store.cookie_state, self.store.cookie_checked_at), (auth115.AuthState.UNKNOWN, 0.0))
        self.assertEqual(self.store.oauth_state, auth115.AuthState.ACTIVE)  # 令牌没变
        other.save_tokens("a2", "r2", 100195125)
        self.assertTrue(self.store.reload_if_changed())
        self.assertEqual((self.store.oauth_state, self.store.oauth_checked_at), (auth115.AuthState.UNKNOWN, 0.0))
        self.cred.unlink()  # 用户删掉凭证文件：按未登录处理，不能继续用内存里的旧凭证
        self.assertFalse(self.store.has_cookie)
        self.assertFalse(self.store.has_oauth)
        self.assertIsNone(self.store.cookie_client())
        self.assertFalse(self.store.reload_if_changed())

    def fake_open_module(self):
        fake = type("M", (), {"P115OpenClient": FakeOpenClient,
                              "check_response": staticmethod(sdk_check_response)})()
        patcher = patch.dict("sys.modules", {"p115client": fake})
        patcher.start()
        self.addCleanup(patcher.stop)

    def no_rate_wait(self):
        """限流器不真的等（风控冷却照常检查）。"""
        sleep = patch("reelay.providers.storage.auth115.rate.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def test_token_refresh_goes_through_traffic_governance(self):
        self.store.save_tokens("old-a", "old-r", 100195125)
        self.fake_open_module()
        self.store._enter_cooldown("操作太频繁")
        with self.assertRaises(StorageBusy):  # 冷却期间不发续期请求
            self.store.refresh_oauth_if_due(force=True)
        self.assertEqual(FakeOpenClient.refreshes, [])
        self.store._cooldown_until = 0.0
        gate_calls = []
        original = self.store._gates["open"].acquire
        self.store._gates["open"].acquire = lambda qps: gate_calls.append(qps) or original(qps)
        self.assertTrue(self.store.refresh_oauth_if_due(force=True))
        self.assertEqual((FakeOpenClient.refreshes, len(gate_calls)), (["old-r"], 1))
        self.assertEqual((self.store.access_token, self.store.refresh_token), ("new-a", "new-r"))
        # 续期回应是风控：进入全局冷却，这一次同样抛 StorageBusy
        with patch.object(FakeOpenClient, "login_refresh_token_open",
                          staticmethod(lambda token, **kw: {"state": 0, "code": 0, "message": "已达到访问上限"})):
            with self.assertRaises(errors.RiskRefused):
                self.store.refresh_oauth_if_due(force=True)
        self.assertIsNotNone(self.store.cooldown())

    def test_open_client_with_only_a_refresh_token_refreshes_under_the_refresh_lock(self):
        self.store.save_tokens("", "only-r", 100195125)
        self.fake_open_module()
        held = []

        def refresh(token, **kw):
            held.append(self.store._refresh_lock.locked())
            return {"state": 1, "code": 0, "data": {"access_token": "fresh-a", "refresh_token": "fresh-r"}}

        with patch.object(FakeOpenClient, "login_refresh_token_open", staticmethod(refresh)):
            client = self.store.open_client()
        self.assertEqual(held, [True])
        self.assertEqual((client.access_token, client.refresh_token), ("fresh-a", "fresh-r"))  # 构造时就有令牌
        self.assertEqual(self.store.access_token, "fresh-a")
        self.assertIs(self.store.open_client(), client)

    def test_a_throttled_refresh_is_not_retried_for_a_while(self):
        """开放平台说令牌换得太频繁（40140117）后，一段时间内不再去换：直接报同一个错误码，写请求据此改用 cookie。"""
        self.store.save_tokens("a1", "r1", 100195125)
        self.fake_open_module()
        calls = []

        def throttled(token, **kw):
            calls.append(token)
            return {"state": 0, "code": errors.OPEN_REFRESH_THROTTLED, "message": "access_token 刷新太频繁"}

        with patch.object(FakeOpenClient, "login_refresh_token_open", staticmethod(throttled)):
            for _ in range(3):
                # 第一次是 115 的回应（SDK 抛 OSError），之后是退避期间直接报的同一个错误码
                with self.assertRaises((OSError, RuntimeError)) as caught:
                    self.store.refresh_oauth_if_due(force=True)
                self.assertTrue(errors.is_auth_error(caught.exception, errors.OPEN_FALLBACK_CODES))
                self.assertFalse(errors.is_auth_error(caught.exception, errors.AUTH_ERRNOS))  # 不是登录失效
            self.assertEqual(calls, ["r1"])
            self.store._refresh_throttled_until = 0.0  # 退避结束：再去换
            with self.assertRaises(OSError):
                self.store.refresh_oauth_if_due(force=True)
            self.assertEqual(calls, ["r1", "r1"])

    def test_only_the_throttled_code_starts_the_refresh_backoff(self):
        """只有错误码 40140117 才退避：refresh_token 真失效（99、40140121、只有「请重新登录」的说明）时照常报失效，
        探活判为 EXPIRED，下一次照样去换，不会被当成「换得太频繁」挡 5 分钟。"""
        self.fake_open_module()
        self.no_rate_wait()
        expiries = {
            "errno 99": {"state": 0, "code": 99, "message": "请重新登录"},
            "40140121": {"state": 0, "code": 40140121, "message": "access_token 刷新失败"},
            "只有说明": {"state": 0, "code": 40140116, "message": "refresh_token 无效，请重新登录"},
        }
        for label, answer in expiries.items():
            with self.subTest(label):
                self.store.save_tokens("", f"r-{label}", 100195125)
                calls = []

                def expired(token, answer=answer, calls=calls, **kw):
                    calls.append(token)
                    return answer
                with patch.object(FakeOpenClient, "login_refresh_token_open", staticmethod(expired)):
                    for _ in range(2):
                        with self.assertRaises(OSError):
                            self.store.refresh_oauth_if_due(force=True)
                    self.assertEqual(self.store.ping_oauth(force=True), auth115.AuthState.EXPIRED)
                self.assertEqual(self.store._refresh_throttled_until, 0.0)
                self.assertEqual(len(calls), 3)  # 每次都真的去换了

    def test_a_throttled_refresh_raised_by_the_request_itself_starts_the_backoff(self):
        """SDK 在发请求时就抛出带 40140117 的异常（不是返回失败的回应）：同样退避。"""
        self.store.save_tokens("a1", "r1", 100195125)
        self.fake_open_module()
        self.no_rate_wait()
        throttled = sdk_error({"state": 0, "code": errors.OPEN_REFRESH_THROTTLED, "message": "access_token 刷新太频繁"})

        def raises(token, **kw):
            raise throttled
        with patch.object(FakeOpenClient, "login_refresh_token_open", staticmethod(raises)), \
                self.assertRaises(OSError):
            self.store.refresh_oauth_if_due(force=True)
        self.assertGreater(self.store._refresh_throttled_until, time.time())

    def test_new_tokens_end_the_refresh_backoff(self):
        """退避说的是旧令牌：重新授权、清除授权、另一个进程换了令牌，或续期成功后，退避都作废。"""
        self.fake_open_module()
        self.no_rate_wait()
        throttled = staticmethod(lambda token, **kw: {"state": 0, "code": errors.OPEN_REFRESH_THROTTLED,
                                                      "message": "access_token 刷新太频繁"})
        fresh = staticmethod(lambda token, **kw: {"state": 1, "code": 0,
                                                  "data": {"access_token": "new-a", "refresh_token": "new-r"}})
        resets = {
            "重新授权": lambda: self.store.save_tokens("a2", "r2", 100195125),
            "清除授权": self.store.clear_oauth,
            "另一个进程换了令牌": lambda: auth115.CredentialStore(self.cred).save_tokens("a4", "r4", 100195125),
        }
        for label, reset in resets.items():
            with self.subTest(label):
                self.store.save_tokens("a1", "r1", 100195125)
                with patch.object(FakeOpenClient, "login_refresh_token_open", throttled), \
                        self.assertRaises(OSError):
                    self.store.refresh_oauth_if_due(force=True)
                self.assertGreater(self.store._refresh_throttled_until, time.time())
                reset()
                self.store.reload_if_changed()
                self.assertEqual(self.store._refresh_throttled_until, 0.0)
                if not self.store.has_oauth:
                    self.store.save_tokens("a3", "r3", 100195125)
                with patch.object(FakeOpenClient, "login_refresh_token_open", fresh):
                    self.assertTrue(self.store.refresh_oauth_if_due(force=True))  # 真的去换了
        # 续期成功同样作废（退避期间不会去换，这里模拟退避恰好过期后换成功）
        self.store._refresh_throttled_until = time.time() - 1
        with patch.object(FakeOpenClient, "login_refresh_token_open", fresh):
            self.store.refresh_oauth_if_due(force=True)
        self.assertEqual(self.store._refresh_throttled_until, 0.0)

    def test_refresh_adopts_tokens_another_process_already_rotated(self):
        self.store.save_tokens("a1", "r1", 100195125)
        self.fake_open_module()
        client = self.store.open_client()
        auth115.CredentialStore(self.cred).save_tokens("a2", "r2", 100195125)  # Web 进程已经续期过
        self.assertEqual(client.refresh_access_token(), {"access_token": "a2", "refresh_token": "r2"})
        self.assertEqual(FakeOpenClient.refreshes, [])  # 没有拿作废的 r1 再去换
        self.assertIs(self.store.open_client(), client)


class TestQrSessions(unittest.TestCase):
    def setUp(self):
        self.store = auth115.CredentialStore(None)

    def fake(self, scan, exchange):
        # 生产调用会带 timeout/retries 等 request_kwargs；旧替身只声明业务参数，这里统一吞掉附加关键字。
        def _scan(payload, **_kw):
            return scan(payload)

        def _exchange(uid, **_kw):
            return exchange(uid)

        class FakeP115Open:
            @staticmethod
            def login_qrcode_token_open(app_id, **_kw):
                return {"state": 1, "code": 0, "data": {"uid": "u1", "time": 1, "sign": "s",
                                                        "qrcode": "https://115.com/scan/dg-u1"}}

            login_qrcode_scan_status = staticmethod(_scan)
            login_qrcode_access_token_open = staticmethod(_exchange)

        patcher = patch.dict("sys.modules", {"p115client": type("M", (), {"P115OpenClient": FakeP115Open})()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_concurrent_polls_exchange_the_confirmation_once(self):
        exchanged = []

        def exchange(uid):
            exchanged.append(uid)
            time.sleep(0.05)  # 让另一个轮询赶上
            return {"state": 1, "data": {"access_token": "qa", "refresh_token": "qr"}}

        self.fake(lambda payload: {"state": 1, "data": {"status": 2}}, exchange)
        self.store.qr_start()
        start = threading.Barrier(2)

        def poll():
            start.wait()
            return self.store.qr_status("u1")

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: poll(), range(2)))
        self.assertEqual(exchanged, ["u1"])
        self.assertTrue(all(r["authenticated"] for r in results))
        self.assertEqual(self.store.access_token, "qa")
        with self.assertRaises(KeyError):  # 用过的会话不再接受轮询
            self.store.qr_status("u1")

    def test_failed_status_response_is_an_error_not_waiting(self):
        self.fake(lambda payload: {"state": 0, "code": 40199002, "message": "二维码已失效", "data": {}},
                  lambda uid: self.fail("不能换取令牌"))
        self.store.qr_start()
        with self.assertRaisesRegex(RuntimeError, "二维码已失效"):
            self.store.qr_status("u1")

    def test_failed_exchange_keeps_the_session_for_the_next_poll(self):
        answers = [{"state": 0, "code": 40140105, "message": "生成令牌失败"},
                   {"state": 1, "data": {"access_token": "qa", "refresh_token": "qr"}}]
        self.fake(lambda payload: {"state": 1, "data": {"status": 2}}, lambda uid: answers.pop(0))
        self.store.qr_start()
        with self.assertRaises(RuntimeError):
            self.store.qr_status("u1")
        self.assertTrue(self.store.qr_status("u1")["authenticated"])


class TestRequestTimeouts(unittest.TestCase):
    """所有 115 HTTP 出口都必须带显式超时并关闭 urllib3 库内隐藏重试（B1-1）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cred = Path(self.tmp.name) / "creds.json"
        self.store = auth115.CredentialStore(self.cred)
        for gate in self.store._gates.values():  # 单测不等待限流间隔
            gate.acquire = lambda qps: None

    def tearDown(self):
        self.tmp.cleanup()

    def _managed(self, captured, result=None):
        class Base:
            def request(self, url, method="GET", payload=None, *, async_=False, **kwargs):
                captured.append({"method": method, "kwargs": kwargs})
                return {} if result is None else result

        return self.store._managed_client_class(Base)()

    def test_request_timeout_builds_native_urllib3_timeout(self):
        from urllib3_future.util.timeout import Timeout
        from urllib3_future.connectionpool import HTTPConnectionPool

        t = auth115.rate.request_timeout(30)
        self.assertIsInstance(t, Timeout)
        self.assertEqual((t.connect_timeout, t.read_timeout), (10, 30))
        # 必须能被连接池原生解析（传元组会在这里抛 ValueError）
        resolved = HTTPConnectionPool("127.0.0.1")._get_timeout(t)
        self.assertEqual(resolved.read_timeout, 30)

    def test_managed_get_injects_read_timeout_and_disables_retry(self):
        captured = []
        self._managed(captured).request("https://webapi.115.com/files")
        kw = captured[0]["kwargs"]
        self.assertIs(kw["retries"], False)
        self.assertEqual((kw["timeout"].connect_timeout, kw["timeout"].read_timeout), (10, 30))

    def test_managed_post_injects_write_timeout(self):
        captured = []
        self._managed(captured).request("https://webapi.115.com/share/receive", method="POST", payload={})
        kw = captured[0]["kwargs"]
        self.assertEqual(kw["timeout"].read_timeout, 60)
        self.assertIs(kw["retries"], False)

    def test_explicit_timeout_and_retries_are_preserved(self):
        captured = []
        m = self._managed(captured)
        m.request("https://webapi.115.com/files", timeout=15, retries=3)
        kw = captured[0]["kwargs"]
        self.assertEqual(kw["timeout"], 15)
        self.assertEqual(kw["retries"], 3)  # 调用方显式指定时不覆盖

    def test_explicit_none_timeout_is_replaced(self):
        captured = []
        self._managed(captured).request("https://webapi.115.com/files", timeout=None)
        self.assertIsNotNone(captured[0]["kwargs"]["timeout"])
        self.assertEqual(captured[0]["kwargs"]["timeout"].read_timeout, 30)

    def test_explicit_none_retries_is_disabled(self):
        captured = []
        self._managed(captured).request("https://webapi.115.com/files", retries=None)
        self.assertIs(captured[0]["kwargs"]["retries"], False)

    def test_rotate_tokens_sets_refresh_timeout_and_no_retry(self):
        self.store.save_tokens("old-a", "r1")
        captured = {}

        class FakeOpen:
            @staticmethod
            def login_refresh_token_open(refresh, **kw):
                captured["refresh"] = refresh
                captured.update(kw)
                return {"state": 1, "code": 0,
                        "data": {"access_token": "new-a", "refresh_token": "new-r"}}

        fake_mod = types.ModuleType("p115client")
        fake_mod.P115OpenClient = FakeOpen
        fake_mod.check_response = lambda resp: resp
        with patch.dict(sys.modules, {"p115client": fake_mod}):
            access, refresh = self.store._rotate_tokens("old-a")
        self.assertEqual((access, refresh), ("new-a", "new-r"))
        self.assertEqual(captured["refresh"], "r1")
        self.assertEqual(captured["timeout"].read_timeout, 20)
        self.assertIs(captured["retries"], False)

    def test_qr_static_calls_pass_graded_timeouts(self):
        calls = []

        class FakeCookie:
            @staticmethod
            def login_qrcode_token(**kw):
                calls.append(("cookie_token", kw))
                return {"data": {"uid": "u"}}

            @staticmethod
            def login_qrcode_scan_status(payload, **kw):
                calls.append(("cookie_status", kw))
                return {"data": {"status": 0}}

            @staticmethod
            def login_qrcode_scan_result(uid, app, **kw):
                calls.append(("cookie_result", kw))
                return {"data": {"cookie": {"UID": "1_A", "CID": "c"}}}

        class FakeOpen:
            @staticmethod
            def login_qrcode_token_open(app_id, **kw):
                calls.append(("open_token", kw))
                return {"code": 0, "data": {"uid": "o"}}

            @staticmethod
            def login_qrcode_scan_status(payload, **kw):
                calls.append(("open_status", kw))
                return {"data": {"status": 0}}

            @staticmethod
            def login_qrcode_access_token_open(uid, **kw):
                calls.append(("open_confirm", kw))
                return {"data": {"access_token": "a", "refresh_token": "r"}}

        fake_mod = types.ModuleType("p115client")
        fake_mod.P115Client = FakeCookie
        fake_mod.P115OpenClient = FakeOpen
        from reelay.providers.storage.auth115 import qr

        class _Store:
            app_id = 1001
            def set_cookies(self, cookies): pass
            def ping_cookie(self, force=False): return "active"
            def save_tokens(self, *a, **k): pass

        store = _Store()
        with patch.dict(sys.modules, {"p115client": fake_mod}):
            qr._cookie_request(store, None)
            qr._cookie_status({"uid": "u"})
            qr._cookie_confirm(store, "u", {"app": "tv"})
            qr._oauth_request(store, None)
            qr._oauth_status({"uid": "o"})
            qr._oauth_confirm(store, "o", {"app_id": 1001})

        by_name = {name: kw for name, kw in calls}
        # 两个状态查询是约 30s 长轮询，读超时 45s；其余四个短接口 20s
        for name in ("cookie_status", "open_status"):
            self.assertEqual(by_name[name]["timeout"].read_timeout, 45, name)
        for name in ("cookie_token", "cookie_result", "open_token", "open_confirm"):
            self.assertEqual(by_name[name]["timeout"].read_timeout, 20, name)
        for name, kw in calls:
            self.assertIs(kw["retries"], False, name)

    def test_move_many_oauth_batch_dedup_chunk_and_empty_noop(self):
        cookie, open_client = install_fake_p115(self.store)
        self.store.set_cookies("UID=1;CID=2")
        self.store.save_tokens("a", "r")

        # 空列表不发任何请求（即使无凭证也不报错）
        self.store.move_many([], 99)
        self.assertEqual(FakeOpenClient.calls, [])
        self.assertEqual(cookie.moves, [])

        # 去重保序，走 OAuth 单次批量移动，file_ids 为逗号分隔
        self.store.move_many([10, 20, 10, 30], 99)
        self.assertEqual(FakeOpenClient.calls, [("move", {"file_ids": "10,20,30", "to_cid": 99})])
        self.assertEqual(cookie.moves, [])

        # 超过单批上限时按 MOVE_BATCH_SIZE 分批发送
        FakeOpenClient.calls.clear()
        with patch.object(auth115.writes, "MOVE_BATCH_SIZE", 2):
            self.store.move_many([1, 2, 3, 4, 5], 88)
        self.assertEqual(
            FakeOpenClient.calls,
            [
                ("move", {"file_ids": "1,2", "to_cid": 88}),
                ("move", {"file_ids": "3,4", "to_cid": 88}),
                ("move", {"file_ids": "5", "to_cid": 88}),
            ],
        )

    def test_move_many_unsent_fallbacks_to_cookie_but_uncertain_never_repeats(self):
        cookie, open_client = install_fake_p115(self.store)
        self.store.set_cookies("UID=1;CID=2")
        self.store.save_tokens("a", "r")

        # 确认未发（连接被拒）→ 安全回退 Cookie，批量传入 list[int]
        FakeOpenClient.fail = connect_refused()
        self.store.move_many([11, 12, 11], 77)
        self.assertEqual(cookie.moves, [([11, 12], 77)])

        # 结果不明（读超时）→ 原样抛出，绝不回退 Cookie 重发
        cookie.moves.clear()
        FakeOpenClient.fail = ReadTimeoutError(None, "/open/ufile/move", "timed out")
        with self.assertRaises(ReadTimeoutError):
            self.store.move_many([21, 22], 77)
        self.assertEqual(cookie.moves, [])

    def test_move_many_target_missing_and_storage_busy(self):
        cookie, open_client = install_fake_p115(self.store)
        self.store.set_cookies("UID=1;CID=2")
        self.store.save_tokens("a", "r")

        # 目标目录不存在 → WriteTargetMissing (FileNotFoundError)，不回退 Cookie
        open_client.fs_move_open = lambda payload: {"state": 0, "errno": 20009, "error": "目标目录不存在"}
        with self.assertRaises(WriteTargetMissing) as missing_cm:
            self.store.move_many([1, 2], 404)
        self.assertIsInstance(missing_cm.exception, FileNotFoundError)
        self.assertEqual(cookie.moves, [])

        # 115 仍在执行上一个操作 → StorageBusy，不回退 Cookie
        open_client.fs_move_open = lambda payload: {
            "state": 0, "errno": 990009, "error": "移动操作尚未执行完成，请稍后再试！",
        }
        with self.assertRaises(StorageBusy):
            self.store.move_many([1, 2], 404)
        self.assertEqual(cookie.moves, [])


class TestQrErrorRedaction(unittest.IsolatedAsyncioTestCase):
    """扫码/换令牌的异常文本与 HTTP 502 detail 不得回显令牌、Cookie、签名（B2-5）。"""

    def test_safe_error_redacts_sensitive_keys(self):
        resp = {"state": 1, "code": 0, "data": {
            "access_token": "ACCESS-SECRET", "refresh_token": "REFRESH-SECRET",
            "uid": "12345", "sign": "SIGN-SECRET", "qrcode": "https://x",
        }}
        text = qr_mod._safe_error(resp)
        self.assertNotIn("ACCESS-SECRET", text)
        self.assertNotIn("REFRESH-SECRET", text)
        self.assertNotIn("SIGN-SECRET", text)
        self.assertNotIn("12345", text)
        self.assertIn("***", text)

    def test_safe_error_prefers_parsed_message(self):
        self.assertEqual(qr_mod._safe_error({"state": False, "error": "二维码已失效"}), "二维码已失效")

    async def test_oauth_confirm_failure_and_http_detail_hide_token(self):
        token_resp = {"state": 1, "data": {"access_token": "tok-leak-xyz", "refresh_token": ""}}

        class FakeOpen:
            @staticmethod
            def login_qrcode_access_token_open(uid, **_kw):
                return token_resp

        fake_mod = types.ModuleType("p115client")
        fake_mod.P115OpenClient = FakeOpen
        with patch.dict(sys.modules, {"p115client": fake_mod}):
            with self.assertRaises(RuntimeError) as caught:
                qr_mod._oauth_confirm(object(), "u1", {"app_id": 1})
            self.assertNotIn("tok-leak-xyz", str(caught.exception))

            # 经过路由 _call 包成 HTTP 502 detail 后仍不得泄露
            from fastapi import HTTPException
            from reelay.providers.storage import p115_routes

            with self.assertRaises(HTTPException) as http_caught:
                await p115_routes._call(qr_mod._oauth_confirm, object(), "u1", {"app_id": 1},
                                        failure="授权失败")
            self.assertEqual(http_caught.exception.status_code, 502)
            self.assertNotIn("tok-leak-xyz", http_caught.exception.detail)


if __name__ == "__main__":
    unittest.main()
