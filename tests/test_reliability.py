"""可靠性与维护：阶段时限、投递流互不阻塞、无引用数据的清理、迁移、旧客户端回收与 Telegram 重试。"""
from __future__ import annotations

import asyncio
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from reelay.core import ai, cooldown, proxy, worker as worker_module
from reelay.providers.telegram import client as telegram
from reelay.core.contracts import ParsedResource, PipelineContext, TaskState, trail_message
from reelay.core.parse_rules import keyword_filter_reason
from reelay.core.registry import Registry
from reelay.core.store import Store, _dump_ctx, migrations
from reelay.core.worker import Worker

from tests.fakes import PipelineCase, ServiceCase, deliver_all, message


class TestStageTimeouts(PipelineCase):
    async def test_a_stage_that_runs_too_long_is_aborted_and_retried(self):
        worker = Worker(self.pipeline(), self.store)
        ctx = message()
        ctx.state = TaskState.RECEIVED
        self.store.save_task(ctx)

        async def hangs(_ctx):
            await asyncio.sleep(60)

        worker.pipeline.process_received = hangs
        with patch.dict(worker_module.STAGE_TIMEOUT_SEC, {TaskState.RECEIVED: 0.05}):
            await asyncio.wait_for(worker._handle(ctx.task_id, TaskState.RECEIVED), 5)
        row = self.store.get_task_record(ctx.task_id)
        self.assertEqual((row["state"], row["retries"]), ("received", 1))  # 按临时错误退避，从识别阶段重试
        self.assertIn("仍未完成", row["error"])
        self.assertEqual(worker._running, {})

    def test_only_tasks_running_far_past_their_limit_count_as_stalled(self):
        worker = Worker(self.pipeline(), self.store)
        now = time.time()
        limit = worker_module.STAGE_TIMEOUT_SEC[TaskState.QUEUED]
        worker._running["slow"] = (now - limit - 1, TaskState.QUEUED)  # 刚超时，正在取消
        self.assertIsNone(worker.stalled(now))
        worker._running["stuck"] = (now - limit - worker_module.STALL_GRACE_SEC - 1, TaskState.QUEUED)
        self.assertEqual(worker.stalled(now), "stuck")

    async def test_storage_stages_are_aborted_and_retried_from_the_same_stage(self):
        for state in (TaskState.QUEUED, TaskState.STORED):
            with self.subTest(state=state):
                worker = Worker(self.pipeline(), self.store)
                ctx = message(text=f"https://115.com/s/abc{state.value} 访问码：abcd")
                ctx.state = state
                if state == TaskState.STORED:
                    ctx.ns("storage")["phase"] = "stored"
                self.store.save_task(ctx)

                async def hangs(_ctx):
                    await asyncio.sleep(60)

                worker.pipeline.execute_save = hangs
                with patch.dict(worker_module.STAGE_TIMEOUT_SEC, {state: 0.05}):
                    await asyncio.wait_for(worker._handle(ctx.task_id, state), 5)
                row = self.store.get_task_record(ctx.task_id)
                self.assertEqual((row["state"], row["retries"]), (state.value, 1))
                self.assertIn("仍未完成", row["error"])
                self.assertEqual(worker._running, {})

    def test_a_stalled_task_raises_one_alert_and_recovers_when_it_ends(self):
        worker = Worker(self.pipeline(), self.store)
        now = time.time()
        stuck_since = now - worker_module.STAGE_TIMEOUT_SEC[TaskState.QUEUED] - worker_module.STALL_GRACE_SEC - 1
        worker._running["stuck"] = (stuck_since, TaskState.QUEUED)
        worker.check_stalled(now)
        worker.check_stalled(now)  # 持续卡住：不重复告警
        alerts = self.store.active_alerts()
        self.assertEqual([a["key"] for a in alerts], [worker_module.STALL_ALERT_KEY])
        self.assertIn("stuck", alerts[0]["text"])
        self.assertIn("restart worker", alerts[0]["text"])

        worker._running.clear()
        worker.check_stalled(now)
        self.assertEqual(self.store.active_alerts(), [])
        before = self.store._conn.total_changes
        with patch.object(self.store, "clear_alert", side_effect=AssertionError("空闲时不该碰库")):
            worker.check_stalled(now)  # 空闲：每秒一次的检查不写库
        self.assertEqual(self.store._conn.total_changes, before)

    def test_an_alert_left_by_the_previous_process_is_cleared_on_the_first_check(self):
        self.store.raise_alert(worker_module.STALL_ALERT_KEY, "任务 old 执行超时后仍未结束", [])
        Worker(self.pipeline(), self.store).check_stalled()
        self.assertEqual(self.store.active_alerts(), [])


