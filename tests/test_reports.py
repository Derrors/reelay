"""日报与追更：缺集统计、日报内容与叙述、追更提醒。"""
from __future__ import annotations

import unittest
import json
from unittest.mock import patch

from reelay.core import messages, runtime, secret_store, subscriptions, tmdb
from reelay.core.config import normalize_config
from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage
from reelay.core.media import format_episodes
from reelay.core.registry import Registry
from reelay.plugins.daily_report import render
from reelay.plugins.episode_tracker import EpisodeRecorder, EpisodeTracker, missing_episodes, render as tracker_render

from tests.fakes import FakeAI, PipelineCase, SHARE, ServiceCase, bot_for, done_task, message


class TestDailyAndEpisodeTracker(PipelineCase):
    def test_render_skips_quiet_days(self):
        self.assertIsNone(render({"received": 0}, "2026-10-19"))
        text = render({"received": 4, "done_count": 1, "done": [{"title": "剧"}],
                       "received_by_state": {"rejected": 2}, "pending_approval": 3}, "2026-10-19")
        self.assertIn("新收 4 条 · 入库 1 条 · 过滤 2 条", text)
        self.assertIn("📺 剧", text)
        self.assertIn("待审批 3", text)
        done = [{"title": "剧", "media_type": "tv", "pairs": [[1, 9]]}, {"title": "<片>", "media_type": "movie"},
                {"title": "剧", "media_type": "tv", "pairs": [[1, 10]]}, {"title": "片", "media_type": "movie"},
                {"title": "片", "media_type": "movie"}, {"title": "番", "media_type": "anime", "pairs": [[1, 1], [2, 1]]}]
        text = render({"received": 6, "done_count": 6, "done": done}, "2026-10-19", story="《剧》已入库")
        self.assertIn("<blockquote>《剧》已入库</blockquote>", text)
        self.assertIn("📺 剧 · S01 E09-E10\n🎬 &lt;片&gt;\n🎬 片 ×2\n🍥 番 · S01–S02 共 2 集", text)
        self.assertNotIn("待处理", text)

    async def test_daily_event_is_emitted_once_per_day(self):
        registry = Registry()
        tracker = EpisodeTracker()
        registry.add_listener(tracker)
        pipeline = self.pipeline({"save_dirs": {"默认": "1"}, "defaults": {"save_to": "默认"},
                                  "schedule": {"daily_hour": 0}}, registry)
        self.assertTrue(await pipeline.emit_daily())
        self.assertFalse(await pipeline.emit_daily())
        self.assertEqual(self.store._conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        row = self.store._conn.execute("SELECT kind, event, target FROM outbox").fetchone()
        self.assertEqual(tuple(row), ("event", "on_daily", "episode_tracker"))

    def test_missing_episode_rules(self):
        self.assertEqual(missing_episodes({20, 21, 23}, total=None, aired=None, from_first=True), [22])
        self.assertEqual(missing_episodes({20, 21}, total=None, aired=24, from_first=True), [22, 23, 24])
        self.assertEqual(missing_episodes({2, 3}, total=4, aired=None, from_first=False), [1, 4])
        self.assertEqual(format_episodes([1, 2, 3, 5]), "E01-E03、E05")

    async def test_tracker_reports_gaps_through_notice(self):
        registry = Registry()
        recorder, tracker = EpisodeRecorder(), EpisodeTracker()
        registry.add_listener(recorder)
        registry.add_listener(tracker)
        pipeline = self.pipeline(registry=registry)
        for episodes in ([20, 21], [23]):
            ctx = message()
            ctx.parsed = ParsedResource(is_media=True, title="一瓯春", season=1, episodes=episodes, share_code="s")
            ctx.save_dir_cid = "1"
            ctx.result = {"storage_verified": True}
            ctx.ns("storage")["identity"] = {"cid": "1", "share_code": f"s{episodes[0]}", "title": "一瓯春",
                                             "season": 1, "episodes": episodes}
            self.store.save_task(ctx)
            ctx.ns("storage")["provider"] = "p115"
            self.store.finish_transfer(ctx)
            with pipeline.scope(pipeline.cfg):
                await recorder.handle(ctx)
        with pipeline.scope(pipeline.cfg):
            await tracker.handle(message())
        notice = json.loads(self.store._conn.execute(
            "SELECT snapshot FROM outbox WHERE kind='notice'").fetchone()[0])
        self.assertTrue(notice["html"])
        self.assertIn("📺 <b>一瓯春</b> · S01\n缺 E22\n已入库 3 集", notice["text"])

    async def test_finished_season_ends_the_subscription(self):
        import time as _time
        cfg = {"save_dirs": {"默认": "1"}, "defaults": {"save_to": "默认"}}
        pipeline = self.pipeline(cfg)
        for item in ({"title": "一瓯春", "season": 1, "tmdbid": 5}, {"title": "在播剧", "season": 1, "tmdbid": 6}):
            self.store.add_subscription(subscriptions.key(item), subscriptions.normalize(item))
        for title, episodes in (("一瓯春", [1, 2, 3]), ("在播剧", [1, 2])):
            ctx = message(msg_id=title)
            ctx.parsed = ParsedResource(is_media=True, title=title, season=1, episodes=episodes, share_code=title)
            ctx.save_dir_cid, ctx.result = "1", {"storage_verified": True}
            ctx.ns("storage")["identity"] = {"cid": "1", "share_code": title, "title": title, "season": 1, "episodes": episodes}
            self.store.save_task(ctx)
            ctx.ns("storage")["provider"] = "p115"
            self.store.finish_transfer(ctx)

        def day(ago):
            return _time.strftime("%Y-%m-%d", _time.localtime(_time.time() - ago * 86400))

        seasons = {5: [day(40), day(33), day(30)], 6: [day(3), day(2)]}  # 一瓯春 30 天前播完；在播剧前天才播完

        def episodes(tv_id, season, **_):
            return [{"episode": i + 1, "air_date": d} for i, d in enumerate(seasons[tv_id])]

        def details(tv_id, **_):
            return {"status": "Returning Series", "seasons": [{"season": 1, "episodes": 3}]}

        with secret_store.override(tmdb_api_key="k"), patch.object(tmdb, "season_episodes", episodes), \
                patch.object(tmdb, "tv_details", details), pipeline.scope(pipeline.cfg):
            await EpisodeTracker().handle(message())
        finished = {s["tmdbid"]: s["finished"] for s in self.store.subscriptions()}
        self.assertEqual((finished[5]["episodes"], finished[6]), (3, None))  # 在播剧最近才播完、也没完结：先不结束
        notice = json.loads(self.store._conn.execute("SELECT snapshot FROM outbox WHERE kind='notice'").fetchone()[0])
        self.assertIn("🏁 《一瓯春》第 1 季已播完，3 集全部入库，订阅已自动结束", notice["text"])
        self.assertEqual(notice["buttons"], [[["▶️ 继续订阅 一瓯春 S01", "so:1"]]])
        # 剧已完结：最后一集刚播也可以结束
        with secret_store.override(tmdb_api_key="k"), patch.object(tmdb, "season_episodes", episodes), \
                patch.object(tmdb, "tv_details", lambda tv_id, **_: {"status": "Ended", "seasons": []}), \
                pipeline.scope(pipeline.cfg):
            await EpisodeTracker().handle(message())
        self.assertTrue(all(s["finished"] for s in self.store.subscriptions()))

    def test_tracker_render_groups_overdue_episodes(self):
        text = tracker_render({
            "甲|S01": {"have": [1], "missing": [2], "aired": None, "overdue": [], "media_type": "anime"},
            "乙|S01": {"have": list(range(1, 11)), "missing": list(range(11, 25)), "aired": 24,
                      "overdue": [{"episode": 20, "days": 20}, {"episode": 21, "days": 20}, {"episode": 13, "days": 7600}]},
            "丙|S02": {"have": [1], "missing": [2, 3], "aired": 3,
                      "overdue": [{"episode": 3, "days": 2}, {"episode": 2, "days": 8}]},
        })
        self.assertTrue(text.startswith("🔔 <b>追更检查</b> · 3 部缺集，2 部逾期\n\n📺 <b>乙</b> · S01"))
        self.assertIn("🍥 <b>甲</b> · S01", text)
        self.assertIn("⏰ E02-E03 已播 2~8 天，仍未入库", text)
        self.assertIn("已入库 10 集 / 已播 24 集\n⏰ E13、E20-E21 已播 20 天~20 年，仍未入库", text)

    async def test_recorder_tracks_each_season_of_a_multi_season_pack(self):
        recorder = EpisodeRecorder()
        pipeline = self.pipeline()
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="毒枭", media_type="tv", episodes=[1, 2], share_code="s")
        ctx.ns("storage")["manifest"] = {"pairs": [[1, 1], [1, 2], [3, 1]]}
        with pipeline.scope(pipeline.cfg):
            await recorder.handle(ctx)
        self.assertEqual(sorted(self.store.state_items("episode_tracker")),
                         ["series:title:毒枭||S01", "series:title:毒枭||S03"])

    async def test_remakes_do_not_overwrite_each_other_and_render_disambiguated_keys(self):
        """同名翻拍（不同 tmdbid / 年份）在记录与巡检中互不覆盖，展示键冲突时附带年份区分。"""
        from reelay.core import works

        recorder, tracker = EpisodeRecorder(), EpisodeTracker()
        pipeline = self.pipeline()

        async def record_show(title: str, year: int, tmdbid: int | None, episodes: list[int], msg_id: str) -> None:
            ctx = message(msg_id=msg_id)
            ctx.parsed = ParsedResource(
                is_media=True, title=title, year=year, media_type="tv", season=1,
                episodes=episodes, share_code=f"s-{msg_id}",
                raw_fields={"tmdbid": tmdbid} if tmdbid else {},
            )
            ctx.save_dir_cid = "1"
            ctx.result = {"storage_verified": True}
            ctx.ns("storage")["identity"] = {
                "cid": "1", "share_code": f"s-{msg_id}", "title": title,
                "season": 1, "episodes": episodes,
                "work": works.identity(title, year, tmdbid, kind="tv"),
            }
            self.store.save_task(ctx)
            ctx.ns("storage")["provider"] = "p115"
            self.store.finish_transfer(ctx)
            with pipeline.scope(pipeline.cfg):
                await recorder.handle(ctx)

        # 两部同名翻拍（2001 版缺 E02，2018 版缺 E03）
        await record_show("流星花园", 2001, 1001, [1, 3], "m1")
        await record_show("流星花园", 2018, 2018, [1, 2, 4], "m2")
        items = self.store.state_items("episode_tracker")
        self.assertIn("series:tmdb:1001|S01", items)
        self.assertIn("series:tmdb:2018|S01", items)
        self.assertEqual(items["series:tmdb:1001|S01"]["year"], 2001)
        self.assertEqual(items["series:tmdb:2018|S01"]["year"], 2018)

        with pipeline.scope(pipeline.cfg):
            await tracker.handle(message(msg_id="daily-remake"))
        report = self.store.state_get("episode_tracker", "last_report")["series"]
        self.assertEqual(sorted(report.keys()), ["流星花园 (2001)|S01", "流星花园 (2018)|S01"])
        self.assertEqual(report["流星花园 (2001)|S01"]["missing"], [2])
        self.assertEqual(report["流星花园 (2018)|S01"]["missing"], [3])

    async def test_tracker_reads_legacy_series_keys_and_prunes_stale_records(self):
        """兼容读取旧格式 series:<title>|Sxx 记录；自动清理超期陈旧记录，同时保留未完结活跃订阅关联记录。"""
        import time as _time
        from reelay.core import works

        tracker = EpisodeTracker()
        pipeline = self.pipeline()
        now = _time.time()

        # 1) 旧格式在追记录（未过期）：应被巡检读取并报告断档，且保持无冲突键 `老剧|S01`
        ctx = message(msg_id="legacy-1")
        ctx.parsed = ParsedResource(is_media=True, title="老剧", media_type="tv", season=1, episodes=[1, 3], share_code="s1")
        ctx.save_dir_cid, ctx.result = "1", {"storage_verified": True}
        ctx.ns("storage")["identity"] = {
            "cid": "1", "share_code": "s1", "title": "老剧", "season": 1, "episodes": [1, 3],
            "work": works.identity("老剧", kind="tv"),
        }
        self.store.save_task(ctx)
        ctx.ns("storage")["provider"] = "p115"
        self.store.finish_transfer(ctx)

        self.store.state_set("episode_tracker", "series:老剧|S01", {
            "title": "老剧", "season": 1, "tmdbid": None, "updated_at": now - 5 * 86400,
        })
        # 2) 超期陈旧记录（120 天前，无活跃订阅）：应被自动清理
        self.store.state_set("episode_tracker", "series:tmdb:9999|S01", {
            "title": "弃坑老剧", "season": 1, "tmdbid": 9999, "updated_at": now - 120 * 86400,
        })
        self.store.state_set("episode_tracker", "series:旧弃坑剧|S02", {
            "title": "旧弃坑剧", "season": 2, "tmdbid": None, "updated_at": now - 120 * 86400,
        })
        # 3) 超期但仍关联未完结活跃订阅的记录：应保留
        sub = subscriptions.normalize({"title": "长线订阅剧", "season": 1, "tmdbid": 7777, "total": 10})
        self.store.add_subscription(subscriptions.key(sub), sub)
        self.store.state_set("episode_tracker", "series:tmdb:7777|S01", {
            "title": "长线订阅剧", "season": 1, "tmdbid": 7777, "updated_at": now - 120 * 86400,
        })
        # 4) 已完结订阅的陈旧记录：应被清理
        done_sub = subscriptions.normalize({"title": "已完结剧", "season": 1, "tmdbid": 8888})
        done_row = self.store.add_subscription(subscriptions.key(done_sub), done_sub)
        self.store.set_subscription_finished(done_row["id"], {"date": "2026-01-01", "episodes": 12})
        self.store.state_set("episode_tracker", "series:tmdb:8888|S01", {
            "title": "已完结剧", "season": 1, "tmdbid": 8888, "updated_at": now - 120 * 86400,
        })

        with pipeline.scope(pipeline.cfg):
            await tracker.handle(message(msg_id="daily-prune"))

        report = self.store.state_get("episode_tracker", "last_report")["series"]
        self.assertIn("老剧|S01", report)
        self.assertEqual(report["老剧|S01"]["missing"], [2])

        remaining = self.store.state_items("episode_tracker")
        self.assertIn("series:老剧|S01", remaining)
        self.assertIn("series:tmdb:7777|S01", remaining)
        self.assertNotIn("series:tmdb:9999|S01", remaining)
        self.assertNotIn("series:旧弃坑剧|S02", remaining)
        self.assertNotIn("series:tmdb:8888|S01", remaining)

    def test_subscriptions_are_not_config(self):
        with self.assertRaises(ValueError):
            normalize_config({"subscriptions": [{"title": "剧"}]})
        with self.assertRaises(ValueError):
            subscriptions.normalize({"season": 1})
        self.assertEqual(subscriptions.normalize({"title": " 剧 ", "total": 12}),
                         {"title": "剧", "season": 1, "total": 12, "tmdbid": None, "auto": True})


