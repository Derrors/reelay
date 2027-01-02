"""管理台 Telegram 个人账号网页登录（扫码、手机号验证码、2FA、会话原子替换、自动回填机主 ID 与注销）。"""
from __future__ import annotations

import asyncio
import datetime
import stat
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from telethon.errors import (
    PasswordHashInvalidError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

from reelay.core import paths, secret_store
from reelay.providers.telegram import auth as telegram_auth
from reelay.providers.telegram import client as telegram
from reelay.providers.telegram.auth import TelegramAuthManager
from tests.fakes import MANUAL_REGEX, WebCase


class _FakeQR:
    def __init__(self, client, url="tg://login?token=v1"):
        self.client = client
        self.url = url
        self.expires = datetime.datetime.now(tz=datetime.timezone.utc) + datetime.timedelta(seconds=30)
        self.recreates = 0

    async def recreate(self):
        self.recreates += 1
        self.url = f"tg://login?token=v{self.recreates + 1}"

    async def wait(self, timeout=None):
        return await self.client.wait_step(timeout)


class _FakeTelegramClient:
    def __init__(self, session_path: str, api_id: int, api_hash: str, *, behavior, **kwargs):
        # 与真实 Telethon SQLiteSession 一致：路径未以 .session 结尾时自动追加 .session
        actual = session_path if session_path.endswith(".session") else f"{session_path}.session"
        self.raw_session_path = session_path
        self.session_path = Path(actual)
        self.session = types.SimpleNamespace(filename=actual)
        self.api_id = api_id
        self.api_hash = api_hash
        self.behavior = behavior
        self.connected = False
        self.disconnects = 0
        self.log_outs = 0
        self.qr = _FakeQR(self)
        behavior["clients"].append(self)

    async def connect(self):
        if self.behavior.get("connect_error") is not None:
            raise self.behavior["connect_error"]
        self.connected = True
        if not self.session_path.exists():
            self.session_path.write_bytes(b"temp-session-initial")

    async def disconnect(self):
        self.connected = False
        self.disconnects += 1

    async def is_user_authorized(self):
        return self.behavior.get("authorized", True)

    async def log_out(self):
        self.log_outs += 1
        err = self.behavior.get("logout_error")
        if err is not None:
            raise err
        return self.behavior.get("logout_result", True)

    async def qr_login(self):
        return self.qr

    async def wait_step(self, timeout):
        step = self.behavior["qr_steps"].pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            return await step(self)
        self.session_path.write_bytes(b"authorized-qr-session")
        return step

    async def send_code_request(self, phone: str):
        self.behavior["sent_phone"] = phone
        return types.SimpleNamespace(
            phone_code_hash="hash-123",
            type=types.SimpleNamespace(),
        )

    async def sign_in(self, *, phone=None, code=None, password=None, phone_code_hash=None):
        self.behavior["sign_ins"].append({"phone": phone, "code": code, "password": password, "hash": phone_code_hash})
        step = self.behavior["sign_in_steps"].pop(0)
        if isinstance(step, BaseException):
            raise step
        self.session_path.write_bytes(b"authorized-phone-session")
        return step

    async def get_me(self):
        return self.behavior.get("me")


class TestTelegramWebAuth(WebCase):
    CONFIG = MANUAL_REGEX

    def setUp(self):
        super().setUp()
        self.behavior = {"clients": [], "qr_steps": [], "sign_ins": [], "sign_in_steps": []}
        fake_mod = types.ModuleType("telethon")
        behavior = self.behavior
        fake_mod.TelegramClient = lambda path, api_id, api_hash, **kw: _FakeTelegramClient(
            path, api_id, api_hash, behavior=behavior, **kw
        )
        p = patch.dict("sys.modules", {"telethon": fake_mod})
        p.start()
        self.addCleanup(p.stop)

    def _set_api(self):
        secret_store.current().update({"telegram_api_id": "123456", "telegram_api_hash": "hashvalue"})

    def test_status_and_missing_credentials_validation(self):
        st = self.client.get("/api/telegram/auth/status").json()
        self.assertFalse(st["api_configured"])
        self.assertFalse(st["session_exists"])
        self.assertIsNone(st["account"])

        resp = self.client.post("/api/telegram/auth/qr")
        self.assertEqual(resp.status_code, 422)
        self.assertIn("API ID", resp.json()["detail"])

    def test_qr_login_auto_refreshes_installs_session_and_autofills_owner_id(self):
        self._set_api()
        user = types.SimpleNamespace(id=998877, username="alice", first_name="Alice", last_name="", bot=False)
        gate = threading.Event()

        async def wait_then_return(client):
            while not gate.is_set():
                await asyncio.sleep(0.01)
            client.session_path.write_bytes(b"authorized-qr-session")
            return user

        self.behavior["qr_steps"] = [asyncio.TimeoutError(), wait_then_return]

        started = self.client.post("/api/telegram/auth/qr")
        self.assertEqual(started.status_code, 200)
        flow_id = started.json()["flow_id"]

        # 等后台任务完成一次超时刷新
        for _ in range(50):
            polled = self.client.get(f"/api/telegram/auth/flow/{flow_id}").json()
            if polled["qr_version"] >= 2:
                break
            time.sleep(0.01)
        self.assertEqual(polled["qr_version"], 2)

        svg = self.client.get(f"/api/telegram/auth/qr/image?flow_id={flow_id}")
        self.assertEqual(svg.status_code, 200)
        self.assertEqual(svg.headers["content-type"], "image/svg+xml")
        self.assertEqual(svg.headers["cache-control"], "no-store")
        self.assertIn("<svg", svg.text)

        # 模拟扫码确认完成
        gate.set()
        for _ in range(50):
            polled = self.client.get(f"/api/telegram/auth/flow/{flow_id}").json()
            if polled["status"] == "done":
                break
            time.sleep(0.01)
        self.assertEqual(polled["status"], "done")
        self.assertEqual(polled["account"], {"id": "998877", "username": "alice", "name": "Alice"})
        self.assertTrue(polled["owner_id_filled"])

        # 写入独立代次会话并经 .active 指针原子切换，不残留临时文件且权限 0o600
        base_session = self.root / paths.USERBOT_SESSION.name
        active_session = telegram.active_session_path(base_session)
        self.assertTrue(self.behavior["clients"][0].raw_session_path.endswith(".session"))
        self.assertNotEqual(active_session, base_session)
        self.assertTrue(active_session.name.startswith(f"{base_session.stem}.gen-"))
        self.assertEqual(active_session.read_bytes(), b"authorized-qr-session")
        self.assertEqual(stat.S_IMODE(active_session.stat().st_mode), 0o600)
        self.assertTrue(telegram.session_pointer(base_session).is_file())
        self.assertEqual(list(self.root.glob("*.web-*")), [])
        self.assertEqual(self.behavior["clients"][0].disconnects, 1)

        # 机主 Telegram ID 自动回填
        st = self.client.get("/api/telegram/auth/status").json()
        self.assertTrue(st["session_exists"])
        self.assertEqual(st["owner_id"], "998877")
        self.assertEqual(st["account"]["username"], "alice")

    def test_qr_login_with_2fa_password_retry_preserves_existing_owner_id(self):
        self._set_api()
        cfg = self.app.state.service.get_config()
        cfg["telegram"]["owner_id"] = "111222"
        asyncio.run(self.app.state.service.save_config(cfg))

        user = types.SimpleNamespace(id=998877, username="bob", first_name="Bob", last_name="", bot=False)
        self.behavior["qr_steps"] = [SessionPasswordNeededError(request=None)]
        self.behavior["sign_in_steps"] = [PasswordHashInvalidError(request=None), user]

        flow_id = self.client.post("/api/telegram/auth/qr").json()["flow_id"]
        for _ in range(50):
            polled = self.client.get(f"/api/telegram/auth/flow/{flow_id}").json()
            if polled["status"] == "need_password":
                break
            time.sleep(0.01)
        self.assertEqual(polled["status"], "need_password")

        wrong = self.client.post("/api/telegram/auth/password", json={"flow_id": flow_id, "password": "bad"})
        self.assertEqual(wrong.status_code, 422)
        self.assertIn("两步验证密码不正确", wrong.json()["detail"])

        ok = self.client.post("/api/telegram/auth/password", json={"flow_id": flow_id, "password": "good"})
        self.assertEqual(ok.status_code, 200)
        body = ok.json()
        self.assertEqual(body["status"], "done")
        self.assertFalse(body["owner_id_filled"])  # 已有 owner_id 不被覆盖
        self.assertEqual(self.client.get("/api/telegram/auth/status").json()["owner_id"], "111222")

    def test_phone_login_handles_invalid_code_2fa_and_logout(self):
        self._set_api()
        bad_phone = self.client.post("/api/telegram/auth/phone", json={"phone": "abc"})
        self.assertEqual(bad_phone.status_code, 422)

        started = self.client.post("/api/telegram/auth/phone", json={"phone": "+86 138-0013-8000"})
        self.assertEqual(started.status_code, 200)
        flow_id = started.json()["flow_id"]
        self.assertEqual(started.json()["status"], "need_code")
        self.assertEqual(self.behavior["sent_phone"], "+8613800138000")

        user = types.SimpleNamespace(id=556677, username="", first_name="Test", last_name="User", bot=False)
        self.behavior["sign_in_steps"] = [
            PhoneCodeInvalidError(request=None),
            SessionPasswordNeededError(request=None),
            user,
        ]
        bad_code = self.client.post("/api/telegram/auth/code", json={"flow_id": flow_id, "code": "00000"})
        self.assertEqual(bad_code.status_code, 422)

        need_pwd = self.client.post("/api/telegram/auth/code", json={"flow_id": flow_id, "code": "12345"})
        self.assertEqual(need_pwd.status_code, 200)
        self.assertEqual(need_pwd.json()["status"], "need_password")

        done = self.client.post("/api/telegram/auth/password", json={"flow_id": flow_id, "password": "secret"})
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json()["status"], "done")
        self.assertEqual(done.json()["account"]["name"], "Test User")
        base_session = self.root / paths.USERBOT_SESSION.name
        active_session = telegram.active_session_path(base_session)
        self.assertTrue(active_session.is_file())
        self.assertTrue(telegram.session_pointer(base_session).is_file())

        # Worker 未在线时，注销走 Web 兜底服务端 log_out 并彻底清理本地代次文件、指针与账号记录
        with patch.object(telegram_auth, "LOGOUT_WAIT_TIMEOUT", 0.05), \
                patch.object(telegram_auth, "LOGOUT_POLL_INTERVAL", 0.01):
            out = self.client.post("/api/telegram/auth/logout")
        self.assertEqual(out.status_code, 200)
        body = out.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["server_logged_out"])
        self.assertEqual(body["handled_by"], "web")
        self.assertEqual(self.behavior["clients"][-1].log_outs, 1)
        self.assertEqual(self.behavior["clients"][-1].disconnects, 1)
        self.assertFalse(active_session.exists())
        self.assertFalse(base_session.exists())
        self.assertFalse(telegram.session_pointer(base_session).exists())
        st = self.client.get("/api/telegram/auth/status").json()
        self.assertFalse(st["session_exists"])
        self.assertIsNone(st["account"])

    def test_bot_account_is_rejected_and_cancel_cleans_temp_files(self):
        self._set_api()
        started = self.client.post("/api/telegram/auth/phone", json={"phone": "+8613800138000"})
        flow_id = started.json()["flow_id"]
        bot_user = types.SimpleNamespace(id=1, username="my_bot", first_name="Bot", last_name="", bot=True)
        self.behavior["sign_in_steps"] = [bot_user]

        res = self.client.post("/api/telegram/auth/code", json={"flow_id": flow_id, "code": "12345"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "error")
        self.assertIn("不能用 Bot", res.json()["error"])
        self.assertFalse((self.root / paths.USERBOT_SESSION.name).exists())
        self.assertEqual(list(self.root.glob("*.web-*")), [])

        # 发起并取消新流程：临时文件与客户端都被清理
        started2 = self.client.post("/api/telegram/auth/phone", json={"phone": "+8613800138000"})
        fid2 = started2.json()["flow_id"]
        self.assertTrue(any(self.root.glob("*.web-*")))
        cancelled = self.client.delete(f"/api/telegram/auth/flow/{fid2}")
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(list(self.root.glob("*.web-*")), [])
        self.assertEqual(self.behavior["clients"][-1].disconnects, 1)

    def test_stale_temp_files_are_purged_on_manager_init(self):
        stale_new = self.root / f"{paths.USERBOT_SESSION.stem}.web-old123.session"
        stale_old = self.root / f"{paths.USERBOT_SESSION.name}.web-old456"
        stale_new.write_bytes(b"leftover")
        stale_old.write_bytes(b"leftover")
        TelegramAuthManager(self.app.state.service, session_path=self.root / paths.USERBOT_SESSION.name)
        self.assertFalse(stale_new.exists())
        self.assertFalse(stale_old.exists())

    def test_relogin_creates_new_generation_without_deleting_active_worker_session(self):
        """重新登录生成独立代次文件并切换指针，绝不直接覆写或删除旧会话及其 -journal。"""
        self._set_api()
        base = self.root / paths.USERBOT_SESSION.name
        old_gen = self.root / f"{base.stem}.gen-old00001.session"
        old_journal = Path(f"{old_gen}-journal")
        old_gen.write_bytes(b"old-worker-session")
        old_journal.write_bytes(b"active-worker-journal")
        telegram.activate_session(base, old_gen)

        user = types.SimpleNamespace(id=334455, username="carol", first_name="Carol", last_name="", bot=False)
        self.behavior["sign_in_steps"] = [user]
        fid = self.client.post("/api/telegram/auth/phone", json={"phone": "+8613800138000"}).json()["flow_id"]
        res = self.client.post("/api/telegram/auth/code", json={"flow_id": fid, "code": "65432"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "done")

        new_active = telegram.active_session_path(base)
        self.assertNotEqual(new_active, old_gen)
        self.assertEqual(new_active.read_bytes(), b"authorized-phone-session")
        # 旧代次与 journal 原封不动保留，交由 Worker 断开后清理
        self.assertTrue(old_gen.exists())
        self.assertEqual(old_journal.read_bytes(), b"active-worker-journal")

    def test_logout_prefers_worker_handshake_and_does_not_open_web_client(self):
        """在线 Worker 响应 logout_request 并回写 logout_ack 时，Web 不再二次打开会话文件。"""
        self._set_api()
        base = self.root / paths.USERBOT_SESSION.name
        gen = telegram.new_generation_session_path(base)
        gen.write_bytes(b"active-gen")
        telegram.activate_session(base, gen)
        store = self.app.state.store
        store.state_set("telegram", "account", {"id": "77", "username": "w", "name": "W"})

        stop = threading.Event()

        def fake_worker():
            while not stop.is_set():
                req = store.state_get("telegram", "logout_request")
                if isinstance(req, dict) and req.get("nonce"):
                    gen.unlink(missing_ok=True)
                    telegram.clear_session_pointer(base)
                    store.state_delete("telegram", "account")
                    store.state_delete("telegram", "logout_request")
                    store.state_set("telegram", "logout_ack", {
                        "nonce": req["nonce"], "server_logged_out": True, "at": time.time(),
                    })
                    return
                time.sleep(0.01)

        worker_thread = threading.Thread(target=fake_worker, daemon=True)
        worker_thread.start()
        try:
            with patch.object(telegram_auth, "LOGOUT_WAIT_TIMEOUT", 1.0), \
                    patch.object(telegram_auth, "LOGOUT_POLL_INTERVAL", 0.01):
                res = self.client.post("/api/telegram/auth/logout")
        finally:
            stop.set()
            worker_thread.join(timeout=2)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True, "server_logged_out": True, "handled_by": "worker"})
        self.assertEqual(self.behavior["clients"], [])  # Web 未额外打开会话客户端
        self.assertFalse(gen.exists())
        self.assertFalse(telegram.session_pointer(base).exists())
        self.assertIsNone(store.state_get("telegram", "logout_ack"))

    def test_logout_web_fallback_degrades_gracefully_on_error_and_cleans_all_local_files(self):
        """Worker 离线且远端 log_out 失败时，优雅降级并彻底清理活跃会话、传统文件、旧代次与指针。"""
        self._set_api()
        base = self.root / paths.USERBOT_SESSION.name
        base.write_bytes(b"legacy-session")
        stale = self.root / f"{base.stem}.gen-stale001.session"
        stale.write_bytes(b"stale-gen")
        active = telegram.new_generation_session_path(base)
        active.write_bytes(b"active-gen")
        telegram.activate_session(base, active)
        self.app.state.store.state_set("telegram", "account", {"id": "88", "username": "u", "name": "U"})
        self.behavior["logout_error"] = ConnectionError("network down")

        with patch.object(telegram_auth, "LOGOUT_WAIT_TIMEOUT", 0.05), \
                patch.object(telegram_auth, "LOGOUT_POLL_INTERVAL", 0.01):
            res = self.client.post("/api/telegram/auth/logout")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True, "server_logged_out": False, "handled_by": "web"})
        self.assertFalse(active.exists())
        self.assertFalse(base.exists())
        self.assertFalse(stale.exists())
        self.assertFalse(telegram.session_pointer(base).exists())
        self.assertIsNone(self.app.state.store.state_get("telegram", "account"))
        self.assertIsNone(self.app.state.store.state_get("telegram", "logout_request"))


if __name__ == "__main__":
    unittest.main()
