"""入口程序：主进程、管理服务与命令行。"""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class TestEntrypoints(unittest.TestCase):
    """启动顺序：先写出默认配置（首次启动），再按数据目录加载密钥与凭证。"""

    def test_open_service_writes_default_config_before_using_data_dir(self):
        from reelay.core import bootstrap, paths
        calls = []
        with tempfile.TemporaryDirectory() as root:
            data = Path(root)
            with patch.object(bootstrap, "ensure_config", lambda path: calls.append(("ensure_config", path))), \
                    patch.object(bootstrap.paths, "use_data_dir", lambda d: calls.append(("use", d))), \
                    patch.object(bootstrap, "load_config", side_effect=StopIteration), self.assertRaises(StopIteration):
                bootstrap.open_service(data)
        self.assertEqual(calls, [("ensure_config", data / paths.CONFIG_NAME), ("use", data)])

    def test_web_main_reads_host_and_port_from_env_file(self):
        import importlib.util
        if importlib.util.find_spec("uvicorn") is None:  # pragma: no cover
            self.skipTest("未安装 web 可选依赖")
        from reelay import web
        from reelay.core import paths
        from reelay.web import app as web_app
        configs = []

        def fake_run(server):
            configs.append(server.config)
            server.started = True

        with tempfile.TemporaryDirectory() as root:
            Path(root, ".env").write_text("REELAY_WEB_HOST=0.0.0.0\nREELAY_WEB_PORT=28181\n"
                                          "REELAY_FORWARDED_ALLOW_IPS=172.18.0.1\n", encoding="utf-8")
            # 不接管根日志器：否则测试进程的日志会写进项目真实的 data/reelay.log
            with patch.dict(os.environ, {}, clear=True), patch.object(paths, "ENV_FILE", Path(root) / ".env"), \
                    patch.object(web_app.logsetup, "setup") as setup, patch("uvicorn.Server.run", fake_run):
                web.main()
        setup.assert_called_once_with(to_file=True, rotate=False)
        self.assertEqual((configs[0].host, configs[0].port), ("0.0.0.0", 28181))
        self.assertEqual(configs[0].forwarded_allow_ips, "172.18.0.1")  # 反向代理转发的客户端地址可信


class TestMainProcess(unittest.IsolatedAsyncioTestCase):
    """主进程的常驻循环：升级后原地重启，任何常驻服务意外退出都不能留下空转进程。"""

    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        from reelay.core import paths, secret_store
        previous_dir, previous_secrets = paths.configured_data_dir(), secret_store.current()

        def restore_paths() -> None:
            paths.use_data_dir(previous_dir)
            secret_store.use(previous_secrets)

        self.addCleanup(restore_paths)
        from reelay.core.bootstrap import open_service
        self.service = open_service(temp.name)

    async def run_live(self, *, source=None, requested=False):
        from reelay import main as entry

        class IdleWorker:
            def __init__(self, *args, **kwargs):
                pass

            async def run(self):
                await asyncio.Event().wait()

        async def idle_source(*args, **kwargs):
            await asyncio.Event().wait()

        with patch.object(entry, "open_service", return_value=self.service), \
                patch.object(entry, "Worker", IdleWorker), \
                patch.object(entry, "_source_loop", source or idle_source), \
                patch.object(entry.upgrade, "restart_requested", return_value=requested), \
                patch.object(self.service.store, "close") as close:
            try:
                return await asyncio.wait_for(entry._run_live(), 5)
            finally:
                close.assert_called_once()  # 无论怎么退出都关闭数据库
                self.addCleanup(self.service.store.close)

    async def test_restart_request_returns_the_restart_code(self):
        from reelay import main as entry
        self.assertEqual(await self.run_live(requested=True), entry.RESTART)

    async def test_a_service_stopping_unexpectedly_ends_the_process(self):
        async def stops_at_once(*args, **kwargs):
            return None

        with self.assertRaisesRegex(RuntimeError, "常驻服务意外停止"):
            await self.run_live(source=stops_at_once)

    async def test_a_crashing_service_propagates_its_error(self):
        async def crashes(*args, **kwargs):
            raise OSError("boom")

        with self.assertRaisesRegex(OSError, "boom"):
            await self.run_live(source=crashes)


