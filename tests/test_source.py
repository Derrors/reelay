"""Telegram 消息源：监听会话、停机补拉、断线告警、日报等补拉完成。"""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import struct
import time
import types
import unittest
from unittest.mock import patch
from typing import Any, ClassVar

from telethon.errors import InvalidBufferError

from reelay.core import runtime, secret_store
from reelay.core.contracts import TaskState
from reelay.core.registry import Registry
from reelay.plugins.episode_tracker import EpisodeTracker
from reelay.providers.decision import DefaultDecision
from reelay.providers.parser import RegexParser
from reelay.providers.telegram import client as telegram
from reelay.providers.telegram.source import TelegramUserbotSource

from tests.fakes import FakeTelegram, PipelineCase, message, tg_message, ingest


class TestTelegramListen(unittest.IsolatedAsyncioTestCase):
    """监听会话：等待凭证与登录、拒绝 Bot 会话、网络错误重试、确认身份前不放行消息、断开后重新连接。"""

    @staticmethod
    def fake_telethon(client_factory):
        module = types.ModuleType("telethon")
        module.TelegramClient = client_factory
        module.events = types.SimpleNamespace(NewMessage=lambda **kwargs: object())
        return patch.dict("sys.modules", {"telethon": module})

    class FakeClient:
        """Telethon 客户端的替身：authorized / bot 决定会话状态，start 是交互登录，监听里不能调用。"""

        def __init__(self, *, authorized=True, bot=False, on_connect=None, on_logout=None):
            self.authorized, self.bot, self.on_connect, self.on_logout = authorized, bot, on_connect, on_logout
            self.handler, self.connected, self.disconnects, self.listened, self.log_outs = None, False, 0, False, 0
            self.gone = None

        def add_event_handler(self, handler, event):
            self.handler = handler

        async def connect(self):
            self.connected = True
            if self.on_connect:
                await self.on_connect(self)

        def is_connected(self):
            return self.connected

        async def is_user_authorized(self):
            return self.authorized

        async def get_me(self):
            return types.SimpleNamespace(bot=self.bot)

        async def start(self):
            raise AssertionError("start() 会在终端里交互登录，监听不能调用")

        async def run_until_disconnected(self):
            self.listened = True
            self.gone = asyncio.get_running_loop().create_future()
            await self.gone

        def drop(self, error=None):
            """连接中断：run_until_disconnected 结束，带 error 时抛出它（与关掉自动重连的 Telethon 一致）。"""
            self.connected = False
            self.gone.set_exception(error) if error else self.gone.set_result(None)

        async def disconnect(self):
            self.connected = False
            self.disconnects += 1
            if self.gone and not self.gone.done():
                self.gone.set_result(None)

        async def log_out(self):
            self.log_outs += 1
            if self.on_logout:
                return await self.on_logout(self)
            return True

    async def until(self, check, timeout=2):
        """等到 check() 为真，返回它的值。"""
        async def poll():
            while not check():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(poll(), timeout)
        return check()

    async def wait_for_status(self, source, status, timeout=2):
        async def poll():
            while source.health()["status"] != status:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(poll(), timeout)
        return source.health()

    async def test_source_waits_for_credentials_and_login_instead_of_exiting(self):
        clients = []

        def factory(*args, **kwargs):
            clients.append(self.FakeClient(authorized=len(clients) > 0))
            return clients[-1]

        with self.fake_telethon(factory), patch("reelay.providers.telegram.source.RETRY_SECONDS", 0.02), \
                secret_store.override(telegram_api_id=None, telegram_api_hash=None) as store:
            source = TelegramUserbotSource()
            listener = asyncio.create_task(source.listen(lambda raw: None))
            health = await self.wait_for_status(source, "not_configured")
            self.assertIn("设置 → Telegram", health["error"])
            self.assertEqual(clients, [])  # 没有凭证不建会话
            store.update({"telegram_api_id": "1", "telegram_api_hash": "dummy"})  # 填写后不用重启
            await self.wait_for_status(source, "not_logged_in")
            self.assertIn("reelay.login", source.health()["error"])
            await self.until(lambda: len(clients) >= 2 and clients[1].listened and source.health()["status"] == "connected")  # 登录后接上
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        self.assertEqual(clients[0].disconnects, 1)  # 没登录的会话断开后再试
        self.assertTrue(clients[1].listened)

    async def test_bot_session_is_reported_and_never_listened(self):
        client = self.FakeClient(bot=True)
        with self.fake_telethon(lambda *args, **kwargs: client), patch("reelay.providers.telegram.source.RETRY_SECONDS", 0.02), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
            source = TelegramUserbotSource()
            listener = asyncio.create_task(source.listen(lambda raw: None))
            health = await self.wait_for_status(source, "not_logged_in")
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        self.assertIn("个人账号", health["error"])
        self.assertGreaterEqual(client.disconnects, 1)
        self.assertFalse(client.listened)

    async def test_network_errors_are_retried(self):
        attempts = []

        async def flaky(client):
            attempts.append(1)
            if len(attempts) == 1:
                raise ConnectionError("network down")

        client = self.FakeClient(on_connect=flaky)
        with self.fake_telethon(lambda *args, **kwargs: client), patch("reelay.providers.telegram.source.RETRY_SECONDS", 0.02), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
            source = TelegramUserbotSource()
            listener = asyncio.create_task(source.listen(lambda raw: None))
            await self.until(lambda: client.listened and source.health()["status"] == "connected")
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(client.listened)

    async def test_personal_source_waits_for_identity_and_resolves_missing_peer(self):
        emitted, callbacks = [], []

        async def deliver_early_message(client):  # 连上后、确认账号之前就到了一条消息
            event = types.SimpleNamespace(chat=None, sender_id=123, chat_id=123,
                                          message=types.SimpleNamespace(id=1, raw_text='https://115.com/s/actual', entities=[]))

            async def get_chat():
                event.chat = types.SimpleNamespace(username='Test', id=123)
                return event.chat
            event.get_chat = get_chat
            callbacks.append(asyncio.create_task(client.handler(event)))
            await asyncio.sleep(0)
            self.assertEqual(emitted, [])

        client = self.FakeClient(on_connect=deliver_early_message)

        async def emit(raw):
            emitted.append(raw)
        with self.fake_telethon(lambda *args, **kwargs: client), \
                secret_store.override(telegram_api_id='1', telegram_api_hash='dummy'):
            source = TelegramUserbotSource()
            source.configure(['@test'])
            listener = asyncio.create_task(source.listen(emit))
            await asyncio.wait_for(asyncio.gather(*await self.until(lambda: callbacks)), 2)
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].source, '@Test')
        self.assertEqual(emitted[0].urls, ['https://115.com/s/actual'])
        self.assertFalse(client.connected)


    async def test_lost_connection_reconnects_in_process_and_backfills(self):
        """今天的事故：代理不通 3.5 小时，恢复时 Telegram 限流（429），处理更新出错——不再让进程退出。"""
        clients, emitted = [], []

        def factory(*args, **kwargs):
            self.assertIs(kwargs.get("auto_reconnect"), False)  # 断线由监听自己重连，不交给 Telethon
            client = self.FakeClient()
            backlog = FakeTelegram([tg_message(6)] if clients else [])  # 断开期间到了一条
            client.get_entity, client.iter_messages = backlog.get_entity, backlog.iter_messages
            clients.append(client)
            return client

        async def emit(raw):
            emitted.append(raw)
        with self.fake_telethon(factory), patch("reelay.providers.telegram.client.RECONNECT_SEC", 0.03), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
            source = TelegramUserbotSource()
            source.configure(["@bot"])
            source.bind_watermark(lambda name: max([5, *(int(raw.msg_id) for raw in emitted)]))  # 入库后水位前进
            listener = asyncio.create_task(source.listen(emit))
            await self.until(lambda: len(clients) >= 1 and clients[0].gone is not None and source.health()["status"] == "connected")
            clients[0].drop(InvalidBufferError(struct.pack("<i", -429)))
            health = await self.until(lambda: "down_for" in source.health() and source.health())
            self.assertEqual(health["status"], "disconnected")  # 带上断开多久，告警与恢复提醒据此计时
            await self.until(lambda: len(clients) >= 2 and clients[1].gone is not None and source.health()["status"] == "connected")
            clients[1].drop()  # 心跳没有回应：run_until_disconnected 正常结束，同样重连
            await self.until(lambda: len(clients) == 3 and clients[2].gone is not None and source.health()["status"] == "connected")
            self.assertFalse(listener.done())
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        self.assertEqual([raw.msg_id for raw in emitted], ["6"])  # 重新连上后补拉了断开期间的消息
        self.assertEqual([client.disconnects for client in clients], [1, 1, 1])  # 每个客户端只断开一次，退出时不重复
        self.assertIsNone(source._client)
        await source.close()
        self.assertEqual(clients[-1].disconnects, 1)

    async def test_waiting_after_a_drop_notices_changed_settings(self):
        """断开后的重连等待与 _connect 一样：其间在管理台改了代理或 API ID / Hash 就立即重连，不等满退避时间。"""
        clients = []

        def factory(*args, **kwargs):
            clients.append(self.FakeClient())
            return clients[-1]

        with self.fake_telethon(factory), patch("reelay.providers.telegram.client.RECONNECT_SEC", 30), \
                patch("reelay.providers.telegram.client.SETTINGS_POLL_SEC", 0.005), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="dummy") as store:
            source = TelegramUserbotSource()
            listener = asyncio.create_task(source.listen(lambda raw: None))
            await self.until(lambda: clients and clients[0].gone is not None)
            clients[0].drop()  # 下一次要等 30 秒
            await self.until(lambda: "down_for" in source.health())
            self.assertIsNone(source._client)  # 等待期间不留着断开的客户端
            store.update({"telegram_api_hash": "changed"})
            await self.until(lambda: len(clients) == 2 and source.health()["status"] == "connected", timeout=1)
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    async def test_numeric_sources_are_looked_up_by_id(self):
        refs = []

        class Recording(FakeTelegram):
            async def get_entity(self, ref):
                refs.append(ref)
                return await super().get_entity(ref)

        source = TelegramUserbotSource()
        source.configure(["-1001234567890", "@Bot"])
        source.bind_watermark(lambda name: 5)
        source._client, source._authorized = Recording([tg_message(3)]), True
        await source._watermarks()
        await source.recent("-1001234567890")
        self.assertEqual(refs, [-1001234567890, "@bot", -1001234567890])  # 数字字符串会被 Telethon 当成电话号码

    async def test_slow_or_rate_limited_connects_are_retried(self):
        outcomes = ["hang", InvalidBufferError(struct.pack("<i", -429)), None]
        problems = []

        async def connect(client):
            step = outcomes.pop(0)
            if step == "hang":
                await asyncio.Event().wait()
            if step is not None:
                raise step

        def factory(*args, **kwargs):
            return self.FakeClient(on_connect=connect)

        with self.fake_telethon(factory), patch("reelay.providers.telegram.client.CONNECT_TIMEOUT", 0.05), \
                patch("reelay.providers.telegram.source.RETRY_SECONDS", 0.05), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
            source = TelegramUserbotSource()
            listener = asyncio.create_task(source.listen(lambda raw: None))
            while source.health()["status"] != "connected":
                error = source.health().get("error")
                if error and error not in problems:
                    problems.append(error)
                await asyncio.sleep(0.005)
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        self.assertTrue(problems[0].startswith("连不上 Telegram：连接超时"))
        self.assertTrue(problems[1].startswith("连不上 Telegram：Invalid response buffer (HTTP code 429)"))

    async def test_rejected_api_hash_is_reported_and_fixed_without_restart(self):
        """API Hash 填错：监听不退出，health 写明原因并逐次拉长重试间隔；在管理台改好后不用等满间隔就接上。"""
        from telethon.errors import ApiIdInvalidError
        attempts = []

        async def connect(client):
            attempts.append(time.monotonic())
            if secret_store.get("telegram_api_hash") == "wrong":
                raise ApiIdInvalidError(request=None)

        with self.fake_telethon(lambda *args, **kwargs: self.FakeClient(on_connect=connect)), \
                patch("reelay.providers.telegram.source.RETRY_SECONDS", 0.1), \
                patch("reelay.providers.telegram.client.SETTINGS_POLL_SEC", 0.005), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="wrong") as store:
            source = TelegramUserbotSource()
            listener = asyncio.create_task(source.listen(lambda raw: None))
            health = await self.wait_for_status(source, "error")
            self.assertIn("API ID / API Hash 不可用", health["error"])
            self.assertIn("设置 → Telegram", health["error"])
            await self.until(lambda: len(attempts) >= 3)
            self.assertGreater(attempts[2] - attempts[1], (attempts[1] - attempts[0]) * 1.5)  # 被拒绝时间隔逐次加倍
            self.assertFalse(listener.done())  # 只会被取消，不会自己结束
            store.update({"telegram_api_hash": "right"})  # 下一次本该等 0.4 秒
            await self.wait_for_status(source, "connected", timeout=0.2)
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    async def test_session_revoked_at_runtime_waits_for_login(self):
        """监听会话在别处被注销：断开后重新连接时发现没登录，报告「未登录」并等待，不退出。"""
        from telethon.errors import AuthKeyUnregisteredError
        clients = []

        def factory(*args, **kwargs):
            clients.append(self.FakeClient(authorized=not clients))
            return clients[-1]

        with self.fake_telethon(factory), patch("reelay.providers.telegram.client.RECONNECT_SEC", 0.01), \
                patch("reelay.providers.telegram.source.RETRY_SECONDS", 0.02), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
            source = TelegramUserbotSource()
            listener = asyncio.create_task(source.listen(lambda raw: None))
            await self.until(lambda: clients and clients[0].gone is not None)
            clients[0].drop(AuthKeyUnregisteredError(request=None))
            health = await self.wait_for_status(source, "not_logged_in")
            self.assertIn("reelay.login", health["error"])
            await self.until(lambda: len(clients) >= 3)  # 照常定时再查
            self.assertFalse(listener.done())
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    async def test_duplicated_session_reports_guidance_and_wakes_when_session_replaced(self):
        """监听会话遇 AuthKeyDuplicatedError 给出明确指引；执行 reelay.login 替换会话文件后立即唤醒重连。"""
        import tempfile
        from pathlib import Path
        from telethon.errors import AuthKeyDuplicatedError

        with tempfile.TemporaryDirectory() as root:
            session_file = Path(root) / "userbot.session"
            session_file.write_bytes(b"stale-session")
            broken = [True]

            async def connect(client):
                if broken[0]:
                    raise AuthKeyDuplicatedError(request=None)

            with self.fake_telethon(lambda *a, **kw: self.FakeClient(on_connect=connect)), \
                    patch("reelay.providers.telegram.source.RETRY_SECONDS", 60), \
                    patch("reelay.providers.telegram.client.SETTINGS_POLL_SEC", 0.01), \
                    secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
                source = TelegramUserbotSource()
                source._session = str(session_file)
                listener = asyncio.create_task(source.listen(lambda raw: None))
                health = await self.wait_for_status(source, "error")
                self.assertIn("监听会话已失效", health["error"])
                self.assertIn("固定 Telegram 出口节点", health["error"])
                self.assertIn("reelay.login", health["error"])
                broken[0] = False
                session_file.unlink()
                session_file.write_bytes(b"fresh-authorized-session")
                await self.wait_for_status(source, "connected", timeout=1)
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)

    async def test_connected_source_hotswaps_when_session_file_is_atomically_replaced(self):
        """已在线时管理台通过原子替换更新 userbot.session，监听主动断开旧连接并立即切到新会话。"""
        import os
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as root:
            session_file = Path(root) / "userbot.session"
            session_file.write_bytes(b"account-1")
            clients = []

            def factory(*args, **kwargs):
                idx = len(clients) + 1
                c = self.FakeClient()
                c.get_me = lambda: asyncio.sleep(0, result=types.SimpleNamespace(
                    id=idx * 100, username=f"user{idx}", first_name=f"User{idx}", last_name="", bot=False
                ))
                clients.append(c)
                return c

            with self.fake_telethon(factory), \
                    patch("reelay.providers.telegram.client.RECONNECT_SEC", 30), \
                    patch("reelay.providers.telegram.client.SETTINGS_POLL_SEC", 0.01), \
                    secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
                source = TelegramUserbotSource()
                source._session = str(session_file)
                listener = asyncio.create_task(source.listen(lambda raw: None))
                await self.until(lambda: len(clients) == 1 and clients[0].gone is not None and source.health()["status"] == "connected")
                self.assertEqual(source.health()["account"]["username"], "user1")

                # 模拟 Web 登录完成后的原子替换（新 inode）
                replacement = Path(root) / "userbot.session.web-new"
                replacement.write_bytes(b"account-2")
                os.replace(replacement, session_file)

                await self.until(lambda: len(clients) == 2 and clients[1].gone is not None and source.health()["status"] == "connected", timeout=1)
                self.assertEqual(clients[0].disconnects, 1)
                self.assertEqual(source.health()["account"]["username"], "user2")
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)

    async def test_connected_source_hotswaps_on_generation_pointer_and_cleans_old_session(self):
        """通过 .active 指针切到新代次会话时，Worker 先彻底断开释放旧句柄，再清理旧代次与传统会话文件。"""
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as root:
            base_file = Path(root) / "userbot.session"
            base_file.write_bytes(b"legacy-account-1")
            Path(f"{base_file}-journal").write_bytes(b"legacy-journal")
            web_tmp = Path(root) / "userbot.web-inprogress.session"
            web_tmp.write_bytes(b"other-web-flow")
            opened_paths: list[str] = []
            clients = []

            def factory(session_path, *args, **kwargs):
                opened_paths.append(session_path)
                idx = len(clients) + 1
                c = self.FakeClient()
                c.get_me = lambda i=idx: asyncio.sleep(0, result=types.SimpleNamespace(
                    id=i * 100, username=f"genuser{i}", first_name=f"Gen{i}", last_name="", bot=False
                ))
                clients.append(c)
                return c

            with self.fake_telethon(factory), \
                    patch("reelay.providers.telegram.client.RECONNECT_SEC", 30), \
                    patch("reelay.providers.telegram.client.SETTINGS_POLL_SEC", 0.01), \
                    secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
                source = TelegramUserbotSource()
                source._session = str(base_file)
                listener = asyncio.create_task(source.listen(lambda raw: None))
                await self.until(lambda: len(clients) == 1 and clients[0].gone is not None and source.health()["status"] == "connected")
                self.assertEqual(opened_paths[0], str(base_file))
                self.assertTrue(base_file.exists())

                # 切换到代次 1：激活时旧文件仍在；Worker 断开旧连接后再清理传统旧文件
                gen1 = telegram.new_generation_session_path(base_file)
                gen1.write_bytes(b"gen-1")
                telegram.activate_session(base_file, gen1)

                await self.until(lambda: len(clients) == 2 and clients[1].gone is not None and source.health()["status"] == "connected", timeout=1)
                self.assertEqual(clients[0].disconnects, 1)
                self.assertEqual(opened_paths[1], str(gen1))
                self.assertFalse(base_file.exists())
                self.assertFalse(Path(f"{base_file}-journal").exists())
                self.assertTrue(gen1.exists())
                self.assertTrue(web_tmp.exists())  # 不误删进行中的 web 登录临时文件

                # 再切换到代次 2：旧代次 1 及附属文件在释放后被清理
                Path(f"{gen1}-wal").write_bytes(b"gen1-wal")
                gen2 = telegram.new_generation_session_path(base_file)
                gen2.write_bytes(b"gen-2")
                telegram.activate_session(base_file, gen2)

                await self.until(lambda: len(clients) == 3 and source.health()["status"] == "connected", timeout=1)
                self.assertEqual(clients[1].disconnects, 1)
                self.assertEqual(opened_paths[2], str(gen2))
                self.assertFalse(gen1.exists())
                self.assertFalse(Path(f"{gen1}-wal").exists())
                self.assertTrue(gen2.exists())
                self.assertTrue(web_tmp.exists())
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)

    async def test_connected_source_handles_worker_logout_handshake(self):
        """管理台发起登出时，在线 Worker 用当前连接执行服务端 log_out、清理本地文件并回写 ack 后进入未登录态。"""
        import tempfile
        from pathlib import Path
        from reelay.providers.telegram import auth as telegram_auth
        from reelay.core.store import Store
        from reelay.providers.telegram.auth import TelegramAuthManager

        with tempfile.TemporaryDirectory() as root:
            base_file = Path(root) / "userbot.session"
            gen1 = telegram.new_generation_session_path(base_file)
            gen1.write_bytes(b"active-gen")
            telegram.activate_session(base_file, gen1)
            store = Store(":memory:")
            store.state_set("telegram", "account", {"id": "100", "username": "u1", "name": "U1"})
            fake_service = types.SimpleNamespace(store=store, get_config=lambda: {})
            manager = TelegramAuthManager(fake_service, session_path=base_file)

            clients = []

            def factory(session_path, *args, **kwargs):
                # 首次连接已授权，登出后文件已删故后续连接返回未授权
                authorized = Path(session_path).exists()
                c = self.FakeClient(authorized=authorized)
                clients.append(c)
                return c

            with self.fake_telethon(factory), \
                    patch("reelay.providers.telegram.client.SETTINGS_POLL_SEC", 0.01), \
                    patch("reelay.providers.telegram.source.RETRY_SECONDS", 0.02), \
                    patch.object(telegram_auth, "LOGOUT_WAIT_TIMEOUT", 2.0), \
                    patch.object(telegram_auth, "LOGOUT_POLL_INTERVAL", 0.01), \
                    secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
                source = TelegramUserbotSource()
                source._session = str(base_file)
                source.bind_store(store)
                listener = asyncio.create_task(source.listen(lambda raw: None))
                try:
                    await self.until(lambda: len(clients) == 1 and clients[0].gone is not None and source.health()["status"] == "connected")
                    result = await manager.logout()
                    self.assertEqual(result, {"ok": True, "server_logged_out": True, "handled_by": "worker"})
                    self.assertEqual(clients[0].log_outs, 1)
                    self.assertEqual(clients[0].disconnects, 1)
                    self.assertFalse(gen1.exists())
                    self.assertFalse(telegram.session_pointer(base_file).exists())
                    self.assertIsNone(store.state_get("telegram", "account"))
                    self.assertIsNone(store.state_get("telegram", "logout_request"))
                    await self.wait_for_status(source, "not_logged_in")
                finally:
                    listener.cancel()
                    await asyncio.gather(listener, return_exceptions=True)
                    store.close()

    async def test_unexpected_errors_after_connecting_reconnect_instead_of_exiting(self):
        """连上之后读水位等步骤意外出错：当作断开、稍后重新连接，监听不结束。"""
        clients = []

        def factory(*args, **kwargs):
            client = self.FakeClient()
            backlog = FakeTelegram([])
            client.get_entity, client.iter_messages = backlog.get_entity, backlog.iter_messages
            clients.append(client)
            return client

        calls = []

        def watermark(name):
            calls.append(name)
            if len(calls) == 1:
                raise RuntimeError("database is locked")
            return None

        with self.fake_telethon(factory), patch("reelay.providers.telegram.client.RECONNECT_SEC", 0.01), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
            source = TelegramUserbotSource()
            source.configure(["@bot"])
            source.bind_watermark(watermark)
            listener = asyncio.create_task(source.listen(lambda raw: None))
            await self.until(lambda: len(clients) >= 2 and clients[-1].listened)
            self.assertFalse(listener.done())
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    def test_telethons_own_reconnect_error_is_not_logged(self):
        logger = logging.getLogger("telethon.network.mtprotosender")
        with self.assertLogs(logger, "ERROR") as logs:
            logger.error("Automatic reconnection failed %d time(s)", 0)  # 关掉自动重连后每次断线都有
            logger.error("Automatic reconnection failed %d time(s)", 3)
        self.assertEqual([r.getMessage() for r in logs.records], ["Automatic reconnection failed 3 time(s)"])

    async def test_disconnect_clears_unretrieved_future_exception(self):
        """握手阶段断开时 Telethon 会同时把异常写入 client.disconnected；断开后必须消费掉，避免 GC 刷 ERROR。"""
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        loop = asyncio.get_running_loop()
        unhandled: list[dict] = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
        try:
            real_client = TelegramClient(StringSession(), 1, "0" * 32, **telegram.CLIENT_OPTIONS)
            fut = loop.create_future()
            fut.set_exception(asyncio.IncompleteReadError(b"", 8))
            real_client._sender._MTProtoSender__disconnected = fut
            await telegram.disconnect(real_client)
            del fut, real_client
            gc.collect()
            self.assertEqual(unhandled, [])

            attempts = 0

            class ShieldedFailClient(self.FakeClient):
                def __init__(self, fail: bool):
                    super().__init__()
                    self._fail = fail
                    self._disconnected = loop.create_future()

                @property
                def disconnected(self):
                    return asyncio.shield(self._disconnected)

                async def connect(self):
                    if self._fail:
                        err = asyncio.IncompleteReadError(b"", 8)
                        self._disconnected.set_exception(err)
                        raise err
                    self.connected = True

                async def disconnect(self):
                    await super().disconnect()
                    if not self._disconnected.done():
                        self._disconnected.set_result(None)

            def factory(*args, **kwargs):
                nonlocal attempts
                attempts += 1
                return ShieldedFailClient(fail=attempts == 1)

            with self.fake_telethon(factory), patch("reelay.providers.telegram.source.RETRY_SECONDS", 0.01), \
                    secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
                source = TelegramUserbotSource()
                listener = asyncio.create_task(source.listen(lambda raw: None))
                await self.wait_for_status(source, "connected")
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
            gc.collect()
            self.assertEqual(attempts, 2)
            self.assertEqual(unhandled, [])
        finally:
            loop.set_exception_handler(previous)

    async def test_handler_ignores_transient_get_chat_disconnect(self):
        """短更新补取来源标识时遇瞬时断线记 warning 并跳过（重连后补拉兜底）；非网络异常仍抛出。"""
        emitted = []
        client = self.FakeClient()

        async def emit(raw):
            emitted.append(raw)

        with self.fake_telethon(lambda *args, **kwargs: client), \
                secret_store.override(telegram_api_id="1", telegram_api_hash="dummy"):
            source = TelegramUserbotSource()
            source.configure(["@test"])
            listener = asyncio.create_task(source.listen(emit))
            await self.wait_for_status(source, "connected")

            transient_event = types.SimpleNamespace(
                chat=None, sender_id=123, chat_id=123,
                message=types.SimpleNamespace(id=1, raw_text="https://115.com/s/abc", entities=[]),
            )

            async def fail_transient():
                raise asyncio.IncompleteReadError(b"", 8)

            transient_event.get_chat = fail_transient
            with self.assertLogs("reelay.source", "WARNING") as logs:
                await client.handler(transient_event)
            self.assertTrue(any("补取消息来源失败" in msg for msg in logs.output))
            self.assertEqual(emitted, [])

            broken_event = types.SimpleNamespace(
                chat=None, sender_id=123, chat_id=123,
                message=types.SimpleNamespace(id=2, raw_text="https://115.com/s/def", entities=[]),
            )

            async def fail_bug():
                raise RuntimeError("boom")

            broken_event.get_chat = fail_bug
            with self.assertRaises(RuntimeError):
                await client.handler(broken_event)

            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

