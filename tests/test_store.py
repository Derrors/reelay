"""数据库：任务快照、去重、调度与恢复、跨线程访问、清理。"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from reelay.core import works
from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage, TaskState
from reelay.core.registry import discover
from reelay.core.store.health import HEARTBEAT_INTERVAL
from reelay.core.store import DEDUP_EPISODE, DEDUP_MESSAGE, DEDUP_SHARE, Store, _dump_ctx, _load_ctx
from reelay.providers.storage.selection import _select_video_items

from tests.fakes import PipelineCase, deliver_all, message


def add_dedup(store: Store, kind: str, key: str, task_id: str | None = None) -> None:
    """直接写一条去重记录（生产代码只在接收消息与提交转存回执时写，见 accept_task / finish_transfer）。"""
    with store._lock, store._conn:
        store._conn.execute("INSERT OR IGNORE INTO dedup VALUES (?,?,?,?)", (kind, key, task_id, time.time()))


class TestStore(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")

    def tearDown(self):
        self.store.close()

    def test_three_layer_dedup(self):
        s = self.store
        # 消息级
        ctx = message(msg_id="m1")
        self.assertFalse(s.seen(DEDUP_MESSAGE, "@bot:m1"))
        self.assertTrue(s.accept_task(ctx))
        self.assertTrue(s.seen(DEDUP_MESSAGE, f"{ctx.raw.source}:m1"))
        self.assertFalse(s.accept_task(message(msg_id="m1")))  # 同一条消息只接收一次
        # 资源级：同一存储的同一目录里才算重复
        add_dedup(s, DEDUP_SHARE, "p115:1:shareX")
        self.assertTrue(s.saved_share("shareX", "1", "p115"))
        self.assertFalse(s.saved_share("shareX", "2", "p115"))
        self.assertFalse(s.saved_share("shareX", "1", "cloudx"))
        self.assertFalse(s.seen(DEDUP_MESSAGE, ""))  # 空键一律不算

    def test_stored_episode_owners_are_scoped_to_title_and_directory(self):
        """追更：只返回同一目标目录、同一剧名已入库的 (季, 集)。"""
        s = self.store
        for ep in range(1, 9):
            add_dedup(s, DEDUP_EPISODE, "p115:1:" + Store.episode_key(works.identity("剧A"), 1, ep))
        add_dedup(s, DEDUP_EPISODE, "p115:2:" + Store.episode_key(works.identity("剧A"), 1, 9))
        add_dedup(s, DEDUP_EPISODE, "p115:1:" + Store.episode_key(works.identity("剧AB"), 1, 9))
        add_dedup(s, DEDUP_EPISODE, "cloudx:1:" + Store.episode_key(works.identity("剧A"), 1, 10))
        self.assertEqual(sorted(s.stored_episode_owners(works.identity("剧A"), "1", "p115")), [(1, ep) for ep in range(1, 9)])

    def test_state_update_keeps_snapshot_consistent(self):
        s = self.store
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="retry", text="x"))
        ctx.state = TaskState.FAILED
        s.save_task(ctx, error="boom")
        self.assertTrue(s.set_state(ctx.task_id, TaskState.QUEUED))
        self.assertEqual(s.get_task(ctx.task_id).state, TaskState.QUEUED)

    def test_saving_without_manifest_is_requeued(self):
        # 转存清单先于写请求落库：没有清单说明还没发出转存，可以安全地重新排队
        s = self.store
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="resume", text="x"))
        ctx.state = TaskState.SAVING
        s.save_task(ctx)
        self.assertEqual(s.recover_interrupted(), 1)
        self.assertEqual(s.get_task(ctx.task_id).state, TaskState.QUEUED)
        self.assertEqual(s.get_task_record(ctx.task_id)["state"], "queued")  # 状态列与快照一致

    def test_task_snapshot_roundtrip_and_recover(self):
        s = self.store
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="1", text="hi"))
        ctx.parsed = ParsedResource(is_media=True, title="片", share_code="sc")
        ctx.state = TaskState.QUEUED
        s.save_task(ctx)
        # 还原
        got = s.get_task(ctx.task_id)
        self.assertEqual(got.parsed.title, "片")
        self.assertEqual(got.state, TaskState.QUEUED)
        # 重启恢复：QUEUED 本来就可以领取，不需要改动
        self.assertEqual(s.recover_interrupted(), 0)
        self.assertEqual(s.list_by_state(TaskState.QUEUED, due_only=True)[0]["task_id"], ctx.task_id)

    def test_recovery_keeps_backoff_and_deferral(self):
        """退避中、被网盘推迟的任务重启后仍要等到点：恢复只改状态，不清 not_before。"""
        s = self.store
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="later", text="x"))
        ctx.state = TaskState.SAVING
        s.defer_task(ctx, until=time.time() + 600)
        self.assertEqual(s.recover_interrupted(), 1)
        self.assertEqual(s.get_task(ctx.task_id).state, TaskState.QUEUED)
        self.assertEqual(s.list_by_state(TaskState.QUEUED, due_only=True), [])
        self.assertEqual(len(s.list_by_state(TaskState.QUEUED)), 1)

    def test_concurrent_edits_of_the_same_state_are_rejected(self):
        """乐观并发：两边读出同一份快照，先写的生效，后写的（即使状态没变）被拒绝，不会悄悄覆盖。"""
        s = self.store
        ctx = message(msg_id="edit")
        ctx.state = TaskState.PENDING_APPROVAL
        s.save_task(ctx)
        mine, theirs = s.get_task(ctx.task_id), s.get_task(ctx.task_id)
        theirs.log("另一个进程的修改")
        s.update_task_context(theirs, expected=TaskState.PENDING_APPROVAL)
        mine.log("我的修改")
        with self.assertRaisesRegex(ValueError, "其他操作"):
            s.update_task_context(mine, expected=TaskState.PENDING_APPROVAL)
        again = s.get_task(ctx.task_id)  # 重新读出后可以写
        s.update_task_context(again, expected=TaskState.PENDING_APPROVAL)
        self.assertEqual(again.version, s.get_task(ctx.task_id).version)


class TestSnapshotAndStore(PipelineCase):
    def test_snapshot_round_trip_keeps_every_parsed_field(self):
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="X", genre_ids=[16], origin_country=["JP"])
        back = _load_ctx(_dump_ctx(ctx))
        self.assertEqual((back.parsed.genre_ids, back.parsed.origin_country), ([16], ["JP"]))

    def test_watermark_is_case_insensitive_and_numeric(self):
        for msg_id in ("9", "120", "dry-1"):
            self.store.save_task(message(msg_id=msg_id, source="@Bot"))
        self.assertEqual(self.store.source_watermark("@bot"), 120)
        self.assertIsNone(self.store.source_watermark("@other"))

    def test_schema_version_is_recorded(self):
        from reelay.core.store import SCHEMA_VERSION
        self.assertEqual(self.store._conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_newer_database_is_refused(self):
        import sqlite3
        newer = self.root / "newer.db"
        conn = sqlite3.connect(newer)
        conn.execute("PRAGMA user_version=999")
        conn.close()
        with self.assertRaises(RuntimeError):
            Store(newer)

    def test_alert_notifies_once_until_recovered(self):
        self.assertTrue(self.store.raise_alert("k", "坏了", ["console"]))
        self.assertFalse(self.store.raise_alert("k", "还是坏的", ["console"]))
        self.assertEqual(self.store.active_alerts()[0]["text"], "还是坏的")
        self.assertTrue(self.store.clear_alert("k", "好了", ["console"]))
        self.assertFalse(self.store.clear_alert("k", "好了", ["console"]))
        events = [r["event"] for r in self.store._conn.execute("SELECT event FROM outbox ORDER BY id")]
        self.assertEqual(events, ["alert", "recovered"])


class TestPersistenceBoundaries(unittest.TestCase):
    def test_installed_sdk_supports_the_required_filesystem_signatures(self):
        import inspect
        try:
            from p115client import P115FileSystem
        except ImportError:
            self.skipTest('未安装 115 可选依赖')
        for method, args, kwargs in (
            ('mkdir', (1,), {'name': 'library'}),
            ('get_attr', (123,), {'refresh': True}),
            ('rename', (123,), {'name': 'new-name'}),
            ('move', (123,), {'to_dir': 1}),
        ):
            with self.subTest(method=method):
                inspect.signature(getattr(P115FileSystem, method)).bind(object(), *args, **kwargs)

    def test_production_default_store_uses_synchronous_full(self):
        """生产默认 Store 必须保持 WAL、PRAGMA synchronous=FULL (2) 与 foreign_keys=ON。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'prod_default.db')
            try:
                sync = store._conn.execute('PRAGMA synchronous').fetchone()[0]
                journal = str(store._conn.execute('PRAGMA journal_mode').fetchone()[0]).lower()
                fkeys = store._conn.execute('PRAGMA foreign_keys').fetchone()[0]
                self.assertEqual(sync, 2)
                self.assertEqual(journal, 'wal')
                self.assertEqual(fkeys, 1)
            finally:
                store.close()

    def test_message_and_task_insertion_roll_back_together(self):
        store = Store(':memory:')
        try:
            store._conn.execute("CREATE TRIGGER fail_task BEFORE INSERT ON tasks BEGIN SELECT RAISE(ABORT, 'disk failure'); END")
            ctx = PipelineContext(RawMessage('@bot', '1', 'message'))
            with self.assertRaises(sqlite3.IntegrityError):
                store.accept_task(ctx)
            self.assertFalse(store.seen(DEDUP_MESSAGE, '@bot:1'))
            store._conn.execute('DROP TRIGGER fail_task')
            self.assertTrue(store.accept_task(ctx))
            self.assertFalse(store.accept_task(ctx))
            self.assertEqual(len(store.list_tasks()), 1)
        finally:
            store.close()

    def test_skipping_prepared_task_releases_claim_in_the_same_transaction(self):
        store = Store(':memory:')
        try:
            ctx = PipelineContext(RawMessage('@bot', 'skip', 'message'))
            ctx.state = TaskState.SAVING
            ctx.ns('storage')['phase'] = 'preparing'
            store.save_task(ctx)
            self.assertTrue(store.claim_resource(ctx, 'p115:1:share'))
            store._conn.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON tasks BEGIN SELECT RAISE(ABORT, 'disk failure'); END")
            ctx.state = TaskState.SKIPPED
            with self.assertRaises(sqlite3.IntegrityError):
                store.save_task(ctx)
            self.assertEqual(store.get_task(ctx.task_id).state, TaskState.SAVING)
            self.assertEqual(store._conn.execute('SELECT COUNT(*) FROM resource_claims').fetchone()[0], 1)
            store._conn.execute('DROP TRIGGER fail_update')
            store.save_task(ctx)
            self.assertEqual(store._conn.execute('SELECT COUNT(*) FROM resource_claims').fetchone()[0], 0)
        finally:
            store.close()

    def test_parsed_and_preparing_tasks_are_recovered(self):
        store = Store(':memory:')
        try:
            parsed = PipelineContext(RawMessage('@bot', 'parsed', 'message'))
            parsed.state = TaskState.PARSED
            preparing = PipelineContext(RawMessage('@bot', 'preparing', 'message'))
            preparing.state = TaskState.SAVING
            preparing.ns('storage')['phase'] = 'preparing'
            for ctx in (parsed, preparing):
                store.save_task(ctx)
            store.recover_interrupted()
            self.assertEqual(store.get_task(parsed.task_id).state, TaskState.RECEIVED)
            self.assertEqual(store.get_task(preparing.task_id).state, TaskState.QUEUED)
        finally:
            store.close()

    def test_two_workers_cannot_own_the_same_database(self):
        with tempfile.TemporaryDirectory() as directory:
            a, b = Store(Path(directory) / 'tasks.db'), Store(Path(directory) / 'tasks.db')
            try:
                a.acquire_worker()
                with self.assertRaises(RuntimeError):
                    b.acquire_worker()
                a.release_worker()
                b.acquire_worker()
                with self.assertRaises(RuntimeError):
                    b.acquire_worker()
            finally:
                a.close()
                b.close()

    def test_registry_instances_do_not_share_provider_clients(self):
        with patch.dict(os.environ, {}, clear=True):
            a, b = discover(), discover()
        self.assertIsNot(a, b)
        self.assertIsNot(a.get_provider('storage', 'p115'), b.get_provider('storage', 'p115'))

    def test_episode_selection_distinguishes_seasons_including_specials(self):
        items = [{'id': 'one', 'name': 'S01E01.mkv'}, {'id': 'special', 'name': 'S00E01.mkv'}]
        p = ParsedResource(episodes=[1], season=0)
        self.assertEqual([x['id'] for x in _select_video_items(items, p)['files']], ['special'])
        show = works.identity('Show')
        self.assertEqual(Store.episode_key(show, None, 1), Store.episode_key(show, 1, 1))


