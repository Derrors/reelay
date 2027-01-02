"""本地影视库扫描队列与代次管理测试：调度、Worker 委托、单飞防重、热更新、代次发布与 GC。"""
from __future__ import annotations

import asyncio
import copy
import inspect
import os
import shutil
import stat
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from reelay.core import health, works
from reelay.core.config import normalize_config
from reelay.core.contracts import Decision, PipelineContext, RawMessage, TaskState
from reelay.plugins.local_library import LocalLibraryPlugin, _config_fingerprint, scanner, settings

from tests._local_library_support import (
    LocalLibraryForceCase,
    LocalLibraryRootsCase,
    _movie_nfo,
    _tvshow_nfo,
    _write,
)


class TestWorkerPeriodicNoOverlap(unittest.IsolatedAsyncioTestCase):
    async def test_slow_periodic_task_is_not_restarted_while_running(self):
        """#6: 慢周期任务未结束前，后续 tick 不会重复启动并发扫描。"""
        from reelay.core.worker import Worker

        started = 0
        release = asyncio.Event()

        async def slow_tick():
            nonlocal started
            started += 1
            await release.wait()

        class FakePipeline:
            def __init__(self):
                self.cfg = {"plugins": {}}

            def scope(self):
                import contextlib
                return contextlib.nullcontext()

            class _Reg:
                @staticmethod
                def capabilities(cap, cfg):
                    return [slow_tick] if cap == "periodic_tick" else []

            reg = _Reg()

        w = object.__new__(Worker)
        w.pipeline = FakePipeline()
        w._periodic_tasks = {}

        w.start_periodic_extensions()
        await asyncio.sleep(0)
        self.assertEqual(started, 1)
        w.start_periodic_extensions()
        await asyncio.sleep(0)
        self.assertEqual(started, 1)  # 仍在运行，不能重复启动
        release.set()
        await asyncio.gather(*(t for t, _, _ in w._periodic_tasks.values()))
        w.start_periodic_extensions()
        await asyncio.sleep(0)
        self.assertEqual(started, 2)  # 结束后下一轮才启动