class TestSourceBackfillAndAlerts(PipelineCase):
    async def test_backfill_emits_messages_after_watermark_only(self):
        source = TelegramUserbotSource()
        source.configure(["@bot"])
        source._client = FakeTelegram([tg_message(5, days=40), tg_message(6, days=30), tg_message(7, action="pin"),
                                       tg_message(8), tg_message(9)])
        source.bind_watermark(lambda name: 5 if name == "@Bot" else None)
        emitted = []

        async def emit(raw):
            emitted.append(raw)

        self.assertEqual(await source.backfill(emit), 2)
        self.assertEqual([raw.msg_id for raw in emitted], ["8", "9"])  # 按时间顺序入库
        self.assertTrue(all(raw.source == "@Bot" and raw.extra["backfill"] for raw in emitted))

    async def test_backfill_uses_watermarks_taken_before_live_messages(self):
        source = TelegramUserbotSource()
        source.configure(["@bot"])
        source._client = FakeTelegram([tg_message(6), tg_message(7), tg_message(8)])
        marks = {"@Bot": 5}
        source.bind_watermark(marks.get)
        snapshot = await source._watermarks()
        marks["@Bot"] = 8  # 放行后实时消息 8 先入库、推高了水位：停机期间的 6、7 仍要补
        emitted = []

        async def emit(raw):
            emitted.append(raw.msg_id)

        self.assertEqual(await source.backfill(emit, snapshot), 3)
        self.assertEqual(emitted, ["6", "7", "8"])

    async def test_one_failing_source_does_not_stop_the_others(self):
        class Partly(FakeTelegram):
            async def get_entity(self, ref):
                if ref == "@gone":
                    raise ValueError('No user has "gone" as username')
                return types.SimpleNamespace(username=ref.lstrip("@").title(), id=len(ref))

            async def iter_messages(self, entity, limit=None, *, min_id=0, reverse=False):
                if entity.username == "Broken":
                    raise ConnectionError("timeout")
                async for msg in FakeTelegram.iter_messages(self, entity, limit, min_id=min_id, reverse=reverse):
                    yield msg

        source = TelegramUserbotSource()
        source.configure(["@gone", "@broken", "@bot"])
        source._client = Partly([tg_message(6), tg_message(7)])
        source.bind_watermark(lambda name: 5)
        emitted = []

        async def emit(raw):
            emitted.append(raw.source)

        with self.assertLogs("reelay.source", "WARNING"):
            self.assertEqual(await source.backfill(emit), 2)
        self.assertEqual(emitted, ["@Bot", "@Bot"])

    async def test_long_downtime_backfills_newest_messages_within_window(self):
        """停机很久时（水位之后先是大量过期消息），上限只计入窗口内最新的消息。"""
        source = TelegramUserbotSource()
        source.configure(["@bot"])
        old = [tg_message(i, days=10) for i in range(11, 411)]
        recent = [tg_message(i) for i in range(411, 416)]
        source._client = FakeTelegram(old + recent)
        source.bind_watermark(lambda name: 10)
        emitted = []

        async def emit(raw):
            emitted.append(raw.msg_id)

        with runtime.scope({"telegram": {"backfill_limit": 3, "backfill_max_days": 7}}):
            self.assertEqual(await source.backfill(emit), 3)
        self.assertEqual(emitted, ["413", "414", "415"])
        emitted.clear()
        self.assertEqual(await source.backfill(emit), 5)  # 默认上限 200：只补 7 天内的 5 条
        self.assertEqual(emitted, [str(i) for i in range(411, 416)])

    async def test_backfilled_tasks_skip_per_task_approval_cards(self):
        from reelay.providers.decision import SubscriptionDecision
        registry = Registry()
        registry.add_provider("parser", RegexParser())
        registry.add_provider("decision", DefaultDecision())
        registry.add_provider("decision", SubscriptionDecision())  # 默认决策
        pipeline = self.pipeline({"save_dirs": {"默认": "1"}, "providers": {"source": "telegram", "notify": ["console"]},
                                  "defaults": {"save_to": "默认", "parser": "regex"}}, registry)
        live, old = message(msg_id="1"), message(msg_id="2")
        old.raw.extra["backfill"] = True
        for ctx in (live, old):
            await ingest(pipeline, ctx)
            self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)
        cards = [r["task_id"] for r in self.store._conn.execute(
            "SELECT task_id FROM outbox WHERE event='pending_approval'")]
        self.assertEqual(cards, [live.task_id])

    async def test_source_loop_sends_one_backfill_summary(self):
        from reelay.main import _source_loop

        class Backfilling:
            name = "fake"
            backfilled = 0
            backfill_done = False

            async def listen(self, emit):
                self.backfilled += 37
                self.backfill_done = True
                await asyncio.Event().wait()

            def health(self):
                return {"status": "connected"}

        registry = Registry()
        registry.add_provider("source", Backfilling())
        pipeline = self.pipeline({"save_dirs": {"默认": "1"}, "defaults": {"save_to": "默认"},
                                  "providers": {"source": "fake", "notify": ["console"]}}, registry)
        pipeline.hold_daily(900)
        self.assertFalse(pipeline.sources_ready)
        loop = asyncio.create_task(_source_loop(pipeline, None, poll_interval=0.05))
        await asyncio.sleep(0.3)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        notices = [json.loads(r[0])["text"] for r in self.store._conn.execute(
            "SELECT snapshot FROM outbox WHERE kind='notice' AND event='notice'")]
        self.assertEqual(len(notices), 1)
        self.assertIn("37 条消息", notices[0])
        self.assertTrue(pipeline.sources_ready)

    async def test_first_listen_does_not_import_history(self):
        source = TelegramUserbotSource()
        source.configure(["@bot"])
        source._client = FakeTelegram([tg_message(1)])
        source.bind_watermark(lambda name: None)
        self.assertEqual(await source.backfill(lambda raw: None), 0)

    async def test_source_loop_alerts_after_prolonged_disconnect(self):
        from reelay.main import _source_loop

        class Disconnected:
            name = "flaky"

            async def listen(self, emit):
                await asyncio.Event().wait()

            def health(self):
                return {"status": "disconnected"}

        registry = Registry()
        registry.add_provider("source", Disconnected())
        pipeline = self.pipeline({"save_dirs": {"默认": "1"}, "defaults": {"save_to": "默认"},
                                  "providers": {"source": "flaky", "notify": ["console"]}}, registry)
        pipeline.cfg["telegram"]["alert_after_sec"] = 0.1  # 校验下限是 10 秒，测试直接改有效配置
        loop = asyncio.create_task(_source_loop(pipeline, None, poll_interval=0.01))
        await asyncio.sleep(0.18)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        self.assertEqual([a["key"] for a in self.store.active_alerts()], ["source"])


    async def test_outage_is_timed_from_the_disconnect_and_reported_on_recovery(self):
        from reelay.main import _source_loop

        class Recovering:
            name = "flaky"
            status = "connected"

            async def listen(self, emit):
                await asyncio.Event().wait()

            def health(self):
                return {"status": "connected"} if self.status == "connected" else {"status": "disconnected",
                                                                                  "down_for": 3600}

        source = Recovering()
        registry = Registry()
        registry.add_provider("source", source)
        pipeline = self.pipeline({"save_dirs": {"默认": "1"}, "defaults": {"save_to": "默认"},
                                  "providers": {"source": "flaky", "notify": ["console"]}}, registry)
        loop = asyncio.create_task(_source_loop(pipeline, None, poll_interval=0.02))
        await asyncio.sleep(0.1)
        source.status = "disconnected"  # 监听发现时已经断了 1 小时：不再等 alert_after（120 秒）才告警
        await asyncio.sleep(0.1)
        self.assertEqual([a["key"] for a in self.store.active_alerts()], ["source"])
        payload = json.loads(self.store._conn.execute(
            "SELECT payload FROM runtime_health WHERE component='source'").fetchone()[0])
        self.assertEqual(payload["status"], "disconnected")
        self.assertNotIn("down_for", payload)  # 每秒都在变，不写进心跳
        source.status = "connected"
        await asyncio.sleep(0.1)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        self.assertEqual(self.store.active_alerts(), [])
        recovered = [json.loads(r[0])["text"] for r in self.store._conn.execute(
            "SELECT snapshot FROM outbox WHERE kind='notice' AND event='recovered'")]
        self.assertEqual(recovered, ["✅ 消息源 flaky 已恢复连接，断开了约 1 小时"])