class TestStoreThreading(unittest.TestCase):
    def test_plugin_state_from_organize_thread_does_not_race_event_loop(self):
        # 整理在线程里读写扩展状态；事件循环同时执行同一条语句曾报 API misuse 或读到对方的结果
        from tests.fakes import fast_store_pragmas
        with fast_store_pragmas(), tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'reelay.db')
            try:
                for i in range(50):
                    store.state_set('organizer', f'file:{i}', {'rank': i})
                errors, stop = [], threading.Event()

                def organize():
                    i = 0
                    while not stop.is_set():
                        try:
                            if store.state_get('organizer', f'file:{i % 50}') is None:
                                raise AssertionError('读到了不属于自己的结果')
                            store.state_set('organizer', f'file:{i % 50}', {'rank': i})
                        except Exception as exc:
                            errors.append(exc)
                            stop.set()
                        i += 1

                thread = threading.Thread(target=organize)
                thread.start()
                deadline = time.monotonic() + 0.25
                iters = 0
                try:
                    while (time.monotonic() < deadline or iters < 100) and not stop.is_set():
                        store.state_get('inbox_advice', 'missing')
                        store.heartbeat('worker', status='running')
                        store.get_task('missing')
                        iters += 1
                finally:
                    stop.set()
                    thread.join()
                self.assertEqual(errors, [])
            finally:
                store.close()

    def test_store_methods_using_the_connection_hold_the_lock(self):
        """所有仓储模块里用到共享连接或缓存的方法都持锁；不持锁的只能是私有辅助方法，且只在持锁的方法里调用。"""
        import ast
        import pathlib
        import reelay.core.store as store_module
        shared = ('self._conn', 'self._config_cache', 'self._read_cache', 'self._heartbeats')
        # 构造时还没有其他线程
        constructors = {'__init__', '_migrate', '_init_pragmas'}
        methods: dict[str, ast.FunctionDef] = {}
        for path in sorted(pathlib.Path(store_module.__file__).parent.glob('*.py')):
            for cls in (n for n in ast.walk(ast.parse(path.read_text(encoding='utf-8'))) if isinstance(n, ast.ClassDef)):
                for node in cls.body:
                    if isinstance(node, ast.FunctionDef) and node.name not in constructors:
                        methods[f'{path.stem}.{cls.name}.{node.name}'] = node
        self.assertIn('tasks.TaskRepository.save_task', methods)  # 确认真的扫到了各仓储模块

        def locked(node):
            return (any(isinstance(d, ast.Name) and d.id == '_locked' for d in node.decorator_list)
                    or 'self._lock' in ast.unparse(node))

        # 不持锁的方法只能是私有辅助方法；调用它们而自己不持锁的方法同样算作辅助方法，直到不再扩大
        helpers = {name for name, node in methods.items()
                   if any(ref in ast.unparse(node) for ref in shared) and not locked(node)}
        while True:
            short = {h.rsplit('.', 1)[1] for h in helpers}
            callers = {name for name, node in methods.items() if name not in helpers and not locked(node)
                       and any(f'self.{h}(' in ast.unparse(node) for h in short)}
            if not callers:
                break
            helpers |= callers
        self.assertEqual(sorted(h for h in helpers if not h.rsplit('.', 1)[1].startswith('_')), [])