class TestDailyNarrative(ServiceCase):
    def setUp(self):
        super().setUp()
        self.report = next(x for x in self.registry.listeners["on_daily"] if x.name == "daily_report")

    async def send(self):
        ctx = PipelineContext(raw=RawMessage(source="system", msg_id="daily", text=""), task_id="daily-x")
        ctx.meta["system"] = {"date": "2026-10-19", "summary": {"received": 3, "done_count": 1, "done": [{"title": "剧"}],
                                                               "pending_approval": 2}}
        with self.pl.scope(self.pl.cfg):
            await self.report.handle(ctx)
        rows = self.store._conn.execute("SELECT snapshot FROM outbox WHERE kind='notice' ORDER BY id").fetchall()
        return json.loads(rows[-1][0])["text"]

    async def test_story_comes_first_and_numbers_stay(self):
        done_task(self.store, "1", title="剧")
        self.report._client = FakeAI({"text": "本周新收 1 部剧，《剧》已入库。"})
        text = await self.send()
        self.assertTrue(text.startswith("📊 <b>Reelay 日报</b> · 2026-10-19\n\n<blockquote>本周新收 1 部剧，《剧》已入库。</blockquote>"
                                        "\n\n📥 <b>过去 24 小时</b>\n新收 3 条"))
        facts = json.loads(self.report._client.calls[0]["messages"][1]["content"])["facts"]
        self.assertEqual(facts["last_7d"]["top"][0]["title"], "剧")
        self.report._client = FakeAI("bad")
        self.assertTrue((await self.send()).startswith("📊 <b>Reelay 日报</b> · 2026-10-19\n\n📥 <b>过去 24 小时</b>"))
        self.configure({**self.CFG, "plugins": {"daily_report": {"narrative": False}}})
        self.report._client = FakeAI({"text": "x"})
        await self.send()
        self.assertEqual(self.report._client.calls, [])


