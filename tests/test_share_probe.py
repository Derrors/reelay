"""分享检查插件：转存前确认分享可用、读出季集。"""
from __future__ import annotations

import asyncio
import threading
import time
import types
import unittest
from unittest.mock import patch
from typing import Any, ClassVar

from reelay.core import runtime
from reelay.core.contracts import Decision, ParsedResource, TaskState
from reelay.core.registry import Registry, discover
from reelay.core.service import ConflictError
from reelay.providers.decision import LLMDecision, SubscriptionDecision

from tests.fakes import FakeAI, PipelineCase, ServiceCase, message, tv_ctx


class FakeShareFS:
    def __init__(self, tree=None, error=None):
        self.tree, self.error, self.calls = tree or {}, error, 0

    def iterdir(self, cid):
        self.calls += 1
        if self.error:
            raise self.error
        return self.tree[cid]


def share_file(name, size=100):
    return {"id": name, "name": name, "size": size, "is_directory": False}


def share_dir(cid):
    return {"id": cid, "name": f"目录{cid}", "is_directory": True}


class TestShareProbe(PipelineCase):
    """消息没写集数的剧集：识别后只读列出分享，补出实际的季与集，提前标出失效与多季。"""

    def setUp(self):
        super().setUp()
        self.parsed = ParsedResource(is_media=True, title="剧", year=2026, media_type="tv", share_code="abc")

    def test_describe_share_reads_season_episodes_and_size(self):
        from reelay.providers.storage.selection import describe_share
        fs = FakeShareFS({0: [share_dir(1), share_file("说明.txt")],
                          1: [share_file(f"Show.S01E{ep:02d}.2160p.mkv", 1024 ** 3) for ep in range(1, 11)]})
        result = describe_share(fs, self.parsed)
        self.assertEqual((result["status"], result["season"], result["episodes"], result["videos"], result["size"]),
                         ("ok", 1, list(range(1, 11)), 10, 10 * 1024 ** 3))
        self.assertEqual(self.parsed.episodes, [])  # 不改识别结果

    def test_describe_share_flags_problems_before_approval(self):
        from reelay.providers.storage.selection import describe_share
        multi = FakeShareFS({0: [share_dir(1), share_dir(2)], 1: [share_file("A.S01E01.mkv")], 2: [share_file("A.S02E01.mkv")]})
        result = describe_share(multi, self.parsed)  # 跨多季按季转存，不再转人工
        self.assertEqual((result["status"], result["season"], result["pairs"]), ("ok", None, [[1, 1], [2, 1]]))
        bare = FakeShareFS({0: [share_file("A.S01E01.mkv"), share_file("A.S02E01.mkv"), share_file("A.E03.mkv")]})
        self.assertEqual(describe_share(bare, self.parsed)["status"], "issue")
        self.assertIn("不带季号", describe_share(bare, self.parsed)["note"])
        gone = describe_share(FakeShareFS(error=OSError(5, {"state": False, "error": "访问码错误"})), self.parsed)
        self.assertEqual(gone["status"], "unavailable")
        self.assertIn("访问码错误", gone["note"])
        with self.assertRaises(ConnectionError):  # 临时错误交给调用方稍后重试
            describe_share(FakeShareFS(error=ConnectionError("timeout")), self.parsed)
        huge = FakeShareFS({0: [share_dir(i) for i in range(1, 40)], **{i: [share_dir(100 + i)] for i in range(1, 40)}})
        self.assertEqual(describe_share(huge, self.parsed, max_dirs=5)["status"], "incomplete")
        self.assertEqual(huge.calls, 5)

    def storage_scope(self, inspect, name="p115"):
        """分享读取经存储 Provider：换成一个只读查询由 inspect(parsed, read) 决定的默认存储。"""
        storage = types.SimpleNamespace(name=name, ready=lambda: True,
                                        inspect_share=lambda parsed, *, describe: inspect(parsed, describe))
        registry = Registry()
        registry.add_provider("storage", storage)
        return runtime.scope({"defaults": {"storage": name}}, runtime.Services(self.store, lambda: [], registry))

    async def test_reads_through_the_tasks_storage_not_a_fixed_name(self):
        """第三方存储的链接在 parsed.links 里（没有 115 分享码，也没有电驴链接）：同样在线程里读取、
        按是否缺集数决定列不列季集、受并发上限约束，出错只记下状态，不按「没有分享码」误当电驴链接。"""
        from reelay.plugins import share_probe
        calls = []

        def inspect(parsed, read):
            calls.append((read, threading.current_thread() is not threading.main_thread()))
            if parsed.media_type == "movie":
                raise ConnectionError("timeout")
            return {"status": "available"}

        hook = share_probe.ShareProbe()
        hook._slots = asyncio.Semaphore(1)
        await hook._slots.acquire()  # 并发名额被占满：第三方存储的读取也要排队
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="剧", media_type="tv",
                                    links={"other_drive": {"code": "x1", "url": "https://other.example/s/x1"}})
        with self.storage_scope(inspect, name="other_drive"):
            probe = asyncio.create_task(hook.run(ctx))
            await asyncio.sleep(0.05)
            self.assertEqual((calls, probe.done()), ([], False))
            hook._slots.release()
            await probe
            movie = message(msg_id="2")
            movie.parsed = ParsedResource(**{**ctx.parsed.__dict__, "media_type": "movie"})
            await hook.run(movie)
        self.assertEqual(calls, [(True, True), (False, True)])  # 在线程里读；电影只查状态，不列季集
        self.assertEqual(ctx.meta["share"]["status"], "available")
        self.assertEqual(movie.meta["share"]["status"], "error")  # 读取出错：记下状态，下次启动重读

    async def test_correction_that_changes_what_to_read_is_reread(self):
        """修正识别把电影改成剧集（或改了季）后，只查过状态的结果不能沿用 12 小时：补读时列出分享读季集。"""
        from reelay.plugins import share_probe
        reads = []

        def inspect(parsed, read):
            reads.append(read)
            return {"status": "ok", "videos": 2, "season": 1, "episodes": [1, 2], "pairs": [[1, 1], [1, 2]]} \
                if read else {"status": "available"}

        hook = share_probe.ShareProbe()
        ctx = message()
        ctx.parsed = ParsedResource(**{**self.parsed.__dict__, "media_type": "movie"})
        ctx.state = TaskState.PENDING_APPROVAL
        with self.storage_scope(inspect):
            await hook.run(ctx)
            self.assertFalse(hook.needs_refresh(ctx))
            ctx.parsed.media_type = "tv"  # 修正识别：其实是剧集，消息没写集数
            self.assertTrue(hook.needs_refresh(ctx))
            await hook.run(ctx)
            self.assertEqual((ctx.meta["share"]["status"], ctx.meta["share"]["episodes"]), ("ok", [1, 2]))
            self.assertFalse(hook.needs_refresh(ctx))
            ctx.parsed.season = 2  # 改了季：分享里按季选集，要重读
            self.assertTrue(hook.needs_refresh(ctx))
        self.assertEqual(reads, [False, True])

    async def probe(self, ctx, describe):
        from reelay.plugins import share_probe
        hook = share_probe.ShareProbe()

        def inspect(parsed, read):
            return describe(parsed) if read else {"status": "available"}

        with self.storage_scope(inspect):
            self.assertTrue(await hook.run(ctx))
            return hook.needs_refresh(ctx)

    async def test_backlog_is_read_concurrently_up_to_the_limit(self):
        """停机后补拉的一批消息：同时读几个分享（请求频率由存储 Provider 限流），不再逐条排队、每条再等几秒。"""
        from reelay.plugins import share_probe
        hook = share_probe.ShareProbe()
        running, peak, release = [0], [0], threading.Event()
        lock = threading.Lock()

        def inspect(parsed, read):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            release.wait(2)
            with lock:
                running[0] -= 1
            return {"status": "available"}

        contexts = []
        for i in range(share_probe.PROBE_CONCURRENCY * 2):
            ctx = message(msg_id=str(i))
            ctx.parsed = ParsedResource(**{**self.parsed.__dict__, "episodes": [1]})
            contexts.append(ctx)
        with self.storage_scope(inspect):
            probes = asyncio.gather(*(hook.run(ctx) for ctx in contexts))

            async def saturated():
                while peak[0] < share_probe.PROBE_CONCURRENCY:
                    await asyncio.sleep(0.005)
            await asyncio.wait_for(saturated(), 2)  # 有时限：读取没有进线程或被串行化时失败而不是挂住
            await asyncio.sleep(0.05)
            self.assertEqual(peak[0], share_probe.PROBE_CONCURRENCY)  # 同时读取的分享数有上限
            release.set()
            started = time.monotonic()
            await asyncio.wait_for(probes, 2)
        self.assertLess(time.monotonic() - started, 1)  # 没有固定的间隔等待
        self.assertEqual({ctx.meta["share"]["status"] for ctx in contexts}, {"available"})

    async def test_hook_only_reads_series_without_episodes(self):
        calls = []

        def describe(parsed):
            calls.append(parsed.title)
            return {"status": "ok", "videos": 10, "size": 71 * 1024 ** 3, "season": 1, "episodes": list(range(1, 11))}

        ctx = message()
        ctx.parsed = self.parsed
        await self.probe(ctx, describe)
        self.assertEqual((ctx.meta["share"]["episodes"], ctx.meta["share"]["size_text"]), (list(range(1, 11)), "71.0 GB"))
        self.assertTrue(any("读取分享：10 个视频" in line for line in ctx.trail))
        for change in ({"episodes": [3]}, {"media_type": "movie"}):  # 只查分享状态，不列季集
            other = message()
            other.parsed = ParsedResource(**{**self.parsed.__dict__, **change})
            await self.probe(other, describe)
            self.assertEqual(other.meta["share"]["status"], "available")
        other = message()
        other.parsed = ParsedResource(**{**self.parsed.__dict__, "share_code": None})
        await self.probe(other, describe)
        self.assertNotIn("share", other.meta)
        self.assertEqual(calls, ["剧"])

    async def test_ed2k_hook_records_movie_and_series_metadata_without_115(self):
        from reelay.core.parse_rules import parse_ed2k
        from reelay.plugins.share_probe import PROBE_VERSION, ShareProbe
        from reelay.providers.storage import P115Storage

        # 只提供凭证就绪标志，不提供客户端：电驴探测不应访问 115。
        storage = P115Storage(auth=types.SimpleNamespace(has_cookie=True))
        registry = Registry()
        registry.add_provider("storage", storage)
        cases = [
            ("movie", ["Film.2026.WEB-DL.1080p.mkv"], None, [], [], "读取电驴链接：1 个视频 1.0 GB"),
            ("tv", ["Show.S01E01.mkv"], 1, [1], [[1, 1]], "读取电驴链接：1 个视频 1.0 GB，S01 E01"),
            ("tv", ["Show.S01E01.mkv", "Show.S02E01.mkv"], None, [1], [[1, 1], [2, 1]],
             "读取电驴链接：2 个视频 2.0 GB，S01–S02 共 2 集"),
        ]
        with runtime.scope({"defaults": {"storage": "p115"}}, runtime.Services(self.store, lambda: [], registry)):
            for media_type, names, season, episodes, pairs, summary in cases:
                with self.subTest(media_type=media_type, names=names):
                    links = " ".join(f"ed2k://|file|{name}|1073741824|{i:032x}|/" for i, name in enumerate(names, 1))
                    ctx = message(links, urls=())
                    ctx.parsed = ParsedResource(is_media=True, media_type=media_type, ed2k=parse_ed2k(links, []))
                    ctx.state = TaskState.PENDING_APPROVAL
                    hook = ShareProbe()
                    self.assertTrue(hook.needs_refresh(ctx))
                    self.assertTrue(await hook.run(ctx))
                    share = ctx.meta["share"]
                    self.assertEqual((share["status"], share["kind"], share["videos"], share["size"]),
                                     ("ok", "ed2k", len(names), len(names) * 1024 ** 3))
                    self.assertEqual((share["season"], share["episodes"], share["pairs"]), (season, episodes, pairs))
                    self.assertEqual(share["version"], PROBE_VERSION)
                    self.assertGreater(share["probed_at"], 0)
                    self.assertFalse(hook.needs_refresh(ctx))
                    self.assertEqual(ctx.trail[-1].split(" ", 2)[2], summary)
                    self.assertEqual((ctx.parsed.season, ctx.parsed.episodes), (None, []))

    def test_movie_summary_omits_empty_episode_suffix(self):
        from reelay.plugins.share_probe import ShareProbe
        result = {"status": "ok", "videos": 1, "season": None, "episodes": [], "pairs": []}
        self.assertEqual(ShareProbe._summary(result), "读取分享：1 个视频")
        self.assertEqual(ShareProbe._summary({**result, "kind": "ed2k", "size_text": "2.0 GB"}),
                         "读取电驴链接：1 个视频 2.0 GB")

    async def test_read_errors_are_retried_on_next_startup(self):
        def describe(parsed):
            raise ConnectionError("timeout")

        ctx = message()
        ctx.parsed, ctx.state = self.parsed, TaskState.PENDING_APPROVAL
        self.assertTrue(await self.probe(ctx, describe))  # needs_refresh
        self.assertEqual(ctx.meta["share"]["status"], "error")

    async def test_inbox_shows_episodes_and_size_read_from_share(self):
        from reelay.core.service import ManagementService
        ctx = message()
        ctx.parsed, ctx.state = self.parsed, TaskState.PENDING_APPROVAL
        ctx.ns("share").update(status="ok", videos=10, season=1, episodes=list(range(1, 11)), size_text="71.1 GB")
        self.store.save_task(ctx)
        service = ManagementService(self.store, self.pipeline(), config_path=str(self.root / "c.yaml"))
        item = service.inbox()["items"][0]
        self.assertEqual((item["season"], item["episodes"], item["size"]), (1, list(range(1, 11)), "71.1 GB"))
        self.assertEqual(item["share"], {"status": "ok", "note": None, "videos": 10, "from_share": True})

    async def test_multi_season_pairs_reach_inbox_task_list_and_library(self):
        from reelay.core.service import ManagementService
        pending = message(msg_id="1")
        pending.parsed, pending.state = self.parsed, TaskState.PENDING_APPROVAL
        pending.ns("share").update(status="ok", videos=4, season=None, episodes=[1, 2],
                                   pairs=[[1, 1], [1, 2], [2, 1], [2, 2]])
        self.store.save_task(pending)
        single = message(msg_id="2")
        single.parsed = ParsedResource(is_media=True, title="单季", media_type="tv", season=1, episodes=[3], share_code="x")
        single.state = TaskState.PENDING_APPROVAL
        self.store.save_task(single)
        service = ManagementService(self.store, self.pipeline(), config_path=str(self.root / "c.yaml"))
        inbox = {i["title"]: i for i in service.inbox()["items"]}
        self.assertEqual(inbox["剧"]["episode_pairs"], [[1, 1], [1, 2], [2, 1], [2, 2]])
        self.assertIsNone(inbox["单季"]["episode_pairs"])

        done = message(msg_id="3")
        done.parsed = ParsedResource(is_media=True, title="剧", media_type="tv", episodes=[1, 2], share_code="d")
        done.state = TaskState.DONE
        done.ns("storage")["manifest"] = {"pairs": [[1, 1], [1, 2], [2, 1], [2, 2]]}
        self.store.save_task(done)
        rows = {r["task_id"]: r for r in service.list_tasks()}
        self.assertEqual(rows[done.task_id]["episode_pairs"], [[1, 1], [1, 2], [2, 1], [2, 2]])
        self.assertIsNone(rows[single.task_id]["episode_pairs"])

    async def test_pending_tasks_are_read_once_at_startup(self):
        from reelay.plugins import share_probe
        ctx = message()
        ctx.parsed, ctx.state = self.parsed, TaskState.PENDING_APPROVAL
        self.store.save_task(ctx)
        pipeline = self.pipeline(registry=discover())

        def gone(self, parsed, *, describe):
            return {"status": "unavailable", "note": "分享无法访问：访问码错误"}

        with patch("reelay.providers.storage.P115Storage.ready", lambda self: True), \
                patch("reelay.providers.storage.P115Storage.inspect_share", gone):
            self.assertEqual(await pipeline.refresh_metadata(), 1)
            self.assertEqual(await pipeline.refresh_metadata(), 0)
            stored = self.store.get_task(ctx.task_id)
            self.assertEqual(stored.meta["share"]["status"], "unavailable")
            stored.meta["share"]["version"] = share_probe.PROBE_VERSION - 1  # 按旧规则读取的结果在启动时重读
            self.store.save_task(stored)
            self.assertEqual(await pipeline.refresh_metadata(), 1)

    async def test_share_status_is_checked_before_listing_and_rechecked_when_old(self):
        from reelay.plugins import share_probe
        snaps = {"gone": {"state": True, "data": {"shareinfo": {"share_state": 7, "forbid_reason": "链接已过期"}}},
                 "late": {"state": True, "data": {"shareinfo": {"share_state": 1, "expire_time": 1}}},
                 "ok": {"state": True, "data": {"shareinfo": {"share_state": 1, "expire_time": 0}}}}
        client = types.SimpleNamespace(share_snap=lambda payload: snaps[payload["share_code"]])
        listed = []
        from reelay.providers.storage import P115Storage
        storage = P115Storage(auth=types.SimpleNamespace(cookie_client=lambda: client))
        with patch("reelay.providers.storage.p115.describe_share",
                   lambda fs, parsed: listed.append(parsed) or {"status": "ok"}), \
                patch("reelay.providers.storage.p115.P115Share", lambda *a: None):
            for code, read in (("gone", True), ("late", False)):
                parsed = ParsedResource(**{**self.parsed.__dict__, "share_code": code})
                self.assertEqual(storage.inspect_share(parsed, describe=read),
                                 {"status": "unavailable", "note": "分享无法访问：链接已过期"})
            ok = ParsedResource(**{**self.parsed.__dict__, "share_code": "ok"})
            self.assertEqual(storage.inspect_share(ok, describe=False), {"status": "available"})
            self.assertEqual(listed, [])  # 不可用的分享不再列目录；不需要季集的只查状态
            self.assertEqual(storage.inspect_share(ok, describe=True), {"status": "ok"})
        hook = share_probe.ShareProbe()
        ctx = message()
        ctx.parsed, ctx.state = ParsedResource(**{**self.parsed.__dict__, "episodes": [3]}), TaskState.PENDING_APPROVAL
        with self.storage_scope(lambda parsed, read: {"status": "available"}):
            await hook.run(ctx)
            self.assertFalse(hook.needs_refresh(ctx))
            ctx.ns("share")["probed_at"] = time.time() - share_probe.CHECK_TTL - 1  # 分享会过期：太久没查就重查
            self.assertTrue(hook.needs_refresh(ctx))
            ctx.ns("share").update(status="unavailable")  # 已确认失效的不再查
            self.assertFalse(hook.needs_refresh(ctx))