class TestAlertWriteFastPath(unittest.TestCase):
    """常态每秒轮询的 clear/raise 在无需变更时不得申请写锁（BEGIN IMMEDIATE）。"""

    def setUp(self):
        self.store = Store(":memory:")
        self.begins: list[str] = []
        self.store._conn.set_trace_callback(lambda sql: self.begins.append(sql)
                                            if "BEGIN IMMEDIATE" in sql else None)

    def tearDown(self):
        self.store._conn.set_trace_callback(None)
        self.store.close()

    def _begin_count(self):
        n = len(self.begins)
        self.begins.clear()
        return n

    def test_clear_unknown_alert_does_not_begin_write(self):
        self.assertFalse(self.store.clear_alert("src", "恢复", []))
        self.assertEqual(self._begin_count(), 0)

    def test_raise_then_identical_raise_and_clear_again_skip_write_lock(self):
        self.assertTrue(self.store.raise_alert("src", "断连", ["chat:1"]))
        self.assertGreaterEqual(self._begin_count(), 1)
        # 首次告警同文案重复：快路径返回，不开写事务
        self.assertFalse(self.store.raise_alert("src", "断连", ["chat:1"]))
        self.assertEqual(self._begin_count(), 0)
        # 文案变化仍要写（更新文本），会开写事务
        self.assertFalse(self.store.raise_alert("src", "断连加剧", ["chat:1"]))
        self.assertGreaterEqual(self._begin_count(), 1)
        # 真正清除：返回 True 并投递恢复通知
        self.assertTrue(self.store.clear_alert("src", "已恢复", ["chat:1"]))
        self.assertGreaterEqual(self._begin_count(), 1)
        # 已恢复后每秒再 clear：快路径，不开写事务
        self.assertFalse(self.store.clear_alert("src", "已恢复", ["chat:1"]))
        self.assertEqual(self._begin_count(), 0)

    def test_alert_change_still_stages_notice_and_persists(self):
        self.assertTrue(self.store.raise_alert("k", "a", ["chat:1"]))
        self.store._conn.set_trace_callback(None)
        row = self.store._conn.execute("SELECT active, text FROM alerts WHERE key='k'").fetchone()
        self.assertEqual((row["active"], row["text"]), (1, "a"))
        notices = self.store._conn.execute(
            "SELECT COUNT(*) c FROM outbox WHERE task_id='system:k' AND event='alert'").fetchone()["c"]
        self.assertEqual(notices, 1)
        self.assertTrue(self.store.clear_alert("k", "ok", ["chat:1"]))
        recovered = self.store._conn.execute(
            "SELECT COUNT(*) c FROM outbox WHERE task_id='system:k' AND event='recovered'").fetchone()["c"]
        self.assertEqual(recovered, 1)