class SlowNotify:
    """名称里带「慢」的通知一直等到 release 才送达。"""
    name = "test"

    def __init__(self):
        self.sent: list[str] = []
        self.release = asyncio.Event()

    async def notify(self, ctx, event):
        pass

    async def notice(self, text):
        if "慢" in text:
            await self.release.wait()
        self.sent.append(text)


class TestDeliveryStreams(PipelineCase):
    def pipeline_with(self, notify):
        registry = Registry()
        registry.add_provider("notify", notify)
        return self.pipeline({"save_dirs": {"默认": "1"}, "defaults": {"save_to": "默认"},
                              "providers": {"notify": ["test"]}}, registry)

    async def test_a_slow_notice_holds_up_only_its_own_kind(self):
        notify = SlowNotify()
        pipeline = self.pipeline_with(notify)
        self.store.stage_notice("alert:a", "慢的第一条", ["test"])
        self.store.stage_notice("alert:b", "另一类", ["test"])
        self.store.stage_notice("alert:a", "同一类的第二条", ["test"])
        first = pipeline.start_deliveries()
        self.assertEqual(len(first), 2)  # 同一类的第二条要等第一条送达
        await asyncio.wait_for(first[1], 5)
        self.assertEqual(notify.sent, ["另一类"])
        self.assertEqual(self.store.claim_deliveries(), [])  # 第一条仍在投递，同一类的不领取
        notify.release.set()
        await asyncio.gather(*first)
        await deliver_all(pipeline)
        self.assertEqual(notify.sent, ["另一类", "慢的第一条", "同一类的第二条"])

    def test_an_idle_poll_writes_nothing(self):
        before = self.store._conn.total_changes
        self.assertEqual(self.store.claim_deliveries(), [])
        self.assertEqual(self.store._conn.total_changes, before)
        self.assertFalse(self.store._conn.in_transaction)

    async def test_events_for_an_extension_that_was_turned_off_are_skipped(self):
        pipeline = self.pipeline_with(SlowNotify())
        now = time.time()
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "INSERT INTO outbox (delivery_key, task_id, kind, event, target, snapshot, created_at, updated_at) "
                "VALUES ('k', 't', 'event', 'on_saved', 'gone', ?, ?, ?)",
                (json.dumps(_dump_ctx(message()), ensure_ascii=False), now, now))
        await deliver_all(pipeline)
        self.assertEqual(self.store.delivery_counts(), {"skipped": 1})