class TestShareCheck(unittest.TestCase):
    def test_one_request_returns_status_and_root_files(self):
        from reelay.providers.storage.drive import share_check
        snaps = []
        client = types.SimpleNamespace(share_snap=lambda payload: snaps.append(payload) or {
            "state": True, "data": {"shareinfo": {"forbid_reason": ""},
                                     "list": [{"n": "Movie.2026.2160p.WEB-DL.mkv", "s": 5, "vdi": 5}, {"n": "Movie.2026.nfo"}, {}]}})
        self.assertEqual(share_check(client, "abc", None),
                         (None, [{"name": "Movie.2026.2160p.WEB-DL.mkv", "size": 5, "vdi": 5},
                                 {"name": "Movie.2026.nfo", "size": None, "vdi": None}], True))
        self.assertEqual(len(snaps), 1)
        gone = types.SimpleNamespace(share_snap=lambda payload: {"state": True, "data": {"shareinfo": {"forbid_reason": "已取消"}}})
        self.assertEqual(share_check(gone, "abc", None), ("已取消", [], False))

    def test_root_videos_fill_resolution_source_and_size(self):
        """文件名没写分辨率时用 115 识别的清晰度（vdi 5 = 2160p、4 = 1080p，别的值不认）；片源按文件名。"""
        from reelay.providers.storage.selection import share_root_facts
        plain = [{"name": f"在你灿烂的季节(2026) - S01E0{i} - 第 {i} 集.mkv", "size": 2 * 1024 ** 3, "vdi": 4}
                 for i in (7, 8)]
        self.assertEqual(share_root_facts([*plain, {"name": "封面.jpg", "size": 1, "vdi": None}], True),
                         {"resolution": "1080p", "root": {"videos": 2, "size": 4 * 1024 ** 3}})
        named = [{"name": "Show.S01E01.2160p.WEB-DL.H265.mkv", "size": 1, "vdi": 4}]
        self.assertEqual(share_root_facts(named, False),  # 根目录没列全：不记总大小
                         {"resolution": "2160p", "release": {"source": "web-dl", "codec": "h265"}})
        self.assertEqual(share_root_facts([{"name": "a.mkv", "size": 1, "vdi": 2}], True),
                         {"root": {"videos": 1, "size": 1}})
        self.assertEqual(share_root_facts([{"name": "第一季", "size": None, "vdi": None}], True), {})


