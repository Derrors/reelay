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

    async def test_catalog_cache_hits_invalidates_and_isolates_mutations(self):
        from unittest.mock import patch

        done_task(self.store, "c1", title="作品甲", media_type="tv", resolution="2160p", episodes=(1, 2), tmdbid=201)
        done_task(self.store, "c2", title="作品乙", media_type="movie", resolution="1080p", episodes=(), tmdbid=202)

        ext_version = ["v1"]
        ext_groups = [[{
            "title": "本地剧", "year": 2025, "media_type": "tv", "tmdb_kind": "tv", "tmdbid": 301,
            "genre_ids": [18], "origin_country": ["CN"], "best_rank": 3, "resolution": "1080p",
            "release": [], "seasons": {"1": [1]}, "episodes": [1], "episode_pairs": None,
            "save_dir_alias": "本地", "poster_path": None, "backdrop_path": None, "rating": None,
            "rating_source": None, "overview": None, "tasks": 0, "file_count": 1, "bytes": 1000,
            "files": ["Season 1/S01E01.strm"], "updated_at": 10.0, "source": "local", "storage_kind": "strm",
        }]]

        def fake_ext_with_sig():
            return (("local_library", "fp1", ext_version[0]),), list(ext_groups[0])

        with patch.object(self.pl, "external_library_groups_with_signature", side_effect=fake_ext_with_sig), \
                patch.object(library, "group_library", wraps=library.group_library) as spy_group, \
                patch.object(library, "merge_library_groups", wraps=library.merge_library_groups) as spy_merge:
            # 1) 首次查询建立缓存；后续分页、不同排序、搜索与 library_query 全部命中缓存，零重复 group_library
            p1 = self.service.library(limit=1, offset=0)
            p2 = self.service.library(limit=1, offset=1)
            by_size = self.service.library(sort="size")
            searched = self.service.library(query="作品甲")
            queried = self.service.library_query(media_type="movie")
            self.assertEqual(p1["total_groups"], 3)
            self.assertEqual(len(p2["groups"]), 1)
            self.assertEqual(len(by_size["groups"]), 3)
            self.assertEqual([g["title"] for g in searched["groups"]], ["作品甲"])
            self.assertEqual([g["title"] for g in queried["items"]], ["作品乙"])
            self.assertEqual(spy_group.call_count, 1)
            self.assertEqual(spy_merge.call_count, 1)

            # 2) 修改返回列表与嵌套 dict/list 绝不污染缓存
            by_size["groups"][0]["title"] = "已篡改"
            by_size["groups"][0]["files"].append("tampered.mkv")
            by_size["groups"][0]["episodes"].append(999)
            by_size["groups"].clear()
            queried["items"][0]["title"] = "已篡改电影"
            fresh = self.service.library()
            self.assertEqual(fresh["total_groups"], 3)
            titles = {g["title"] for g in fresh["groups"]}
            self.assertEqual(titles, {"作品甲", "作品乙", "本地剧"})
            self.assertTrue(all("tampered.mkv" not in (g.get("files") or []) for g in fresh["groups"]))
            self.assertTrue(all(999 not in (g.get("episodes") or []) for g in fresh["groups"]))
            self.assertEqual(spy_group.call_count, 1)

            # 3) 外部库版本变化：合并缓存立即刷新，但 Reelay 内部 group_library 仍复用缓存
            ext_version[0] = "v2"
            ext_groups[0] = [{**ext_groups[0][0], "title": "本地剧新版"}]
            after_ext = self.service.library()
            self.assertIn("本地剧新版", {g["title"] for g in after_ext["groups"]})
            self.assertEqual(spy_group.call_count, 1)
            self.assertEqual(spy_merge.call_count, 2)

            # 4) 新任务入库：SQLite library_generation 递增，两层缓存均立即失效刷新
            done_task(self.store, "c3", title="作品丙", media_type="movie", resolution="2160p", episodes=(), tmdbid=203)
            after_db = self.service.library()
            self.assertEqual(after_db["total_groups"], 4)
            self.assertIn("作品丙", {g["title"] for g in after_db["groups"]})
            self.assertEqual(spy_group.call_count, 2)
            self.assertEqual(spy_merge.call_count, 3)

    async def test_snapshots_since_projection_matches_full_deserialization_for_source_quality(self):
        # 构造全分支任务：广告、结构化 skip_reason、旧 trail（UTF-8 原文与 \uXXXX 转义）、fallback/unavailable/tmdb 各形态
        ad = message(text="广告消息", msg_id="p-ad", source="@mix")
        ad.parsed = ParsedResource(is_ad=True)
        ad.state = TaskState.REJECTED
        self.store.save_task(ad)

        for idx, reason in enumerate(("duplicate", "filtered", "prefilter", "manual", "unsubscribed")):
            t = message(text=f"skip {reason}", msg_id=f"p-sr-{idx}", source="@mix")
            t.parsed = ParsedResource(is_media=(reason != "filtered"), title="片")
            t.ns("task")["skip_reason"] = reason
            t.trail = ["去重命中 干扰" if reason != "duplicate" else "过滤：干扰"]
            t.state = TaskState.SKIPPED
            self.store.save_task(t)

        # 旧快照（无 skip_reason，UTF-8 原文 trail）
        legacy_flt = message(text="旧过滤", msg_id="p-lflt", source="@mix")
        legacy_flt.parsed = ParsedResource(is_media=False)
        legacy_flt.trail = ["过滤：缺少链接"]
        legacy_flt.state = TaskState.SKIPPED
        self.store.save_task(legacy_flt)

        # 旧快照（无 skip_reason，parse.prefilter）
        legacy_pre = message(text="旧预过滤", msg_id="p-lpre", source="@mix")
        legacy_pre.parsed = ParsedResource(is_media=False)
        legacy_pre.ns("parse")["prefilter"] = "命中屏蔽词"
        legacy_pre.state = TaskState.SKIPPED
        self.store.save_task(legacy_pre)

        # 旧快照（无 skip_reason，且数据库里以 ensure_ascii=True 的 \uXXXX 形式存储中文 trail）
        legacy_dup = message(text="旧去重转义", msg_id="p-ldup", source="@mix")
        legacy_dup.parsed = ParsedResource(is_media=True, title="旧剧")
        legacy_dup.trail = ["执行前去重命中：已入库"]
        legacy_dup.state = TaskState.SKIPPED
        self.store.save_task(legacy_dup)
        raw_snap = json.loads(
            self.store._conn.execute("SELECT snapshot FROM tasks WHERE task_id=?", (legacy_dup.task_id,)).fetchone()[0]
        )
        ascii_json = json.dumps(raw_snap, ensure_ascii=True)
        self.assertIn("\\u53bb\\u91cd\\u547d\\u4e2d", ascii_json)
        with self.store._conn:
            self.store._conn.execute("UPDATE tasks SET snapshot=? WHERE task_id=?", (ascii_json, legacy_dup.task_id))

        # 正常媒体 + TMDB 各形态（matched=True, matched=False, matched=True+note, matched=True+error, 无 matched）+ fallback + unavailable
        def done_for_mix(msg_id: str, title: str, resolution: str):
            ctx = message(text=f"{title} {resolution}", msg_id=msg_id, source="@mix")
            ctx.parsed = ParsedResource(is_media=True, media_type="tv", title=title, resolution=resolution, episodes=[1])
            ctx.state = TaskState.DONE
            self.store.save_task(ctx)
            return ctx

        t_ok = done_for_mix("p-ok", "好剧", "2160p")
        t_ok.ns("parse")["fallback"] = True
        t_ok.ns("tmdb")["matched"] = True
        self.store.save_task(t_ok)

        t_miss = done_for_mix("p-miss", "未中", "1080p")
        t_miss.ns("tmdb")["matched"] = False
        self.store.save_task(t_miss)

        t_note = done_for_mix("p-note", "备注", "1080p")
        t_note.ns("tmdb").update(matched=True, note="跳过")
        self.store.save_task(t_note)

        t_err = done_for_mix("p-err", "报错", "1080p")
        t_err.ns("tmdb").update(matched=True, error="timeout")
        self.store.save_task(t_err)

        t_unavail = message(text="失效分享", msg_id="p-unavail", source="@mix")
        t_unavail.parsed = ParsedResource(is_media=True, title="过期")
        t_unavail.ns("share")["status"] = "unavailable"
        t_unavail.state = TaskState.SKIPPED
        self.store.save_task(t_unavail)

        # 对照：直接读取 SQLite 完整 JSON 全量反序列化
        full_snaps = []
        for r in self.store._conn.execute(
            "SELECT state, source, snapshot FROM tasks WHERE created_at>=0 AND task_id NOT LIKE 'daily-%' ORDER BY created_at DESC"
        ):
            s = json.loads(r["snapshot"])
            s["state"], s["source"] = r["state"], r["source"]
            full_snaps.append(s)

        projected = self.store.snapshots_since(0)
        self.assertEqual(library.source_quality(projected, {}), library.source_quality(full_snaps, {}))
        # 验证默认投影不含 raw，include_raw=True 时仅对 rejected/skipped 带 raw.text
        self.assertTrue(all("raw" not in s for s in projected))
        with_raw = self.store.snapshots_since(0, include_raw=True)
        self.assertEqual(library.source_quality(with_raw, {}), library.source_quality(full_snaps, {}))
        self.assertTrue(any(s.get("raw", {}).get("text") == "广告消息" for s in with_raw if s["state"] == "rejected"))
        self.assertTrue(all("raw" not in s for s in with_raw if s["state"] == "done"))


if __name__ == "__main__":
    unittest.main()
