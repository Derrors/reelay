"""媒体库：聚合查询与来源质量。"""
from __future__ import annotations

import unittest
import json

from reelay.core import library
from reelay.core.contracts import ParsedResource, TaskState
from reelay.plugins.episode_tracker import overdue_episodes

from tests.fakes import FakeAI, ServiceCase, done_task, message


class TestLibraryAndQuality(ServiceCase):
    async def test_library_filters_and_missing_episodes(self):
        done_task(self.store, "1", title="葬送的芙莉莲", media_type="tv", resolution="2160p", genre_ids=(16,),
                  origin_country=("JP",), episodes=(1, 2, 4))
        done_task(self.store, "2", title="电影", media_type="movie", resolution="1080p", episodes=(),
                  origin_country=("US",))
        anime = self.service.library_query(media_type="anime", min_resolution="2160p", origin_country="jp")
        self.assertEqual([item["title"] for item in anime["items"]], ["葬送的芙莉莲"])
        self.assertEqual(anime["items"][0]["seasons"], {"1": [1, 2, 4]})
        self.assertEqual(self.service.library_query(min_resolution="2160p", media_type="movie")["total"], 0)
        with self.assertRaises(ValueError):
            self.service.library_query(min_resolution="8k")
        missing = self.service.missing_episodes("芙莉莲")["items"]
        self.assertEqual(missing[0]["missing"], [3])
        self.assertIn("没有 TMDB 播出信息", missing[0]["note"])

    async def test_library_and_task_list_carry_tmdb_artwork(self):
        """海报卡片的评分角标与简介、详情顶部的剧照横幅：取第一条带这些字段的任务。"""
        first = done_task(self.store, "1", title="剧", episodes=(1,), tmdbid=7)
        later = done_task(self.store, "2", title="剧", episodes=(2,), tmdbid=7)
        later.parsed.raw_fields.update(poster_path="/p.jpg", backdrop_path="/b.jpg", rating=8.6, overview="简介")
        self.store.save_task(later)
        group = self.service.library()["groups"][0]
        self.assertEqual((group["poster_path"], group["backdrop_path"], group["rating"], group["overview"]),
                         ("/p.jpg", "/b.jpg", 8.6, "简介"))
        rows = {row["task_id"]: row for row in self.store.list_tasks()}
        self.assertEqual((rows[later.task_id]["backdrop_path"], rows[later.task_id]["rating"]), ("/b.jpg", 8.6))
        self.assertIsNone(rows[first.task_id]["rating"])
        self.assertEqual(self.service.dashboard()["backdrop"], "/b.jpg")  # 管理台背景

    def test_overdue_episodes_skip_the_first_day(self):
        dates = {7: "2026-10-16", 8: "2026-10-18", 9: "2026-10-19"}
        self.assertEqual(overdue_episodes([7, 8, 9], dates, "2026-10-19"), [{"episode": 7, "days": 3}])

    async def test_source_quality_stats_and_ai_advice(self):
        for i in range(12):
            ad = message(text=f"推广：进群领资源 {i}", msg_id=f"ad{i}", source="@noisy")
            ad.parsed = ParsedResource(is_ad=True)
            ad.state = TaskState.REJECTED
            self.store.save_task(ad)
        done_task(self.store, "1", title="剧")
        for i in range(10):  # 确认前就过期的分享：单独统计，也不作为被拒样例交给 AI
            gone = message(text=f"剧 第{i}集 已过期", msg_id=f"gone{i}", source="@slow")
            gone.parsed = ParsedResource(is_media=True, title="剧", media_type="tv")
            gone.ns("share").update(status="unavailable", note="分享无法访问：链接已过期")
            gone.state = TaskState.SKIPPED
            self.store.save_task(gone)
        stats = {item["source"]: item for item in self.service.source_quality()["sources"]}
        self.assertEqual((stats["@slow"]["unavailable"], stats["@slow"]["unavailable_rate"]), (10, 1.0))
        self.assertIn("分享常在确认前失效", stats["@slow"]["flags"])
        self.assertEqual((stats["@noisy"]["received"], stats["@noisy"]["ad_rate"]), (12, 1.0))
        self.assertIn("广告占一半以上", stats["@noisy"]["flags"])
        self.assertEqual(stats["@bot"]["resolution"], "1080p")
        self.store.add_feedback(task_id="x", source="@noisy", kind="approve", text="资源 剧 第3集", parsed={}, label={})
        self.parser._client = FakeAI({"items": [{"source": "@noisy", "summary": "几乎都是推广", "suggestions": ["加屏蔽词"],
                                                 "add_block_keywords": ["进群", "剧"]}]})
        advice = await self.service.source_quality_advice()
        self.assertEqual(advice["items"][0]["dropped_keywords"], ["剧"])  # 批准过的消息里出现过，不能屏蔽
        self.assertEqual(advice["changes"], [{"section": "来源 @noisy", "kind": "add", "text": "屏蔽关键词：进群"}])
        noisy = next(s for s in advice["sections"]["sources"] if s["bot"] == "@noisy")
        self.assertEqual(noisy["filters"]["block_keywords"], ["进群"])
        payload = json.loads(self.parser._client.calls[0]["messages"][1]["content"])
        self.assertTrue(all("<链接>" in s or "http" not in s for s in payload[0]["rejected_samples"]))
        slow = next(item for item in payload if item["source"] == "@slow")
        self.assertEqual(slow["rejected_samples"], [])
        # 有的模型（如经中转的 Gemini）不包一层 {"items": …}，直接回数组
        self.parser._client = FakeAI([{"source": "@noisy", "summary": "几乎都是推广", "suggestions": [],
                                       "add_block_keywords": ["进群"]}])
        self.assertEqual((await self.service.source_quality_advice())["changes"], advice["changes"])

    def test_rates_are_none_without_data(self):
        self.assertEqual(library.source_quality([], {}), [])

    async def test_source_quality_prefers_structured_skip_reason_and_falls_back_for_legacy(self):
        # 1) 新结构化 skip_reason 优先于 trail 文本匹配
        snaps = [
            {"source": "@s", "state": "skipped", "parsed": {"is_media": True},
             "meta": {"task": {"skip_reason": "duplicate"}}, "trail": ["过滤：无干扰"]},
            {"source": "@s", "state": "skipped", "parsed": {"is_media": False},
             "meta": {"task": {"skip_reason": "filtered"}}, "trail": ["去重命中干扰字样"]},
            {"source": "@s", "state": "skipped", "parsed": {"is_media": False},
             "meta": {"task": {"skip_reason": "prefilter"}}, "trail": []},
            {"source": "@s", "state": "skipped", "parsed": {"is_media": True},
             "meta": {"task": {"skip_reason": "manual"}}, "trail": ["去重命中：但最终人工忽略"]},
            {"source": "@s", "state": "skipped", "parsed": {"is_media": True},
             "meta": {"task": {"skip_reason": "unsubscribed"}}, "trail": []},
            # 2) 旧快照无 skip_reason 时仍回退 trail 与 parse.prefilter
            {"source": "@s", "state": "skipped", "parsed": {"is_media": True},
             "meta": {}, "trail": ["执行前去重命中：已入库"]},
            {"source": "@s", "state": "skipped", "parsed": {"is_media": False},
             "meta": {"parse": {"prefilter": "命中屏蔽词"}}, "trail": []},
            {"source": "@s", "state": "skipped", "parsed": {"is_media": False},
             "meta": {}, "trail": ["过滤：缺少链接"]},
        ]
        stats = library.source_quality(snaps, {})[0]
        self.assertEqual(stats["received"], 8)
        self.assertEqual(stats["duplicates"], 2)  # 1 结构化 + 1 旧回退
        self.assertEqual(stats["filtered"], 4)    # 2 结构化(filtered/prefilter) + 2 旧回退

        # 3) 端到端验证流水线实际写入结构化 skip_reason
        self.configure({
            **self.CFG,
            "defaults": {**self.CFG["defaults"], "parser": "regex", "decision": "default"},
            "sources": [{"bot": "@rulebot", "filters": {"block_keywords": ["广告词"]}}],
        })
        filtered_ctx = message(text="包含广告词的资源 https://115.com/s/sw3abc12345", msg_id="sr-1", source="@rulebot")
        await self.pl.accept(filtered_ctx)
        await self.pl.process_received(filtered_ctx)
        saved_filtered = self.store.get_task(filtered_ctx.task_id)
        self.assertEqual(saved_filtered.state, TaskState.SKIPPED)
        self.assertEqual(saved_filtered.ns("task").get("skip_reason"), "filtered")

        # 人工忽略待审批任务写入 skip_reason="manual"
        pending_ctx = message(text="好剧 第1集 https://115.com/s/sw3def12345", msg_id="sr-2", source="@rulebot")
        await self.pl.accept(pending_ctx)
        await self.pl.process_received(pending_ctx)
        self.assertEqual(self.store.get_task(pending_ctx.task_id).state, TaskState.PENDING_APPROVAL)
        await self.service.reject(pending_ctx.task_id)
        saved_rejected = self.store.get_task(pending_ctx.task_id)
        self.assertEqual(saved_rejected.state, TaskState.SKIPPED)
        self.assertEqual(saved_rejected.ns("task").get("skip_reason"), "manual")

    async def test_movie_and_tv_with_same_tmdbid_do_not_collide(self):
        done_task(self.store, "m1", title="同名电影", media_type="movie", episodes=(), tmdbid=100)
        done_task(self.store, "t1", title="同名剧集", media_type="tv", episodes=(1, 2), tmdbid=100)
        groups = self.service.library()["groups"]
        self.assertEqual(len(groups), 2)
        self.assertEqual({(g["title"], g["media_type"]) for g in groups},
                         {("同名电影", "movie"), ("同名剧集", "tv")})

    async def test_library_limit_zero_and_negative_values(self):
        done_task(self.store, "m1", title="电影甲", media_type="movie", episodes=(), tmdbid=101)
        done_task(self.store, "m2", title="电影乙", media_type="movie", episodes=(), tmdbid=102)
        empty = self.service.library(limit=0)
        self.assertEqual(empty["groups"], [])
        self.assertEqual(empty["total_groups"], 2)
        for bad in (-1, True):
            with self.assertRaises(ValueError):
                self.service.library(limit=bad)


if __name__ == "__main__":
    unittest.main()
