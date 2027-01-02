"""Worker：失败退避、115 鉴权失效与风控时暂停。"""
from __future__ import annotations

import asyncio
import json
import unittest
import time
from unittest.mock import patch

from reelay.core.config import normalize_config
from reelay.providers.storage.auth115 import is_auth_failure
from reelay.core.contracts import MAX_AUTO_RETRIES, ParsedResource, StorageBusy, TaskState
from reelay.core.registry import Registry
from reelay.core.supervise import Tolerance
from reelay.core.worker import Worker
from reelay.providers.storage.p115 import P115Storage

from tests.fakes import PipelineCase, message


class FailingStorage:
    name = "p115"
    is_auth_failure = staticmethod(is_auth_failure)  # 鉴权失效的判定由存储提供，Worker 不认识具体的网盘

    def __init__(self, error):
        self.error = error

    async def prepare(self, ctx):
        raise RuntimeError(self.error)


class TestWorkerBackoffAndAuthPause(PipelineCase):
    def queued(self):
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="片", media_type="movie", share_code="abc")
        ctx.state = TaskState.QUEUED
        self.store.save_task(ctx)
        return ctx

    def worker(self, error):
        registry = Registry()
        registry.add_provider("storage", FailingStorage(error))
        return Worker(self.pipeline(registry=registry), self.store)

    async def test_failed_task_is_rescheduled_without_sleeping(self):
        worker = self.worker("网络抖动")
        ctx = self.queued()
        started = time.monotonic()
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        self.assertLess(time.monotonic() - started, 1)
        row = self.store._conn.execute("SELECT state, retries, not_before FROM tasks").fetchone()
        self.assertEqual((row["state"], row["retries"]), ("queued", 1))
        self.assertGreater(row["not_before"], time.time())
        self.assertEqual(self.store.list_by_state(TaskState.QUEUED, due_only=True), [])

    async def test_auth_pause_message_comes_from_the_storage_provider(self):
        registry = Registry()
        storage = FailingStorage("{'state': False, 'error': '请重新登录', 'errno': 99}")
        storage.display_name, storage.relogin_hint = "CloudX", "在 CloudX 控制台重新授权"
        registry.add_provider("storage", storage)
        worker = Worker(self.pipeline(registry=registry), self.store)
        ctx = self.queued()
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        self.assertEqual(worker.storage_paused, "CloudX 返回鉴权失败（需要重新登录），转存与整理已暂停；"
                                                "请在 CloudX 控制台重新授权，恢复后自动继续")

    async def test_auth_failure_pauses_storage_without_consuming_retries(self):
        worker = self.worker("{'state': False, 'error': '请重新登录', 'errno': 99}")
        ctx = self.queued()
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        row = self.store._conn.execute("SELECT state, retries, not_before FROM tasks").fetchone()
        self.assertEqual((row["state"], row["retries"], row["not_before"]), ("queued", 0, 0))
        self.assertTrue(worker.storage_paused)
        self.assertEqual(self.store.active_alerts()[0]["key"], "p115_auth")
        # 暂停期间不领取转存任务
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        self.assertEqual(self.store._conn.execute("SELECT retries FROM tasks").fetchone()[0], 0)
        worker.resume_storage()
        self.assertIsNone(worker.storage_paused)
        self.assertEqual(self.store.active_alerts(), [])

    async def test_auto_retry_backoff_lasts_minutes_not_seconds(self):
        """115 或网络抖动常持续几十秒到几分钟：退避要覆盖这个量级，不能十几秒内就用完重试次数。"""
        from reelay.core.worker import RETRY_BACKOFF_SEC, retry_delay
        self.assertEqual(len(RETRY_BACKOFF_SEC), MAX_AUTO_RETRIES)
        total = 0
        for count in range(1, MAX_AUTO_RETRIES + 1):
            delays = {retry_delay(count) for _ in range(50)}
            base = RETRY_BACKOFF_SEC[count - 1]
            self.assertTrue(all(0.8 * base <= d <= 1.2 * base for d in delays))
            self.assertGreater(len(delays), 1)  # 带抖动：同时失败的任务不会在同一秒一起重试
            total += base
        self.assertGreaterEqual(total, 600)
        self.assertEqual(sorted(RETRY_BACKOFF_SEC), list(RETRY_BACKOFF_SEC))  # 逐次拉长

    async def test_failed_task_waits_the_backoff_before_the_next_attempt(self):
        worker = self.worker("网络抖动")
        ctx = self.queued()
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        not_before = self.store._conn.execute("SELECT not_before FROM tasks").fetchone()[0]
        self.assertGreaterEqual(not_before - time.time(), 0.8 * 30 - 1)  # 第一次失败至少等半分钟左右

    async def test_uncaught_error_retries_from_the_stage_that_failed_not_a_stale_one(self):
        """解析失败留下的 retry_from 不能让后来在转存阶段抛出的异常退回到解析阶段（重复调用 AI、重新决策）。"""
        worker = self.worker("x")
        ctx = self.queued()
        ctx.ns("task")["retry_from"] = "received"  # 早先解析失败留下的旧值
        self.store.save_task(ctx)
        with patch.object(worker.pipeline, "execute_save", side_effect=RuntimeError("钩子失败")):
            await worker._handle(ctx.task_id, TaskState.QUEUED)
        row = self.store._conn.execute("SELECT state, retries FROM tasks").fetchone()
        self.assertEqual((row["state"], row["retries"]), ("queued", 1))
        self.assertEqual(self.store.get_task(ctx.task_id).ns("task")["retry_from"], "queued")

    async def test_error_after_the_transfer_finished_retries_from_stored(self):
        worker = self.worker("x")
        ctx = self.queued()

        async def finish_then_fail(task):
            task.state = TaskState.ORGANIZING  # 转存已核验落库，整理阶段抛出了未捕获的异常
            raise RuntimeError("整理异常")

        with patch.object(worker.pipeline, "execute_save", side_effect=finish_then_fail):
            await worker._handle(ctx.task_id, TaskState.QUEUED)
        self.assertEqual(self.store._conn.execute("SELECT state FROM tasks").fetchone()[0], "stored")

    async def test_error_after_organize_sets_done_still_retries_from_stored(self):
        """_organize 在 notify/save_task 之前已把 state 置为 DONE：收尾异常不能把已落盘转存退回 queued。"""
        worker = self.worker("x")
        ctx = self.queued()

        async def finalize_then_fail(task):
            task.ns("storage")["phase"] = "stored"
            task.state = TaskState.DONE  # 模拟 _organize 已改状态，但随后的通知或落库抛了异常
            raise RuntimeError("database is locked")

        with patch.object(worker.pipeline, "execute_save", side_effect=finalize_then_fail):
            await worker._handle(ctx.task_id, TaskState.QUEUED)
        self.assertEqual(self.store._conn.execute("SELECT state FROM tasks").fetchone()[0], "stored")
        self.assertEqual(self.store.get_task(ctx.task_id).ns("task")["retry_from"], "stored")

    async def test_auth_failure_checks_the_tasks_own_storage_in_multi_storage_setup(self):
        """多存储混用：默认存储为 cloudx、某任务使用 p115 时，115 鉴权失败仍能识别并按 p115 提示重登。"""
        class CloudX:
            name = "cloudx"
            display_name = "CloudX"
            relogin_hint = "在 CloudX 控制台重新授权"
            is_auth_failure = staticmethod(lambda _err: False)

        registry = Registry()
        registry.add_provider("storage", CloudX())
        p115 = FailingStorage("{'state': False, 'error': '请重新登录', 'errno': 99}")
        p115.display_name, p115.relogin_hint = "115", "在管理台「设置 → 115 网盘」重新扫码登录"
        registry.add_provider("storage", p115)
        cfg = {"save_dirs": {"默认": "0"}, "defaults": {"save_to": "默认", "storage": "cloudx"}}
        worker = Worker(self.pipeline(cfg=cfg, registry=registry), self.store)
        ctx = self.queued()
        ctx.source_rule = {"storage": "p115"}
        ctx.ns("storage")["provider"] = "p115"
        self.store.save_task(ctx)
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        row = self.store._conn.execute("SELECT state, retries FROM tasks").fetchone()
        self.assertEqual((row["state"], row["retries"]), ("queued", 0))
        self.assertIn("115 返回鉴权失败", worker.storage_paused or "")
        self.assertEqual(self.store.active_alerts()[0]["key"], "p115_auth")
        worker.resume_storage()
        self.assertEqual(self.store.active_alerts(), [])

    async def test_deterministic_failures_are_not_auto_retried(self):
        worker = self.worker("x")
        ctx = self.queued()
        ctx.state = TaskState.FAILED
        ctx.ns("task").update(retry_from="queued", no_auto_retry=True)
        self.store.save_task(ctx, error="无法从文件名识别集号")
        worker._schedule_retry(ctx.task_id, TaskState.QUEUED)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.FAILED)