class TestStoreMaintenance(PipelineCase):
    def saved(self, msg_id: str, state: TaskState, **storage) -> PipelineContext:
        ctx = message(msg_id=msg_id)
        ctx.state = state
        if storage:
            ctx.ns("storage").update(storage)
        self.store.save_task(ctx)
        return ctx

    def test_every_task_is_read_in_batches_even_with_equal_timestamps(self):
        ids = {self.saved(str(i), TaskState.RECEIVED).task_id for i in range(5)}
        with self.store._lock, self.store._conn:
            self.store._conn.execute("UPDATE tasks SET updated_at=1")
        seen = [ctx.task_id for _, ctx in self.store.iter_task_contexts(TaskState.RECEIVED, batch=2)]
        self.assertEqual(sorted(seen), sorted(ids))

    def test_transfers_that_gave_up_are_not_picked_for_recheck(self):
        waiting = self.saved("1", TaskState.NEED_MANUAL, phase="receiving", manifest={"files": []})
        self.saved("2", TaskState.NEED_MANUAL, phase="receiving", manifest={"files": []},
                   auto_recheck={"since": 0, "gave_up": True})
        due = self.store.transfers_to_recheck(time.time() + 10, 0)
        self.assertEqual([ctx.task_id for _, ctx in due], [waiting.task_id])

    def test_only_unreferenced_old_config_snapshots_are_pruned(self):
        for revision in ("used", "queued", "unused", "current", "fresh"):
            self.store.put_config_snapshot(revision, {"revision": revision})
        with self.store._lock, self.store._conn:
            self.store._conn.execute("UPDATE config_snapshots SET created_at=0 WHERE revision<>'fresh'")
        ctx = message()
        ctx.meta["runtime"] = {"revision": "used"}
        self.store.save_task(ctx)
        now = time.time()
        with self.store._lock, self.store._conn:  # Outbox：已送达的快照清空成空串，待送的仍引用版本
            for key, snapshot, status in (("sent", "", "done"),
                                          ("waiting", json.dumps({"meta": {"runtime": {"revision": "queued"}}}), "pending")):
                self.store._conn.execute(
                    "INSERT INTO outbox (delivery_key, task_id, kind, event, target, snapshot, status, created_at, "
                    "updated_at) VALUES (?, 't', 'event', 'on_saved', 'x', ?, ?, ?, ?)", (key, snapshot, status, now, now))
        self.assertEqual(self.store.prune_config_snapshots("current", time.time() - 60), 1)
        self.assertIsNone(self.store.config_snapshot("unused"))
        for revision in ("used", "queued", "current", "fresh"):
            self.assertIsNotNone(self.store.config_snapshot(revision))

    def test_old_message_keys_are_pruned_only_when_their_task_is_gone(self):
        kept = message(msg_id="1")
        self.store.accept_task(kept)
        with self.store._lock, self.store._conn:
            for key, created in (("@bot:2", 0), ("@bot:3", time.time())):
                self.store._conn.execute("INSERT INTO dedup VALUES ('message', ?, 'gone', ?)", (key, created))
            self.store._conn.execute("UPDATE dedup SET created_at=0 WHERE key='@bot:1'")
        self.assertEqual(self.store.prune_message_keys(time.time() - 60), 1)
        self.assertTrue(self.store.seen("message", "@bot:1"))  # 任务还在
        self.assertFalse(self.store.seen("message", "@bot:2"))
        self.assertTrue(self.store.seen("message", "@bot:3"))  # 还在补拉窗口内

    def test_upgrading_an_old_database_adds_task_versions(self):
        path = self.root / "old.db"
        old = Store(path)
        ctx = message()
        old.save_task(ctx)
        with old._conn:
            old._conn.execute("ALTER TABLE tasks DROP COLUMN version")  # 1.6 之前的任务表没有版本号
            old._conn.execute("CREATE INDEX idx_feedback_source ON feedback(source, kind, id)")
            old._conn.execute("PRAGMA user_version=3")
        old.close()
        store = Store(path)  # 打开时自动迁移
        self.addCleanup(store.close)
        self.assertIsNone(store._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='idx_feedback_source'").fetchone())
        # 已有任务从 1 起：两处同时读出的旧任务，后写的一方能发现冲突（停在 0 就不做比较，会悄悄覆盖）
        first, second = store.get_task(ctx.task_id), store.get_task(ctx.task_id)
        self.assertEqual((first.version, second.version), (1, 1))
        first.state = TaskState.QUEUED
        store.update_task_context(first)
        self.assertEqual(store.get_task(ctx.task_id).version, 2)
        second.state = TaskState.REJECTED
        with self.assertRaises(ValueError):
            store.update_task_context(second)
        self.assertFalse(store.set_state(ctx.task_id, TaskState.REJECTED, version=second.version))
        self.assertEqual(store.get_task(ctx.task_id).state, TaskState.QUEUED)

    def test_new_tasks_start_at_version_one_and_stale_state_changes_are_refused(self):
        ctx = message()
        ctx.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx)
        read = self.store.get_task(ctx.task_id)
        self.assertEqual(read.version, 1)
        self.store.refresh_snapshot(self.store.get_task(ctx.task_id))  # 别处改了同一状态下的内容
        self.assertFalse(self.store.set_state(ctx.task_id, TaskState.REJECTED, version=read.version))
        self.assertTrue(self.store.set_state(ctx.task_id, TaskState.REJECTED,
                                             version=self.store.get_task(ctx.task_id).version))

    def test_several_processes_creating_a_new_database_at_once_all_succeed(self):
        """主进程、管理服务等同时首次启动：切换 WAL 与建表不能因为锁升级冲突报 database is locked。
        要用真的进程：同一进程里的线程复现不了（去掉初始化锁后这里几乎每轮都失败）。"""
        import subprocess
        import sys
        script = ("import sys\n"
                  "from reelay.core.store import Store\n"
                  "print('READY', flush=True)\n"
                  "sys.stdin.read()\n"
                  "Store(sys.argv[1]).close()\n")
        for trial in range(2):
            path = self.root / f"fresh{trial}.db"
            procs = [subprocess.Popen([sys.executable, "-c", script, str(path)], cwd=Path.cwd(),
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(6)]
            results = []
            try:
                for p in procs:
                    self.assertEqual(p.stdout.readline().strip(), "READY")
                for p in procs:
                    p.stdin.close()
                for p in procs:
                    p.wait(timeout=30)
                    err = p.stderr.read()
                    results.append((p.returncode, err))
            finally:  # 某个进程卡住超时：其余的也要结束并回收，不留下孤儿进程
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    for pipe in (p.stdin, p.stdout, p.stderr):
                        if pipe and not pipe.closed:
                            pipe.close()
            self.assertEqual([err.strip().splitlines()[-1:] for code, err in results if code], [])

    def test_a_database_opened_through_a_symlink_shares_the_init_lock(self):
        real = self.root / "real"
        real.mkdir()
        Store(real / "x.db").close()
        (self.root / "link.db").symlink_to(real / "x.db")  # 如把库链接到别的盘
        (real / "x.db.init.lock").unlink()
        Store(self.root / "link.db").close()
        self.assertTrue((real / "x.db.init.lock").exists())  # 按真实路径取锁：与直接打开的进程互斥
        self.assertFalse((self.root / "link.db.init.lock").exists())

    def test_a_failed_open_closes_its_connection(self):
        import sqlite3
        path = self.root / "newer.db"
        Store(path).close()
        with sqlite3.connect(path) as conn:
            conn.execute(f"PRAGMA user_version={migrations.SCHEMA_VERSION + 1}")  # 新版本程序写过的库
        conn.close()
        opened, real_connect = [], sqlite3.connect

        def connect(*args, **kwargs):
            opened.append(real_connect(*args, **kwargs))
            return opened[-1]

        with patch("reelay.core.store.base.sqlite3.connect", connect), self.assertRaises(RuntimeError):
            Store(path)
        with self.assertRaises(sqlite3.ProgrammingError):  # 已关闭
            opened[0].execute("SELECT 1")

    def test_two_processes_opening_an_old_database_migrate_it_once(self):
        """两个进程同时打开待升级的库：迁移在 BEGIN IMMEDIATE 里先读版本，后到的一方看到已升级就跳过。"""
        import sqlite3
        import threading
        path = self.root / "race.db"
        Store(path).close()
        with sqlite3.connect(path) as conn:
            conn.execute("PRAGMA user_version=5")
            conn.execute("INSERT INTO plugin_state VALUES ('organizer', 'file:1', '{}', 0)")
        conn.close()
        calls, real = [], migrations.MIGRATIONS[-1]

        def slow_step(conn):
            calls.append(threading.get_ident())
            time.sleep(0.2)  # 迁移进行中，另一个连接在 BEGIN IMMEDIATE 上排队
            real(conn)

        errors, stores = [], []

        def open_store():
            try:
                stores.append(Store(path))
            except Exception as exc:
                errors.append(exc)

        with patch.object(migrations, "MIGRATIONS", (*migrations.MIGRATIONS[:-1], slow_step)):
            threads = [threading.Thread(target=open_store) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        for store in stores:
            self.addCleanup(store.close)
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual({s._conn.execute("PRAGMA user_version").fetchone()[0] for s in stores},
                         {migrations.SCHEMA_VERSION})

    def test_upgrading_turns_the_single_subtitle_format_into_a_list(self):
        """v7：任务快照、待投递快照与人工裁决样本里的发布版本信息，单值字幕形式都改成数组；其他内容不动。"""
        old = {"subtitles": ["chs"], "subtitle_format": "embedded", "audio": [], "hdr": [], "source": None,
               "codec": None, "packaging": None, "group": None}
        unknown = {**old, "subtitle_format": None}
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, media_type="tv", title="剧", release=dict(old),
                                    raw_fields={"llm_raw": {"release": unknown}})
        ctx.meta.update(share={"release": dict(old)}, note={"subtitle_format": "不是版本信息"})
        ctx.state = TaskState.DONE
        self.store.save_task(ctx)  # 旧版本写下的快照
        conn = self.store._conn
        with conn:
            conn.execute("INSERT INTO feedback (task_id, kind, parsed, label, created_at) VALUES (?,?,?,?,0)",
                         (ctx.task_id, "approve", json.dumps({"release": old}), "{}"))
            conn.execute("INSERT INTO tasks (task_id, state, snapshot, created_at, updated_at) VALUES (?,?,?,0,0)",
                         ("t2", "done", '{"text": "subtitle_format"}'))
            conn.execute("PRAGMA user_version=6")
            migrations.migrate(conn)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], migrations.SCHEMA_VERSION)
        task = json.loads(conn.execute("SELECT snapshot FROM tasks WHERE task_id=?", (ctx.task_id,)).fetchone()[0])
        new = {**{k: v for k, v in old.items() if k != "subtitle_format"}, "subtitle_formats": ["embedded"]}
        self.assertEqual(task["parsed"]["release"], new)
        self.assertEqual(task["meta"]["share"]["release"], new)
        self.assertEqual(task["parsed"]["raw_fields"]["llm_raw"]["release"]["subtitle_formats"], [])
        self.assertEqual(task["meta"]["note"], {"subtitle_format": "不是版本信息"})
        self.assertEqual(json.loads(conn.execute("SELECT parsed FROM feedback").fetchone()[0])["release"], new)
        self.assertEqual(conn.execute("SELECT snapshot FROM tasks WHERE task_id='t2'").fetchone()[0],
                         '{"text": "subtitle_format"}')
        self.assertEqual(self.store.get_task(ctx.task_id).parsed.release, new)

    def test_upgrading_drops_the_organizers_per_file_state(self):
        self.store.state_set("organizer", "file:1", {"rank": 1})
        self.store.state_set("organizer", "skipped:2", {"kept": "1"})
        self.store.state_set("organizer", "layout", "keep")
        conn = self.store._conn
        with conn:
            conn.execute("PRAGMA user_version=5")
            migrations.migrate(conn)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], migrations.SCHEMA_VERSION)
        keys = {row[0] for row in conn.execute("SELECT key FROM plugin_state WHERE plugin='organizer'")}
        self.assertEqual(keys, {"layout"})


