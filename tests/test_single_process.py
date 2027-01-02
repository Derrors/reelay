"""单进程合设模式（--with-web / REELAY_WITH_WEB）、Provider 路由扩展、EventBus 即时唤醒与检查点视图兼容测试。"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import socket
import sqlite3
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import AsyncMock, patch

from reelay import main as entry
from reelay.core import health, paths, secret_store, upgrade
from reelay.core.bootstrap import open_service
from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage, TaskState
from reelay.core.pipeline.inventory import (
    ExternalLibraryState,
    FileSignature,
    OrganizeCheckpoint,
    StorageCheckpoint,
    TargetBinding,
)
from reelay.core.registry import Registry
from reelay.core.store import Store

from tests.fakes import LOCAL, TestClient, fast_fsync, fast_pbkdf2, fast_store_pragmas, message, needs_web


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _http_get_json(url: str) -> tuple[int, dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class _TempDataMixin:
    """隔离临时数据目录、密钥与环境变量，避免污染真实 data/。"""

    def setup_temp_data(self) -> Path:
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        for patcher in (fast_store_pragmas(), fast_pbkdf2(), fast_fsync()):
            patcher.start()
            self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        prev_dir, prev_secrets = paths.configured_data_dir(), secret_store.current()

        def restore() -> None:
            paths.use_data_dir(prev_dir)
            secret_store.use(prev_secrets)

        self.addCleanup(restore)
        return Path(temp.name)


@needs_web
class TestExternalServiceInjectionAndProviderRoutes(_TempDataMixin, unittest.TestCase):
    def test_injected_service_is_shared_and_not_closed_by_lifespan(self):
        from reelay.web.app import create_app
        from reelay.web.realtime import EventBus

        root = self.setup_temp_data()
        service = open_service(root)
        self.addCleanup(service.store.close)
        bus = EventBus(store=service.store)

        with patch("reelay.mcp_server.http_endpoint", return_value=None):
            app = create_app(data_dir=root, frontend_dir=root / "frontend", service=service, bus=bus)

        self.assertTrue(hasattr(app.state, "telegram_auth"))
        tg_auth = app.state.telegram_auth
        with patch.object(tg_auth, "close_all", new_callable=AsyncMock) as close_all:
            with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 50000)) as client:
                self.assertIs(app.state.service, service)
                self.assertIs(app.state.store, service.store)
                self.assertIs(app.state.bus, bus)
                self.assertEqual(client.get("/api/health").status_code, 200)
                tg_res = client.get("/api/telegram/auth/status")
                self.assertEqual(tg_res.status_code, 200)
                self.assertIn("api_configured", tg_res.json())
            # 退出 lifespan 时必须执行 Provider 关闭钩子（TelegramAuthManager.close_all）
            close_all.assert_awaited_once()
        # 外部注入的 store 绝不能在 Web lifespan 退出时被关闭
        self.assertIsInstance(service.store.counts_by_state(), dict)

    def test_standalone_app_closes_its_own_store_on_shutdown(self):
        from reelay.web.app import create_app

        root = self.setup_temp_data()
        with patch("reelay.mcp_server.http_endpoint", return_value=None):
            app = create_app(data_dir=root, frontend_dir=root / "frontend")
        with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 50000)) as client:
            self.assertEqual(client.get("/api/health").status_code, 200)
            store = app.state.store
        with self.assertRaises(sqlite3.ProgrammingError):
            store.counts_by_state()

    def test_mount_provider_routes_supports_all_kinds_hooks_and_prefix_guard(self):
        from fastapi import APIRouter, FastAPI

        from reelay.web.app import mount_provider_routes

        closed = []

        class SourceWithRoutes:
            name = "custom_source"

            @staticmethod
            def web_router(service):
                api = APIRouter()

                @api.get("/api/custom-source/ping")
                async def ping():
                    return {"svc": service}

                return api, lambda: closed.append("source"), {"custom_marker": 42}

        class NotifyWithBadRoute:
            name = "bad_notify"

            @staticmethod
            def web_router(service):
                api = APIRouter()

                @api.get("/unprotected/hook")
                async def bad():
                    return {"ok": True}

                return api

        reg = Registry()
        reg.add_provider("source", SourceWithRoutes())
        app = FastAPI()
        hooks = mount_provider_routes(app, reg, "shared-svc")
        self.assertEqual(app.state.custom_marker, 42)
        self.assertEqual(len(hooks), 1)
        self.assertEqual(TestClient(app).get("/api/custom-source/ping").json(), {"svc": "shared-svc"})
        hooks[0]()
        self.assertEqual(closed, ["source"])

        bad_reg = Registry()
        bad_reg.add_provider("notify", NotifyWithBadRoute())
        with self.assertRaisesRegex(ValueError, "/api/"):
            mount_provider_routes(FastAPI(), bad_reg, "shared-svc")


@needs_web
class TestEventBusPoke(unittest.IsolatedAsyncioTestCase):
    async def test_poke_wakes_watcher_immediately_without_waiting_full_interval(self):
        from reelay.web import realtime
        from reelay.web.realtime import EventBus

        store = Store(":memory:")
        self.addCleanup(store.close)
        bus = EventBus(store=store)
        with patch.object(realtime, "WATCH_INTERVAL", 60.0):
            bus.start()
            try:
                queue = bus.subscribe()
                # subscribe 内部 poke：首帧立即到达，无需干等 60s
                first = await asyncio.wait_for(queue.get(), timeout=1.0)
                self.assertIn('"type":"state"', first)
                # 写入新任务并 poke：毫秒级收到变更帧
                ctx = message(msg_id="poke-1")
                ctx.state = TaskState.RECEIVED
                store.accept_task(ctx)
                bus.poke()
                update = await asyncio.wait_for(queue.get(), timeout=1.0)
                self.assertIn('"tasks"', update)
            finally:
                await bus.stop()


@needs_web
class TestSingleProcessLiveRun(_TempDataMixin, unittest.IsolatedAsyncioTestCase):
    async def _start_single_process(self, root: Path, port: int):
        service = open_service(root)

        class HeartbeatWorker:
            def __init__(self, pipeline, store, concurrency=1, *, on_activity=None):
                self.store = store
                self.on_activity = on_activity

            async def run(self):
                self.store.heartbeat("worker", status=health.WORKER_STATUS_RUNNING)
                if self.on_activity:
                    self.on_activity()
                await asyncio.Event().wait()

        async def heartbeat_source(pipeline, emit, *, on_activity=None):
            pipeline.store.heartbeat("source", status="connected")
            if on_activity:
                on_activity()
            await asyncio.Event().wait()

        class DummyBot:
            def __init__(self, svc):
                self.service = svc

            async def start(self):
                pass

            async def run_forever(self):
                await asyncio.Event().wait()

            async def send(self, *args, **kwargs):
                pass

            def health(self):
                return {"status": "not_configured"}

            async def close(self):
                pass

        return service, HeartbeatWorker, heartbeat_source, DummyBot

    async def test_single_process_shares_service_serves_routes_and_restarts_cleanly(self):
        root = self.setup_temp_data()
        port = _free_port()
        service, fake_worker, fake_source, fake_bot = await self._start_single_process(root, port)
        real_close = service.store.close
        close_calls = 0

        def counting_close():
            nonlocal close_calls
            close_calls += 1
            real_close()

        with patch.object(entry, "open_service", return_value=service), \
                patch.object(entry, "Worker", fake_worker), \
                patch.object(entry, "_source_loop", fake_source), \
                patch("reelay.control.bot.ControlBot", fake_bot), \
                patch("reelay.mcp_server.http_endpoint", return_value=None), \
                patch.object(service.store, "close", side_effect=counting_close):
            live_task = asyncio.create_task(
                entry._run_live(with_web=True, web_host="127.0.0.1", web_port=port)
            )
            base_url = f"http://127.0.0.1:{port}"
            try:
                # 等待 uvicorn 监听就绪
                for _ in range(100):
                    if live_task.done():
                        await live_task
                    try:
                        status, payload = await asyncio.to_thread(_http_get_json, f"{base_url}/api/health")
                        if status == 200:
                            self.assertTrue(payload.get("ok"))
                            break
                    except OSError:
                        await asyncio.sleep(0.05)
                else:
                    self.fail("单进程合设 Web 服务未在预期时间内就绪")

                # Provider 路由（Telegram 认证状态）正常响应
                tg_status, tg_payload = await asyncio.to_thread(_http_get_json, f"{base_url}/api/telegram/auth/status")
                self.assertEqual(tg_status, 200)
                self.assertIn("api_configured", tg_payload)

                # 主进程与 Web 共享同一个 Store / ManagementService
                ctx = message(msg_id="sp-shared-1")
                ctx.state = TaskState.RECEIVED
                service.store.accept_task(ctx)
                tasks_status, tasks_payload = await asyncio.to_thread(_http_get_json, f"{base_url}/api/tasks")
                self.assertEqual(tasks_status, 200)
                self.assertTrue(any(item["task_id"] == ctx.task_id for item in tasks_payload["items"]))

                # 健康检查 worker + web 在合设模式下均通过
                self.assertTrue(health.check_worker(root / paths.DATABASE_NAME))
                self.assertTrue(await asyncio.to_thread(health.check_web, f"{base_url}/api/health"))

                # 触发一键升级重启钩子：应优雅停机并返回 RESTART，不泄漏任务
                self.assertIsNotNone(upgrade.restart_hook)
                upgrade.restart_hook()
                code = await asyncio.wait_for(live_task, timeout=10.0)
                self.assertEqual(code, entry.RESTART)
            finally:
                if not live_task.done():
                    live_task.cancel()
                    with contextlib.suppress(BaseException):
                        await live_task
        self.assertIsNone(upgrade.restart_hook)
        self.assertEqual(close_calls, 1)  # 仅由主进程最后统一关闭一次，Web lifespan 不关闭外部 store

    async def test_single_process_cancels_gracefully_without_leaking_tasks(self):
        root = self.setup_temp_data()
        port = _free_port()
        service, fake_worker, fake_source, fake_bot = await self._start_single_process(root, port)
        real_close = service.store.close
        close_calls = 0

        def counting_close():
            nonlocal close_calls
            close_calls += 1
            real_close()

        before = set(asyncio.all_tasks())
        with patch.object(entry, "open_service", return_value=service), \
                patch.object(entry, "Worker", fake_worker), \
                patch.object(entry, "_source_loop", fake_source), \
                patch("reelay.control.bot.ControlBot", fake_bot), \
                patch("reelay.mcp_server.http_endpoint", return_value=None), \
                patch.object(service.store, "close", side_effect=counting_close):
            live_task = asyncio.create_task(
                entry._run_live(with_web=True, web_host="127.0.0.1", web_port=port)
            )
            url = f"http://127.0.0.1:{port}/api/health"
            for _ in range(100):
                if live_task.done():
                    await live_task
                try:
                    status, _ = await asyncio.to_thread(_http_get_json, url)
                    if status == 200:
                        break
                except OSError:
                    await asyncio.sleep(0.05)
            else:
                self.fail("单进程合设 Web 服务未就绪")

            # 模拟 SIGTERM 取消主协程
            live_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(live_task, timeout=10.0)

        await asyncio.sleep(0.05)
        leaked = [t for t in (set(asyncio.all_tasks()) - before) if not t.done()]
        self.assertEqual(leaked, [], f"优雅退出后仍有未清理任务：{leaked}")
        self.assertIsNone(upgrade.restart_hook)
        self.assertEqual(close_calls, 1)


class TestSingleProcessCliAndHealth(unittest.TestCase):
    def test_cli_flags_and_env_enable_with_web_and_resolve_address(self):
        captured: list[tuple[bool, str | None, int | None]] = []

        async def fake_run_live(*, with_web=False, web_host=None, web_port=None):
            captured.append((with_web, web_host, web_port))
            return 0

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(entry, "load_env"), \
                patch.object(entry.logsetup, "setup"), \
                patch.object(entry, "_run_live", fake_run_live):
            with self.assertRaises(SystemExit) as cm:
                entry.main([])
            self.assertEqual(cm.exception.code, 0)
            self.assertEqual(captured[-1], (False, None, None))

        with patch.dict(os.environ, {"REELAY_WITH_WEB": "1", "REELAY_WEB_HOST": "0.0.0.0", "REELAY_WEB_PORT": "29090"}, clear=True), \
                patch.object(entry, "load_env"), \
                patch.object(entry, "_check_web_dependencies"), \
                patch.object(entry.logsetup, "setup"), \
                patch.object(entry, "_run_live", fake_run_live):
            with self.assertRaises(SystemExit) as cm:
                entry.main([])
            self.assertEqual(cm.exception.code, 0)
            self.assertEqual(captured[-1], (True, "0.0.0.0", 29090))

        with patch.dict(os.environ, {"REELAY_HOST": "127.0.0.2", "REELAY_PORT": "29191"}, clear=True), \
                patch.object(entry, "load_env"), \
                patch.object(entry, "_check_web_dependencies"), \
                patch.object(entry.logsetup, "setup"), \
                patch.object(entry, "_run_live", fake_run_live):
            with self.assertRaises(SystemExit) as cm:
                entry.main(["--with-web", "--host", "127.0.0.1", "--port", "29292"])
            self.assertEqual(cm.exception.code, 0)
            self.assertEqual(captured[-1], (True, "127.0.0.1", 29292))

    def test_missing_web_dependencies_prints_clear_error_and_exits(self):
        stderr = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(entry, "load_env"), \
                patch("importlib.util.find_spec", return_value=None), \
                contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as cm:
            entry.main(["--with-web"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("Web 管理服务依赖未安装", stderr.getvalue())
        self.assertIn("fastapi", stderr.getvalue())
        self.assertIn("uvicorn", stderr.getvalue())

    def test_health_detects_combined_mode_and_checks_both(self):
        self.assertEqual(health.detect_role(b"python\0-m\0reelay.main\0--with-web\0"), "all")
        with patch.dict(os.environ, {"REELAY_WITH_WEB": "1"}, clear=True), \
                patch("reelay.core.health.Path.read_bytes", side_effect=OSError):
            self.assertEqual(health.detect_role(), "all")
        with patch.object(health, "check_worker", return_value=True) as w_ok, \
                patch.object(health, "check_web", return_value=True) as web_ok:
            self.assertEqual(health.main(["all"]), 0)
            w_ok.assert_called_once()
            web_ok.assert_called_once()
        with patch.object(health, "check_worker", return_value=True), \
                patch.object(health, "check_web", return_value=False):
            self.assertEqual(health.main(["all"]), 1)
        with patch.object(health, "check_worker", return_value=False), \
                patch.object(health, "check_web", return_value=True):
            self.assertEqual(health.main(["all"]), 1)


class TestInventoryTypedViewsCompatibility(unittest.TestCase):
    """验证强类型检查点视图与升级前旧任务 JSON 快照 100% 语义/格式兼容。"""

    def test_legacy_snapshot_roundtrip_and_typed_views(self):
        ctx = PipelineContext(RawMessage("@bot", "m1", "test", ["https://115.com/s/abc"]))
        ctx.parsed = ParsedResource(
            is_media=True,
            is_ad=False,
            confidence=0.95,
            media_type="tv",
            title="测试剧",
            season=1,
            episodes=[1, 2],
            share_code="abc",
        )
        ctx.save_dir_cid = "200"
        ctx.meta = {
            "task": {"approved_by_user": True, "generation": 2},
            "storage": {
                "provider": "p115",
                "phase": "receiving",
                "resource_key": "p115:200:abc",
                "identity": {"cid": "100", "provider": "p115"},
                "manifest": {
                    "files": [
                        {"id": 2, "name": "B.2160p.mkv", "size": 2048, "sha1": "abcd"},
                        {"id": 1, "name": "A.1080p.mkv", "size": 1024, "sha1": None},
                    ]
                },
                "message_hints": {"season": 1, "episodes": [1], "media_type": "tv"},
                "auto_recheck": {"gave_up": False},
            },
            "organize": {"applied": True, "base_cid": "100", "dir_changed": True},
            "external_library": {
                "movie_force_approved": True,
                "movie_force_target": {"provider": "p115", "cid": "200"},
                "movie_baseline_rank": 1080,
                "upgrade_approved": True,
                "upgrade_pairs": [[1, 2]],
                "baseline_task_ids": ["t1"],
                "baseline_ranks": {"1:2": 1080},
            },
        }

        ext = ExternalLibraryState.from_ctx(ctx)
        self.assertTrue(ext.approved_by_user)
        self.assertTrue(ext.movie_force_approved)
        self.assertEqual(ext.movie_force_target, TargetBinding(provider="p115", cid="200"))
        self.assertFalse(ext.movie_force_target.differs_from("p115", "200"))
        self.assertTrue(ext.movie_force_target.differs_from("p115", "999"))
        self.assertEqual(ext.upgrade_pairs, ((1, 2),))
        self.assertEqual(ext.baseline_task_ids, frozenset({"t1"}))
        self.assertEqual(ext.baseline_ranks, {"1:2": 1080})

        sigs = FileSignature.from_manifest_files(ctx.meta["storage"]["manifest"]["files"])
        self.assertEqual([s.id for s in sigs], ["1", "2"])
        self.assertEqual(sigs[1].sha1, "ABCD")

        org = OrganizeCheckpoint.from_ctx(ctx)
        self.assertTrue(org.requires_verified_move("200"))
        self.assertFalse(org.is_applied_for("200"))
        self.assertTrue(org.is_applied_for("100"))

        cp = StorageCheckpoint(ctx)
        self.assertTrue(cp.auto_recheck_eligible)
        with cp.temporary_selection([[1, 1]], {"1:1": 1080}):
            self.assertEqual(ctx.meta["storage"]["stored_episodes"], [[1, 1]])
            self.assertEqual(ctx.meta["storage"]["upgrade_check"], {"1:1": 1080})
        self.assertNotIn("stored_episodes", ctx.meta["storage"])
        self.assertNotIn("upgrade_check", ctx.meta["storage"])

        cp.drop_plan()
        self.assertEqual(ctx.parsed.episodes, [1])
        self.assertNotIn("manifest", ctx.meta["storage"])
        self.assertNotIn("phase", ctx.meta["storage"])

        ExternalLibraryState.clear_approval(ctx)
        self.assertNotIn("approved_by_user", ctx.meta["task"])
        self.assertNotIn("movie_force_approved", ctx.meta["external_library"])
        self.assertEqual(ctx.meta["external_library"]["movie_baseline_rank"], 1080)


if __name__ == "__main__":
    unittest.main()