class TestMultiSeasonAndShareProbe(ServiceCase):
    """与「跨多季的合集按季转存」「消息没写集数时读取分享」配合：订阅放行、建议、推荐版本与「追这部剧」。"""
    SUBSCRIPTIONS: ClassVar[list[dict[str, Any]]] = [{"title": "剧", "season": 2, "tmdbid": 100}]

    def probed(self, pairs, msg_id="1", status="ok", **fields):
        """消息没写季集、由 share_probe 读出（季, 集）的剧集。"""
        ctx = tv_ctx(msg_id=msg_id, season=None, episodes=(), **fields)
        seasons = {s for s, _ in pairs}
        ctx.meta["share"] = {"status": status, "season": seasons.pop() if len(seasons) == 1 else None,
                             "episodes": sorted({e for _, e in pairs}), "pairs": [list(p) for p in pairs]}
        return ctx

    def stored(self, pairs, msg_id="s", title="剧"):
        ctx = tv_ctx(msg_id=msg_id, title=title, season=None, episodes=sorted({e for _, e in pairs}))
        ctx.save_dir_cid, ctx.result = "2", {"storage_verified": True}
        ctx.ns("storage").update(provider="p115", manifest={"pairs": [list(p) for p in pairs]}, identity={
            "cid": "2", "share_code": f"s{msg_id}", "title": title, "season": None,
            "episodes": sorted({e for _, e in pairs}), "pairs": [list(p) for p in pairs]})
        ctx.state = TaskState.STORED
        self.store.save_task(ctx)
        self.store.finish_transfer(ctx)
        ctx.state = TaskState.DONE
        self.store.save_task(ctx)

    async def decide(self, ctx, provider=None):
        with self.pl.scope(self.pl.cfg):
            return await (provider or SubscriptionDecision()).decide(ctx)

    async def test_subscription_uses_the_share_season_and_pins_it(self):
        ctx = self.probed([(2, 1), (2, 2)])
        self.assertEqual(await self.decide(ctx), Decision.SAVE)
        self.assertEqual(ctx.parsed.season, 2)  # 转存时只取订阅的这一季
        self.assertTrue(any("记为第 2 季" in line for line in ctx.trail))

    async def test_multi_season_packs_and_unknown_seasons_are_not_released(self):
        multi = self.probed([(1, 1), (2, 1)])
        self.assertEqual(await self.decide(multi), Decision.ASK)
        self.assertIsNone(multi.parsed.season)
        self.assertTrue(any("跨多季（S01–S02 共 2 集）" in line for line in multi.trail))
        unknown = self.probed([(2, 1)], status="error")  # 读取分享出错：不知道是哪一季
        self.assertEqual(await self.decide(unknown), Decision.ASK)
        self.assertTrue(any("无法确认只涉及第 2 季" in line for line in unknown.trail))
        # 只写了集数的消息按第 1 季，与订阅的第 2 季不符
        self.assertEqual(await self.decide(tv_ctx(season=None, episodes=(3,))), Decision.ASK)

    async def test_preferences_veto_withdraws_the_pinned_season(self):
        provider = LLMDecision()
        provider._client = FakeAI({"decision": "skip", "reason": "不要"})
        ctx = self.probed([(2, 1)])
        ctx.source_rule["preferences"] = "只要 4K"
        self.assertEqual(await self.decide(ctx, provider), Decision.SKIP)
        self.assertIsNone(ctx.parsed.season)
        self.assertNotIn("subscription", ctx.meta)
        # 重新判断时不沿用上次的放行记录（否则会误撤回识别出的季号）
        stale = tv_ctx(season=3, episodes=(1,))
        stale.meta["subscription"] = {"pinned": True}
        self.assertEqual(await self.decide(stale, LLMDecision()), Decision.ASK)
        self.assertEqual(stale.parsed.season, 3)

    async def test_advice_and_versions_follow_share_pairs(self):
        self.stored([(1, 1), (1, 2)])
        first = self.probed([(1, 1), (1, 2), (2, 1)], msg_id="1")
        second = self.probed([(1, 1), (1, 2), (2, 1)], msg_id="2", resolution="2160p")
        other = self.probed([(1, 1), (1, 2)], msg_id="3")
        for ctx in (first, second, other):
            ctx.state = TaskState.PENDING_APPROVAL
            self.store.save_task(ctx)
        items = {item["task_id"]: item for item in self.service.inbox()["items"]}
        self.assertEqual(items[second.task_id]["version"]["count"], 2)  # 同样的季集才算同一内容的不同版本
        self.assertIsNone(items[other.task_id]["version"])
        self.assertEqual(items[second.task_id]["advice"]["text"],
                         "已入库 S01 E01-E02；这是 S02 E01（2160p）；同一集 2 个版本中最符合偏好；在你的订阅里")
        self.assertEqual(items[first.task_id]["advice"]["action"], "reject")
        self.assertEqual(items[other.task_id]["advice"]["action"], "reject")  # 分享里的集都已入库
        self.assertTrue(items[second.task_id]["subscribed"])  # 涉及的第 2 季在订阅里

    async def test_follow_this_show_uses_the_share_season(self):
        single = self.probed([(3, 1)], msg_id="1", tmdbid=7)
        multi = self.probed([(1, 1), (2, 1)], msg_id="2", tmdbid=8)
        for ctx in (single, multi):
            ctx.state = TaskState.PENDING_APPROVAL
            self.store.save_task(ctx)
        result = await self.service.subscribe_from_task(single.task_id)
        self.assertEqual((result["subscription"]["season"], result["pending"]), (3, [single.task_id]))
        with self.assertRaises(ConflictError):
            await self.service.subscribe_from_task(multi.task_id)

    def test_library_groups_multi_season_packs_by_season(self):
        self.stored([(1, 1), (1, 2), (2, 1)])
        item = self.service.library_query()["items"][0]
        self.assertEqual(item["seasons"], {"1": [1, 2], "2": [1]})