class TestLocalScanQueueAndGenerations(LocalLibraryRootsCase):
    """扫描请求队列合并、force 保留、Worker 委托、单飞防重、配置指纹隔离与代次发布/GC。"""

    async def test_mid_scan_force_request_preserved_and_version_mismatch_isolated(self):
        """#5 #14 #15: 扫描中途到达的 force 请求不被吞掉；meta/index 代次不一致不混读；scan/test_root 均为 async。"""
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])
        plugin = LocalLibraryPlugin()
        self.assertTrue(inspect.iscoroutinefunction(plugin.scan))
        self.assertTrue(inspect.iscoroutinefunction(plugin.test_root))

        # #14: req1 运行期间提交了 req2(force=True)，req1 完成后 req2 必须保留待下一轮处理
        with self.pl.scope():
            services = self.pl.services
            state = services.state("local_library")
            cfg = {**settings.DEFAULTS, **self.service.get_config()["plugins"]["local_library"]}
            cfg_fp = _config_fingerprint(cfg)
            req1 = plugin._enqueue_scan_request(services, cfg_fp=cfg_fp, force=False)
            claimed = plugin._claim_scan_request(services, cfg_fp=cfg_fp)
            self.assertEqual(claimed, ([req1["seq"]], False))
            orig_scan = scanner.scan_library

            def inject_req2(*args, **kwargs):
                plugin._enqueue_scan_request(services, cfg_fp=cfg_fp, force=True)
                return orig_scan(*args, **kwargs)

            with patch("reelay.plugins.local_library.scanner.scan_library", side_effect=inject_req2):
                plugin._run_scan_sync(services, cfg, force=False, request_seqs=[req1["seq"]])
            st_after = plugin.status({"request_seq": req1["seq"]})
            self.assertTrue(st_after["scan_pending"])
            self.assertEqual(st_after["handled_seq"], req1["seq"])
            self.assertEqual(st_after["request_result"]["status"], "done")
            q = state.get("scan_queue")
            self.assertEqual(q["pending"][cfg_fp]["seq"], req1["seq"] + 1)
            self.assertTrue(q["pending"][cfg_fp]["force"])

            # #5: meta 与 index 代次不一致时 _load_index 不返回错配旧索引
            meta = state.get("meta")
            bad_by_fp = {**(meta.get("by_fp") or {}), cfg_fp: {"version": "mismatched-version", "scanned_at": 1.0, "stats": {}}}
            state.set("meta", {**meta, "version": "mismatched-version", "by_fp": bad_by_fp})
            plugin._loaded_cache.clear()
            self.assertIsNone(plugin._load_index(services, cfg_fp))

    def test_settings_validation(self):
        ok = normalize_config({"plugins": {"local_library": {
            "enabled": True,
            "scan_interval_minutes": 30,
            "roots": [{"path": "/media", "type": "auto"}],
            "movie_policy": "skip_same_or_lower",
        }}})
        self.assertEqual(ok["plugins"]["local_library"]["roots"], [{"path": "/media", "type": "auto"}])
        with self.assertRaises(ValueError):
            normalize_config({"plugins": {"local_library": {"movie_policy": "invalid"}}})
        with self.assertRaises(ValueError):
            normalize_config({"plugins": {"local_library": {"include_strm": False, "include_video": False}}})
        with self.assertRaises(ValueError):
            normalize_config({"plugins": {"local_library": {"roots": [{"path": "", "type": "auto"}]}}})

    async def test_r1_real_worker_running_heartbeat_delegates_scan_and_preserves_index(self):
        """R1: 真实 Worker 心跳 status=running 时，Web scan(force=True) 委托给 Worker 且不清空 5 部共享库存。"""
        for i in range(1, 6):
            d = self.media_dir / f"Movie {i} (202{i})"
            _write(d / f"Movie {i} (202{i}) - 1080p.strm", f"https://example/{i}")
            _write(d / f"Movie {i} (202{i}) - 1080p.nfo", _movie_nfo(f"Movie {i}", 1000 + i, 2020 + i))
        plugin, res = await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])
        self.assertEqual(res["stats"]["works"], 5)

        # 清空目录但留下一个空子目录（模拟 Web 侧未正确挂载的空目录占位），记录真实 Worker running 心跳
        import shutil
        for child in list(self.media_dir.iterdir()):
            shutil.rmtree(child)
        (self.media_dir / "empty_subdir").mkdir()
        self.store.heartbeat("worker", status=health.WORKER_STATUS_RUNNING)

        with self.pl.scope():
            scan_res = await plugin.scan({"force": True})
            self.assertTrue(scan_res["queued"])
            snap = plugin.snapshot()
        self.assertIsNotNone(snap)
        self.assertEqual(len(snap["movies"]), 5)

    async def test_r7_publish_failure_keeps_previous_generation_readable_by_cold_reader(self):
        """R7: 新一代写 cache 失败时，旧代仍完整存在，全新冷读者可正常读出原有库存。"""
        m = self.media_dir / "老片 (2020)"
        _write(m / "老片 (2020) - 1080p.strm", "https://example/old")
        _write(m / "老片 (2020) - 1080p.nfo", _movie_nfo("老片", 50701, 2020))
        plugin, res1 = await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])
        self.assertEqual(res1["stats"]["works"], 1)

        from reelay.plugins import local_library as ll_mod
        orig_write = ll_mod._atomic_write_json
        calls = 0

        def fail_on_cache(path, data):
            nonlocal calls
            calls += 1
            if "cache." in path.name:
                raise OSError("simulated disk full on cache write")
            return orig_write(path, data)

        with self.pl.scope(), patch("reelay.plugins.local_library._atomic_write_json", side_effect=fail_on_cache):
            with self.assertRaises(OSError):
                await plugin.scan({"force": True})

        # 全新冷实例读取：仍完整读到旧代 1 部作品（绝不返回 None）
        cold = LocalLibraryPlugin()
        with self.pl.scope():
            snap = cold.snapshot()
        self.assertIsNotNone(snap)
        self.assertEqual(len(snap["movies"]), 1)
        self.assertEqual(snap["movies"][0]["name"], "老片")

    async def test_r11_scan_request_coalesces_and_preserves_force_with_monotonic_seq(self):
        """R11: tick 前依次提交 A(force=True) 与 B(force=False) 合并为同一序号且保留 force=True，tick 后双端达终态。"""
        m = self.media_dir / "片 (2023)"
        _write(m / "片 (2023) - 1080p.strm", "https://example/1")
        plugin, _ = await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])
        self.store.heartbeat("worker", status=health.WORKER_STATUS_RUNNING)

        with self.pl.scope():
            res_a = await plugin.scan({"force": True})
            res_b = await plugin.scan({"force": False})
            self.assertTrue(res_a["queued"] and res_b["queued"])
            self.assertEqual(res_a["request_seq"], res_b["request_seq"])
            self.assertTrue(res_b["force"])  # force=True 未被后面的 force=False 降级

            seen_force: list[bool] = []
            orig_scan = scanner.scan_library

            def spy_scan(*args, **kwargs):
                seen_force.append(bool(kwargs.get("force")))
                return orig_scan(*args, **kwargs)

            plugin._next_tick_at = 0.0
            with patch("reelay.plugins.local_library.scanner.scan_library", side_effect=spy_scan):
                await plugin.tick()
            st = plugin.status({})
        self.assertEqual(seen_force, [True])
        self.assertFalse(st["scan_pending"])
        self.assertGreaterEqual(st["handled_seq"], res_a["request_seq"])

    async def test_r16_daily_single_flight_and_timeout_cancellation_do_not_duplicate_scans(self):
        """R16: 并发 on_daily 处理器与 wait_for 超时重试均复用同一在途扫描，不重复扫描也不堆叠线程。"""
        m = self.media_dir / "慢盘片 (2024)"
        _write(m / "慢盘片 (2024) - 1080p.strm", "https://example/slow")
        plugin, _ = await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])

        # 让上次扫描时间显得已过期，确保 handle 确实进入刷新路径
        with self.pl.scope():
            state = self.pl.services.state("local_library")
            meta = state.get("meta")
            by_fp = {k: {**v, "scanned_at": 0.0} for k, v in (meta.get("by_fp") or {}).items()}
            state.set("meta", {**meta, "scanned_at": 0.0, "by_fp": by_fp})

        scan_starts = 0
        orig_scan = scanner.scan_library

        def slow_scan(*args, **kwargs):
            nonlocal scan_starts
            scan_starts += 1
            time.sleep(0.25)
            return orig_scan(*args, **kwargs)

        daily = PipelineContext(raw=RawMessage(source="system", msg_id="d16", text=""))
        with self.pl.scope(), patch("reelay.plugins.local_library.scanner.scan_library", side_effect=slow_scan):
            # 1) refresh_for_check 与 handle 并发 → 只执行 1 次扫描
            t_ref = asyncio.create_task(plugin.refresh_for_check())
            await asyncio.sleep(0.03)
            t_hdl = asyncio.create_task(plugin.handle(daily))
            # 2) 第三个调用方因 wait_for 超时取消后再重试，仍复用同一个在途 Future
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(plugin.refresh_for_check(), timeout=0.03)
            ok_retry = await plugin.refresh_for_check()
            ok_ref, _ = await asyncio.gather(t_ref, t_hdl)
        self.assertTrue(ok_ref and ok_retry)
        self.assertEqual(scan_starts, 1)

    async def test_r18_root_switch_isolates_index_by_config_fingerprint(self):
        """R18: 根目录从 A 切到 B：B 未扫描前新任务不误读 A；B 扫完后旧任务配置快照仍只读 A 不串读 B。"""
        root_a = self.root / "RootA"
        root_b = self.root / "RootB"
        _write(root_a / "MovieA (2021)/MovieA (2021) - 1080p.strm", "https://example/a")
        _write(root_a / "MovieA (2021)/MovieA (2021) - 1080p.nfo", _movie_nfo("MovieA", 51801, 2021))
        _write(root_b / "Other (2022)/Other (2022) - 1080p.strm", "https://example/b")
        _write(root_b / "Other (2022)/Other (2022) - 1080p.nfo", _movie_nfo("Other", 51802, 2022))

        plugin, _ = await self._setup_roots([{"path": str(root_a), "type": "auto"}], movie_policy="skip_all")
        cfg_a = normalize_config(self.service.get_config())

        # 切换到 B，但不扫描 B
        cfg_b_raw = {
            **self.CFG,
            "plugins": {
                "local_library": {
                    "enabled": True,
                    "roots": [{"path": str(root_b), "type": "auto"}],
                    "movie_policy": "skip_all",
                },
            },
        }
        self.configure(cfg_b_raw)
        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx_new = self._movie_ctx("MovieA", 51801, mode="auto", share_code="r18_new")
        with self.pl.scope():
            snap_unready = plugin.snapshot()
            self.assertTrue(snap_unready["unavailable"])
            self.assertEqual(snap_unready["movies"], [])
            # B 未扫描，绝不按 A 跳过 MovieA，也不盲目自动放行，转人工确认
            self.assertEqual(await decider.decide(ctx_new), Decision.ASK)

        # 扫描 B 后：在 B 配置下只看到 Other；旧任务持 A 配置快照时仍只看到 MovieA，绝不看到 Other
        with self.pl.scope():
            await plugin.scan({"force": False})
            snap_b = plugin.snapshot()
        self.assertFalse(snap_b["unavailable"])
        self.assertEqual([m["name"] for m in snap_b["movies"]], ["Other"])

        with self.pl.scope(cfg_a):
            snap_a = plugin.snapshot()
        self.assertFalse(snap_a["unavailable"])
        self.assertEqual([m["name"] for m in snap_a["movies"]], ["MovieA"])

    async def test_t1_fast_done_future_callback_never_reenters_inflight_lock(self):
        """T1: submit 返回已完成的 Future（快成功与快失败）时，回调在锁外注册，绝不触发同步重入死锁。"""
        import concurrent.futures

        plugin = LocalLibraryPlugin()
        cfg = {**settings.DEFAULTS, "roots": [{"path": str(self.media_dir), "type": "auto"}]}

        class InstantExecutor:
            def __init__(self, fail: bool):
                self.fail = fail

            def submit(self, fn, *args, **kwargs):
                f: concurrent.futures.Future = concurrent.futures.Future()
                if self.fail:
                    f.set_exception(RuntimeError("fast boom"))
                else:
                    f.set_result({"version": "v1", "stats": {"complete": True}})
                return f

        with self.pl.scope():
            services = self.pl.services
            plugin._executor = InstantExecutor(fail=False)
            res = await asyncio.wait_for(plugin._run_or_join_scan(services, cfg, force=False), timeout=1.0)
            self.assertEqual(res["version"], "v1")
            self.assertIsNone(plugin._inflight)

            plugin._executor = InstantExecutor(fail=True)
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(plugin._run_or_join_scan(services, cfg, force=False), timeout=1.0)
            self.assertIsNone(plugin._inflight)

    async def test_t8_gc_pins_active_task_generation_and_evicted_generation_routes_to_ask(self):
        """T8: GC 保留在途任务引用的配置代次；若旧代确实不可用则回退人工确认而非自动 SAVE。"""
        root_a = self.root / "T8A"
        _write(root_a / "旧片 (2020)/旧片 (2020) - 1080p.strm", "https://example/a")
        _write(root_a / "旧片 (2020)/旧片 (2020) - 1080p.nfo", _movie_nfo("旧片", 60801, 2020))
        plugin, _ = await self._setup_roots([{"path": str(root_a), "type": "auto"}], movie_policy="skip_all")

        # 保存一条持配置 A 的在途任务到 SQLite tasks 表
        ctx_active = self._movie_ctx("旧片", 60801, mode="auto", share_code="t8_active")
        self.pl.stamp_config(ctx_active)
        ctx_active.state = TaskState.QUEUED
        self.store.save_task(ctx_active)
        cfg_a = self.pl.task_config(ctx_active)

        # 连续切换并扫描 5 个新配置（超出 MAX_KEEP_FPS=4）
        for idx in range(5):
            r = self.root / f"T8Other{idx}"
            _write(r / f"新片{idx} (2024)/新片{idx} (2024) - 1080p.strm", f"https://example/{idx}")
            _write(r / f"新片{idx} (2024)/新片{idx} (2024) - 1080p.nfo", _movie_nfo(f"新片{idx}", 60810 + idx, 2024))
            await self._setup_roots([{"path": str(r), "type": "auto"}], movie_policy="skip_all")

        # 在途任务 A 对应的代次未被 GC 淘汰 → 决策仍为 SKIP
        decider = self.pl.reg.get_provider("decision", "subscription")
        with self.pl.scope(ctx_active):
            snap_a = plugin.snapshot()
            self.assertFalse(snap_a["unavailable"])
            self.assertEqual(await decider.decide(ctx_active), Decision.SKIP)

        # 若某配置代次已不可用（例如未入库快照且已淘汰），绝不自动放行 SAVE，而是退回 ASK
        ctx_active.state = TaskState.DONE
        self.store.save_task(ctx_active)
        r_extra = self.root / "T8Extra"
        _write(r_extra / "额外 (2024)/额外 (2024) - 1080p.strm", "https://example/x")
        await self._setup_roots([{"path": str(r_extra), "type": "auto"}], movie_policy="skip_all")
        ctx_detached = self._movie_ctx("旧片", 60801, mode="auto", share_code="t8_det")
        with self.pl.scope(cfg_a):
            self.assertTrue(plugin.snapshot()["unavailable"])
            self.assertEqual(await decider.decide(ctx_detached), Decision.ASK)

    async def test_t9_t10_t19_per_config_fp_queue_crash_force_inherit_and_per_seq_outcomes(self):
        """T9/T10/T19: 请求按 config_fp 隔离；崩溃重启继承已认领 force；按 seq 独立保留成败终态。"""
        root_a = self.root / "QRootA"
        root_b = self.root / "QRootB"
        _write(root_a / "片A (2021)/片A (2021) - 1080p.strm", "https://example/a")
        _write(root_b / "片B (2022)/片B (2022) - 1080p.strm", "https://example/b")

        plugin, _ = await self._setup_roots([{"path": str(root_a), "type": "auto"}])
        cfg_a = normalize_config(self.service.get_config())
        self.store.heartbeat("worker", status=health.WORKER_STATUS_RUNNING)

        # T9: Web 刚保存 B 并提交全量请求，而 Worker 仍持 A 配置执行 tick
        cfg_b_raw = {**self.CFG, "plugins": {"local_library": {"enabled": True, "roots": [{"path": str(root_b), "type": "auto"}]}}}
        self.configure(cfg_b_raw)
        cfg_b = normalize_config(self.service.get_config())
        with self.pl.scope(cfg_b):
            res_b = await plugin.scan({"force": True})
            seq_b = res_b["request_seq"]

        # Worker 仍持旧配置 A 跑 tick → 不得认领或完成 B 的请求
        plugin._next_tick_at = 0.0
        with self.pl.scope(cfg_a):
            await plugin.tick()
        with self.pl.scope(cfg_b):
            st_b_mid = plugin.status({"request_seq": seq_b})
            self.assertTrue(st_b_mid["scan_pending"])
            self.assertEqual(st_b_mid["handled_seq"], 0)
            self.assertIsNone(st_b_mid["version"])

        # Worker 加载 B 后 tick → 真正执行 B 的 force=True 扫描并完成 seq_b
        seen_force: list[bool] = []
        orig_scan = scanner.scan_library

        def spy_scan(*args, **kwargs):
            seen_force.append(bool(kwargs.get("force")))
            return orig_scan(*args, **kwargs)

        plugin._next_tick_at = 0.0
        with self.pl.scope(cfg_b), patch("reelay.plugins.local_library.scanner.scan_library", side_effect=spy_scan):
            await plugin.tick()
            st_b_done = plugin.status({"request_seq": seq_b})
        self.assertEqual(seen_force, [True])
        self.assertFalse(st_b_done["scan_pending"])
        self.assertIsNotNone(st_b_done["version"])
        self.assertEqual(st_b_done["request_result"]["status"], "done")

        # T10: A(force=True) 已被旧实例认领未完成，后接 B(force=False)，再模拟 Worker 重启（新实例）
        with self.pl.scope(cfg_b):
            services = self.pl.services
            fp_b = _config_fingerprint({**settings.DEFAULTS, **cfg_b["plugins"]["local_library"]})
            r1 = plugin._enqueue_scan_request(services, cfg_fp=fp_b, force=True)
            claimed1 = plugin._claim_scan_request(services, cfg_fp=fp_b)
            self.assertEqual(claimed1, ([r1["seq"]], True))
            r2 = plugin._enqueue_scan_request(services, cfg_fp=fp_b, force=False)

            restarted = LocalLibraryPlugin()
            restarted._next_tick_at = 0.0
            seen_force.clear()
            with patch("reelay.plugins.local_library.scanner.scan_library", side_effect=spy_scan):
                await restarted.tick()
            self.assertEqual(seen_force, [True])  # 继承了未完成的 force=True
            self.assertEqual(restarted.status({"request_seq": r1["seq"]})["request_result"]["status"], "done")
            self.assertEqual(restarted.status({"request_seq": r2["seq"]})["request_result"]["status"], "done")

            # T19: 请求 F 失败后，请求 S 成功清除全局 error；按 request_seq 查 F 仍返回失败终态
            rf = restarted._enqueue_scan_request(services, cfg_fp=fp_b, force=False)
            restarted._next_tick_at = 0.0
            with patch("reelay.plugins.local_library.scanner.scan_library", side_effect=OSError("boom-rf")):
                await restarted.tick()
            rs = restarted._enqueue_scan_request(services, cfg_fp=fp_b, force=False)
            restarted._next_tick_at = 0.0
            await restarted.tick()
            st_f = restarted.status({"request_seq": rf["seq"]})
            st_s = restarted.status({"request_seq": rs["seq"]})
            self.assertEqual(st_f["request_result"]["status"], "error")
            self.assertIn("boom-rf", st_f["request_result"]["error"])
            self.assertEqual(st_s["request_result"]["status"], "done")

    async def test_t11_outbox_retry_reuses_scan_completed_during_backoff(self):
        """T11: 首次投递因 wait_for 超时取消，扫描在退避期内完成，下一轮重试直接复用已完成结果，仅扫 1 次。"""
        import threading

        m = self.media_dir / "退避片 (2024)"
        _write(m / "退避片 (2024) - 1080p.strm", "https://example/backoff")
        plugin, _ = await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])

        entered = threading.Event()
        finish = threading.Event()
        scan_count = 0
        orig_scan = scanner.scan_library

        def gated_scan(*args, **kwargs):
            nonlocal scan_count
            scan_count += 1
            entered.set()
            finish.wait(2.0)
            return orig_scan(*args, **kwargs)

        with self.pl.scope(), patch("reelay.plugins.local_library.scanner.scan_library", side_effect=gated_scan):
            # 第 1 次投递触发扫描并超时取消
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(plugin.refresh_for_check(token="daily-2026-12-19"), timeout=0.05)
            self.assertTrue(entered.wait(1.0))
            # 退避期间第 1 次扫描完成并退出 _inflight（等待真实完成信号，避免固定 sleep 在高负载下抖动）
            finish.set()
            deadline = time.monotonic() + 3.0
            while plugin._inflight is not None and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertIsNone(plugin._inflight)
            # 第 2 次投递到达 → 复用已完成结果，不再重扫
            ok = await asyncio.wait_for(plugin.refresh_for_check(token="daily-2026-12-19"), timeout=0.5)
        self.assertTrue(ok)
        self.assertEqual(scan_count, 1)

    def test_t18_atomic_write_json_fsyncs_parent_directories(self):
        """T18: 不可变代次文件原子替换后同步代次目录，首次创建时一并同步父目录。"""
        from reelay.plugins import local_library as ll_mod

        synced: list[Path] = []
        target = self.root / "new_gen_dir" / "index.v1.json"
        with patch("reelay.plugins.local_library._fsync_dir", side_effect=lambda p: synced.append(p)):
            ll_mod._atomic_write_json(target, {"ok": True})
        self.assertEqual(synced, [target.parent, target.parent.parent])