class TestSupervision(PipelineCase):
    """监控循环：偶发错误不让主进程退出；连续失败才抛出；心跳不被慢速的 115 调用拖住。"""

    def test_tolerance_raises_only_after_consecutive_failures(self):
        tolerance = Tolerance("测试循环", limit=3)
        error = RuntimeError("boom")
        for _ in range(2):
            tolerance.failed(error)
        tolerance.ok()  # 成功一次，计数清零
        for _ in range(2):
            tolerance.failed(error)
        with self.assertRaises(RuntimeError):
            tolerance.failed(error)

    async def test_monitor_survives_occasional_errors(self):
        worker = Worker(self.pipeline(), self.store)
        calls = []

        async def check_auth():
            calls.append(1)
            if len(calls) <= 2:
                raise RuntimeError("构造 115 客户端失败")
            worker._stop.set()

        worker._next_auth_check = 0.0
        with patch.object(worker, "check_auth", check_auth), patch("reelay.core.worker.MONITOR_INTERVAL", 0.01):
            await asyncio.wait_for(worker._monitor(), timeout=3)
        self.assertEqual(len(calls), 3)  # 前两次出错后继续，没有把整个进程带走

    async def test_monitor_gives_up_after_too_many_consecutive_failures(self):
        worker = Worker(self.pipeline(), self.store)

        async def check_auth():
            raise RuntimeError("一直失败")

        with patch.object(worker, "check_auth", check_auth), patch("reelay.core.worker.MONITOR_INTERVAL", 0.001):
            with self.assertRaisesRegex(RuntimeError, "一直失败"):
                await asyncio.wait_for(worker._monitor(), timeout=3)

    async def test_heartbeat_keeps_beating_while_a_115_call_is_slow(self):
        """115 请求卡住时监控循环停在那里，心跳不能跟着停（compose 健康检查 30 秒没有心跳就判为不健康）。"""
        worker = Worker(self.pipeline(), self.store)
        release = asyncio.Event()

        async def slow_check_auth():
            await release.wait()

        worker._next_auth_check = 0.0
        with patch.object(worker, "check_auth", slow_check_auth), patch("reelay.core.worker.MONITOR_INTERVAL", 0.01), \
                patch("reelay.core.worker.PULSE_INTERVAL", 0.01), \
                patch.object(worker.store, "heartbeat", wraps=worker.store.heartbeat) as heartbeat:
            tasks = [asyncio.create_task(worker._monitor()), asyncio.create_task(worker._pulse())]
            try:
                await asyncio.sleep(0.15)
                self.assertFalse(tasks[0].done())  # 监控还卡在 check_auth 里
                self.assertGreater(heartbeat.call_count, 3)  # 心跳在独立的循环里继续记录
                self.assertEqual(self.store.health_status()["worker"]["status"], "running")
            finally:
                release.set()
                worker._stop.set()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_config_reload_is_not_delayed_by_slow_monitor_calls(self):
        worker = Worker(self.pipeline(), self.store)
        reloads = []
        worker.pipeline.reload_config = lambda: reloads.append(1)
        release = asyncio.Event()

        async def slow_check_auth():
            await release.wait()

        worker._next_auth_check = 0.0
        with patch.object(worker, "check_auth", slow_check_auth), patch("reelay.core.worker.MONITOR_INTERVAL", 0.01), \
                patch("reelay.core.worker.PULSE_INTERVAL", 0.01):
            tasks = [asyncio.create_task(worker._monitor()), asyncio.create_task(worker._pulse())]
            try:
                await asyncio.sleep(0.1)
                self.assertGreater(len(reloads), 3)
            finally:
                release.set()
                worker._stop.set()
                await asyncio.gather(*tasks, return_exceptions=True)


