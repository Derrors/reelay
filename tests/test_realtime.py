"""实时推送：有变化才广播、慢客户端不拖住观察者、推送流随登录状态结束。"""
from __future__ import annotations

import asyncio
import time
import unittest
import unittest.mock

from reelay.core.contracts import TaskState
from reelay.core.store import Store
from reelay.web import realtime
from reelay.web.realtime import EventBus, close_all_streams, event_stream

from tests.fakes import message


class RealtimeCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.bus = EventBus(store=self.store)

    def changed(self) -> list[str]:
        changed, signature = self.bus._snapshot()
        self.bus._last_signature = signature
        return changed


class TestSnapshot(RealtimeCase):
    def test_first_snapshot_reports_everything_then_only_differences(self):
        self.assertEqual(self.changed(), ["counts", "deliveries", "runtime", "tasks"])
        self.assertEqual(self.changed(), [])
        ctx = message()
        ctx.state = TaskState.RECEIVED
        self.store.accept_task(ctx)
        self.assertEqual(self.changed(), ["counts", "tasks"])
        self.store.stage_notice("k", "通知", ["console"])
        self.assertEqual(self.changed(), ["deliveries"])
        self.store.raise_alert("source", "断开", ["console"])
        self.assertIn("runtime", self.changed())
        before = self.store.active_alerts()[0]["updated_at"]
        # 持续异常且文案不变时，不重复写库、也不触发 SSE 反复广播
        self.assertFalse(self.store.raise_alert("source", "断开", ["console"]))
        self.assertEqual(self.store.active_alerts()[0]["updated_at"], before)
        self.assertEqual(self.changed(), [])
        # 文案变化时更新并通知前端
        self.assertFalse(self.store.raise_alert("source", "断开超过 5 分钟", ["console"]))
        self.assertIn("runtime", self.changed())


    def test_every_displayed_heartbeat_change_is_pushed(self):
        """顶栏与仪表盘显示的运行状态都来自心跳：卡住的任务、配置报错、控制 Bot、网盘凭证变化时都要推送。"""
        self.store.heartbeat("worker", status="running", config_revision="r1", inflight=0)
        self.changed()
        for component, payload in (("worker", {"status": "running", "config_revision": "r1", "stalled": "t1"}),
                                   ("worker", {"status": "running", "config_revision": "r1", "config_error": "坏了"}),
                                   ("worker", {"status": "running", "config_revision": "r2"}),
                                   ("source", {"status": "error", "error": "API ID 被拒绝"}),
                                   ("control_bot", {"status": "connected"}),
                                   ("p115_cookie", {"status": "expired", "error": "登录失效"})):
            with self.subTest(component=component, payload=payload):
                self.store.heartbeat(component, **payload)
                self.assertEqual(self.changed(), ["runtime"])
        # 正在处理的条数与写入时间不算显示状态的变化
        self.store.heartbeat("worker", status="running", config_revision="r2", inflight=3)
        self.assertEqual(self.changed(), [])


    def test_heartbeats_going_stale_are_pushed_by_each_components_own_rule(self):
        """心跳过期也是状态变化：常驻组件 30 秒，定时探活的两个探活周期，只在调用时记录的不过期。
        与管理台连接状态的判断一致，不会在没变化时推送，也不会漏推真正的过期。"""
        self.store.heartbeat("worker", status="running")
        self.store.heartbeat("p115_cookie", status="active", check_interval=300)
        self.store.heartbeat("llm", status="ok", event_driven=True)
        self.changed()

        def age(component, seconds):
            with self.store._lock, self.store._conn:
                self.store._conn.execute("UPDATE runtime_health SET updated_at=? WHERE component=?",
                                         (time.time() - seconds, component))

        age("p115_cookie", 35)
        age("llm", 3600)
        self.assertEqual(self.changed(), [])  # 都还在有效期内
        age("p115_cookie", 605)
        self.assertEqual(self.changed(), ["runtime"])
        self.assertTrue(self.store.health_status()["p115_cookie"]["stale"])
        age("worker", 35)
        self.assertEqual(self.changed(), ["runtime"])


class TestBroadcast(RealtimeCase):
    def test_full_queue_drops_the_oldest_frame(self):
        queue = self.bus.subscribe()
        for number in range(queue.maxsize + 1):
            self.bus._broadcast({"type": "state", "n": number})
        self.assertEqual(queue.qsize(), queue.maxsize)
        self.assertIn('"n":1', queue.get_nowait())  # 第 0 帧被丢掉，最新的还在

    def test_close_streams_ends_subscribers_even_when_their_queue_is_full(self):
        queue = self.bus.subscribe()
        for number in range(queue.maxsize):
            self.bus._broadcast({"type": "state", "n": number})
        close_all_streams()
        frames = [queue.get_nowait() for _ in range(queue.qsize())]
        self.assertIsNone(frames[-1])
        self.assertEqual(self.bus._subscribers, set())


class TestWatcher(RealtimeCase):
    async def test_broadcasts_first_state_and_changes_and_skips_the_database_when_idle(self):
        with unittest.mock.patch.object(realtime, "WATCH_INTERVAL", 0.01):
            with unittest.mock.patch.object(self.store, "counts_by_state", wraps=self.store.counts_by_state) as counts:
                self.bus.start()
                await asyncio.sleep(0.05)
                counts.assert_not_called()  # 没有客户端时不查库
                queue = self.bus.subscribe()
                first = await asyncio.wait_for(queue.get(), 1)
                self.assertIn('"changed":["counts","deliveries","runtime","tasks"]', first)
                self.store.accept_task(message())
                self.assertIn('"tasks"', await asyncio.wait_for(queue.get(), 1))
            await self.bus.stop()
        self.assertIsNone(self.bus._task)

    async def test_survives_a_failing_read(self):
        with unittest.mock.patch.object(realtime, "WATCH_INTERVAL", 0.01):
            with unittest.mock.patch.object(self.store, "counts_by_state", side_effect=[RuntimeError("busy"), {}]):
                queue = self.bus.subscribe()
                self.bus.start()
                with self.assertLogs("reelay.web.events", "WARNING"):
                    await asyncio.sleep(0.05)
                self.assertIn('"type":"state"', await asyncio.wait_for(queue.get(), 1))
            await self.bus.stop()


class TestEventStream(RealtimeCase):
    async def test_stream_announces_itself_and_ends_when_closed(self):
        stream = event_stream(self.bus)
        self.assertEqual(await anext(stream), b": connected\n\n")
        self.assertIn(b"event: hello", await anext(stream))
        self.bus._broadcast({"type": "ping"})
        self.assertIn(b"event: ping", await anext(stream))
        self.bus.close_streams()
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)

    async def test_stream_ends_after_logout(self):
        allowed = [True, False]
        stream = event_stream(self.bus, lambda: allowed.pop(0))
        await anext(stream), await anext(stream)
        self.bus._broadcast({"type": "state"})
        self.assertIn(b"event: state", await anext(stream))
        self.bus._broadcast({"type": "state"})
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        self.assertEqual(self.bus._subscribers, set())  # 结束时退订


if __name__ == "__main__":
    unittest.main()