class TestLocalQueueLifecycleRegressions(LocalLibraryForceCase):
    """队列 superseded/expired、目录 fsync 失败回滚、跨代次原子快照与在途任务 GC 固定。"""

    async def test_f1_queued_movie_returns_to_ask_when_index_becomes_unavailable(self):
        """F1: 库存健康且无该片时自动入队的电影，在执行前该代索引丢失/不可用时退回人工确认且零 save。"""
        from reelay.plugins import local_library as ll_mod

        root_a = self.root / "F1A"
        _write(root_a / "另一片 (2020)/另一片 (2020) - 1080p.strm", "https://example/other")
        _write(root_a / "另一片 (2020)/另一片 (2020) - 1080p.nfo", _movie_nfo("另一片", 71001, 2020))
        plugin, meta = await self._setup_roots([{"path": str(root_a), "type": "auto"}], movie_policy="skip_same_or_lower")

        ctx = self._movie_ctx("未入库新片", 71002, resolution="1080p", mode="auto", share_code="f1_mv")
        self.pl.stamp_config(ctx)
        decider = self.pl.reg.get_provider("decision", "subscription")
        with self.pl.scope(ctx):
            self.assertEqual(await decider.decide(ctx), Decision.SAVE)
        ctx.state = TaskState.QUEUED
        self.store.save_task(ctx)

        # 模拟数据卷丢失该代索引文件并清空内存缓存（冷读 → unavailable=True, external_movies=[]）
        gen_idx = ll_mod._index_gen_path(self.pl.services.data_dir(), meta["version"])
        gen_idx.unlink(missing_ok=True)
        plugin._loaded_cache.clear()

        saves: list[str] = []

        class RecordingStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [{"id": "1", "name": "Movie.1080p.mkv", "size": 2048}], "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {"landed": [{"id": "1", "name": "Movie.1080p.mkv", "size": 2048}], "storage_verified": True, "verified": True}
            async def discard(self, task_ctx):
                return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": RecordingStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))

        self.assertEqual(saves, [])
        after = self.store.get_task(ctx.task_id)
        self.assertEqual(after.state, TaskState.PENDING_APPROVAL)
        self.assertTrue((after.meta.get("external_library") or {}).get("unavailable"))

    async def test_f2_backoff_reused_scan_does_not_trust_newer_incomplete_generation(self):
        """F2: 退避期复用旧代 A 的 complete=True 时，若最新已发布代次 C 掉盘不完整，追更完结不信任 C。"""
        import threading
        from reelay.plugins.episode_tracker import EpisodeTracker

        root = self.root / "F2"
        show = root / "测试剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("测试剧", 72001, 2024))
        _write(show / "Season 1/测试剧 - S01E01 - 1080p.strm", "https://example/1")
        plugin, _ = await self._setup_roots([{"path": str(root), "type": "tv"}])
        self.subscribe({"title": "测试剧", "season": 1, "tmdbid": 72001, "total": 2})

        entered = threading.Event()
        release = threading.Event()
        orig_scan = scanner.scan_library
        first_call = [True]

        def slow_first(cfg, *, previous_cache=None, force=False, **kwargs):
            if first_call[0]:
                first_call[0] = False
                entered.set()
                release.wait(timeout=5)
            return orig_scan(cfg, previous_cache=previous_cache, force=force, **kwargs)

        token = "daily-f2-2026-12-19"
        with self.pl.scope(), patch("reelay.plugins.local_library.scanner.scan_library", side_effect=slow_first):
            # 第 1 次投递：A 扫描（只有 E01）超时被 Outbox wait_for 取消
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(plugin.refresh_for_check(token=token), timeout=0.05)
            self.assertTrue(entered.wait(timeout=2))
            release.set()
            # 等待 A 在后台完成（complete=True，仅 E01）
            for _ in range(50):
                await asyncio.sleep(0.02)
                with plugin._inflight_lock:
                    if plugin._inflight is None:
                        break

        # 随后 E02 到盘 → B 扫描发布完整 [1, 2]
        _write(show / "Season 1/测试剧 - S01E02 - 1080p.strm", "https://example/2")
        with self.pl.scope():
            meta_b = await plugin.scan({"force": False})
            self.assertTrue(meta_b["stats"]["complete"])
            self.assertEqual(meta_b["stats"]["episodes"], 2)

        # 再删掉 E02 并模拟掉盘（目录不存在）→ C 扫描 complete=False，保留旧 [1, 2]
        (show / "Season 1/测试剧 - S01E02 - 1080p.strm").unlink()
        moved = self.root / "F2_gone"
        root.rename(moved)
        try:
            with self.pl.scope():
                # 直接走同步扫发布降级代 C（complete=False, preserved=True, 保留 [1, 2]）
                meta_c = await plugin._run_or_join_scan(self.pl.services, {
                    **settings.DEFAULTS,
                    **self.pl.cfg["plugins"]["local_library"],
                }, force=False)
                self.assertFalse(meta_c["stats"]["complete"])

                # 同 daily token 重试 EpisodeTracker：绝不能用 A 的 True 去信任 C 的保留 [1, 2]
                tracker = EpisodeTracker()
                daily_ctx = PipelineContext(raw=RawMessage(source="system", msg_id="d1", text=""), task_id=token)
                with patch("reelay.plugins.episode_tracker.tmdb.season_episodes",
                           return_value=[{"episode_number": 1, "air_date": "2024-01-01"},
                                         {"episode_number": 2, "air_date": "2024-01-02"}]):
                    await tracker.handle(daily_ctx)
        finally:
            moved.rename(root)

        sub = self.store.subscriptions()[0]
        self.assertIsNone(sub["finished"])

    async def test_f7_dir_fsync_eio_aborts_publish_and_preserves_old_generation(self):
        """F7: 目录 fd 的 fsync 抛出 EIO 时扫描必须报错并保留旧代，不推进 SQLite meta；EINVAL 降级则正常通过。"""
        import errno

        root = self.root / "F7"
        _write(root / "老片 (2020)/老片 (2020) - 1080p.strm", "https://example/1")
        _write(root / "老片 (2020)/老片 (2020) - 1080p.nfo", _movie_nfo("老片", 77001, 2020))
        plugin, meta_v1 = await self._setup_roots([{"path": str(root), "type": "movie"}])
        v1 = meta_v1["version"]

        # 新增电影后，仅对目录 fd 的 os.fsync 注入 EIO
        _write(root / "新片 (2024)/新片 (2024) - 2160p.strm", "https://example/2")
        _write(root / "新片 (2024)/新片 (2024) - 2160p.nfo", _movie_nfo("新片", 77002, 2024))
        orig_fsync = os.fsync

        def fail_dir_fsync(fd: int):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "Input/output error")
            return orig_fsync(fd)

        with patch("reelay.plugins.local_library.os.fsync", side_effect=fail_dir_fsync), self.pl.scope():
            with self.assertRaises(OSError) as cm:
                await plugin.scan({"force": True})
            self.assertEqual(cm.exception.errno, errno.EIO)

        # SQLite meta 仍指向旧代 v1，未推进
        meta_after = self.pl.services.state("local_library").get("meta")
        self.assertEqual(meta_after["version"], v1)

        # 对比：底层文件系统返回 EINVAL（不支持目录 fsync）时容忍降级并成功发布
        def einval_dir_fsync(fd: int):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "Invalid argument")
            return orig_fsync(fd)

        with patch("reelay.plugins.local_library.os.fsync", side_effect=einval_dir_fsync), self.pl.scope():
            meta_v2 = await plugin.scan({"force": True})
        self.assertNotEqual(meta_v2["version"], v1)
        self.assertEqual(meta_v2["stats"]["works"], 2)

    async def test_f8_and_f9_superseded_requests_expired_state_and_periodic_error_overview(self):
        """F8 & F9: 切配置后旧配置 pending 标 superseded；历史淘汰标 expired；周期扫错误正确反映在 status.error。"""
        from reelay.core.health import WORKER_STATUS_RUNNING

        root_a = self.root / "F8A"
        root_b = self.root / "F8B"
        _write(root_a / "片A (2020)/片A (2020) - 1080p.strm", "https://example/a")
        _write(root_b / "片B (2021)/片B (2021) - 1080p.strm", "https://example/b")

        self.store.heartbeat("worker", status=WORKER_STATUS_RUNNING)
        cfg_a = copy.deepcopy(self.pl.cfg)
        cfg_a["plugins"]["local_library"] = {
            **settings.DEFAULTS, "enabled": True,
            "roots": [{"path": str(root_a), "type": "movie"}],
        }
        self.configure(cfg_a)
        plugin = self._local_lib_plugin()

        # 配置 A 入队 seq=1（尚未被 Worker 认领）
        with self.pl.scope():
            r1 = await plugin.scan({"force": True})
        self.assertEqual(r1["request_seq"], 1)

        # 切换到配置 B 并发起 seq=2，再由 Worker tick 执行 B
        cfg_b = copy.deepcopy(cfg_a)
        cfg_b["plugins"]["local_library"]["roots"] = [{"path": str(root_b), "type": "movie"}]
        self.configure(cfg_b)
        with self.pl.scope():
            r2 = await plugin.scan({"force": False})
            self.assertEqual(r2["request_seq"], 2)
            plugin._next_tick_at = 0.0
            await plugin.tick()
            st_for_1 = plugin.status({"request_seq": 1})
            st_for_2 = plugin.status({"request_seq": 2})

        # F8: seq=1 已被标记为 superseded 并移出 pending（回切 A 也不会意外补跑）
        self.assertEqual(st_for_1["request_state"], "superseded")
        self.assertEqual(st_for_1["request_result"]["status"], "superseded")
        self.assertEqual(st_for_2["request_state"], "done")
        self.assertEqual(st_for_2["request_result"]["status"], "done")
        q = plugin._read_queue(self.pl.services.state("local_library"))
        self.assertEqual(q["pending"], {})

        # F9: 手动 seq=2 成功后，后续周期扫描（无 seq）抛错 → 概览 status.error 必须显示周期错误，且 seq=2 终态仍为 done
        with self.pl.scope(), patch("reelay.plugins.local_library.scanner.scan_library",
                                     side_effect=RuntimeError("periodic io boom")):
            plugin._next_tick_at = 0.0
            # 让周期到期触发背景扫描
            state = self.pl.services.state("local_library")
            m = state.get("meta")
            m["by_fp"][st_for_2["saved_config_fp"]]["scanned_at"] = 1.0
            m["scanned_at"] = 1.0
            state.set("meta", m)
            await plugin.tick()
            st_after_err = plugin.status({"request_seq": 2})
        self.assertIn("periodic io boom", st_after_err["error"])
        self.assertEqual(st_after_err["request_result"]["status"], "done")

        # 反向：周期扫描恢复成功后，概览 status.error 清空
        with self.pl.scope():
            plugin._next_tick_at = 0.0
            await plugin.tick()
            st_recovered = plugin.status({"request_seq": 2})
        self.assertEqual(st_recovered["error"], "")

        # F8 淘汰检查：连续写满 >24 条历史后，查询 seq=1 返回 request_state='expired'
        state = self.pl.services.state("local_library")
        q = plugin._read_queue(state)
        for s in range(3, 32):
            q["history"][str(s)] = {"seq": s, "config_fp": st_for_2["saved_config_fp"],
                                    "status": "done", "error": "", "version": "v", "stats": None, "finished_at": time.time()}
        q["next_seq"] = 32
        plugin._write_queue(state, q)
        with self.pl.scope():
            st_exp = plugin.status({"request_seq": 1})
        self.assertEqual(st_exp["request_state"], "expired")
        self.assertIsNone(st_exp["request_result"])

    async def test_f16_gc_pins_retryable_failed_task_generation(self):
        """F16: 处于 FAILED 可重试状态的任务同样固定其配置代次，后续多轮切换目录发布后重试仍可读原代。"""
        root_a = self.root / "F16A"
        _write(root_a / "失败重试片 (2020)/失败重试片 (2020) - 1080p.strm", "https://example/a")
        _write(root_a / "失败重试片 (2020)/失败重试片 (2020) - 1080p.nfo", _movie_nfo("失败重试片", 86001, 2020))
        plugin, _ = await self._setup_roots([{"path": str(root_a), "type": "movie"}], movie_policy="skip_all")

        ctx_failed = self._movie_ctx("失败重试片", 86001, mode="auto", share_code="f16_fail")
        self.pl.stamp_config(ctx_failed)
        ctx_failed.state = TaskState.FAILED
        ctx_failed.ns("task")["retry_from"] = TaskState.QUEUED.value
        self.store.save_task(ctx_failed)

        # 连续发布 5 个其他根目录配置触发 GC
        for idx in range(5):
            r = self.root / f"F16Other{idx}"
            _write(r / f"其他片{idx} (2024)/其他片{idx} (2024) - 1080p.strm", f"https://example/{idx}")
            await self._setup_roots([{"path": str(r), "type": "movie"}], movie_policy="skip_all")

        # 重试 FAILED 任务，其引用的原配置 A 代次依然完好可用（命中原片跳过）
        await self.service.retry(ctx_failed.task_id)
        with self.pl.scope(self.store.get_task(ctx_failed.task_id)):
            snap_a = plugin.snapshot()
            self.assertFalse(snap_a["unavailable"])
            self.assertEqual(len(snap_a["movies"]), 1)
            self.assertEqual(snap_a["movies"][0]["name"], "失败重试片")

    async def test_p4_f8_stale_worker_periodic_scan_never_supersedes_newer_web_force_request(self):
        """条目 4 (F8): Web 保存 B 并请求 force=true 后，未热载的旧 Worker 按 A 跑到期周期增量，绝不取消 B 的 force 请求。"""
        from reelay.core.health import WORKER_STATUS_RUNNING

        root_a = self.root / "P4A"
        root_b = self.root / "P4B"
        _write(root_a / "片A (2020)/片A (2020) - 1080p.strm", "https://example/a")
        _write(root_b / "片B (2021)/片B (2021) - 1080p.strm", "https://example/b")

        self.store.heartbeat("worker", status=WORKER_STATUS_RUNNING)
        cfg_a = copy.deepcopy(self.pl.cfg)
        cfg_a["plugins"]["local_library"] = {
            **settings.DEFAULTS, "enabled": True,
            "roots": [{"path": str(root_a), "type": "movie"}],
            "scan_interval_minutes": 15,
        }
        self.configure(cfg_a)
        plugin = self._local_lib_plugin()
        cfg_a_sec = {**settings.DEFAULTS, **cfg_a["plugins"]["local_library"]}

        # 1) Web 已保存配置 B 并入队 force=True 请求（seq=1）
        cfg_b = copy.deepcopy(cfg_a)
        cfg_b["plugins"]["local_library"]["roots"] = [{"path": str(root_b), "type": "movie"}]
        self.configure(cfg_b)
        with self.pl.scope():
            req_b = await plugin.scan({"force": True})
        self.assertTrue(req_b["queued"])
        seq_b = req_b["request_seq"]

        # 2) 尚未热加载的旧 Worker 在稍晚时间按 A 配置执行了一轮到期周期增量扫描
        with self.pl.scope(cfg_a):
            await plugin._run_or_join_scan(self.pl.services, cfg_a_sec, force=False)

        # B 的 pending force 请求绝不能被 A 的周期扫描标成 superseded
        with self.pl.scope(cfg_b):
            st_b = plugin.status({"request_seq": seq_b})
        self.assertEqual(st_b["request_state"], "pending")
        self.assertIsNone(st_b["request_result"])

        # 3) Worker 热加载 B 后 tick → 正常认领并执行 force=True 全量重建
        observed_forces: list[bool] = []
        orig_scan = scanner.scan_library

        def spy_scan(cfg_arg, *, previous_cache=None, force=False, **kwargs):
            observed_forces.append(bool(force))
            return orig_scan(cfg_arg, previous_cache=previous_cache, force=force, **kwargs)

        with self.pl.scope(cfg_b), patch("reelay.plugins.local_library.scanner.scan_library", side_effect=spy_scan):
            plugin._next_tick_at = 0.0
            await plugin.tick()
            st_b_done = plugin.status({"request_seq": seq_b})
        self.assertEqual(observed_forces, [True])
        self.assertEqual(st_b_done["request_state"], "done")
        self.assertEqual(st_b_done["request_result"]["status"], "done")

    async def test_p8_and_d_estale_entry_double_failure_cross_gen_and_pinned_gc_safety(self):
        """条目 8 + 交叉核查 D: 目录项 is_dir 抛 ESTALE 不误报 complete=True；两次失败不洗白 unavailable；active_task_configs 报错跳过 GC。"""
        import errno
        from reelay.plugins import local_library as ll_mod

        root = self.root / "P8"
        m_a = root / "电影A (2020)"
        m_b = root / "电影B (2021)"
        _write(m_a / "电影A (2020) - 1080p.strm", "https://example/a")
        _write(m_a / "电影A (2020) - 1080p.nfo", _movie_nfo("电影A", 98001, 2020))
        _write(m_b / "电影B (2021) - 1080p.strm", "https://example/b")
        _write(m_b / "电影B (2021) - 1080p.nfo", _movie_nfo("电影B", 98002, 2021))

        scan_cfg = {**settings.DEFAULTS, "enabled": True, "roots": [{"path": str(root), "type": "movie"}]}
        idx_ok, cache_ok = scanner.scan_library(scan_cfg, previous_cache=None, force=True)
        self.assertEqual(idx_ok["stats"]["works"], 2)
        self.assertTrue(idx_ok["stats"]["complete"])

        # 构造模拟 ESTALE 的 os.scandir 包装：仅对「电影B」的 is_dir 抛 ESTALE
        orig_scandir = os.scandir

        class StaleEntry:
            def __init__(self, real):
                self._real = real
                self.name = real.name
                self.path = real.path
            def is_symlink(self): return False
            def is_dir(self, *, follow_symlinks=True):
                raise OSError(errno.ESTALE, "Stale file handle")
            def is_file(self, *, follow_symlinks=True):
                raise OSError(errno.ESTALE, "Stale file handle")

        class WrappedScandir:
            def __init__(self, path):
                self._cm = orig_scandir(path)
                self._path = Path(path)
            def __enter__(self):
                it = self._cm.__enter__()
                if self._path == root:
                    return [StaleEntry(e) if e.name == m_b.name else e for e in it]
                return it
            def __exit__(self, *a):
                return self._cm.__exit__(*a)

        # 条目 8a（冷扫无旧缓存）：作品 2→1 但绝不能报 complete=True，且 unrecovered_errors >= 1
        with patch("reelay.plugins.local_library.scanner.os.scandir", side_effect=WrappedScandir):
            idx_stale_cold, cache_stale = scanner.scan_library(scan_cfg, previous_cache=None, force=False)
        self.assertFalse(idx_stale_cold["stats"]["complete"])
        self.assertGreaterEqual(idx_stale_cold["stats"]["unrecovered_errors"], 1)
        self.assertTrue(idx_stale_cold["stats"]["warnings"])

        # 条目 8b（热扫有旧缓存）：恢复电影B（2 部都在）且仍报 complete=False
        with patch("reelay.plugins.local_library.scanner.os.scandir", side_effect=WrappedScandir):
            idx_stale_warm, _ = scanner.scan_library(scan_cfg, previous_cache=cache_ok, force=False)
        self.assertEqual(idx_stale_warm["stats"]["works"], 2)
        self.assertFalse(idx_stale_warm["stats"]["complete"])

        # 交叉核查 D1: 首扫 A 可读、B 不可读（unavailable=True → 对 B 判 ASK）；第二轮整根掉盘保留首扫缓存，仍须 unavailable=True → 仍判 ASK
        cfg_d = copy.deepcopy(self.pl.cfg)
        cfg_d["plugins"]["local_library"] = {
            **settings.DEFAULTS, "enabled": True,
            "roots": [{"path": str(root), "type": "movie"}],
            "movie_policy": "skip_same_or_lower",
        }
        self.configure(cfg_d)
        plugin = self._local_lib_plugin()
        decider = self.pl.reg.get_provider("decision", "subscription")

        with patch("reelay.plugins.local_library.scanner.os.scandir", side_effect=WrappedScandir), self.pl.scope():
            await plugin._run_or_join_scan(self.pl.services, cfg_d["plugins"]["local_library"], force=False)
            self.assertTrue(plugin.snapshot()["unavailable"])
            ctx_b1 = self._movie_ctx("电影B", 98002, mode="auto", share_code="d1_b1")
            self.assertEqual(await decider.decide(ctx_b1), Decision.ASK)

        moved = self.root / "P8_offline"
        root.rename(moved)
        try:
            with self.pl.scope():
                meta_d2 = await plugin._run_or_join_scan(self.pl.services, cfg_d["plugins"]["local_library"], force=False)
                self.assertGreaterEqual(meta_d2["stats"]["unrecovered_errors"], 1)
                self.assertTrue(plugin.snapshot()["unavailable"])
                ctx_b2 = self._movie_ctx("电影B", 98002, mode="auto", share_code="d1_b2")
                self.assertEqual(await decider.decide(ctx_b2), Decision.ASK)
        finally:
            moved.rename(root)

        # 交叉核查 D2: 读取 active_task_configs 抛错时必须跳过本轮 GC，不删除在途任务配置 A 的代次文件
        plugin_ok, meta_a = await self._setup_roots([{"path": str(root), "type": "movie"}], movie_policy="skip_all")
        ver_a = meta_a["version"]
        ctx_pin = self._movie_ctx("电影A", 98001, mode="auto", share_code="d2_pin")
        self.pl.stamp_config(ctx_pin)
        ctx_pin.state = TaskState.QUEUED
        self.store.save_task(ctx_pin)

        with patch.object(self.pl.services, "active_task_configs", side_effect=RuntimeError("db busy")):
            for i in range(6):
                other = self.root / f"D2Other{i}"
                _write(other / f"他片{i} (2024)/他片{i} (2024) - 1080p.strm", f"https://example/{i}")
                await self._setup_roots([{"path": str(other), "type": "movie"}], movie_policy="skip_all")
        self.assertTrue(ll_mod._index_gen_path(self.pl.services.data_dir(), ver_a).is_file())
        with self.pl.scope(self.store.get_task(ctx_pin.task_id)):
            self.assertFalse(plugin_ok.snapshot()["unavailable"])

    async def test_s7_config_save_supersedes_pending_force_without_new_request(self):
        """S7: 配置 A 的全量请求尚未领取时，仅保存配置 B（不点扫描），A 的请求立即进入 superseded，切回 A 后也不会补跑旧 force。"""
        from reelay.core.health import WORKER_STATUS_RUNNING

        root_a = self.root / "S7_A"
        root_b = self.root / "S7_B"
        _write(root_a / "片A (2024)/片A (2024) - 1080p.strm", "https://example/a")
        _write(root_b / "片B (2024)/片B (2024) - 1080p.strm", "https://example/b")

        self.store.heartbeat("worker", status=WORKER_STATUS_RUNNING)
        cfg_a = copy.deepcopy(self.pl.cfg)
        cfg_a["plugins"]["local_library"] = {
            **settings.DEFAULTS, "enabled": True, "roots": [{"path": str(root_a), "type": "movie"}],
        }
        self.configure(cfg_a)
        plugin = self._local_lib_plugin()

        # 在 A 下提交异步全量扫描（seq=1，未领取）
        with self.pl.scope():
            enq = await plugin.scan({"force": True})
        seq_a = enq["request_seq"]
        self.assertTrue(enq["queued"])

        # 保存新配置 B（不点击扫描）→ 权威配置切换应立即把 A 的 pending 置为 superseded
        cfg_b = copy.deepcopy(cfg_a)
        cfg_b["plugins"]["local_library"] = {
            **settings.DEFAULTS, "enabled": True, "roots": [{"path": str(root_b), "type": "movie"}],
        }
        await self.service.save_config(cfg_b)
        with self.pl.scope():
            st_b = plugin.status({"request_seq": seq_a})
        self.assertEqual(st_b["request_state"], "superseded")
        self.assertFalse(st_b["scan_pending"])

        # Worker 在 B 下正常周期扫描
        with self.pl.scope():
            plugin._next_tick_at = 0.0
            await plugin.tick()
            self.assertEqual(plugin.status({})["stats"]["works"], 1)

        # 再切回 A 并先建普通增量索引，验证旧 force 绝不会被补执行
        await self.service.save_config(cfg_a)
        seen_forces: list[bool] = []
        real_scan = scanner.scan_library

        def spy_scan(*args, **kwargs):
            seen_forces.append(bool(kwargs.get("force", False)))
            return real_scan(*args, **kwargs)

        with patch("reelay.plugins.local_library.scanner.scan_library", side_effect=spy_scan), self.pl.scope():
            plugin._next_tick_at = 0.0
            await plugin.tick()
        self.assertEqual(seen_forces, [False])

    async def test_b6_atomic_single_snapshot_prevents_cross_generation_split_read_send(self):
        """阻断 #6: 第 1 次读取为不可用代（应 ASK）、第 2 次为恢复代（skip_all，应 SKIP）；单次复核必须取同一快照，绝不拼装放行发送。"""
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["local_library"] = {**settings.DEFAULTS, "enabled": True, "roots": [{"path": str(self.root), "type": "movie"}]}
        cfg["plugins"]["organizer"] = {"enabled": False}
        self.configure(cfg)
        plugin = self._local_lib_plugin()
        w_m = works.identity("跨代影", 2024, 97006, kind="movie")

        gen_calls = {"n": 0}

        def flip_snapshot():
            gen_calls["n"] += 1
            if gen_calls["n"] == 1:
                return {
                    "plugin": "local_library", "unavailable": True, "complete": False,
                    "version": "g1", "scanned_at": 1.0, "series": [], "movies": [], "groups": [],
                    "policy": {"dedup_episodes": True, "movie_policy": "skip_all", "upgrade_better_quality": False, "merge_into_library": True},
                }
            return {
                "plugin": "local_library", "unavailable": False, "complete": True,
                "version": "g2", "scanned_at": 2.0, "series": [],
                "movies": [{"name": "跨代影", "work": w_m, "best_rank": 4, "resolution": "2160p"}],
                "groups": [],
                "policy": {"dedup_episodes": True, "movie_policy": "skip_all", "upgrade_better_quality": False, "merge_into_library": True},
            }

        ctx = self._movie_ctx("跨代影", 97006, resolution="720p", share_code="b6_sc")
        ctx.state = TaskState.QUEUED
        self.pl.stamp_config(ctx)
        self.store.save_task(ctx)
        saves: list[str] = []

        class RecordingStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [{"id": "1", "name": "跨代影.720p.mkv", "size": 4096}], "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {"landed": [], "storage_verified": True, "verified": True}
            async def discard(self, task_ctx): return None

        with patch.object(plugin, "snapshot", side_effect=flip_snapshot), \
             patch.dict(self.pl.reg.providers["storage"], {"p115": RecordingStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
        self.assertEqual(saves, [])
        self.assertEqual(gen_calls["n"], 1)  # 一次复核只读一次快照
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)

    async def test_b8_lost_cache_preserves_readable_index_and_stale_worker_reload_never_supersedes_newer_web_request(self):
        """阻断 #8: (a) 仅缓存丢失+挂载空目录时仍触发掉盘保护，不发布 works=0/complete=True；(b) 延迟的旧 Worker B 回调绝不取消 Web 新配置 C 的全量请求。"""
        from reelay.core.config import load_config
        from reelay.core.health import WORKER_STATUS_RUNNING
        from reelay.core.pipeline import Pipeline
        from reelay.core.registry import discover
        from reelay.core.service import ManagementService
        from reelay.core.store import Store
        from reelay.plugins import local_library as ll_mod

        # --- (a) 删除 cache.<ver>.json 且清空挂载目录 → 保留仍可读的非空索引（works=1, complete=False） ---
        root_a = self.root / "B8A"
        mov_dir = root_a / "珍藏片 (2024)"
        _write(mov_dir / "movie.nfo", _movie_nfo("珍藏片", 97008, 2024))
        _write(mov_dir / "珍藏片 (2024) - 1080p.strm", "https://example/keep")
        plugin, meta1 = await self._setup_roots([{"path": str(root_a), "type": "movie"}])
        self.assertEqual(meta1["stats"]["works"], 1)
        self.assertTrue(meta1["stats"]["complete"])

        # 只删除同代缓存文件（保留 index 文件），并模拟挂载点呈现空目录，由 Worker 扫描执行
        ll_mod._cache_gen_path(self.pl.services.data_dir(), meta1["version"]).unlink()
        shutil.rmtree(mov_dir)
        with self.pl.scope():
            await plugin.scan({"force": False})
            await plugin.tick()
            meta2 = self.pl.services.state("local_library").get("meta")
        self.assertEqual(meta2["stats"]["works"], 1)
        self.assertFalse(meta2["stats"]["complete"])
        self.assertTrue(meta2["stats"]["roots"][0]["preserved"])

        # --- (b) 两个独立 Pipeline + SQLite 连接：Worker 延迟 apply(B) 绝不把 Web 新保存 C 的 pending 请求标 superseded ---
        root_b = self.root / "B8_B"
        root_c = self.root / "B8_C"
        _write(root_b / "片B (2024)/片B (2024) - 1080p.strm", "https://example/b")
        _write(root_c / "片C (2024)/片C (2024) - 1080p.strm", "https://example/c")

        db_file = self.root / "dual.db"
        cfg_file = self.root / "dual_config.yaml"
        base_cfg = copy.deepcopy(self.pl.cfg)
        base_cfg["plugins"]["local_library"] = {
            **settings.DEFAULTS, "enabled": True, "roots": [{"path": str(root_a), "type": "movie"}],
        }

        store_web = Store(db_file)
        store_worker = Store(db_file)
        self.addCleanup(store_web.close)
        self.addCleanup(store_worker.close)
        store_web.heartbeat("worker", status=WORKER_STATUS_RUNNING)

        pl_web = Pipeline(discover(), store_web, base_cfg)
        pl_web.config_path = cfg_file
        pl_worker = Pipeline(discover(), store_worker, base_cfg)
        pl_worker.config_path = cfg_file
        svc_web = ManagementService(store_web, pl_web, config_path=str(cfg_file))
        plugin_web = pl_web.reg.action("local_library", "scan").__self__
        plugin_worker = pl_worker.reg.action("local_library", "scan").__self__

        # 1) Web 先保存配置 B，Worker 读到 B 但尚未 apply
        cfg_b = copy.deepcopy(base_cfg)
        cfg_b["plugins"]["local_library"]["roots"] = [{"path": str(root_b), "type": "movie"}]
        await svc_web.save_config(cfg_b)
        loaded_b = load_config(cfg_file)
        seq_b = int((store_web.active_config_state() or {}).get("seq") or 0)

        # 2) Web 保存更新的配置 C，并入队 C 的全量扫描请求
        cfg_c = copy.deepcopy(base_cfg)
        cfg_c["plugins"]["local_library"]["roots"] = [{"path": str(root_c), "type": "movie"}]
        await svc_web.save_config(cfg_c)
        with pl_web.scope():
            enq_c = await plugin_web.scan({"force": True})
        seq_c = enq_c["request_seq"]
        self.assertTrue(enq_c["queued"])

        # 3) 延迟到达的 Worker 才应用过时的 B（以及即使直接触发旧序号回调）→ 绝不能把 C 的 pending 标为 superseded
        pl_worker.apply_config(loaded_b)
        with pl_worker.scope():
            plugin_worker.on_config_changed(loaded_b, config_seq=seq_b)
        with pl_web.scope():
            st_c = plugin_web.status({"request_seq": seq_c})
        self.assertEqual(st_c["request_state"], "pending")
        self.assertTrue(st_c["scan_pending"])


if __name__ == "__main__":
    unittest.main()