class BusyStorage:
    name = "p115"

    def __init__(self, until):
        self.until = until

    async def prepare(self, ctx):
        raise StorageBusy("115 触发风控，冷却中", self.until)


class TestStorageBusy(PipelineCase):
    def worker_for(self, credentials):
        """Worker 的风控冷却由存储 Provider 提供：注册真实的 P115Storage，换成测试用的凭证中心。"""
        storage = P115Storage()
        storage._auth = credentials
        registry = Registry()
        registry.add_provider("storage", storage)
        return Worker(self.pipeline(registry=registry), self.store)

    async def test_busy_storage_defers_the_task_without_failing_or_retrying(self):
        until = time.time() + 600
        registry = Registry()
        registry.add_provider("storage", BusyStorage(until))
        worker = Worker(self.pipeline(registry=registry), self.store)
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="片", media_type="movie", share_code="abc")
        ctx.state = TaskState.QUEUED
        self.store.save_task(ctx)
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        row = self.store._conn.execute("SELECT state, retries, not_before, error FROM tasks").fetchone()
        self.assertEqual((row["state"], row["retries"], row["error"]), ("queued", 0, None))
        self.assertAlmostEqual(row["not_before"], until, places=3)  # 冷却结束才再领取
        self.assertEqual(self.store.list_by_state(TaskState.QUEUED, due_only=True), [])
        self.assertIn("自动继续", self.store.get_task(ctx.task_id).trail[-1])
        self.assertEqual(self.store.active_alerts(), [])  # 不算失败，不发提醒
        self.assertEqual(self.store.delivery_counts(), {})

    async def test_risk_cooldown_pauses_storage_until_it_ends(self):
        from reelay.providers.storage import auth115
        credentials = auth115.CredentialStore()
        worker = self.worker_for(credentials)
        credentials._enter_cooldown("操作太频繁")
        worker.check_cooldown()
        self.assertIn("风控", worker.storage_paused)
        self.assertEqual(self.store.active_alerts()[0]["key"], P115Storage.cooldown_alert_key)
        with patch("time.time", return_value=credentials.cooldown()[0] + 1):  # 冷却到点
            worker.check_cooldown()
        self.assertIsNone(worker.storage_paused)
        self.assertEqual(self.store.active_alerts(), [])


    async def test_cooldown_survives_a_restart(self):
        from reelay.providers.storage import auth115
        before = auth115.CredentialStore()
        before._enter_cooldown("操作太频繁")
        self.worker_for(before).check_cooldown()
        until = before.cooldown()[0]
        after = auth115.CredentialStore()  # 主进程重启：冷却只在内存里，新进程的凭证中心没有冷却
        restarted = self.worker_for(after)
        restarted.check_cooldown()
        self.assertIn("风控", restarted.storage_paused)  # 接着冷却
        self.assertAlmostEqual(after.cooldown()[0], until, places=3)
        self.assertEqual(self.store.active_alerts()[0]["key"], P115Storage.cooldown_alert_key)
        with patch("time.time", return_value=until + 1):  # 冷却到点：库里记下的冷却也不再生效
            restarted.check_cooldown()
        self.assertIsNone(restarted.storage_paused)
        self.assertEqual(self.store.active_alerts(), [])

    async def test_stale_cooldown_alert_is_cleared_on_start(self):
        # 上次冷却期间重启、冷却没有存下来：告警一直显示生效中，下次真的触发风控也不会再提醒
        self.store.raise_alert(P115Storage.cooldown_alert_key, "115 触发风控，转存与整理暂停到 20:19", ["console"])
        from reelay.providers.storage import auth115
        self.worker_for(auth115.CredentialStore()).check_cooldown()
        self.assertEqual(self.store.active_alerts(), [])
        recovered = [json.loads(r[0])["text"] for r in self.store._conn.execute(
            "SELECT snapshot FROM outbox WHERE event='recovered'")]
        self.assertEqual(recovered, ["✅ 115 风控冷却结束，转存与整理继续执行"])