class TestScheduleRetryAtomic(unittest.TestCase):
    """schedule_retry 在单事务内完成计数+状态迁移，避免与人工重试竞态。"""

    def setUp(self):
        self.store = Store(":memory:")

    def tearDown(self):
        self.store.close()

    def _failed_task(self, retries: int = 0) -> str:
        ctx = PipelineContext(RawMessage("src", "m1", "text"))
        ctx.state = TaskState.FAILED
        ctx.ns("task")["retry_from"] = TaskState.QUEUED.value
        self.store.save_task(ctx, error="boom")
        if retries:
            with self.store._lock, self.store._conn:
                self.store._conn.execute("UPDATE tasks SET retries=?", (retries,))
        return ctx.task_id

    def test_first_three_retries_schedule_with_backoff(self):
        for expected_count in (1, 2, 3):
            task_id = self._failed_task(retries=expected_count - 1)
            before = time.time()
            result = self.store.schedule_retry(
                task_id, TaskState.QUEUED, max_retries=3,
                delay_for=lambda c: 30.0 * c, error="boom")
            self.assertEqual(result, (expected_count, True))
            row = self.store._conn.execute(
                "SELECT state, retries, not_before FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            self.assertEqual(row["state"], TaskState.QUEUED.value)
            self.assertEqual(row["retries"], expected_count)
            self.assertGreaterEqual(row["not_before"], before + 30.0 * expected_count - 1)
            self.assertEqual(self.store.get_task(task_id).state, TaskState.QUEUED)  # 快照同步

    def test_fourth_attempt_is_exhausted_and_pinned_to_max_plus_one(self):
        task_id = self._failed_task(retries=3)
        result = self.store.schedule_retry(
            task_id, TaskState.QUEUED, max_retries=3, delay_for=lambda c: 30.0 * c, error="boom")
        self.assertEqual(result, (4, False))
        row = self.store._conn.execute(
            "SELECT state, retries FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        self.assertEqual(row["state"], TaskState.FAILED.value)  # 不重新排队
        self.assertEqual(row["retries"], 4)  # failure_explainer 据此判定 retries > MAX(3)

    def test_manual_retry_that_moved_state_away_is_not_counted(self):
        task_id = self._failed_task(retries=0)
        # 模拟 Web/MCP 人工重试已把任务清零并改回 QUEUED（与 Worker 的失败收尾并发）
        self.store.set_state(task_id, TaskState.QUEUED)
        with self.store._lock, self.store._conn:
            self.store._conn.execute("UPDATE tasks SET retries=0 WHERE task_id=?", (task_id,))
        result = self.store.schedule_retry(
            task_id, TaskState.QUEUED, max_retries=3, delay_for=lambda c: 1.0, error="boom")
        self.assertIsNone(result)  # 不再盲增
        row = self.store._conn.execute(
            "SELECT state, retries FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        self.assertEqual((row["state"], row["retries"]), (TaskState.QUEUED.value, 0))


class TestStoreHousekeeping(unittest.TestCase):
    def test_old_llm_calls_are_pruned(self):
        store = Store(":memory:")
        store.record_llm_call(purpose="parse", model="m", task_id=None, outcome="ok", error=None,
                              duration_ms=5, prompt_tokens=1, completion_tokens=1)
        self.assertEqual(store.prune_llm_calls(0), 0)
        self.assertEqual(store.prune_llm_calls(float("inf")), 1)
        store.close()



class TestHousekeeping(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def test_unchanged_heartbeats_are_written_at_most_every_interval(self):
        clock = "reelay.core.store.health.time.time"

        def beat(at, **payload):
            with patch(clock, return_value=at):
                self.store.heartbeat("worker", **payload)
            return self.store.health_status()["worker"]["updated_at"]

        self.assertEqual(beat(1000.0, status="running"), 1000.0)
        self.assertEqual(beat(1005.0, status="running"), 1000.0)  # 内容没变、不到间隔：不写库
        self.assertEqual(beat(1006.0, status="stopped"), 1006.0)  # 状态变化立即写入
        self.assertEqual(beat(1006.0 + HEARTBEAT_INTERVAL, status="stopped"), 1006.0 + HEARTBEAT_INTERVAL)

    def test_stats_top_titles_follow_the_requested_window(self):
        now = time.time()
        for msg_id, title, age in (("1", "新剧", 0), ("2", "新剧", 0), ("3", "旧剧", 40 * 86400)):
            ctx = PipelineContext(RawMessage("@b", msg_id, "x"))
            ctx.parsed = ParsedResource(is_media=True, title=title)
            ctx.state = TaskState.DONE
            self.store.save_task(ctx)
            with self.store._conn:
                self.store._conn.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (now - age, ctx.task_id))
        stats = self.store.task_stats(now - 30 * 86400)
        self.assertEqual([(t["title"], t["count"], t["done"]) for t in stats["top_titles"]], [("新剧", 2, 2)])
        self.assertEqual(len(stats["done_sizes"]), 0)

    def test_old_deliveries_are_pruned(self):
        now = time.time()
        rows = {"recent-done": ("done", now), "old-done": ("done", now - 8 * 86400),
                "old-skipped": ("skipped", now - 8 * 86400), "recent-failed": ("failed", now - 8 * 86400),
                "old-failed": ("failed", now - 31 * 86400), "old-pending": ("pending", now - 31 * 86400)}
        for key, (status, updated) in rows.items():
            self.store.stage_notice(key, key, ["console"])
            with self.store._conn:
                self.store._conn.execute("UPDATE outbox SET status=?, updated_at=? WHERE snapshot LIKE ?",
                                         (status, updated, f'%"{key}"%'))
        removed = self.store.prune_deliveries(done_before=now - 7 * 86400, failed_before=now - 30 * 86400)
        self.assertEqual(removed, 3)
        left = {json.loads(row["snapshot"])["key"] for row in self.store._conn.execute("SELECT snapshot FROM outbox")}
        self.assertEqual(left, {"recent-done", "recent-failed", "old-pending"})  # 还没投递的不清理



class TestReadCache(unittest.TestCase):
    """媒体库与已入库汇总是全表扫描：库没有变化时复用上一次的结果，任何写入（含其他进程）都使缓存失效。"""

    def setUp(self):
        from tests.fakes import fast_store_pragmas
        self.enterContext(fast_store_pragmas())
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "reelay.db"
        self.store = Store(self.path)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.store.close)

    def done(self, store, msg_id, title, episodes=(1,)):
        from tests.fakes import done_task
        return done_task(store, msg_id, title=title, episodes=episodes, tmdbid=100 + len(title))

    def counting(self, name):
        original = getattr(Store, name)
        return patch.object(Store, name, autospec=True, side_effect=original)

    def test_unchanged_library_is_computed_once(self):
        self.done(self.store, "m1", "剧甲")
        with self.counting("_load_done_snapshots") as load:
            first = self.store.done_snapshots()
            self.assertIs(self.store.done_snapshots(), first)
            self.assertEqual(load.call_count, 1)
            self.store.done_snapshots(query="剧")  # 不同的查询各自缓存
            self.assertEqual(load.call_count, 2)

    def test_own_writes_invalidate_the_cache(self):
        self.done(self.store, "m1", "剧甲")
        self.assertEqual([s["parsed"]["title"] for s in self.store.done_snapshots()], ["剧甲"])
        series = self.store.stored_series()
        self.done(self.store, "m2", "剧乙", episodes=(1, 2))
        self.assertEqual({s["parsed"]["title"] for s in self.store.done_snapshots()}, {"剧甲", "剧乙"})
        self.assertEqual(len(self.store.stored_series()), len(series) + 1)

    def test_commits_from_another_process_invalidate_the_cache(self):
        """Web 与 Worker 是两个进程各开一个连接：Worker 入库后 Web 的缓存必须失效。"""
        worker_store = Store(self.path)
        self.addCleanup(worker_store.close)
        self.assertEqual(self.store.done_snapshots(), [])
        self.assertEqual(self.store.stored_series(), [])
        self.done(worker_store, "m1", "剧甲")
        self.assertEqual([s["parsed"]["title"] for s in self.store.done_snapshots()], ["剧甲"])
        self.assertEqual([e["name"] for e in self.store.stored_series()], ["剧甲"])

    def test_plugins_get_a_copy_of_the_stored_series(self):
        from reelay.core.runtime import Services
        self.done(self.store, "m1", "剧甲", episodes=(1, 2))
        services = Services.__new__(Services)
        services.store = self.store
        mine = services.stored_series()
        mine[0]["episodes"].add(99)  # 插件改了自己拿到的汇总
        mine.clear()
        self.assertEqual(self.store.stored_series()[0]["episodes"], {1, 2})

    def test_replaced_file_keys_follow_new_conflicts(self):
        self.assertEqual(self.store.replaced_file_keys(), frozenset())
        ctx = self.done(self.store, "m1", "剧甲")
        ctx.ns("organize")["conflicts"] = [{"action": "replace", "existing_id": "7"}]
        self.store.save_task(ctx)
        self.assertEqual(self.store.replaced_file_keys(), {("p115", "7")})

    def test_projected_snapshots_group_exactly_like_full_snapshots(self):
        """只读汇总用到的字段（省掉轨迹、原文等大字段）；结果必须与读完整快照时完全一致。"""
        from reelay.core import library
        for i, (title, eps) in enumerate((("剧甲", (1, 2)), ("剧乙", (3,)))):
            ctx = self.done(self.store, f"m{i}", title, episodes=eps)
            ctx.ns("storage").update(landed=[{"id": f"f{i}", "name": "a.mkv", "size": 1024 ** 3}],
                                     manifest={"pairs": [[1, e] for e in eps]})
            ctx.ns("organize")["plan"] = [{"src_id": f"f{i}", "target_dir": title, "target_name": "a.mkv"}]
            ctx.log("很长的轨迹" * 50)
            self.store.save_task(ctx)
        full = []
        for row in self.store._conn.execute("SELECT snapshot, updated_at FROM tasks WHERE state='done'"):
            snap = json.loads(row["snapshot"])
            snap["updated_at"] = row["updated_at"]
            full.append(snap)
        full.sort(key=lambda snap: -snap["updated_at"])
        self.assertEqual(library.group_library(self.store.done_snapshots()), library.group_library(full))
        self.assertTrue(all("trail" not in snap for snap in self.store.done_snapshots()))  # 确实没有读大字段


class TestAlertsWaitForTelegram(PipelineCase):
    """断线告警在 Telegram 断开时发不出：不按次数放弃，恢复后补发并写明发生时间，恢复通知排在它后面。"""

    def rows(self):
        return [dict(r) for r in self.store._conn.execute("SELECT id, event, status, attempts FROM outbox ORDER BY id")]

    def test_alerts_keep_retrying_while_other_notices_give_up(self):
        self.store.raise_alert("source", "连不上 Telegram", ["console"])
        self.store.stage_notice("daily", "日报", ["other"])
        alert, daily = [row["id"] for row in self.rows()]
        for _ in range(20):  # 断了很久：一般通知 8 次就放弃，告警继续等
            self.store.finish_delivery(alert, error="ConnectionError")
            self.store.finish_delivery(daily, error="ConnectionError")
        self.assertEqual([(r["status"], r["attempts"]) for r in self.rows()], [("pending", 20), ("failed", 20)])
        next_attempt = self.store._conn.execute("SELECT next_attempt FROM outbox WHERE id=?", (alert,)).fetchone()[0]
        self.assertLessEqual(next_attempt - time.time(), 61)  # 恢复后一分钟内补发
        with self.store._conn:  # 超过 24 小时仍发不出才放弃
            self.store._conn.execute("UPDATE outbox SET created_at=? WHERE id=?", (time.time() - 86401, alert))
        self.store.finish_delivery(alert, error="ConnectionError")
        self.assertEqual(self.rows()[0]["status"], "failed")

    async def test_late_alert_is_marked_and_sent_before_the_recovery(self):
        sent = []

        async def sender(**kwargs):
            sent.append(kwargs["text"])

        pipeline = self.pipeline(registry=discover())
        console = pipeline.reg.get_provider("notify", "console")
        console.configure(sender=sender)
        self.addCleanup(console.configure)
        self.store.raise_alert("source", "连不上 Telegram", ["console"])
        with self.store._conn:  # 断线时发出的告警，13 分钟后才连上
            self.store._conn.execute("UPDATE outbox SET created_at=created_at-780")
        self.store.clear_alert("source", "已恢复连接，断开了约 13 分钟", ["console"])
        await deliver_all(pipeline)
        self.assertEqual(len(sent), 2)
        self.assertTrue(sent[0].startswith("⚠️ 连不上 Telegram\n（") and sent[0].endswith("发生，当时发不出，恢复后补发）"))
        self.assertEqual(sent[1], "✅ 已恢复连接，断开了约 13 分钟")
        self.store.raise_alert("source", "又断了", ["console"])  # 及时送达的告警不加说明
        await deliver_all(pipeline)
        self.assertEqual(sent[-1], "⚠️ 又断了")

class TestWorkIdentity(unittest.TestCase):
    """内容级去重按作品区分：同名的不同作品（如翻拍剧）不会互相当成已入库。"""

    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def test_same_title_works_are_told_apart_by_tmdb_id_then_year(self):
        add_dedup(self.store, DEDUP_EPISODE, "p115:1:" + Store.episode_key(works.identity("幕府将军", 1980, 1001), 1, 1))

        def stored(*args, **kwargs):
            return sorted(self.store.stored_episode_owners(works.identity(*args, **kwargs), "1", "p115"))

        self.assertEqual(stored("幕府将军", 2024, 126308), [])  # 翻拍：TMDB ID 不同
        self.assertEqual(stored("Shogun", 1980, 1001), [(1, 1)])  # 同一部，片名改过也算
        self.assertEqual(stored("幕府将军", 2024), [])  # TMDB 没匹配上：年份不同
        self.assertEqual(stored("幕府 将军！", 1980), [(1, 1)])  # 规范片名与年份相同
        self.assertEqual(stored("幕府将军"), [(1, 1)])  # 不知道年份：按同一部，宁可确认也不重复转存
        self.assertEqual(stored("幕府将军", 1980, 1001, kind="movie"), [])  # 同号的电影是另一部
        series = self.store.stored_series()
        self.assertEqual(works.episodes(series, works.identity("幕府将军", tmdbid=1001), 1), {1})
        self.assertEqual(works.episodes(series, works.identity("幕府将军", tmdbid=126308), 1), set())

    def test_old_episode_keys_are_migrated_with_work_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reelay.db"
            store = Store(path)
            ctx = PipelineContext(RawMessage("@b", "1", "x"))
            ctx.parsed = ParsedResource(is_media=True, title="幕府将军", year=1980, media_type="tv", season=1,
                                        episodes=[1], raw_fields={"tmdbid": 1001})
            ctx.state = TaskState.DONE
            store.save_task(ctx)
            add_dedup(store, DEDUP_EPISODE, "1:幕府将军|S01|E01", ctx.task_id)  # 1.0.x 的格式：只有片名
            add_dedup(store, DEDUP_EPISODE, "dryrun:5:没有任务的剧|S00|E02", "gone")
            add_dedup(store, DEDUP_SHARE, "1:abc", ctx.task_id)  # 115 早期的资源级键只写了 CID
            with store._conn:
                store._conn.execute("INSERT INTO resource_claims VALUES (?,?,?)",
                                    ("p115:1:episode:幕府 将军|S01|E02", ctx.task_id, 0))
                store._conn.execute("PRAGMA user_version=1")
            store.close()
            store = Store(path)  # 打开时自动迁移
            try:
                keys = sorted(r[0] for r in store._conn.execute("SELECT key FROM dedup WHERE kind='episode'"))
                # v2 加上作品身份，v3 给 115 的键补上存储名
                self.assertEqual(keys, ["dryrun:5:没有任务的剧|||S00|E02", "p115:1:幕府将军|1980|tv:1001|S01|E01"])
                claims = [r[0] for r in store._conn.execute("SELECT resource_key FROM resource_claims")]
                self.assertEqual(claims, ["p115:1:episode:幕府将军|S01|E02"])
                from reelay.core.store import SCHEMA_VERSION
                self.assertEqual(store._conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertTrue(store.saved_share("abc", "1", "p115"))
                self.assertEqual(sorted(store.stored_episode_owners(works.identity("幕府将军", 2024, 126308), "1", "p115")), [])
                self.assertEqual(sorted(store.stored_episode_owners(works.identity("幕府将军", 1980), "1", "p115")), [(1, 1)])
                self.assertEqual(sorted(store.stored_episode_owners(works.identity("没有任务的剧", 2001), "5", "dryrun")),
                                 [(0, 2)])  # 找不到任务：身份未知，按同一部处理
            finally:
                store.close()



class TestRetention(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def task(self, msg_id: str, state: TaskState, age_days: float) -> PipelineContext:
        ctx = message(msg_id=msg_id)
        ctx.state = state
        self.assertTrue(self.store.accept_task(ctx))
        with self.store._conn:
            self.store._conn.execute("UPDATE tasks SET updated_at=? WHERE task_id=?",
                                     (time.time() - age_days * 86400, ctx.task_id))
        return ctx

    def test_prune_tasks_only_removes_old_skipped_and_rejected(self):
        old_skipped, old_rejected = self.task("1", TaskState.SKIPPED, 40), self.task("2", TaskState.REJECTED, 40)
        keep = [self.task("3", TaskState.SKIPPED, 1), self.task("4", TaskState.DONE, 40),
                self.task("5", TaskState.PENDING_APPROVAL, 40), self.task("6", TaskState.NEED_MANUAL, 40)]
        claimed = self.task("7", TaskState.SKIPPED, 40)  # 还占着资源的任务不能删（外键），也不该删
        with self.store._conn:
            self.store._conn.execute("INSERT INTO resource_claims VALUES ('k', ?, 0)", (claimed.task_id,))
        self.assertEqual(self.store.prune_tasks(time.time() - 30 * 86400), 2)
        self.assertIsNone(self.store.get_task(old_skipped.task_id))
        self.assertIsNone(self.store.get_task(old_rejected.task_id))
        for ctx in [*keep, claimed]:
            self.assertIsNotNone(self.store.get_task(ctx.task_id))
        # 消息级去重不受影响：同一条消息不会重新进入
        self.assertFalse(self.store.accept_task(message(msg_id="1")))

    def test_orphans_are_pruned_but_live_records_stay(self):
        live, gone = message(msg_id="live"), message(msg_id="gone")
        self.store.save_task(live)
        self.store.web_session_add("fresh", time.time() + 3600)
        with self.store._conn:
            self.store._conn.execute("INSERT INTO web_sessions VALUES ('old', ?)", (time.time() - 10,))
            self.store._conn.execute("INSERT INTO bot_cards VALUES ('1', 1, ?, ?)", (live.task_id, time.time()))
            self.store._conn.execute("INSERT INTO bot_cards VALUES ('1', 2, ?, ?)", (gone.task_id, time.time()))  # 任务已不在
        self.assertEqual(self.store.prune_orphans(), 2)
        self.assertEqual([r[0] for r in self.store._conn.execute("SELECT token_hash FROM web_sessions")], ["fresh"])
        self.assertEqual([r[0] for r in self.store._conn.execute("SELECT message_id FROM bot_cards")], [1])

    def test_finished_delivery_drops_its_snapshot(self):
        rows = {}
        for key, outcome in (("done", {}), ("skipped", {"skipped": True}), ("failed", {"error": "ConnectionError"})):
            self.store.stage_notice(key, key, [key])  # 不同接收方：同一接收方要按顺序投递
            row = self.store.claim_deliveries()[0]
            rows[key] = row["id"]
            self.store.finish_delivery(row["id"], **outcome)
        left = {row["id"]: row["snapshot"] for row in self.store._conn.execute("SELECT id, snapshot FROM outbox")}
        self.assertEqual((left[rows["done"]], left[rows["skipped"]]), ("", ""))
        self.assertEqual(json.loads(left[rows["failed"]])["key"], "failed")  # 还要重试，快照留着

    def test_floodwait_retry_does_not_consume_attempts(self):
        self.store.stage_notice("fw", "限流", ["chat:1"])
        row = self.store.claim_deliveries()[0]
        self.store.finish_delivery(row["id"], error="FloodWait", retry_after=30)
        rec = self.store._conn.execute("SELECT attempts, status, next_attempt FROM outbox WHERE id=?",
                                        (row["id"],)).fetchone()
        self.assertEqual(rec["attempts"], 0)  # 服务端要求的等待不消耗重试预算
        self.assertEqual(rec["status"], "pending")
        self.assertGreater(rec["next_attempt"], time.time() + 20)

    def test_floodwait_over_24h_is_given_up(self):
        self.store.stage_notice("fw-old", "限流很久", ["chat:1"])
        row = self.store.claim_deliveries()[0]
        # 把创建时间回拨到 25 小时前
        self.store._conn.execute("UPDATE outbox SET created_at=? WHERE id=?", (time.time() - 25 * 3600, row["id"]))
        self.store._conn.commit()
        self.store.finish_delivery(row["id"], error="FloodWait", retry_after=30)
        rec = self.store._conn.execute("SELECT status FROM outbox WHERE id=?", (row["id"],)).fetchone()
        self.assertEqual(rec["status"], "failed")  # 次数不增但超 24h 总窗，兜底放弃

    def test_pruned_deliveries_are_not_staged_again_when_the_task_is_saved_later(self):
        """已投递的记录被清理后，再保存同一任务（重试、改识别、重新整理）不能把旧通知重新放进 Outbox。"""
        ctx = message()
        ctx.ns("deliveries")["0:notify:saved:console:0"] = {"kind": "notify", "event": "saved", "target": "console"}
        self.store.save_task(ctx)
        row = self.store.claim_deliveries()[0]
        self.store.finish_delivery(row["id"])
        self.assertEqual(self.store.prune_deliveries(done_before=time.time() + 1, failed_before=time.time() + 1), 1)

        self.store.save_task(ctx)  # 同一个内存对象再保存
        reloaded = self.store.get_task(ctx.task_id)
        self.store.save_task(reloaded)  # 从库里读回来再保存
        self.assertEqual(self.store.delivery_counts(), {})

    def test_new_delivery_is_still_staged_after_earlier_ones_were_pruned(self):
        ctx = message()
        ctx.ns("deliveries")["0:notify:saved:console:0"] = {"kind": "notify", "event": "saved", "target": "console"}
        self.store.save_task(ctx)
        self.store.finish_delivery(self.store.claim_deliveries()[0]["id"])
        self.store.prune_deliveries(done_before=time.time() + 1, failed_before=time.time() + 1)
        ctx.ns("deliveries")["0:notify:failed:console:0"] = {"kind": "notify", "event": "failed", "target": "console"}
        self.store.save_task(ctx)
        self.assertEqual([r["event"] for r in self.store.claim_deliveries()], ["failed"])

    def test_failed_save_does_not_mark_deliveries_as_staged(self):
        """保存失败时意图仍要保留，下一次保存才能把它写进 Outbox。"""
        ctx = message()
        ctx.ns("deliveries")["0:notify:saved:console:0"] = {"kind": "notify", "event": "saved", "target": "console"}
        with patch("reelay.core.store.tasks.jsonlib.dumps", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.store.save_task(ctx)
        self.store.save_task(ctx)
        self.assertEqual(self.store.delivery_counts(), {"pending": 1})

    def test_transaction_rollback_after_write_task_does_not_mark_staged_in_memory(self):
        """_write_task 之后的同事务 SQL 或提交失败回滚时，内存中的投递意图不能被误标为 staged。"""
        ctx = message()
        ctx.ns("deliveries")["0:notify:saved:console:0"] = {"kind": "notify", "event": "saved", "target": "console"}
        # 通过触发器在 defer_task 的第二条 UPDATE 语句上制造失败并回滚整个事务
        with self.store._conn:
            self.store._conn.execute(
                "CREATE TEMP TRIGGER fail_defer BEFORE UPDATE OF not_before ON tasks "
                "BEGIN SELECT RAISE(ABORT, 'commit failed'); END"
            )
        try:
            with self.assertRaises(sqlite3.Error):
                self.store.defer_task(ctx, until=time.time() + 60)
        finally:
            with self.store._conn:
                self.store._conn.execute("DROP TRIGGER IF EXISTS fail_defer")
        self.assertEqual(self.store.delivery_counts(), {})
        self.assertFalse(ctx.ns("deliveries")["0:notify:saved:console:0"].get("staged"))
        self.store.save_task(ctx)
        self.assertEqual(self.store.delivery_counts(), {"pending": 1})

    def test_saving_a_task_serializes_the_snapshot_once(self):
        ctx = message()
        ctx.ns("deliveries").update({str(i): {"kind": "notify", "event": "saved", "target": "console"} for i in range(5)})
        from reelay.core import jsonlib
        with patch("reelay.core.store.tasks.jsonlib.dumps", wraps=jsonlib.dumps) as dumps:
            self.store.save_task(ctx)
        self.assertEqual(dumps.call_count, 1)


if __name__ == "__main__":
    unittest.main()