class TestDryRun(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_passes_its_smoke_check(self):
        from reelay import main as entry
        from tests.fakes import fast_fsync, fast_store_pragmas
        output = io.StringIO()
        with fast_store_pragmas(), fast_fsync(), contextlib.redirect_stdout(output):
            self.assertEqual(await entry._run_dry(), 0)
        self.assertIn("PASS", output.getvalue())


class TestLogin(unittest.IsolatedAsyncioTestCase):
    """reelay.login：旧会话触发 AuthKeyDuplicatedError 等失效错误时自动清理并重试交互登录。"""

    async def test_login_resets_invalidated_session_and_retries(self):
        import stat
        import types
        from telethon.errors import AuthKeyDuplicatedError
        from reelay import login as login_mod
        from reelay.core import paths, secret_store
        from reelay.providers.telegram import client as telegram

        with tempfile.TemporaryDirectory() as root:
            data = Path(root)
            session_path = data / "userbot.session"
            session_path.write_bytes(b"revoked")
            Path(f"{session_path}-wal").write_bytes(b"wal")
            clients = []

            class FakeClient:
                def __init__(self, path, *args, **kwargs):
                    self.disconnects = 0
                    self.session = types.SimpleNamespace(
                        filename=path,
                        delete=lambda: Path(path).unlink(missing_ok=True) or True,
                    )
                    clients.append(self)

                async def start(self):
                    if len(clients) == 1:
                        Path(self.session.filename).write_bytes(b"broken-attempt")
                        Path(f"{self.session.filename}-wal").write_bytes(b"wal")
                        raise AuthKeyDuplicatedError(request=None)
                    Path(self.session.filename).write_bytes(b"fresh")
                    Path(f"{self.session.filename}-journal").write_bytes(b"j")

                async def get_me(self):
                    return types.SimpleNamespace(id=7, username="tester", bot=False)

                async def disconnect(self):
                    self.disconnects += 1

            fake_telethon = types.ModuleType("telethon")
            fake_telethon.TelegramClient = FakeClient
            output = io.StringIO()
            with secret_store.override(telegram_api_id="1", telegram_api_hash="h") as store, \
                    patch.dict("sys.modules", {"telethon": fake_telethon}), \
                    patch.object(paths, "USERBOT_SESSION", session_path), \
                    patch.object(paths, "SECRETS", data / "secrets.json"), \
                    patch.object(login_mod.secret_store, "use", return_value=store), \
                    patch.object(login_mod, "ensure_config"), \
                    patch.object(login_mod, "load_config", return_value={}), \
                    patch.object(login_mod.proxy, "telethon", return_value=None), \
                    contextlib.redirect_stdout(output):
                await login_mod.login()

            self.assertEqual(len(clients), 2)
            self.assertEqual([c.disconnects for c in clients], [1, 1])
            # 第一次失败生成的代次文件及其附属文件已清理
            self.assertFalse(Path(clients[0].session.filename).exists())
            self.assertFalse(Path(f"{clients[0].session.filename}-wal").exists())
            # 第二次成功写入新代次并经 .active 指针切换，不覆盖运行中旧 userbot.session
            active = telegram.active_session_path(session_path)
            self.assertNotEqual(active, session_path)
            self.assertEqual(active.read_bytes(), b"fresh")
            self.assertEqual(stat.S_IMODE(active.stat().st_mode), 0o600)
            self.assertFalse(Path(f"{active}-journal").exists())
            self.assertEqual(session_path.read_bytes(), b"revoked")
            self.assertIn("旧监听会话已失效", output.getvalue())
            self.assertIn("@tester", output.getvalue())

    async def test_login_rejects_bot_without_switching_active_pointer(self):
        import types
        from reelay import login as login_mod
        from reelay.core import paths, secret_store
        from reelay.providers.telegram import client as telegram

        with tempfile.TemporaryDirectory() as root:
            data = Path(root)
            session_path = data / "userbot.session"
            existing = telegram.new_generation_session_path(session_path)
            existing.write_bytes(b"existing-valid")
            telegram.activate_session(session_path, existing)
            created: list[Path] = []

            class BotClient:
                def __init__(self, path, *args, **kwargs):
                    self.session = types.SimpleNamespace(filename=path)
                    created.append(Path(path))

                async def start(self):
                    created[-1].write_bytes(b"bot-session")

                async def get_me(self):
                    return types.SimpleNamespace(id=1, username="mybot", bot=True)

                async def disconnect(self):
                    pass

            fake_telethon = types.ModuleType("telethon")
            fake_telethon.TelegramClient = BotClient
            with secret_store.override(telegram_api_id="1", telegram_api_hash="h") as store, \
                    patch.dict("sys.modules", {"telethon": fake_telethon}), \
                    patch.object(paths, "USERBOT_SESSION", session_path), \
                    patch.object(paths, "SECRETS", data / "secrets.json"), \
                    patch.object(login_mod.secret_store, "use", return_value=store), \
                    patch.object(login_mod, "ensure_config"), \
                    patch.object(login_mod, "load_config", return_value={}), \
                    patch.object(login_mod.proxy, "telethon", return_value=None), \
                    self.assertRaises(SystemExit) as cm:
                await login_mod.login()

            self.assertIn("Bot", str(cm.exception))
            self.assertFalse(created[0].exists())
            self.assertEqual(telegram.active_session_path(session_path), existing)

    async def test_login_exits_when_invalidated_session_cannot_be_deleted(self):
        import types
        from telethon.errors import AuthKeyDuplicatedError
        from reelay import login as login_mod
        from reelay.core import paths, secret_store

        with tempfile.TemporaryDirectory() as root:
            session_path = Path(root) / "userbot.session"

            class LockedClient:
                def __init__(self, *args, **kwargs):
                    self.disconnects = 0
                    self.session = types.SimpleNamespace(delete=lambda: False)

                async def start(self):
                    raise AuthKeyDuplicatedError(request=None)

                async def disconnect(self):
                    self.disconnects += 1

            fake_telethon = types.ModuleType("telethon")
            fake_telethon.TelegramClient = LockedClient
            with secret_store.override(telegram_api_id="1", telegram_api_hash="h") as store, \
                    patch.dict("sys.modules", {"telethon": fake_telethon}), \
                    patch.object(paths, "USERBOT_SESSION", session_path), \
                    patch.object(paths, "SECRETS", Path(root) / "secrets.json"), \
                    patch.object(login_mod.secret_store, "use", return_value=store), \
                    patch.object(login_mod, "ensure_config"), \
                    patch.object(login_mod, "load_config", return_value={}), \
                    patch.object(login_mod.proxy, "telethon", return_value=None), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaises(SystemExit) as cm:
                await login_mod.login()
            self.assertIn("无法删除", str(cm.exception))

    async def test_login_syncs_local_db_account_and_clears_stale_logout_state(self):
        import types
        from reelay import login as login_mod
        from reelay.core import paths, secret_store
        from reelay.providers.telegram import client as telegram
        from reelay.core.store import Store

        with tempfile.TemporaryDirectory() as root:
            data = Path(root)
            session_path = data / "userbot.session"
            db_path = data / paths.DATABASE_NAME
            store = Store(db_path)
            try:
                store.state_set("telegram", "account", {"id": "100", "username": "old_user", "name": "Old"})
                store.state_set("telegram", "logout_request", {"nonce": "stale-nonce", "requested_at": 1.0})
                store.state_set("telegram", "logout_ack", {"nonce": "stale-nonce", "server_logged_out": True})
            finally:
                store.close()

            class FreshClient:
                def __init__(self, path, *args, **kwargs):
                    self.session = types.SimpleNamespace(filename=path)

                async def start(self):
                    Path(self.session.filename).write_bytes(b"new-account-session")

                async def get_me(self):
                    return types.SimpleNamespace(id=200, username="new_user", first_name="New", last_name="", bot=False)

                async def disconnect(self):
                    pass

            fake_telethon = types.ModuleType("telethon")
            fake_telethon.TelegramClient = FreshClient
            with secret_store.override(telegram_api_id="1", telegram_api_hash="h") as sec, \
                    patch.dict("sys.modules", {"telethon": fake_telethon}), \
                    patch.object(paths, "USERBOT_SESSION", session_path), \
                    patch.object(paths, "SECRETS", data / "secrets.json"), \
                    patch.object(login_mod.secret_store, "use", return_value=sec), \
                    patch.object(login_mod, "ensure_config"), \
                    patch.object(login_mod, "load_config", return_value={}), \
                    patch.object(login_mod.proxy, "telethon", return_value=None), \
                    contextlib.redirect_stdout(io.StringIO()):
                await login_mod.login()

            self.assertNotEqual(telegram.active_session_path(session_path), session_path)
            check = Store(db_path)
            try:
                self.assertIsNone(check.state_get("telegram", "logout_request"))
                self.assertIsNone(check.state_get("telegram", "logout_ack"))
                self.assertEqual(check.state_get("telegram", "account"),
                                 {"id": "200", "username": "new_user", "name": "New"})
            finally:
                check.close()


if __name__ == "__main__":
    unittest.main()