class TestTaskInterval(PipelineCase):
    """p115.task_interval_sec：相邻两个任务开始转存/整理至少隔几秒，所有并发共用。"""

    def queued(self, n=1):
        tasks = []
        for i in range(n):
            ctx = message(msg_id=f"m{i}")
            ctx.parsed = ParsedResource(is_media=True, title=f"片{i}", media_type="movie", share_code=f"s{i}")
            ctx.state = TaskState.QUEUED
            self.store.save_task(ctx)
            tasks.append(ctx)
        return tasks

    def worker(self, interval, concurrency=3):
        """间隔由存储 Provider 的 task_interval 按配置给出：注册真实的 P115Storage（转存本身换成假的）。"""
        registry = Registry()
        registry.add_provider("storage", P115Storage())
        worker = Worker(self.pipeline(registry=registry), self.store, concurrency=concurrency)
        worker.pipeline.cfg["p115"]["task_interval_sec"] = interval
        self.started = []

        async def execute_save(ctx):
            self.started.append((ctx.task_id, time.monotonic()))
            await asyncio.sleep(0.01)
            ctx.state = TaskState.DONE
            self.store.save_task(ctx)

        worker.pipeline.execute_save = execute_save
        return worker

    async def test_default_keeps_tasks_back_to_back(self):
        worker = self.worker(0)
        first, second = self.queued(2)
        self.assertEqual(normalize_config({})["p115"]["task_interval_sec"], 0)
        await worker._handle(first.task_id, TaskState.QUEUED)
        await worker._handle(second.task_id, TaskState.QUEUED)
        self.assertEqual(len(self.started), 2)

    async def test_second_task_waits_without_changing_state_and_config_applies_at_once(self):
        worker = self.worker(60)
        first, second = self.queued(2)
        await worker._handle(first.task_id, TaskState.QUEUED)
        await worker._handle(second.task_id, TaskState.QUEUED)
        self.assertEqual([t for t, _ in self.started], [first.task_id])
        row = self.store.get_task_record(second.task_id)
        self.assertEqual((row["state"], row["retries"]), ("queued", 0))  # 没开始，不算失败
        self.assertGreater(worker.spacing_wait(), 50)
        worker.pipeline.cfg["p115"]["task_interval_sec"] = 0  # 改小立即生效
        await worker._handle(second.task_id, TaskState.QUEUED)
        self.assertEqual(len(self.started), 2)

    async def test_poll_holds_storage_tasks_but_not_parsing(self):
        worker = self.worker(60)
        first, second = self.queued(2)
        received = message(msg_id="new")
        self.store.save_task(received)
        await worker._handle(first.task_id, TaskState.QUEUED)
        with patch("reelay.core.worker.POLL_INTERVAL", 0.02):
            poll = asyncio.create_task(worker._poll(drain=False))
            await asyncio.sleep(0.05)
            worker.stop()
            await poll
        queued = {}
        for name, queue in worker._queues.items():
            queued[name] = []
            while not queue.empty():
                queued[name].append(queue.get_nowait())
        # 转存等间隔，识别照常入队（两条队列互不阻塞）
        self.assertEqual(queued, {"parse": [(received.task_id, TaskState.RECEIVED)], "storage": []})

    async def test_interval_is_shared_across_consumers(self):
        worker = self.worker(0.08, concurrency=3)
        self.queued(3)
        await asyncio.wait_for(worker.run(drain=True), timeout=5)
        self.assertEqual(len(self.started), 3)  # 排空模式等间隔走完，不提前退出
        times = [t for _, t in self.started]
        gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
        self.assertTrue(all(gap >= 0.07 for gap in gaps), gaps)

    def test_interval_validation(self):
        self.assertEqual(normalize_config({"p115": {"task_interval_sec": 8}})["p115"]["task_interval_sec"], 8)
        for bad in (-1, 3601, "5", True):
            with self.assertRaises(ValueError):
                normalize_config({"p115": {"task_interval_sec": bad}})