class TestTracker(ServiceCase):
    async def report(self):
        recorder, tracker = EpisodeRecorder(), EpisodeTracker()
        for episodes in ([20, 21], [23]):
            ctx = message(f"一瓯春 第{episodes[0]}集 {SHARE}", msg_id=str(episodes[0]))
            ctx.parsed = ParsedResource(is_media=True, title="一瓯春", season=1, episodes=episodes, share_code="s")
            ctx.save_dir_cid = "1"
            ctx.result = {"storage_verified": True}
            ctx.ns("storage")["identity"] = {"cid": "1", "share_code": f"s{episodes[0]}", "title": "一瓯春",
                                             "season": 1, "episodes": episodes}
            self.store.save_task(ctx)
            ctx.ns("storage")["provider"] = "p115"
            self.store.finish_transfer(ctx)
            with self.pl.scope(self.pl.cfg):
                await recorder.handle(ctx)
        self.store._conn.execute("DELETE FROM outbox")
        with self.pl.scope(self.pl.cfg):
            await tracker.handle(message())
        row = self.store._conn.execute("SELECT snapshot FROM outbox WHERE kind='notice'").fetchone()
        return json.loads(row[0]) if row else None

    async def test_dismiss_missing_episodes_from_the_reminder(self):
        notice = await self.report()
        digest = messages.short_key("一瓯春|S01")
        self.assertEqual(notice["buttons"], [[["🔕 一瓯春 S01", f"tm:{digest}"]]])
        bot = bot_for(self.service)
        _, options, _ = await bot.callback(f"tm:{digest}", "提醒")
        self.assertEqual(options[0], [("🙈 E22 不用等了", f"tmi:{digest}")])
        text, undo, _ = await bot.callback(f"tmi:{digest}", "提醒")
        self.assertIn("E22 不再提醒", text)
        self.assertIsNone(await self.report())  # 只缺 E22，已忽略：不再提醒
        text, buttons, _ = await bot.callback(f"tmu:{digest}", "提醒")  # 这时最新的提醒里已经没有这部剧
        self.assertIn("照常提醒", text)
        self.assertIsNotNone(await self.report())
        await bot.callback(f"tmo:{digest}", "提醒")
        self.assertIsNone(await self.report())
        state = runtime.PluginState(self.store, "episode_tracker")
        self.assertEqual(state.get("muted:一瓯春|S01"), {"all": True, "episodes": []})

    async def test_episode_tracker_caches_season_queries_and_daily_lease_is_extended(self):
        from unittest.mock import patch
        from reelay.core import tmdb
        from reelay.core.store.outbox import DAILY_LEASE_SEC

        await self.service.add_subscription({"title": "热播剧", "season": 1, "tmdbid": 888})
        calls = []

        def fake_season(tmdbid, season, *, language, timeout):
            calls.append((tmdbid, season))
            return [
                {"episode": 1, "air_date": "2026-10-01"},
                {"episode": 2, "air_date": "2099-01-01"},
            ]

        tracker = EpisodeTracker()
        with patch.object(tmdb, "api_key", return_value="k"), \
                patch.object(tmdb, "season_episodes", fake_season), \
                self.pl.scope(self.pl.cfg):
            await tracker.handle(message())
        # 订阅完结检查与缺集巡检共用同一轮缓存，同一 (tmdbid, season) 只查一次 TMDB
        self.assertEqual(calls, [(888, 1)])

        # on_daily 系统事件在 Outbox 里应获得更长的租约时间
        ctx = PipelineContext(raw=RawMessage(source="system", msg_id="daily-test", text=""), task_id="daily-test")
        ctx.ns("deliveries")["event:episode_tracker"] = {"kind": "event", "event": "on_daily", "target": "episode_tracker"}
        self.store.stage_system_event(ctx)
        claimed = [r for r in self.store.claim_deliveries() if r["task_id"] == "daily-test"]
        self.assertEqual(len(claimed), 1)
        row = self.store._conn.execute("SELECT lease_until, updated_at FROM outbox WHERE id=?",
                                       (claimed[0]["id"],)).fetchone()
        self.assertGreaterEqual(row["lease_until"] - row["updated_at"], DAILY_LEASE_SEC - 1)

    async def test_list_subscriptions_matches_remakes_by_identity_and_legacy_fallback(self):
        from unittest.mock import patch
        from reelay.core import tmdb

        # 场景 1：两部同名翻拍剧同时存在且巡检键附带年份消歧，订阅列表按作品身份精准绑定各自 aired 与 missing
        await self.service.add_subscription({"title": "幕府将军", "season": 1, "tmdbid": 1001})
        await self.service.add_subscription({"title": "幕府将军", "season": 1, "tmdbid": 126308})
        done_task(self.store, "r1", title="幕府将军", episodes=[1], season=1, tmdbid=1001)
        done_task(self.store, "r2", title="幕府将军", episodes=[1, 2], season=1, tmdbid=126308)

        recorder, tracker = EpisodeRecorder(), EpisodeTracker()
        for msg_id, year, tid in (("r1", 1980, 1001), ("r2", 2024, 126308)):
            ctx = message(f"幕府将军 ({year}) 第1集 {SHARE}", msg_id=msg_id)
            ctx.parsed = ParsedResource(is_media=True, title="幕府将军", year=year, season=1, episodes=[1], share_code="s")
            ctx.parsed.raw_fields["tmdbid"] = tid
            with self.pl.scope(self.pl.cfg):
                await recorder.handle(ctx)

        def fake_season(tmdbid, season, *, language, timeout):
            if tmdbid == 1001:
                return [{"episode": ep, "air_date": "1980-09-15"} for ep in range(1, 7)]
            return [{"episode": ep, "air_date": "2024-02-27"} for ep in range(1, 11)]

        with patch.object(tmdb, "api_key", return_value="k"), \
                patch.object(tmdb, "season_episodes", fake_season), \
                patch.object(tmdb, "tv_details", return_value={"status": "Returning Series", "seasons": []}), \
                self.pl.scope(self.pl.cfg):
            await tracker.handle(message())

        last_report = self.store.state_get("episode_tracker", "last_report") or {}
        self.assertIn("幕府将军 (1980)|S01", last_report["series"])
        self.assertIn("幕府将军 (2024)|S01", last_report["series"])
        self.assertEqual(last_report["series"]["幕府将军 (2024)|S01"]["tmdbid"], 126308)

        subs_by_tid = {item["tmdbid"]: item for item in self.service.list_subscriptions()["items"]}
        self.assertEqual(subs_by_tid[1001]["aired"], 6)
        self.assertEqual(subs_by_tid[1001]["missing"], [2, 3, 4, 5, 6])
        self.assertEqual(subs_by_tid[126308]["aired"], 10)
        self.assertEqual(subs_by_tid[126308]["missing"], [3, 4, 5, 6, 7, 8, 9, 10])

        # 场景 2：report 中仅有 1980 版（无冲突时键为裸片名 幕府将军|S01），绝不能错绑到 2024 版订阅
        self.store.state_set("episode_tracker", "last_report", {
            "date": "2026-10-19",
            "series": {
                "幕府将军|S01": {
                    "title": "幕府将军", "season": 1, "year": 1980, "tmdbid": 1001,
                    "have": [1], "missing": [2, 3, 4, 5, 6], "aired": 6, "overdue": [], "media_type": "tv",
                },
            },
        })
        subs_by_tid = {item["tmdbid"]: item for item in self.service.list_subscriptions()["items"]}
        self.assertEqual(subs_by_tid[1001]["aired"], 6)
        self.assertIsNone(subs_by_tid[126308]["aired"])
        self.assertEqual(subs_by_tid[126308]["missing"], [])

        # 场景 3：旧版本持久化的无结构化身份字段 last_report 仍可按裸片名键回退匹配
        await self.service.add_subscription({"title": "老番", "season": 1})
        self.store.state_set("episode_tracker", "last_report", {
            "date": "2026-10-19",
            "series": {
                "老番|S01": {"have": [1], "missing": [2, 3, 4], "aired": 4, "overdue": [], "media_type": "tv"},
            },
        })
        legacy_sub = next(item for item in self.service.list_subscriptions()["items"] if item["title"] == "老番")
        self.assertEqual(legacy_sub["aired"], 4)
        self.assertEqual(legacy_sub["missing"], [1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