class TestSingleApprovalAdvice(ServiceCase):
    async def test_only_versions_of_the_same_work_are_loaded(self):
        def pending(msg_id, title, resolution):
            ctx = message(msg_id=msg_id)
            ctx.parsed = ParsedResource(is_media=True, title=title, media_type="tv", season=1, episodes=[1],
                                        resolution=resolution, share_code=f"s{msg_id}")
            ctx.state = TaskState.PENDING_APPROVAL
            self.store.save_task(ctx)
            return ctx

        first, second = pending("1", "剧甲", "1080p"), pending("2", "剧甲", "2160p")
        pending("3", "剧乙", "1080p")
        siblings = self.service._version_siblings(first)
        self.assertEqual(sorted(ctx.task_id for ctx in siblings), sorted([first.task_id, second.task_id]))


class TestRejectConflicts(ServiceCase):
    def pending(self) -> PipelineContext:
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="剧甲", media_type="tv", season=1, episodes=[1],
                                    resolution="1080p", share_code="s1")
        ctx.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx)
        return ctx

    async def test_a_task_changed_while_rejecting_is_not_overwritten(self):
        from reelay.core.service import ConflictError
        ctx = self.pending()
        real = self.service.advice_action

        def changed_meanwhile(read, **kwargs):
            self.store.refresh_snapshot(self.store.get_task(ctx.task_id))  # 另一个页面刚修正过这个任务
            return real(read, **kwargs)

        with patch.object(self.service, "advice_action", side_effect=changed_meanwhile):
            with self.assertRaises(ConflictError):
                await self.service.reject(ctx.task_id)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0], 0)

        await self.service.reject(ctx.task_id)  # 刷新后重试：按最新的内容忽略
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.SKIPPED)
        with self.assertRaises(ConflictError):
            await self.service.reject(ctx.task_id)  # 已经不是待审批