class TestBareLinkShareProbe(PipelineCase):
    async def test_bare_115_share_backfills_title_from_files_and_root_folder_and_enriches_tmdb(self):
        from reelay.core import secret_store, tmdb
        from reelay.plugins.share_probe import ShareProbe
        from reelay.plugins.tmdb_enrich import TmdbEnrich

        # 场景 1：视频名为 S01E01.mkv（不含片名），根目录名为「漫长的季节.2023」→ 组合补全片名/年份/季集并触发 TMDB
        calls = []

        def inspect(parsed, describe):
            calls.append(describe)
            return {
                "status": "ok",
                "videos": 2,
                "size": 2 << 30,
                "season": 1,
                "episodes": [1, 2],
                "pairs": [[1, 1], [1, 2]],
                "files": ["S01E01.2160p.WEB-DL.mkv", "S01E02.2160p.WEB-DL.mkv"],
                "root_name": "漫长的季节.2023",
            }

        storage = types.SimpleNamespace(name="p115", ready=lambda: True, inspect_share=inspect)
        registry = Registry()
        registry.add_provider("storage", storage)
        registry.add_hook(TmdbEnrich())
        hit = {"id": 224372, "name": "漫长的季节", "first_air_date": "2023-04-22",
               "genre_ids": [18, 9648], "origin_country": ["CN"], "poster_path": "/season.jpg",
               "_kind": "tv", "_score": 1.0}

        ctx = message("https://115cdn.com/s/swbare777?password=abcd",
                      urls=("https://115cdn.com/s/swbare777?password=abcd",), source="manual")
        ctx.parsed = ParsedResource(is_media=True, title=None, share_code="swbare777", receive_code="abcd")
        ctx.state = TaskState.PARSED

        with secret_store.override(tmdb_api_key="test-tmdb-key"), \
                patch.object(tmdb, "best_match", lambda kind, title, year, **kw: (
                    (hit, [hit]) if kind == "tv" and "漫长的季节" in title else (None, [])
                )), \
                patch.object(tmdb, "details", lambda *a, **kw: {}), \
                runtime.scope({"defaults": {"storage": "p115"}}, runtime.Services(self.store, lambda: [], registry)):
            self.assertTrue(await ShareProbe().run(ctx))

        self.assertEqual(calls, [True])
        self.assertEqual(ctx.parsed.title, "漫长的季节")
        self.assertEqual(ctx.parsed.year, 2023)
        self.assertEqual(ctx.parsed.media_type, "tv")
        self.assertEqual(ctx.parsed.season, 1)
        self.assertEqual(ctx.parsed.episodes, [1, 2])
        self.assertEqual(ctx.parsed.resolution, "2160p")
        self.assertTrue(ctx.meta["tmdb"]["matched"])
        self.assertEqual(ctx.parsed.raw_fields.get("tmdbid"), 224372)
        self.assertEqual(ctx.meta["share"]["basis"], ShareProbe._basis(ctx))
        self.assertNotIn("sample_videos", ctx.meta["share"])
        self.assertNotIn("root_dirs", ctx.meta["share"])

    async def test_p115_inspect_share_attaches_sample_names_for_bare_link_only(self):
        from reelay.providers.storage import p115 as p115_mod
        from reelay.providers.storage.p115 import P115Storage

        root_entries = [
            {"name": "沙丘2.Dune.Part.Two.2024.2160p.WEB-DL.mkv", "size": 20 << 30, "vdi": 5, "is_dir": False},
            {"name": "Subs", "size": None, "vdi": None, "is_dir": True},
        ]
        storage = P115Storage()
        bare = ParsedResource(is_media=True, title=None, share_code="swbare888", receive_code="abcd")
        named = ParsedResource(is_media=True, title="沙丘2", share_code="swbare888", receive_code="abcd")

        with patch.object(storage, "_require_client", return_value=object()), \
                patch.object(p115_mod, "share_check", return_value=(None, root_entries, True)):
            bare_res = storage.inspect_share(bare, describe=False)
            named_res = storage.inspect_share(named, describe=False)

        self.assertEqual(bare_res["sample_videos"], ["沙丘2.Dune.Part.Two.2024.2160p.WEB-DL.mkv"])
        self.assertEqual(bare_res["root_dirs"], ["Subs"])
        self.assertNotIn("sample_videos", named_res)
        self.assertNotIn("root_dirs", named_res)

    async def test_bare_115_share_recovers_from_initial_issue_after_tv_backfill(self):
        from reelay.plugins.share_probe import ShareProbe

        # 第一次因 media_type=None 按电影多文件判 issue，回填为剧集后重查变为 ok
        def inspect(parsed, describe):
            if parsed.media_type != "tv":
                return {
                    "status": "issue",
                    "videos": 2,
                    "note": "电影分享里有多个正片视频",
                    "files": ["繁花.2023.S01E01.1080p.mkv", "繁花.2023.S01E02.1080p.mkv"],
                }
            return {
                "status": "ok",
                "videos": 2,
                "size": 2 << 30,
                "season": 1,
                "episodes": [1, 2],
                "pairs": [[1, 1], [1, 2]],
            }

        storage = types.SimpleNamespace(name="p115", ready=lambda: True, inspect_share=inspect)
        registry = Registry()
        registry.add_provider("storage", storage)
        ctx = message("https://115cdn.com/s/swtv999", urls=("https://115cdn.com/s/swtv999",), source="manual")
        ctx.parsed = ParsedResource(is_media=True, title=None, share_code="swtv999")
        ctx.state = TaskState.PARSED

        with runtime.scope({"defaults": {"storage": "p115"}}, runtime.Services(self.store, lambda: [], registry)):
            self.assertTrue(await ShareProbe().run(ctx))

        self.assertEqual(ctx.parsed.title, "繁花")
        self.assertEqual(ctx.parsed.media_type, "tv")
        self.assertEqual(ctx.meta["share"]["status"], "ok")
        self.assertEqual(ctx.meta["share"]["pairs"], [[1, 1], [1, 2]])

    async def test_describe_strips_temporary_sample_fields_and_no_organizer_import(self):
        import ast
        from pathlib import Path
        from reelay.plugins.share_probe import ShareProbe
        import reelay.plugins.share_probe as sp_mod

        # 确认 share_probe 不再跨插件导入 organizer
        tree = ast.parse(Path(sp_mod.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "organizer" in node.module:
                self.fail(f"share_probe 不应跨插件导入 {node.module}")

        storage = types.SimpleNamespace(
            name="p115",
            ready=lambda: True,
            inspect_share=lambda parsed, describe: {
                "status": "ok",
                "videos": 1,
                "size": 1 << 30,
                "season": 1,
                "episodes": [1],
                "pairs": [[1, 1]],
                "sample_videos": ["Show.S01E01.mkv"],
                "root_dirs": ["Show"],
            },
        )
        registry = Registry()
        registry.add_provider("storage", storage)
        ctx = message("https://115cdn.com/s/swdesc1", urls=("https://115cdn.com/s/swdesc1",))
        ctx.parsed = ParsedResource(is_media=True, title="Show", media_type="tv", share_code="swdesc1")

        with runtime.scope({"defaults": {"storage": "p115"}}, runtime.Services(self.store, lambda: [], registry)):
            described = await ShareProbe().describe(ctx)

        self.assertIsNotNone(described)
        self.assertNotIn("sample_videos", described)
        self.assertNotIn("root_dirs", described)
        self.assertNotIn("sample_videos", ctx.meta["share"])
        self.assertNotIn("root_dirs", ctx.meta["share"])


if __name__ == "__main__":
    unittest.main()