class TestMonitorWatchdog(PipelineCase):
    def test_monitor_stalled_boundary(self):
        worker = Worker(self.pipeline(), self.store)
        self.assertFalse(worker.monitor_stalled(now=1000.0))  # 尚未启动
        worker._monitor_at = 1000.0
        self.assertFalse(worker.monitor_stalled(now=1000.0 + 300))   # 恰好阈值不算
        self.assertTrue(worker.monitor_stalled(now=1000.0 + 301))   # 超过阈值才算

    async def test_check_auth_timeout_is_bounded_and_reraises(self):
        class HangingAuth:
            name = "p115"

            def probe_auth(self):
                return asyncio.Event().wait()  # 永不返回

        registry = Registry()
        registry.add_provider("storage", HangingAuth())
        worker = Worker(self.pipeline(registry=registry), self.store)
        with patch("reelay.core.worker.MONITOR_STEP_TIMEOUT_SEC", 0.05):
            with self.assertRaises(asyncio.TimeoutError):
                await worker.check_auth()

    async def test_record_dir_paths_timeout_sets_backoff_without_raising(self):
        class HangingDir:
            name = "p115"

            def dir_path(self, cid):
                time.sleep(0.12)  # 工作线程里短睡；wait_for 0.03s 先超时

        registry = Registry()
        registry.add_provider("storage", HangingDir())
        worker = Worker(self.pipeline(registry=registry), self.store)
        with patch("reelay.core.worker.MONITOR_STEP_TIMEOUT_SEC", 0.03):
            await worker.record_dir_paths()  # 不抛出
        self.assertGreater(worker._next_dir_paths, time.time())
        self.assertEqual(worker.pipeline.dir_paths(), {})

    def test_constant_monitor_stalled_false_keeps_heartbeat_dedup(self):
        # 布尔常量不会像时间戳那样让心跳内容每秒变化、破坏 10s 写盘去重
        self.store.heartbeat("worker", status="running", monitor_stalled=False)
        first = self.store._conn.execute(
            "SELECT updated_at FROM runtime_health WHERE component='worker'").fetchone()[0]
        self.store.heartbeat("worker", status="running", monitor_stalled=False)
        second = self.store._conn.execute(
            "SELECT updated_at FROM runtime_health WHERE component='worker'").fetchone()[0]
        self.assertEqual(first, second)
        # 状态翻转为 True 时内容变化，立即落库
        self.store.heartbeat("worker", status="running", monitor_stalled=True)
        third = self.store._conn.execute(
            "SELECT payload FROM runtime_health WHERE component='worker'").fetchone()[0]
        self.assertTrue(json.loads(third)["monitor_stalled"])


if __name__ == "__main__":
    unittest.main()