class TestRetiredClients(unittest.IsolatedAsyncioTestCase):
    def test_switching_proxy_closes_the_old_http_client_later(self):
        self.addCleanup(proxy._CLIENTS.clear)
        with patch.object(proxy, "RETIRE_GRACE_SEC", 0.01):
            old = proxy.http_client("http://127.0.0.1:9")
            new = proxy.http_client("http://127.0.0.1:10")
            deadline = time.monotonic() + 2
            while not old.is_closed and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertTrue(old.is_closed)
        self.assertFalse(new.is_closed)
        new.close()

    async def test_retired_ai_clients_are_closed_after_the_grace_period(self):
        class Client:
            closed = False

            async def close(self):
                self.closed = True

        client = Client()
        with patch.object(proxy, "RETIRE_GRACE_SEC", 0.01):
            ai._retire(client)
            await asyncio.sleep(0.05)
        self.assertTrue(client.closed)


class TestCooldownSync(PipelineCase):
    def test_a_later_cooldown_is_shared_between_processes(self):
        class Storage:
            name = "drive"

            def __init__(self):
                self.until = None

            def cooldown(self):
                return (self.until, "限流") if self.until and self.until > time.time() else None

            def sync_cooldown(self, saved):
                until = float((saved or {}).get("until") or 0)
                if until > (self.until or 0):
                    self.until = until

        services = self.pipeline().services
        web, worker = Storage(), Storage()
        web.until = time.time() + 600
        self.assertEqual(cooldown.push(services, web)[0], web.until)
        self.assertEqual(self.store.state_get("kernel", "drive_cooldown")["until"], web.until)
        cooldown.pull(services, worker)
        self.assertEqual(worker.until, web.until)
        web.until = time.time() + 60  # 更早结束的冷却不覆盖库里的记录
        cooldown.push(services, web)
        self.assertEqual(self.store.state_get("kernel", "drive_cooldown")["until"], worker.until)