class TestDailyWaitsForStartupBackfill(PipelineCase):
    CFG: ClassVar[dict[str, Any]] = {"save_dirs": {"默认": "1"}, "defaults": {"save_to": "默认"}, "schedule": {"daily_hour": 0}}

    def daily_summary(self):
        row = self.store._conn.execute("SELECT snapshot FROM outbox WHERE event='on_daily'").fetchone()
        return json.loads(row[0])["meta"]["system"]["summary"]

    async def test_daily_report_waits_until_backfilled_messages_are_parsed(self):
        registry = Registry()
        registry.add_listener(EpisodeTracker())
        pipeline = self.pipeline(self.CFG, registry)
        now = time.time()
        pipeline.hold_daily(900, now=now)
        self.assertFalse(await pipeline.emit_daily(now=now + 1))  # 消息源还在补拉
        pipeline.sources_ready = True
        ctx = await pipeline.accept(message())
        self.assertFalse(await pipeline.emit_daily(now=now + 2))  # 补拉的消息还没解析
        self.store.set_state(ctx.task_id, TaskState.PENDING_APPROVAL, expected=TaskState.RECEIVED)
        self.assertTrue(await pipeline.emit_daily(now=now + 3))
        self.assertEqual(self.daily_summary()["received"], 1)

    async def test_daily_report_is_not_held_forever_when_source_never_connects(self):
        registry = Registry()
        registry.add_listener(EpisodeTracker())
        pipeline = self.pipeline(self.CFG, registry)
        now = time.time()
        pipeline.hold_daily(900, now=now)
        self.assertFalse(await pipeline.emit_daily(now=now + 60))
        self.assertTrue(await pipeline.emit_daily(now=now + 901))

    async def test_daily_report_is_not_held_without_startup_hold(self):
        registry = Registry()
        registry.add_listener(EpisodeTracker())
        pipeline = self.pipeline(self.CFG, registry)
        await pipeline.accept(message())
        self.assertTrue(await pipeline.emit_daily())


if __name__ == "__main__":
    unittest.main()