class TestTelegramRetry(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_ends_early_once_settings_change(self):
        settings = {"token": "old"}
        with patch.object(telegram, "SETTINGS_POLL_SEC", 0.01):
            asyncio.get_running_loop().call_later(0.05, settings.update, {"token": "new"})
            started = time.monotonic()
            self.assertTrue(await telegram.wait_unless_changed(10, lambda: dict(settings), {"token": "old"}))
            self.assertLess(time.monotonic() - started, 2)
            self.assertFalse(await telegram.wait_unless_changed(0.02, lambda: dict(settings), {"token": "new"}))

    def test_rejected_settings_back_off_exponentially_up_to_the_cap(self):
        delays = [telegram.rejected_delay(n, 30) for n in range(1, 10)]
        self.assertEqual(delays[:3], [30, 60, 120])
        self.assertEqual(delays[-1], telegram.RECONNECT_MAX_SEC)


class TestSmallHelpers(unittest.TestCase):
    def test_trail_message_drops_the_time_prefix(self):
        self.assertEqual(trail_message("12-15 09:03:07 解析完成"), "解析完成")
        self.assertEqual(trail_message("9:03:07 解析完成"), "解析完成")  # 旧版记录只有时刻
        self.assertEqual(trail_message("管理端批准转存"), "管理端批准转存")

    def test_sizes_just_under_a_gigabyte_are_not_shown_as_1024_mb(self):
        from reelay.core.media import size_text
        self.assertEqual(size_text(650 * 1024 ** 2), "650 MB")
        self.assertEqual(size_text(1073500000), "1.0 GB")  # 1023.77 MB 四舍五入后就是 1 GB
        self.assertEqual(size_text(int(2.6 * 1024 ** 3)), "2.6 GB")

    def test_keyword_filters_follow_the_source_rule(self):
        ctx = message("剧 第1集 广告 115.com")
        self.assertIsNone(keyword_filter_reason(ctx))
        ctx.source_rule = {"filters": {"must_have": ["4K"]}}
        self.assertEqual(keyword_filter_reason(ctx), "未命中 must_have")
        ctx.source_rule = {"filters": {"block_keywords": ["广告"]}}
        self.assertEqual(keyword_filter_reason(ctx), "命中黑名单关键词")


if __name__ == "__main__":
    unittest.main()
