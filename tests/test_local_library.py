"""本地影视库主插件集成测试：媒体库汇总、封面代理、Web API、决策/洗版/追更与整理去重联动。"""
from __future__ import annotations

import asyncio
import copy
import os
import time
import types
import unittest
from unittest.mock import patch

from reelay.agent_tools import AgentTools
from reelay.core import health, library, works
from reelay.core.contracts import Decision, ParsedResource, PipelineContext, RawMessage, TaskState
from reelay.core.service.base import ConflictError
from reelay.plugins.episode_tracker import EpisodeTracker
from reelay.plugins.local_library import settings
from reelay.plugins.share_probe import ShareProbe
from reelay.providers.storage.selection import ShareStorage, _select_video_items, describe_share

from tests._local_library_support import (
    FAKE_JPEG,
    LocalLibraryForceCase,
    LocalLibraryRootsCase,
    _movie_nfo,
    _tvshow_nfo,
    _write,
)
from tests.fakes import ServiceCase, WebCase, done_task, message, needs_web


class TestLocalLibraryIntegration(ServiceCase):
    async def asyncSetUp(self):
        self.media_dir = self.root / "Media"
        # 1) 本地剧集：庆余年 S01 E01-E02（1080p）+ S00 E03（特别篇，测试不污染正片 S01E03）
        show = self.media_dir / "剧集/国产剧集/庆余年 (2019)"
        _write(show / "tvshow.nfo", _tvshow_nfo("庆余年", 96162, 2019, genres=("Drama",), countries=("China",)), bom=True)
        _write(show / "poster.jpg", "posterbytes")
        _write(show / "Season 1/庆余年 - S01E01 - 1080p.strm", "https://example/q1")
        _write(show / "Season 1/庆余年 - S01E02 - 1080p.strm", "https://example/q2")
        _write(show / "Specials/庆余年 - S00E03 - 番外.strm", "https://example/qsp3")

        # 2) 本地动漫：葬送的芙莉莲 S01 E01-E02（2160p）
        anime = self.media_dir / "动漫/日本番剧/葬送的芙莉莲 (2023)"
        _write(anime / "tvshow.nfo", _tvshow_nfo("葬送的芙莉莲", 209867, 2023, genres=("Animation",)), bom=True)
        _write(anime / "Season 1/葬送的芙莉莲 - S01E01 - 2160p.strm", "https://example/f1")
        _write(anime / "Season 1/葬送的芙莉莲 - S01E02 - 2160p.strm", "https://example/f2")

        # 3) 本地电影：流浪地球2（1080p）与 妖猫传（2160p）与 无清晰度老片
        m1 = self.media_dir / "电影/国产电影/流浪地球2 (2023)"
        _write(m1 / "流浪地球2 (2023) - 1080p.strm", "https://example/m1")
        _write(m1 / "流浪地球2 (2023) - 1080p.nfo", _movie_nfo("流浪地球2", 842675, 2023, genres=("科幻",)), bom=True)
        _write(m1 / "poster.jpg", "m1poster")

        m2 = self.media_dir / "电影/国产电影/妖猫传 (2017)"
        _write(m2 / "妖猫传 (2017) - 2160p.strm", "https://example/m2")
        _write(m2 / "妖猫传 (2017) - 2160p.nfo", _movie_nfo("妖猫传", 434221, 2017, genres=("奇幻",)), bom=True)

        m3 = self.media_dir / "电影/欧美电影/未知画质片 (2020)"
        _write(m3 / "未知画质片 (2020).strm", "https://example/m3")
        _write(m3 / "未知画质片 (2020).nfo", _movie_nfo("未知画质片", 777001, 2020, countries=("United States",)), bom=True)

        await self._enable_local_library()

    async def _enable_local_library(self, **overrides):
        cfg = self.service.get_config()
        section = {
            **settings.DEFAULTS,
            "enabled": True,
            "roots": [{"path": str(self.media_dir), "type": "auto"}],
            **overrides,
        }
        cfg["plugins"]["local_library"] = section
        self.configure(cfg)
        plugin = self.pl.reg.action("local_library", "scan")
        with self.pl.scope():
            res = await plugin({})
        self.assertFalse(res.get("queued"))

    def _tv_ctx(self, title: str, tmdbid: int, episodes: list[int], *, season: int = 1,
                resolution: str = "1080p", mode: str = "auto") -> PipelineContext:
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="1", text="https://115.com/s/sc",
                                             urls=["https://115.com/s/sc"]))
        ctx.parsed = ParsedResource(
            is_media=True, title=title, media_type="tv", season=season, episodes=episodes,
            resolution=resolution, share_code="sc", confidence=0.95, raw_fields={"tmdbid": tmdbid},
        )
        ctx.meta["tmdb"] = {"matched": True, "tmdbid": tmdbid, "kind": "tv"}
        ctx.source_rule = {"approval_mode": mode, "filters": {}}
        return ctx

    def _movie_ctx(self, title: str, tmdbid: int, *, resolution: str | None = "1080p",
                   mode: str = "auto") -> PipelineContext:
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="1", text="https://115.com/s/sc",
                                             urls=["https://115.com/s/sc"]))
        ctx.parsed = ParsedResource(
            is_media=True, title=title, media_type="movie", resolution=resolution,
            share_code="sc", confidence=0.95, raw_fields={"tmdbid": tmdbid},
        )
        ctx.meta["tmdb"] = {"matched": True, "tmdbid": tmdbid, "kind": "movie"}
        ctx.source_rule = {"approval_mode": mode, "filters": {}}
        return ctx

    async def test_decision_episode_dedup_season0_isolation_and_optional_upgrade(self):
        decider = self.pl.reg.get_provider("decision", "subscription")
        await self.service.add_subscription({"title": "庆余年", "season": 1, "tmdbid": 96162, "total": 3})

        # E01-E02 已在本地库且分享清单确认为 E01-E02 → 直接 SKIP 且轨迹含「去重命中」
        c_dup = self._tv_ctx("庆余年", 96162, [1, 2], resolution="1080p")
        c_dup.meta["share"] = {"status": "ok", "season": 1, "episodes": [1, 2], "pairs": [[1, 1], [1, 2]]}
        with self.pl.scope():
            self.assertEqual(await decider.decide(c_dup), Decision.SKIP)
        self.assertTrue(any("去重命中" in line for line in c_dup.trail))

        # E03 只有特别篇 S00E03，正片 S01E03 尚未入库 → 订阅自动放行 SAVE！
        c_new = self._tv_ctx("庆余年", 96162, [3], resolution="1080p", mode="manual")
        with self.pl.scope():
            self.assertEqual(await decider.decide(c_new), Decision.SAVE)

        # 开启剧集高画质洗版确认：本地 1080p + 新消息 2160p → 转人工 ASK，即使已订阅也不自动 SAVE
        await self._enable_local_library(upgrade_better_quality=True)
        c_up = self._tv_ctx("庆余年", 96162, [1, 2], resolution="2160p", mode="auto")
        with self.pl.scope():
            self.assertEqual(await decider.decide(c_up), Decision.ASK)
        self.assertTrue(any("洗版" in line for line in c_up.trail))

    async def test_decision_movie_skip_same_or_lower_and_upgrade_ask(self):
        decider = self.pl.reg.get_provider("decision", "subscription")

        # 妖猫传本地已有 2160p：来 1080p 或 2160p 均 SKIP
        for res in ("1080p", "2160p"):
            c = self._movie_ctx("妖猫传", 434221, resolution=res, mode="auto")
            with self.pl.scope():
                self.assertEqual(await decider.decide(c), Decision.SKIP)
            self.assertTrue(any("去重命中" in line for line in c.trail))

        # 流浪地球2 本地只有 1080p：来 2160p 即使 auto 模式也转人工 ASK 洗版！
        c_up = self._movie_ctx("流浪地球2", 842675, resolution="2160p", mode="auto")
        with self.pl.scope():
            self.assertEqual(await decider.decide(c_up), Decision.ASK)
        self.assertTrue(any("洗版" in line for line in c_up.trail))

        # 本地清晰度未知：来 2160p 保守转人工 ASK
        c_unk = self._movie_ctx("未知画质片", 777001, resolution="2160p", mode="auto")
        with self.pl.scope():
            self.assertEqual(await decider.decide(c_unk), Decision.ASK)

        # movie_policy=skip_all：直接跳过
        await self._enable_local_library(movie_policy="skip_all")
        c_all = self._movie_ctx("流浪地球2", 842675, resolution="2160p", mode="auto")
        with self.pl.scope():
            self.assertEqual(await decider.decide(c_all), Decision.SKIP)

    async def test_transfer_excludes_episodes_already_in_local_library(self):
        """合集包含 E01-E03，本地库已有 E01-E02 → 转存准备只取 E03。"""
        seen_stored: list[list[int]] = []

        class RecordingStorage:
            name = "p115"

            async def prepare(self, ctx: PipelineContext) -> dict:
                seen_stored.extend(ctx.ns("storage").get("stored_episodes") or [])
                return {"files": [{"id": "3", "name": "庆余年.S01E03.mkv", "season": 1, "episode": 3}],
                        "season": 1, "episodes": [3], "pairs": [[1, 3]], "temp_cid": "t"}

            async def save(self, ctx: PipelineContext) -> dict:
                return {"landed": [{"id": "3", "name": "庆余年.S01E03.mkv", "size": 1024}],
                        "storage_verified": True, "verified": True}

            async def verify(self, ctx: PipelineContext) -> dict:
                return await self.save(ctx)

            async def abandon(self, ctx: PipelineContext) -> None:
                return None

        self.pl.reg.providers["storage"]["p115"] = RecordingStorage()
        ctx = self._tv_ctx("庆余年", 96162, [1, 2, 3], resolution="1080p")
        ctx.state = TaskState.QUEUED
        ctx.save_dir_alias = "默认"
        self.store.save_task(ctx)

        await self.pl.execute_save(ctx)
        self.assertIn([1, 1], seen_stored)
        self.assertIn([1, 2], seen_stored)
        self.assertNotIn([1, 3], seen_stored)

    async def test_subscriptions_and_episode_tracker_merge_local_library(self):
        # Reelay 自己只转存了 E03，本地库里有 E01-E02
        done_task(self.store, "q3", title="庆余年", media_type="tv", episodes=(3,), tmdbid=96162)
        await self.service.add_subscription({"title": "庆余年", "season": 1, "tmdbid": 96162, "total": 3})

        subs = self.service.list_subscriptions()["items"]
        self.assertEqual(subs[0]["have"], [1, 2, 3])
        self.assertEqual(subs[0]["missing"], [])

        # 每日缺集巡检应自动把订阅标为已完结（3 集全部齐了，且不发缺集告警）
        tracker = EpisodeTracker()
        daily_ctx = PipelineContext(raw=RawMessage(source="system", msg_id="daily", text=""))
        with self.pl.scope(), patch("reelay.core.tmdb.api_key", return_value=""):
            await tracker.handle(daily_ctx)
        subs_after = self.service.list_subscriptions()["items"]
        self.assertIsNotNone(subs_after[0]["finished"])
        self.assertEqual(subs_after[0]["finished"]["episodes"], 3)

    async def test_inbox_advice_library_merge_artwork_and_mcp_search(self):
        # 收件箱里有一条流浪地球2 2160p（本地库有 1080p）→ 建议文案明确提示本地影视库已有 1080p
        pending = self._movie_ctx("流浪地球2", 842675, resolution="2160p", mode="manual")
        pending.state = TaskState.PENDING_APPROVAL
        self.store.save_task(pending)
        inbox_items = self.service.inbox()["items"]
        advice = inbox_items[0]["advice"]
        self.assertEqual(advice["action"], "review")
        self.assertIn("本地影视库已有", advice["text"])
        self.assertIn("1080p", advice["text"])

        # Reelay 自己入库了庆余年 E03 → 媒体库页合并后 庆余年 source=both 且集数为 [1,2,3]；葬送的芙莉莲 source=local
        done_task(self.store, "q3", title="庆余年", media_type="tv", episodes=(3,), tmdbid=96162)
        lib_all = self.service.library()
        self.assertTrue(lib_all["has_local"])
        by_title = {g["title"]: g for g in lib_all["groups"]}
        self.assertEqual(by_title["庆余年"]["source"], "both")
        self.assertEqual(by_title["庆余年"]["episodes"], [1, 2, 3])
        self.assertEqual(by_title["葬送的芙莉莲"]["source"], "local")
        self.assertEqual(by_title["葬送的芙莉莲"]["storage_kind"], "strm")
        self.assertEqual(by_title["葬送的芙莉莲"]["bytes"], 0)

        # 来源筛选
        only_reelay = self.service.library(source="reelay")
        self.assertEqual([g["title"] for g in only_reelay["groups"]], ["庆余年"])
        only_local = self.service.library(source="local")
        self.assertEqual(only_local["total_groups"], 5)

        # MCP / Agent 问答：查 4K 日本动画 → 命中本地库里的《葬送的芙莉莲》
        tools = AgentTools(self.service)
        found = tools.search_library(media_type="anime", min_resolution="2160p", origin_country="JP")
        self.assertEqual([i["title"] for i in found["items"]], ["葬送的芙莉莲"])
        self.assertEqual(found["items"][0]["source"], "local")

        # 本地海报白名单解析 + 防穿越
        poster_url = by_title["流浪地球2"]["poster_path"]
        self.assertTrue(poster_url.startswith("/api/library/artwork/"))
        token = poster_url.rsplit("/", 1)[-1]
        resolved = self.pl.external_artwork(token)
        self.assertIsNotNone(resolved)
        resolved_root, resolved_parts, resolved_mime = resolved
        self.assertEqual(resolved_mime, "image/jpeg")
        self.assertEqual((resolved_root.joinpath(*resolved_parts)).read_text(encoding="utf-8"), "m1poster")
        self.assertIsNone(self.pl.external_artwork("../etc/passwd"))
        self.assertIsNone(self.pl.external_artwork("deadbeef000000000000"))

    async def test_approved_episode_upgrade_transfers_only_approved_pairs_and_survives_recheck(self):
        """#1 & #35: 批准剧集洗版后首次选集和恢复清单均放行获准洗版的集，同时继续跳过其他已存集。"""
        await self._enable_local_library(upgrade_better_quality=True)
        # 庆余年本地已有 S01E01(1080p) 与 S01E02(1080p)；再把 E02 改成 2160p
        _write(self.media_dir / "剧集/国产剧集/庆余年 (2019)/Season 1/庆余年 - S01E02 - 2160p.strm", "https://example/q2-4k")
        await self._enable_local_library(upgrade_better_quality=True)

        decider = self.pl.reg.get_provider("decision", "subscription")
        # 1) 纯洗版 + 同画质重复混合：E01(1080p→2160p 可洗版) + E02(已有 2160p 不洗版) + E03(新集)
        ctx = self._tv_ctx("庆余年", 96162, [1, 2, 3], resolution="2160p", mode="auto")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        self.assertEqual(ctx.meta["external_library"]["upgrade_pairs"], [[1, 1]])
        ctx.state = TaskState.PENDING_APPROVAL
        ctx.save_dir_alias = "默认"
        self.store.save_task(ctx)

        # 批准后标记 upgrade_approved=True
        await self.service.approve(ctx.task_id)
        approved = self.store.get_task(ctx.task_id)
        self.assertTrue(approved.meta["external_library"]["upgrade_approved"])

        transferred: list[tuple[int, int]] = []

        class UpgradeStorage:
            name = "p115"

            async def prepare(self, task_ctx: PipelineContext) -> dict:
                stored = {tuple(x) for x in task_ctx.ns("storage").get("stored_episodes") or []}
                # 获准洗版的 (1, 1) 不在 stored 中，但已有 2160p 的 (1, 2) 仍在 stored 中
                assert (1, 1) not in stored and (1, 2) in stored, f"unexpected stored={stored}"
                return {
                    "files": [
                        {"id": "1", "name": "庆余年.S01E01.2160p.mkv", "season": 1, "episode": 1},
                        {"id": "3", "name": "庆余年.S01E03.2160p.mkv", "season": 1, "episode": 3},
                    ],
                    "season": 1, "episodes": [1, 3], "pairs": [[1, 1], [1, 3]], "temp_cid": "t",
                }

            async def save(self, task_ctx: PipelineContext) -> dict:
                for f in task_ctx.ns("storage")["manifest"]["files"]:
                    transferred.append((f["season"], f["episode"]))
                return {
                    "landed": [{"id": f["id"], "name": f["name"], "size": 1024}
                               for f in task_ctx.ns("storage")["manifest"]["files"]],
                    "storage_verified": True, "verified": True,
                }

            async def verify(self, task_ctx: PipelineContext) -> dict:
                return await self.save(task_ctx)

            async def abandon(self, task_ctx: PipelineContext) -> None:
                return None

        self.pl.reg.providers["storage"]["p115"] = UpgradeStorage()
        await self.pl.execute_save(approved)
        self.assertEqual(transferred, [(1, 1), (1, 3)])
        self.assertNotEqual(self.store.get_task(ctx.task_id).state, TaskState.SKIPPED)

    async def test_episodes_from_share_does_not_skip_when_share_has_missing_episode(self):
        """#2: episodes_from=share（默认）消息只写已存 E01，但分享探测有 E01+E02，不跳过且订阅可放行。"""
        await self.service.add_subscription({"title": "庆余年", "season": 1, "tmdbid": 96162, "total": 5})
        decider = self.pl.reg.get_provider("decision", "subscription")

        ctx_share = self._tv_ctx("庆余年", 96162, [1], resolution="1080p", mode="manual")
        ctx_share.meta["share"] = {"status": "ok", "season": 1, "episodes": [1, 2, 3], "pairs": [[1, 1], [1, 2], [1, 3]]}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_share), Decision.SAVE)

        # episodes_from=message 时才按消息集数跳过
        ctx_msg = self._tv_ctx("庆余年", 96162, [1], resolution="1080p", mode="manual")
        ctx_msg.source_rule["episodes_from"] = "message"
        ctx_msg.meta["share"] = {"status": "ok", "season": 1, "episodes": [1, 2, 3], "pairs": [[1, 1], [1, 2], [1, 3]]}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_msg), Decision.SKIP)

    async def test_s00_internal_does_not_finish_s01_and_tracker_refreshes_disk_first(self):
        """#3 & #4: Reelay 内部 S00 不污染 S01；每日追更前先刷新外部库，磁盘删集后不会误完结订阅。"""
        # #3: Reelay 仅有 S00E03，本地仅有 S01E01-02，订阅 S01 总数 3 → 仍缺 E03，绝不完结
        done_task(self.store, "sp3", title="庆余年", media_type="tv", season=0, episodes=(3,), tmdbid=96162)
        await self.service.add_subscription({"title": "庆余年", "season": 1, "tmdbid": 96162, "total": 3})
        subs = self.service.list_subscriptions()["items"]
        self.assertEqual(subs[0]["have"], [1, 2])

        tracker = EpisodeTracker()
        daily_ctx = PipelineContext(raw=RawMessage(source="system", msg_id="d1", text=""))
        with self.pl.scope(), patch("reelay.core.tmdb.api_key", return_value=""):
            await tracker.handle(daily_ctx)
        self.assertIsNone(self.service.list_subscriptions()["items"][0]["finished"])
        report = self.pl.query("episode_report") or {}
        self.assertEqual(report["series"]["庆余年|S01"]["missing"], [3])

        # #4: 先把 E03 放进本地库并扫描（快照显示齐集 1..3），再从磁盘删掉 E03，然后直接跑巡检
        ep3 = _write(self.media_dir / "剧集/国产剧集/庆余年 (2019)/Season 1/庆余年 - S01E03 - 1080p.strm", "https://example/q3")
        await self._enable_local_library()
        self.assertEqual(self.service.list_subscriptions()["items"][0]["have"], [1, 2, 3])
        ep3.unlink()  # 巡检前磁盘已移走 E03，尚未手动重扫
        with self.pl.scope(), patch("reelay.core.tmdb.api_key", return_value=""):
            await tracker.handle(daily_ctx)
        # EpisodeTracker 先显式刷新了本地库，因此看到的是最新 [1, 2]，没有误标完结
        sub_after = self.service.list_subscriptions()["items"][0]
        self.assertIsNone(sub_after["finished"])
        self.assertEqual(sub_after["have"], [1, 2])

    async def test_anime_movie_per_episode_ranks_share_resolution_and_multi_plugin_isolation(self):
        """#23 #24 #27: 动画电影走电影去重；单集画质不跨集继承；分享探测清晰度参与洗版；多插件策略隔离。"""
        decider = self.pl.reg.get_provider("decision", "subscription")

        # #23: 解析为 anime 但 TMDB kind=movie → 命中 skip_all
        await self._enable_local_library(movie_policy="skip_all")
        ctx_anime_mov = self._movie_ctx("流浪地球2", 842675, resolution="2160p", mode="auto")
        ctx_anime_mov.parsed.media_type = "anime"
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_anime_mov), Decision.SKIP)

        # #24: Reelay 已有 E04（无逐集画质），本地只有 E01-E02（1080p）；来 2160p E04 不应继承 E01 的 1080p
        await self._enable_local_library(upgrade_better_quality=True)
        done_task(self.store, "q4", title="庆余年", media_type="tv", episodes=(4,), tmdbid=96162)
        ctx_e4 = self._tv_ctx("庆余年", 96162, [4], resolution="2160p", mode="auto")
        ctx_e4.meta["share"] = {"status": "ok", "season": 1, "episodes": [4], "pairs": [[1, 4]]}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_e4), Decision.SKIP)

        # #24 反向: 消息没写清晰度，但分享探测确认 2160p → 命中洗版转人工 ASK
        ctx_share_res = self._tv_ctx("庆余年", 96162, [1], resolution="", mode="auto")
        ctx_share_res.parsed.resolution = None
        ctx_share_res.meta["share"] = {"status": "ok", "resolution": "2160p", "pairs": [[1, 1]]}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_share_res), Decision.ASK)

        # #27: 多插件隔离（A 持有剧集且 upgrade=False；B 不持有该剧且 upgrade=True → 不应误 ASK）
        work = works.identity("孤剧", 2024, 55501, kind="tv")
        merged = works.merge_series(
            [],
            [
                {"work": work, "name": "孤剧", "season": 1, "episodes": [1],
                 "episode_ranks": {1: 3}, "upgrade_better_quality": False},
                {"work": works.identity("他剧", 2024, 55502, kind="tv"), "name": "他剧", "season": 1,
                 "episodes": [1], "episode_ranks": {1: 3}, "upgrade_better_quality": True},
            ],
        )
        rank, allow = works.external_episode_info(merged, work, 1, 1)
        self.assertEqual((rank, allow), (3, False))

        # #27: 两个外部库返回同一部作品、Reelay 无记录 → source 仍是 local 而非 both
        ext_a = {"title": "双外剧", "year": 2024, "media_type": "tv", "tmdbid": 8888, "seasons": {"1": [1]},
                 "episodes": [1], "best_rank": 3, "bytes": 0, "files": ["a/E01.strm"], "updated_at": 10.0,
                 "source": "local", "storage_kind": "strm"}
        ext_b = {**ext_a, "seasons": {"1": [2]}, "episodes": [2], "files": ["b/E02.strm"]}
        combined = library.merge_library_groups([], [ext_a, ext_b])
        self.assertEqual(len(combined), 1)
        self.assertEqual(combined[0]["source"], "local")

    async def test_library_source_isolation_aliases_remakes_bytes_and_punctuation_search(self):
        """#20 #21 #26 #29 #30 #39: 身份年区分、单边 ID 合并、来源隔离、别名搜索与订阅、双库体积/文件、纯标点搜索。"""
        # #20: 两部无 ID 同名不同年翻拍保持为两部；单边有 ID 同名同年份合并为 both
        remake_1 = {"title": "沙丘", "year": 1984, "media_type": "movie", "tmdbid": None, "best_rank": 3,
                    "bytes": 10, "files": ["1984.mkv"], "updated_at": 1.0, "source": "local", "storage_kind": "video"}
        remake_2 = {"title": "沙丘", "year": 2021, "media_type": "movie", "tmdbid": None, "best_rank": 4,
                    "bytes": 20, "files": ["2021.mkv"], "updated_at": 2.0, "source": "local", "storage_kind": "video"}
        res_remake = library.merge_library_groups([], [remake_1, remake_2])
        self.assertEqual(len(res_remake), 2)

        r_only = {"title": "同片", "year": 2023, "media_type": "movie", "tmdbid": 7001, "best_rank": 3,
                  "bytes": 100, "files": ["r.mkv"], "updated_at": 5.0, "source": "reelay", "storage_kind": "cloud"}
        l_noid = {"title": "同片", "year": 2023, "media_type": "movie", "tmdbid": None, "best_rank": 4,
                  "bytes": 200, "files": ["l.mkv"], "updated_at": 6.0, "source": "local", "storage_kind": "video"}
        res_one_id = library.merge_library_groups([r_only], [l_noid])
        self.assertEqual(len(res_one_id), 1)
        self.assertEqual(res_one_id[0]["source"], "both")

        # #21 #29 #30: 同 TMDB ID，Reelay 用中文名存 2160p E02（1 GiB），本地用英文名存 1080p E01（2 GiB）
        gib = 1024 ** 3
        r_tv = {"title": "双语剧", "year": 2024, "media_type": "tv", "tmdbid": 9001, "best_rank": 4,
                "resolution": "2160p", "seasons": {"1": [2]}, "episodes": [2], "bytes": 1 * gib,
                "files": ["cloud/E02.mkv"], "updated_at": 10.0, "source": "reelay", "storage_kind": "cloud"}
        l_tv = {"title": "Bilingual Show", "year": 2024, "media_type": "tv", "tmdbid": 9001, "best_rank": 3,
                "resolution": "1080p", "seasons": {"1": [1]}, "episodes": [1], "bytes": 2 * gib,
                "files": ["local/E01.mkv"], "updated_at": 9.0, "source": "local", "storage_kind": "video"}
        # source=local 严格隔离清晰度、集数、文件、体积
        only_local = library.merge_library_groups([r_tv], [l_tv], source="local")
        self.assertEqual(only_local[0]["episodes"], [1])
        self.assertEqual(only_local[0]["best_rank"], 3)
        self.assertEqual(only_local[0]["files"], ["local/E01.mkv"])
        self.assertEqual(only_local[0]["bytes"], 2 * gib)
        self.assertEqual(library.filter_library(only_local, min_resolution="2160p"), [])
        # #29: 搜索英文别名不改变来源与集数，且筛 reelay 仍命中
        q_all = library.merge_library_groups([r_tv], [l_tv], query="Bilingual")
        self.assertEqual(q_all[0]["source"], "both")
        self.assertEqual(q_all[0]["episodes"], [1, 2])
        self.assertEqual(sorted(q_all[0]["files"]), ["cloud/E02.mkv", "local/E01.mkv"])
        self.assertEqual(q_all[0]["bytes"], 3 * gib)  # #30: 1 GiB + 2 GiB
        q_reelay = library.merge_library_groups([r_tv], [l_tv], query="Bilingual", source="reelay")
        self.assertEqual(len(q_reelay), 1)
        self.assertEqual(q_reelay[0]["episodes"], [2])

        # #26: 同 TMDB ID 异名合并后保留别名，无 ID 订阅按本地名可查到全部集
        merged_series = works.merge_series(
            [{"work": works.identity("片名A", 2024, 9100), "name": "片名A", "season": 1, "episodes": {2}}],
            [{"work": works.identity("片名B", 2024, 9100), "name": "片名B", "season": 1, "episodes": [1]}],
        )
        self.assertEqual(works.episodes(merged_series, works.identity("片名B"), 1), {1, 2})

        # #39: 纯标点搜索不命中全部作品
        self.assertEqual(self.service.library(query="?")["total_groups"], 0)

    async def test_selection_task_snapshot_movie_recheck_race_patch_and_reject_feedback(self):
        """#22 #25 #28 #36 #37 #45: 选集先剔旧集、任务配置快照、排队电影复核、慢准备竞态、修正重算、忽略重复电影不记负样本。"""
        # #25: 分享内已有 E01 有双版本、缺的 E02 唯一 → 剔除已存 E01 后直接选中 E02，不 NeedsManual
        p = ParsedResource(is_media=True, title="庆余年", media_type="tv", season=1)
        videos = [
            {"id": "1a", "name": "庆余年.S01E01.1080p.mkv", "size": 1000},
            {"id": "1b", "name": "庆余年.S01E01.2160p.mkv", "size": 2000},
            {"id": "2", "name": "庆余年.S01E02.2160p.mkv", "size": 2000},
        ]
        sel = _select_video_items(videos, p, stored=[(1, 1)], scope="share")
        self.assertEqual(sel["episodes"], [2])

        # #28: 2160p 待审批洗版改为 720p 后，收件箱动态重算不再显示洗版建议（已确认完整分享清单时回到 reject）
        await self._enable_local_library(upgrade_better_quality=True)
        decider = self.pl.reg.get_provider("decision", "subscription")
        up_ctx = self._tv_ctx("庆余年", 96162, [1], resolution="2160p", mode="auto")
        up_ctx.meta["share"] = {"status": "ok", "season": 1, "episodes": [1], "pairs": [[1, 1]]}
        with self.pl.scope():
            self.assertEqual(await decider.decide(up_ctx), Decision.ASK)
        up_ctx.state = TaskState.PENDING_APPROVAL
        self.store.save_task(up_ctx)
        self.assertEqual(self.service.inbox()["items"][0]["advice"]["action"], "review")
        self.service.patch_parsed(up_ctx.task_id, {"resolution": "720p"})
        self.assertNotIn("external_library", self.store.get_task(up_ctx.task_id).meta)
        self.assertEqual(self.service.inbox()["items"][0]["advice"]["action"], "reject")

        # #45: movie_policy=ask 命中本地库电影后忽略，不记为负向反馈样本
        await self._enable_local_library(movie_policy="ask")
        mov_ask = self._movie_ctx("妖猫传", 434221, resolution="2160p", mode="auto")
        with self.pl.scope():
            self.assertEqual(await decider.decide(mov_ask), Decision.ASK)
        self.assertTrue(mov_ask.meta["external_library"]["movie_in_library"])
        mov_ask.state = TaskState.PENDING_APPROVAL
        self.store.save_task(mov_ask)
        await self.service.reject(mov_ask.task_id)
        self.assertEqual(self.store.recent_feedback(source="@b", kinds=("reject",), limit=10), [])

        # #22 & #36: 自动排队电影在执行前入库（skip_all）→ 执行前复核跳过；且尊重任务配置快照
        await self._enable_local_library(movie_policy="skip_all")
        q_mov = self._movie_ctx("流浪地球2", 842675, resolution="2160p", mode="auto")
        q_mov.state = TaskState.QUEUED
        q_mov.save_dir_alias = "默认"
        self.pl.stamp_config(q_mov)
        self.store.save_task(q_mov)
        # 排队期间关闭插件（当前配置关闭，但任务快照仍是开启+skip_all）
        cfg = self.service.get_config()
        cfg["plugins"]["local_library"]["enabled"] = False
        self.configure(cfg)
        await self.pl.execute_save(q_mov)
        self.assertEqual(self.store.get_task(q_mov.task_id).state, TaskState.SKIPPED)

        # #37: 慢 prepare 期间本地库存补进了 E03 → 发送前 _recheck_manifest 拦截并清理暂存目录
        await self._enable_local_library()
        discarded = []
        saved_calls = []
        scan_action = self.pl.reg.action("local_library", "scan")

        class SlowPrepareStorage:
            name = "p115"

            async def prepare(self, task_ctx: PipelineContext) -> dict:
                # 模拟列分享期间磁盘刚落盘 E03 并刷新了索引（不重配 Pipeline，只直接重扫）
                _write(self.media_dir_ref / "剧集/国产剧集/庆余年 (2019)/Season 1/庆余年 - S01E03 - 1080p.strm", "https://q3")
                with self.pl_ref.scope():
                    await scan_action({})
                return {
                    "files": [{"id": "3", "name": "庆余年.S01E03.mkv", "season": 1, "episode": 3}],
                    "season": 1, "episodes": [3], "pairs": [[1, 3]], "temp_cid": "tmp-race",
                }

            async def save(self, task_ctx: PipelineContext) -> dict:
                saved_calls.append(task_ctx.task_id)
                return {"landed": [], "storage_verified": True, "verified": True}

            async def discard(self, task_ctx: PipelineContext) -> None:
                discarded.append(task_ctx.task_id)

        st = SlowPrepareStorage()
        st.media_dir_ref = self.media_dir
        st.pl_ref = self.pl
        self.pl.reg.providers["storage"]["p115"] = st
        race_ctx = self._tv_ctx("庆余年", 96162, [3], resolution="1080p", mode="auto")
        race_ctx.state = TaskState.QUEUED
        race_ctx.save_dir_alias = "默认"
        self.store.save_task(race_ctx)
        await self.pl.execute_save(race_ctx)
        self.assertEqual(self.store.get_task(race_ctx.task_id).state, TaskState.SKIPPED)
        self.assertEqual(saved_calls, [])
        self.assertEqual(discarded, [race_ctx.task_id])


@needs_web
class TestLocalLibraryWebApi(WebCase):
    def test_extension_actions_library_source_and_artwork_route(self):
        media_dir = self.root / "Media"
        m = media_dir / "电影/国产电影/流浪地球2 (2023)"
        _write(m / "流浪地球2 (2023) - 2160p.strm", "https://example/1")
        _write(m / "流浪地球2 (2023) - 2160p.nfo", _movie_nfo("流浪地球2", 842675, 2023), bom=True)
        (m / "poster.jpg").parent.mkdir(parents=True, exist_ok=True)
        (m / "poster.jpg").write_bytes(FAKE_JPEG)

        client = self.client
        # 1) test_root 动作
        r_ok = client.post("/api/extensions/local_library/actions/test_root", json={"path": str(media_dir)})
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertTrue(r_ok.json()["ok"])
        r_miss = client.post("/api/extensions/local_library/actions/test_root", json={"path": str(media_dir) + "_404"})
        self.assertEqual(r_miss.status_code, 200)
        self.assertEqual(r_miss.json()["status"], "not_found")

        # 2) 保存启用配置并触发 scan 动作
        cfg_resp = client.get("/api/config").json()
        rev = cfg_resp["revision"]
        section = {
            **cfg_resp["config"]["plugins"]["local_library"],
            "enabled": True,
            "roots": [{"path": str(media_dir), "type": "auto"}],
        }
        patch_resp = client.patch("/api/config/sections", json={
            "revision": rev,
            "sections": {"plugins": {**cfg_resp["config"]["plugins"], "local_library": section}},
        })
        self.assertEqual(patch_resp.status_code, 200, patch_resp.text)

        scan_resp = client.post("/api/extensions/local_library/actions/scan", json={})
        self.assertEqual(scan_resp.status_code, 200, scan_resp.text)
        self.assertEqual(scan_resp.json()["stats"]["works"], 1)

        # 3) /api/library?source=local 返回本地作品与海报代理地址
        lib = client.get("/api/library?source=local").json()
        self.assertEqual(lib["total_groups"], 1)
        self.assertTrue(lib["has_local"])
        self.assertEqual(lib["source_counts"]["local"], 1)
        poster = lib["groups"][0]["poster_path"]
        self.assertTrue(poster.startswith("/api/library/artwork/"))

        # 4) /api/library/artwork/{token} 返回固定图片 MIME 与 nosniff，校验光栅魔数，非法 token 404
        img = client.get(poster)
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img.content, FAKE_JPEG)
        self.assertEqual(img.headers.get("content-type"), "image/jpeg")
        self.assertEqual(img.headers.get("x-content-type-options"), "nosniff")
        bad = client.get("/api/library/artwork/nonexistent000000")
        self.assertEqual(bad.status_code, 404)

        # 4b) R8: 伪造非图片字节即使后缀是 .jpg 也返回 404
        (m / "poster.jpg").write_bytes(b"<html>not-a-jpeg</html>")
        self.assertEqual(client.get(poster).status_code, 404)
        (m / "poster.jpg").write_bytes(FAKE_JPEG)

        # 5) #10 & R8: 已索引海报被替换为软链指向库内非图片文件或中间目录替换为软链时均返回 404
        secret_txt = m / "notes.txt"
        _write(secret_txt, "not-an-image")
        (m / "poster.jpg").unlink()
        (m / "poster.jpg").symlink_to(secret_txt)
        symlink_resp = client.get(poster)
        self.assertEqual(symlink_resp.status_code, 404)

        # 中间目录被替换为指向库外真 JPEG 的软链：dirfd O_NOFOLLOW 逐层打开仍拒绝 404
        outside = self.root / "outside_dir"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "poster.jpg").write_bytes(FAKE_JPEG)
        import shutil
        shutil.rmtree(m)
        m.symlink_to(outside)
        self.assertEqual(client.get(poster).status_code, 404)
        m.unlink()
        m.mkdir(parents=True, exist_ok=True)
        (m / "poster.jpg").write_bytes(FAKE_JPEG)

        # 6) #7 & R1: 真实 Worker 心跳为 running（WORKER_STATUS_RUNNING），Web 端全量重建只委托 Worker 排队不清空索引
        self.app.state.service.store.heartbeat("worker", status=health.WORKER_STATUS_RUNNING)
        queued_resp = client.post("/api/extensions/local_library/actions/scan", json={"force": True})
        self.assertEqual(queued_resp.status_code, 200, queued_resp.text)
        self.assertTrue(queued_resp.json()["queued"])
        self.assertTrue(queued_resp.json()["request_id"])
        self.assertGreaterEqual(queued_resp.json()["request_seq"], 1)
        self.assertEqual(client.get("/api/library?source=local").json()["total_groups"], 1)

        # 7) #33: 插件关闭时拒绝排入无人消费的扫描请求
        cfg_now = client.get("/api/config").json()
        disabled_sec = {**cfg_now["config"]["plugins"]["local_library"], "enabled": False}
        p2 = client.patch("/api/config/sections", json={
            "revision": cfg_now["revision"],
            "sections": {"plugins": {**cfg_now["config"]["plugins"], "local_library": disabled_sec}},
        })
        self.assertEqual(p2.status_code, 200, p2.text)
        dis_scan = client.post("/api/extensions/local_library/actions/scan", json={})
        self.assertEqual(dis_scan.status_code, 422)
        self.assertIn("请先启用", dis_scan.json().get("detail", ""))


@needs_web
class TestFifthReviewWebApprovalReplay(WebCase):
    """条目 1 HTTP 端到端：POST /api/tasks/{id}/approve 重放首次载荷返回 409，带独立 confirm_mismatch 与轮次返回 200。"""

    def test_http_approve_replay_returns_409_and_explicit_reconfirm_returns_200(self):
        store = self.app.state.service.store
        ctx = message(text="大片 2160p", msg_id="web_f14")
        ctx.parsed = ParsedResource(
            is_media=True, confidence=0.95, media_type="movie",
            title="大片", year=2024, resolution="2160p", share_code="wf14",
            raw_fields={"tmdbid": 91999},
        )
        ctx.meta["tmdb"] = {"matched": True, "tmdbid": 91999, "kind": "movie"}
        ctx.meta["task"] = {"generation": 1, "approval_round": 2}
        ctx.meta["external_library"] = {
            "movie_in_library": True,
            "existing_resolution": "1080p",
            "existing_rank": 3,
            "actual_resolution": "720p",
            "actual_rank": 2,
            "actual_file": "Film.720p.mkv",
            "upgrade_basis": "mismatch_reconfirm",
        }
        ctx.state = TaskState.PENDING_APPROVAL
        store.save_task(ctx)

        # 重放首次普通批准载荷（空体或仅 save_dir_alias）→ 必须 409 Conflict
        r1 = self.client.post(f"/api/tasks/{ctx.task_id}/approve", json={"save_dir_alias": None})
        self.assertEqual(r1.status_code, 409)
        self.assertEqual(store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)

        # 错轮次二次确认 → 必须 409 Conflict
        r2 = self.client.post(
            f"/api/tasks/{ctx.task_id}/approve",
            json={"confirm_mismatch": True, "approval_round": 1},
        )
        self.assertEqual(r2.status_code, 409)

        # 缺少 approval_round 的强制确认 → 必须 409 Conflict（第六轮 S1）
        r_no_round = self.client.post(
            f"/api/tasks/{ctx.task_id}/approve",
            json={"confirm_mismatch": True},
        )
        self.assertEqual(r_no_round.status_code, 409)

        # 正确轮次 + 明确 confirm_mismatch=true → 200 OK 且设置 movie_force_approved
        r3 = self.client.post(
            f"/api/tasks/{ctx.task_id}/approve",
            json={"confirm_mismatch": True, "approval_round": 2},
        )
        self.assertEqual(r3.status_code, 200)
        done = store.get_task(ctx.task_id)
        self.assertEqual(done.state, TaskState.QUEUED)
        self.assertTrue((done.meta.get("external_library") or {}).get("movie_force_approved"))

    def test_http_unavailable_reconfirm_rejects_plain_or_missing_round_and_accepts_explicit(self):
        """第六轮 S1 HTTP 端到端：索引不可用退回待审后，普通批准、批量批准、缺轮次与错轮次均 409，独立 confirm_unavailable + 轮次 200。"""
        store = self.app.state.service.store
        ctx = message(text="追剧 S01E01-E02", msg_id="web_s1_unav")
        ctx.parsed = ParsedResource(
            is_media=True, confidence=0.95, media_type="tv",
            title="追剧", year=2024, season=1, episodes=[1, 2], resolution="2160p", share_code="ws1u",
            raw_fields={"tmdbid": 96100},
        )
        ctx.meta["tmdb"] = {"matched": True, "tmdbid": 96100, "kind": "tv"}
        ctx.meta["task"] = {"generation": 1, "approval_round": 1}
        ctx.meta["external_library"] = {"unavailable": True}
        ctx.state = TaskState.PENDING_APPROVAL
        store.save_task(ctx)

        # 普通 approve → 409
        self.assertEqual(self.client.post(f"/api/tasks/{ctx.task_id}/approve", json={}).status_code, 409)
        # 批量 approve → 失败计入 failed，任务仍在 PENDING_APPROVAL
        rb = self.client.post("/api/tasks/batch", json={"action": "approve", "task_ids": [ctx.task_id]})
        self.assertEqual(rb.status_code, 200)
        self.assertEqual(rb.json()["done"], 0)
        self.assertEqual(len(rb.json()["failed"]), 1)
        # 缺 approval_round → 409
        self.assertEqual(
            self.client.post(f"/api/tasks/{ctx.task_id}/approve", json={"confirm_unavailable": True}).status_code, 409
        )
        # 错轮次 → 409
        self.assertEqual(
            self.client.post(
                f"/api/tasks/{ctx.task_id}/approve",
                json={"confirm_unavailable": True, "approval_round": 0},
            ).status_code,
            409,
        )
        # 明确 confirm_unavailable + 正确轮次 → 200
        ok = self.client.post(
            f"/api/tasks/{ctx.task_id}/approve",
            json={"confirm_unavailable": True, "approval_round": 1},
        )
        self.assertEqual(ok.status_code, 200)
        done = store.get_task(ctx.task_id)
        self.assertEqual(done.state, TaskState.QUEUED)
        self.assertTrue((done.meta.get("external_library") or {}).get("unavailable_approved"))


class TestLocalLibraryPipelineRegressions(LocalLibraryRootsCase):
    """本地影视库与管线、分享探测、封面代理安全、追更完结及异名并发占位联动回归。"""

    async def test_r2_refresh_failure_or_preserved_root_defers_subscription_finish(self):
        """R2: 扫描 I/O 异常或根目录不可达 preserved=True 时，EpisodeTracker 不凭旧快照永久完结订阅。"""
        show = self.media_dir / "追剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("追剧", 50101, 2024))
        for ep in (1, 2, 3):
            _write(show / f"Season 1/追剧 - S01E{ep:02d} - 1080p.strm", f"https://example/{ep}")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])
        await self.service.add_subscription({"title": "追剧", "season": 1, "tmdbid": 50101, "total": 3})

        # 盘上删掉 E03，再分别模拟 (a) 扫描抛异常 与 (b) 根目录不可达（preserved=True）
        (show / "Season 1/追剧 - S01E03 - 1080p.strm").unlink()
        tracker = EpisodeTracker()
        daily = PipelineContext(raw=RawMessage(source="system", msg_id="d_r2", text=""))

        with self.pl.scope(), patch("reelay.core.tmdb.api_key", return_value=""), \
                patch("reelay.plugins.local_library.scanner.scan_library", side_effect=OSError("disk io error")):
            await tracker.handle(daily)
        self.assertIsNone(self.service.list_subscriptions()["items"][0]["finished"])

        with self.pl.scope(), patch("reelay.core.tmdb.api_key", return_value=""), \
                patch("reelay.plugins.local_library.scanner.inspect_root",
                      return_value={"path": str(self.media_dir), "ok": False, "empty": True,
                                    "status": "not_found", "message": "目录不存在", "warning": None}):
            await tracker.handle(daily)
        self.assertIsNone(self.service.list_subscriptions()["items"][0]["finished"])

        # 未受影响的 Reelay 自身入库记录（1..3）仍可正常完结订阅
        done_task(self.store, "r2_own", title="追剧", media_type="tv", season=1, episodes=(1, 2, 3), tmdbid=50101)
        with self.pl.scope(), patch("reelay.core.tmdb.api_key", return_value=""), \
                patch("reelay.plugins.local_library.scanner.scan_library", side_effect=OSError("disk io error")):
            await tracker.handle(daily)
        self.assertIsNotNone(self.service.list_subscriptions()["items"][0]["finished"])

    async def test_r3_real_available_share_probes_on_demand_instead_of_skipping(self):
        """R3: 默认 episodes_from=share、消息写 E01、本地已有 E01、ShareProbe 仅返回 available 时按需补探测不跳过含 E02 的分享。"""
        show = self.media_dir / "长剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("长剧", 50201, 2024))
        _write(show / "Season 1/长剧 - S01E01 - 1080p.strm", "https://example/1")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])

        describe_calls: list[bool] = []

        class ReadyStorage:
            name = "p115"

            @staticmethod
            def ready() -> bool:
                return True

            @staticmethod
            def inspect_share(parsed, *, describe: bool) -> dict:
                describe_calls.append(describe)
                if not describe:
                    return {"status": "available"}
                return {"status": "ok", "videos": 2, "season": 1, "episodes": [1, 2],
                        "pairs": [[1, 1], [1, 2]], "pair_ranks": {"1:1": 3, "1:2": 3}}

        self.pl.reg.providers["storage"]["p115"] = ReadyStorage()
        ctx = self._tv_ctx("长剧", 50201, [1], mode="auto", share_code="r3_a")
        probe = ShareProbe()
        decider = self.pl.reg.get_provider("decision", "subscription")
        with self.pl.scope():
            await probe.run(ctx)
            self.assertEqual(ctx.meta["share"]["status"], "available")
            verdict = await decider.decide(ctx)
        self.assertEqual(describe_calls, [False, True])
        self.assertEqual(verdict, Decision.SAVE)
        self.assertEqual(ctx.meta["share"]["pairs"], [[1, 1], [1, 2]])

        # episodes_from=message 时仍直接按消息 E01 跳过且不额外列目录
        describe_calls.clear()
        ctx_msg = self._tv_ctx("长剧", 50201, [1], mode="auto", share_code="r3_b")
        ctx_msg.source_rule["episodes_from"] = "message"
        with self.pl.scope():
            await probe.run(ctx_msg)
            self.assertEqual(await decider.decide(ctx_msg), Decision.SKIP)
        self.assertEqual(describe_calls, [False])

    async def test_r4_pre_transfer_movie_recheck_enters_pending_approval_and_discards_stage(self):
        """R4: 自动排队电影在发送前（准备前与清单复核阶段）本地出现同片时，movie_policy=ask 或更高/未知画质回退 PENDING_APPROVAL 并释放占位。"""
        for label, policy, local_res, incoming_res in (
            ("ask_policy", "ask", "1080p", "1080p"),
            ("higher_res", "skip_same_or_lower", "1080p", "2160p"),
            ("unknown_res", "skip_same_or_lower", "1080p", None),
        ):
            with self.subTest(label):
                empty_root = self.root / f"r4_empty_{label}"
                empty_root.mkdir(parents=True, exist_ok=True)
                await self._setup_roots([{"path": str(empty_root), "type": "auto"}], movie_policy=policy)

                ctx = self._movie_ctx("星际穿越", 157336, resolution=incoming_res, mode="auto", share_code=f"r4_{label}")
                ctx.state = TaskState.QUEUED
                ctx.save_dir_alias = "默认"
                self.store.save_task(ctx)

                # 自动放行入队后，本地库才出现同片
                m = empty_root / "星际穿越 (2014)"
                _write(m / f"星际穿越 (2014) - {local_res}.strm", "https://example/interstellar")
                _write(m / f"星际穿越 (2014) - {local_res}.nfo", _movie_nfo("星际穿越", 157336, 2014))
                await self._setup_roots([{"path": str(empty_root), "type": "auto"}], movie_policy=policy)

                saved_calls = 0
                discard_calls = 0

                class RecordingStorage:
                    name = "p115"

                    async def prepare(self, task_ctx):
                        return {"files": [{"id": "1", "name": "Interstellar.mkv"}], "episodes": [], "pairs": [], "staging_cid": 99}

                    async def save(self, task_ctx):
                        nonlocal saved_calls
                        saved_calls += 1
                        return {"landed": [{"id": "1", "name": "Interstellar.mkv", "size": 1024}], "storage_verified": True}

                    async def discard(self, task_ctx):
                        nonlocal discard_calls
                        discard_calls += 1

                with patch.dict(self.pl.reg.providers["storage"], {"p115": RecordingStorage()}):
                    await self.pl.execute_save(ctx)
                after = self.store.get_task(ctx.task_id)
                self.assertEqual(saved_calls, 0)
                self.assertEqual(after.state, TaskState.PENDING_APPROVAL)
                self.assertTrue(after.meta["external_library"]["movie_in_library"])
                # 占位已被原子释放（另一任务可重新占位）
                other = self._movie_ctx("星际穿越", 157336, resolution="2160p", mode="auto", share_code=f"r4_o_{label}")
                other.save_dir_cid = "3"
                self.store.save_task(other)
                self.assertTrue(self.store.claim_resource(other, f"p115:3:r4_{label}"))
                self.store.release_resource(other.task_id)

        # (b) 已有暂存清单（phase=ready）在恢复发送前本地库出现同片 → _recheck_manifest 丢弃暂存并回退 PENDING_APPROVAL
        stage_root = self.root / "r4_stage"
        m2 = stage_root / "星际穿越 (2014)"
        _write(m2 / "星际穿越 (2014) - 1080p.strm", "https://example/interstellar")
        _write(m2 / "星际穿越 (2014) - 1080p.nfo", _movie_nfo("星际穿越", 157336, 2014))
        await self._setup_roots([{"path": str(stage_root), "type": "auto"}], movie_policy="ask")
        ctx_ready = self._movie_ctx("星际穿越", 157336, resolution="2160p", mode="auto", share_code="r4_ready")
        ctx_ready.state = TaskState.QUEUED
        ctx_ready.save_dir_alias = "默认"
        ctx_ready.save_dir_cid = "3"
        ctx_ready.ns("storage").update(
            provider="p115", phase="ready", resource_key="p115:3:r4_ready",
            manifest={"files": [{"id": "1", "name": "Interstellar.2160p.mkv"}], "episodes": [], "pairs": [], "staging_cid": 88},
        )
        self.store.save_task(ctx_ready)

        stage_saves, stage_discards = 0, 0

        class StageStorage:
            name = "p115"

            async def save(self, task_ctx):
                nonlocal stage_saves
                stage_saves += 1
                return {"landed": [], "storage_verified": True}

            async def discard(self, task_ctx):
                nonlocal stage_discards
                stage_discards += 1

        with patch.dict(self.pl.reg.providers["storage"], {"p115": StageStorage()}):
            await self.pl.execute_save(ctx_ready)
        after_ready = self.store.get_task(ctx_ready.task_id)
        self.assertEqual(stage_saves, 0)
        self.assertEqual(stage_discards, 1)
        self.assertEqual(after_ready.state, TaskState.PENDING_APPROVAL)
        self.assertNotIn("manifest", after_ready.meta.get("storage") or {})

    async def test_r5_first_video_resolution_never_authorizes_downgrade_on_other_episode(self):
        """R5: 分享首条 E05=2160p、E01=720p，本地 E01=1080p：决策不给 E01 写洗版，且执行前按实际选中文件复核拦截降级。"""
        show = self.media_dir / "混画质剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("混画质剧", 50501, 2024))
        _write(show / "Season 1/混画质剧 - S01E01 - 1080p.strm", "https://example/e1")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}], upgrade_better_quality=True)

        # (a) describe_share 输出逐集 pair_ranks：E05=2160p(4), E01=720p(2)
        class FakeShareFS:
            def iterdir(self, cid):
                return [
                    {"id": "5", "name": "Show.S01E05.2160p.mkv", "size": 4096, "is_directory": False},
                    {"id": "1", "name": "Show.S01E01.720p.mkv", "size": 1024, "is_directory": False},
                ]

        desc = describe_share(FakeShareFS(), ParsedResource(is_media=True, title="混画质剧", media_type="tv"))
        self.assertEqual(desc["pair_ranks"], {"1:1": 2, "1:5": 4})

        # (b) 决策层：即便 share.resolution 是根首视频 2160p，E01 实际 720p 不写入 upgrade_pairs
        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._tv_ctx("混画质剧", 50501, [1], resolution=None, mode="auto", share_code="r5_a")
        ctx.meta["share"] = {**desc, "resolution": "2160p"}
        with self.pl.scope():
            verdict = await decider.decide(ctx)
        self.assertEqual(verdict, Decision.SAVE)  # E05 缺失 → 放行只转存 E05，不对 E01 触发洗版
        self.assertNotIn("external_library", ctx.meta)

        # (c) 哪怕消息谎称 2160p 并人工批准 E01 洗版，执行前 _recheck_manifest 看到实际文件是 720p 仍拦截且不调用 save
        ctx_lie = self._tv_ctx("混画质剧", 50501, [1], resolution="2160p", mode="auto", share_code="r5_lie")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_lie), Decision.ASK)
        ctx_lie.state = TaskState.PENDING_APPROVAL
        ctx_lie.save_dir_alias = "默认"
        self.store.save_task(ctx_lie)
        await self.service.approve(ctx_lie.task_id)

        save_called = 0
        discard_called = 0

        class DowngradeStorage:
            name = "p115"

            async def prepare(self, task_ctx):
                return {
                    "files": [{"id": "1", "name": "Show.S01E01.720p.mkv", "season": 1, "episode": 1}],
                    "season": 1, "episodes": [1], "pairs": [[1, 1]], "staging_cid": 77,
                }

            async def save(self, task_ctx):
                nonlocal save_called
                save_called += 1
                return {"landed": [], "storage_verified": True}

            async def discard(self, task_ctx):
                nonlocal discard_called
                discard_called += 1

        self.pl.reg.providers["storage"]["p115"] = DowngradeStorage()
        await self.pl.execute_save(self.store.get_task(ctx_lie.task_id))
        self.assertEqual(save_called, 0)
        self.assertEqual(discard_called, 1)
        self.assertEqual(self.store.get_task(ctx_lie.task_id).state, TaskState.SKIPPED)

    async def test_r13_anime_movie_consistent_across_probe_selection_and_library(self):
        """R13: TMDB kind=movie 的动画电影在 ShareProbe、选集器与媒体库聚合全程按电影处理。"""
        ctx = self._movie_ctx("千与千寻", 129, resolution="2160p", media_type="anime", share_code="r13_anime")
        self.assertFalse(ShareProbe._wanted(ctx))

        listing = [{"id": "1", "name": "Spirited.Away.2001.2160p.mkv", "size": 10 * 1024 ** 3, "is_dir": False}]
        sel = ShareStorage._select(ctx, listing)
        self.assertEqual([f["name"] for f in sel["files"]], ["Spirited.Away.2001.2160p.mkv"])
        self.assertEqual(sel["pairs"], [])

        # 入库记录带 meta.tmdb.kind=movie → 按 movie ID 空间与本地电影 tmdbid=129 合并为 both，不与 TV tmdbid=129 碰撞
        lm = self.media_dir / "动画电影/千与千寻 (2001)"
        _write(lm / "千与千寻 (2001) - 1080p.strm", "https://example/sa")
        _write(lm / "千与千寻 (2001) - 1080p.nfo", _movie_nfo("千与千寻", 129, 2001, genres=("Animation",)))
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])

        t_anime_mov = done_task(self.store, "r13m", title="千与千寻", media_type="anime", episodes=(), tmdbid=129)
        t_anime_mov.meta["tmdb"] = {"matched": True, "kind": "movie", "tmdbid": 129}
        self.store.save_task(t_anime_mov)
        t_tv_same_id = done_task(self.store, "r13t", title="同ID剧集", media_type="tv", episodes=(1,), tmdbid=129)
        t_tv_same_id.meta["tmdb"] = {"matched": True, "kind": "tv", "tmdbid": 129}
        self.store.save_task(t_tv_same_id)

        groups = self.service.library()["groups"]
        self.assertEqual(len(groups), 2)
        by_title = {g["title"]: g for g in groups}
        self.assertEqual(by_title["千与千寻"]["source"], "both")
        self.assertEqual(by_title["同ID剧集"]["source"], "reelay")

    async def test_r14_internal_group_library_preserves_year_and_aliases(self):
        """R14: 无 ID 同名不同年内部快照不被 group_library 混并；同 ID 多标题内部快照保留别名可搜。"""
        t1 = done_task(self.store, "r14_1984", title="沙丘", media_type="movie", episodes=(), tmdbid=None)
        t1.parsed.year = 1984
        self.store.save_task(t1)
        t2 = done_task(self.store, "r14_2021", title="沙丘", media_type="movie", episodes=(), tmdbid=None)
        t2.parsed.year = 2021
        self.store.save_task(t2)

        dune = [g for g in self.service.library()["groups"] if g["title"] == "沙丘"]
        self.assertEqual(len(dune), 2)
        self.assertEqual({g["year"] for g in dune}, {1984, 2021})
        self.assertTrue(all(g["tasks"] == 1 for g in dune))

        done_task(self.store, "r14_cn", title="庆余年", media_type="tv", episodes=(1,), tmdbid=96162)
        done_task(self.store, "r14_en", title="Joy of Life", media_type="tv", episodes=(2,), tmdbid=96162)
        found = self.service.library(query="Joy of Life")["groups"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["episodes"], [1, 2])

    async def test_r17_two_approved_upgrade_tasks_do_not_both_save_same_episode(self):
        """R17: 两条不同分享均以 E01(1080p→2160p) 获批，第一条落库后第二条必须命中内核去重跳过，仅调用 1 次 save。"""
        show = self.media_dir / "双洗版剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("双洗版剧", 51701, 2024))
        _write(show / "Season 1/双洗版剧 - S01E01 - 1080p.strm", "https://example/e1-1080")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}], upgrade_better_quality=True)

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx_a = self._tv_ctx("双洗版剧", 51701, [1], resolution="2160p", mode="auto", share_code="r17_a")
        ctx_b = self._tv_ctx("双洗版剧", 51701, [1], resolution="2160p", mode="auto", share_code="r17_b")
        for ctx in (ctx_a, ctx_b):
            with self.pl.scope():
                self.assertEqual(await decider.decide(ctx), Decision.ASK)
            ctx.state = TaskState.PENDING_APPROVAL
            ctx.save_dir_alias = "默认"
            self.store.save_task(ctx)
            await self.service.approve(ctx.task_id)

        saves: list[str] = []

        class RecordingUpgradeStorage(ShareStorage):
            name = "p115"

            async def prepare(self, task_ctx):
                listing = [{"id": "1", "name": "Show.S01E01.2160p.mkv", "size": 2048, "is_dir": False}]
                sel = await self.select(task_ctx, listing)
                return {**sel, "to_cid": task_ctx.save_dir_cid, "staging_cid": 11}

            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {
                    "landed": [{"id": f["id"], "name": f["name"], "size": 2048}
                               for f in task_ctx.ns("storage")["manifest"]["files"]],
                    "storage_verified": True, "verified": True,
                }

            async def discard(self, task_ctx):
                return None

        self.pl.reg.providers["storage"]["p115"] = RecordingUpgradeStorage()
        await self.pl.execute_save(self.store.get_task(ctx_a.task_id))
        await self.pl.execute_save(self.store.get_task(ctx_b.task_id))

        self.assertEqual(saves, [ctx_a.task_id])
        self.assertEqual(self.store.get_task(ctx_b.task_id).state, TaskState.SKIPPED)

    async def test_t2_and_t12_share_probe_error_and_disabled_probe_respect_switch_and_never_skip(self):
        """T2 & T12: ShareProbe 超时得 error/issue 时不按消息旧集 SKIP；关闭 share_probe 时绝不发 inspect_share。"""
        show = self.media_dir / "探剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("探剧", 60201, 2024))
        _write(show / "Season 1/探剧 - S01E01 - 1080p.strm", "https://example/e1")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}])

        calls: list[bool] = []

        class FlakyStorage:
            name = "p115"

            @staticmethod
            def ready() -> bool:
                return True

            @staticmethod
            def inspect_share(parsed, *, describe: bool) -> dict:
                calls.append(describe)
                raise TimeoutError("115 read timeout")

        probe = ShareProbe()
        decider = self.pl.reg.get_provider("decision", "subscription")
        with patch.dict(self.pl.reg.providers["storage"], {"p115": FlakyStorage()}), self.pl.scope():
            ctx = self._tv_ctx("探剧", 60201, [1], mode="auto", share_code="t2_err")
            await probe.run(ctx)
            self.assertEqual(ctx.meta["share"]["status"], "error")
            # T2: status=error 时不能凭消息 E01 整包 SKIP，应留给 prepare 选集去重
            self.assertEqual(await decider.decide(ctx), Decision.SAVE)

            ctx_issue = self._tv_ctx("探剧", 60201, [1], mode="auto", share_code="t2_issue")
            ctx_issue.meta["share"] = {"status": "issue", "note": "命名歧义"}
            self.assertEqual(await decider.decide(ctx_issue), Decision.SAVE)

        # T12: 显式关闭 share_probe 与 local_library，只留 Reelay 自有 E01 去重，绝不调用 inspect_share
        done_task(self.store, "t12_e1", title="自有剧", media_type="tv", episodes=(1,), tmdbid=60299)
        calls.clear()
        cfg_off = {
            **self.CFG,
            "plugins": {
                "share_probe": {"enabled": False},
                "local_library": {"enabled": False},
            },
        }
        self.configure(cfg_off)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": FlakyStorage()}), self.pl.scope():
            ctx_off = self._tv_ctx("自有剧", 60299, [1], mode="auto", share_code="t12_sc")
            verdict = await decider.decide(ctx_off)
        self.assertEqual(calls, [])
        self.assertEqual(verdict, Decision.SAVE)

    def test_t3_real_p115_share_adapter_preserves_vdi_into_pair_ranks(self):
        """T3: 真实 115 P115Share/list_share/_dir_item 保留逐文件 vdi，经 describe_share 准确产出 pair_ranks。"""
        from reelay.providers.storage.drive import P115Share

        class Fake115Client:
            @staticmethod
            def share_snap(payload, timeout=30):
                return {
                    "state": True,
                    "data": {
                        "count": 2,
                        "list": [
                            {"fid": "101", "cid": "0", "n": "Show.S01E01.mkv", "s": 4096, "vdi": 5},
                            {"fid": "102", "cid": "0", "n": "Show.S01E02.mkv", "s": 2048, "vdi": 4},
                        ],
                    },
                }

        share = P115Share(Fake115Client(), "sc_vdi", "")
        desc = describe_share(share, ParsedResource(is_media=True, title="Show", media_type="tv"))
        self.assertEqual(desc["status"], "ok")
        self.assertEqual(desc["pair_ranks"], {"1:1": 4, "1:2": 3})

    async def test_t4_movie_trailer_720p_never_causes_2160p_feature_to_skip(self):
        """T4: 电影分享首条 720p 预告、唯一正片 2160p，本地有 1080p 且消息无清晰度 → 不按预告 SKIP，转人工确认。"""
        from reelay.providers.storage.selection import share_root_facts

        m = self.media_dir / "正片电影 (2023)"
        _write(m / "正片电影 (2023) - 1080p.strm", "https://example/f")
        _write(m / "正片电影 (2023) - 1080p.nfo", _movie_nfo("正片电影", 60401, 2023))
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}], movie_policy="skip_same_or_lower")

        facts = share_root_facts(
            [
                {"name": "Trailer.720p.mkv", "size": 50 * 1024 ** 2, "vdi": None},
                {"name": "Film.2160p.mkv", "size": 20 * 1024 ** 3, "vdi": 5},
            ],
            True,
        )
        self.assertEqual(facts["resolution"], "2160p")
        self.assertEqual(facts["root"]["videos"], 2)

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._movie_ctx("正片电影", 60401, resolution=None, mode="auto", share_code="t4_mv")
        # 即便 share.resolution 被写成了 720p，多视频根摘要也不能替正片作跳过决定
        ctx.meta["share"] = {"status": "available", "resolution": "720p", "root": {"videos": 2, "size": 20 * 1024 ** 3}}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)

    async def test_t6_and_t7_reorganize_idempotent_and_internal_4k_blocks_later_same_upgrade(self):
        """T6 & T7: 重整旧任务 A 不把 dedup 所有者从 B 改回 A；A 落地 2160p 后外部仍 1080p 时，新来 2160p B 直接 SKIP。"""
        show = self.media_dir / "洗版剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("洗版剧", 60601, 2024))
        _write(show / "Season 1/洗版剧 - S01E01 - 1080p.strm", "https://example/1080")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}], upgrade_better_quality=True)

        # A（1080p）先落库，B（2160p）后落库
        task_a = done_task(self.store, "t6_a", title="洗版剧", media_type="tv", resolution="1080p", episodes=(1,), tmdbid=60601)
        task_b = done_task(self.store, "t6_b", title="洗版剧", media_type="tv", resolution="2160p", episodes=(1,), tmdbid=60601)
        work = works.identity("洗版剧", 2024, 60601, kind="tv")
        self.assertEqual(self.store.stored_episode_owners(work, "2", "p115")[(1, 1)], {task_b.task_id})

        # T6: 让 A 重放整理阶段（再次调 finish_transfer），所有者必须仍为 B
        task_a.state = TaskState.STORED
        self.store.finish_transfer(task_a)
        self.assertEqual(self.store.stored_episode_owners(work, "2", "p115")[(1, 1)], {task_b.task_id})

        # T7: 此时外部本地库仍是 1080p，但 Reelay 内部已落库 B=2160p；新来的 2160p 任务 C 直接 SKIP，不再误报洗版
        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx_c = self._tv_ctx("洗版剧", 60601, [1], resolution="2160p", mode="auto", share_code="t7_c")
        ctx_c.meta["share"] = {"status": "ok", "season": 1, "episodes": [1], "pairs": [[1, 1]]}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_c), Decision.SKIP)

    async def test_t13_anime_movie_and_tv_filter_tmdb_kind_and_ed2k_describe(self):
        """T13: 同 TMDB ID 的动画电影与动画剧集按 movie/tv 过滤准确，web 返回 tmdb_kind，电驴描述动画电影得 ok。"""
        from reelay.providers.storage.selection import describe_ed2k

        t_mov = done_task(self.store, "t13m", title="动画电影55", media_type="anime", episodes=(), tmdbid=55)
        t_mov.meta["tmdb"] = {"matched": True, "kind": "movie", "tmdbid": 55}
        self.store.save_task(t_mov)
        t_tv = done_task(self.store, "t13t", title="动画剧集55", media_type="anime", episodes=(1,), tmdbid=55)
        t_tv.meta["tmdb"] = {"matched": True, "kind": "tv", "tmdbid": 55}
        self.store.save_task(t_tv)

        movies = self.service.library(media_type="movie")["groups"]
        self.assertEqual([g["title"] for g in movies], ["动画电影55"])
        self.assertEqual(movies[0]["tmdb_kind"], "movie")
        tvs = self.service.library(media_type="tv")["groups"]
        self.assertEqual([g["title"] for g in tvs], ["动画剧集55"])
        self.assertEqual(tvs[0]["tmdb_kind"], "tv")

        ed2k_parsed = ParsedResource(
            is_media=True, title="千与千寻", media_type="anime", episodes=[],
            ed2k=[{"name": "Spirited.Away.2001.2160p.mkv", "size": 10 * 1024 ** 3, "hash": "aa" * 16, "url": "ed2k://|file|a|1|b|/"}],
        )
        desc = describe_ed2k(ed2k_parsed, tmdb_ns={"matched": True, "kind": "movie"})
        self.assertEqual(desc["status"], "ok")

    def test_t14_artwork_reader_nonblock_rejects_fifo(self):
        """T14: 末级文件被替换为 FIFO 管道时，O_NONBLOCK 打开不会阻塞且立即被 S_ISREG 拒绝。"""
        from reelay.web.library import _read_artwork_safe

        fifo = self.media_dir / "poster.jpg"
        os.mkfifo(fifo)
        self.assertIsNone(_read_artwork_safe(self.media_dir, ("poster.jpg",), "image/jpeg"))

    async def test_t16_strict_actual_file_check_blocks_downgrade_even_if_external_removed_or_filename_unranked(self):
        """T16: 外部移走 E01 而内部 1080p 仍在时，实际选中 720p 被拦；外部仍在但实际文件无清晰度标时也不凭消息文案放行。"""
        show = self.media_dir / "严核剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("严核剧", 61601, 2024))
        ep1 = _write(show / "Season 1/严核剧 - S01E01 - 1080p.strm", "https://example/e1")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}], upgrade_better_quality=True)

        # 目标目录 "2"（剧集）内部已有 1080p E01（与 LibraryRouter 路由后的真实目标一致）
        old = self._tv_ctx("严核剧", 61601, [1], resolution="1080p", share_code="t16_old")
        old.save_dir_cid, old.save_dir_alias = "2", "剧集"
        old.ns("storage").update(
            provider="p115",
            identity={"cid": "2", "share_code": "t16_old", "title": "严核剧", "season": 1, "episodes": [1],
                      "work": works.identity("严核剧", 2024, 61601, kind="tv")},
        )
        old.state = TaskState.STORED
        old.result = {"storage_verified": True}
        self.store.save_task(old)
        self.store.finish_transfer(old)

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._tv_ctx("严核剧", 61601, [1], resolution="2160p", mode="auto", share_code="t16_new")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        ctx.state = TaskState.PENDING_APPROVAL
        ctx.save_dir_alias = "默认"
        self.store.save_task(ctx)
        await self.service.approve(ctx.task_id)

        # 外部移走 E01 后重扫，仅剩内部 1080p；实际选中文件是 720p → 绝不能调用 save
        ep1.unlink()
        _write(show / "Season 1/严核剧 - S01E02 - 1080p.strm", "https://example/e2")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}], upgrade_better_quality=True)

        saves = 0

        class LowResStorage(ShareStorage):
            name = "p115"

            async def prepare(self, task_ctx):
                listing = [{"id": "1", "name": "Show.S01E01.720p.mkv", "size": 1024, "is_dir": False}]
                sel = await self.select(task_ctx, listing)
                return {**sel, "to_cid": task_ctx.save_dir_cid, "staging_cid": 51}

            async def save(self, task_ctx):
                nonlocal saves
                saves += 1
                return {"landed": [], "storage_verified": True}

            async def discard(self, task_ctx):
                return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": LowResStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
        self.assertEqual(saves, 0)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.SKIPPED)

        # 情况 (b): 外部 E01=1080p 仍在，消息文案写 2160p 但实际选中文件既无分辨率也无 vdi → 同样拦截不发 save
        _write(show / "Season 1/严核剧 - S01E01 - 1080p.strm", "https://example/e1")
        await self._setup_roots([{"path": str(self.media_dir), "type": "auto"}], upgrade_better_quality=True)
        ctx_unranked = self._tv_ctx("严核剧", 61601, [1], resolution="2160p", mode="auto", share_code="t16_unr")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_unranked), Decision.ASK)
        ctx_unranked.state = TaskState.PENDING_APPROVAL
        ctx_unranked.save_dir_alias = "默认"
        self.store.save_task(ctx_unranked)
        await self.service.approve(ctx_unranked.task_id)

        class UnrankedStorage(ShareStorage):
            name = "p115"

            async def prepare(self, task_ctx):
                listing = [{"id": "1", "name": "Show.S01E01.mkv", "size": 1024, "is_dir": False}]
                sel = await self.select(task_ctx, listing)
                return {**sel, "to_cid": task_ctx.save_dir_cid, "staging_cid": 52}

            async def save(self, task_ctx):
                nonlocal saves
                saves += 1
                return {"landed": [], "storage_verified": True}

            async def discard(self, task_ctx):
                return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": UnrankedStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_unranked.task_id))
        self.assertEqual(saves, 0)
        self.assertEqual(self.store.get_task(ctx_unranked.task_id).state, TaskState.SKIPPED)

    async def test_t17_same_tmdb_different_titles_concurrent_claims_serialize_to_one_save(self):
        """T17: 同 TMDB TV ID 的中英文异名分享并发执行，经 TMDB 规范占位键串行化，仅调用 1 次 save。"""
        ctx_cn = self._tv_ctx("庆余年", 61799, [1], resolution="2160p", mode="auto", share_code="t17_cn")
        ctx_en = self._tv_ctx("Joy of Life", 61799, [1], resolution="2160p", mode="auto", share_code="t17_en")
        for ctx in (ctx_cn, ctx_en):
            ctx.state = TaskState.QUEUED
            ctx.save_dir_alias = "默认"
            self.store.save_task(ctx)

        saves: list[str] = []
        entered_prepare = asyncio.Event()
        release_prepare = asyncio.Event()

        class ConcurrentStorage(ShareStorage):
            name = "p115"

            async def prepare(self, task_ctx):
                entered_prepare.set()
                await release_prepare.wait()
                listing = [{"id": "1", "name": "Show.S01E01.2160p.mkv", "size": 2048, "is_dir": False}]
                sel = await self.select(task_ctx, listing)
                return {**sel, "to_cid": task_ctx.save_dir_cid, "staging_cid": 61}

            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {
                    "landed": [{"id": f["id"], "name": f["name"], "size": 2048}
                               for f in task_ctx.ns("storage")["manifest"]["files"]],
                    "storage_verified": True, "verified": True,
                }

            async def discard(self, task_ctx):
                return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": ConcurrentStorage()}):
            t1 = asyncio.create_task(self.pl.execute_save(self.store.get_task(ctx_cn.task_id)))
            await entered_prepare.wait()
            # 此时 t1 正在 prepare 持占位，t2 并发尝试占位必须被同 TMDB 键挡回 QUEUED
            await self.pl.execute_save(self.store.get_task(ctx_en.task_id))
            self.assertEqual(self.store.get_task(ctx_en.task_id).state, TaskState.QUEUED)
            release_prepare.set()
            await t1
            # t1 完成后再跑 t2 → 命中内核去重跳过
            await self.pl.execute_save(self.store.get_task(ctx_en.task_id))

        self.assertEqual(saves, [ctx_cn.task_id])
        self.assertEqual(self.store.get_task(ctx_en.task_id).state, TaskState.SKIPPED)


class TestLocalLibraryUpgradeAndConflictRegressions(LocalLibraryForceCase):
    """洗版二次确认、整理冲突裁决回滚、多存储命名空间隔离与翻拍去重联动回归。"""

    async def test_f3_nested_movie_share_with_root_trailer_or_subdir_never_skips(self):
        """F3: 根目录只有 720p 预告+正片子目录，或根目录 720p 正片+4K 子目录时，均不凭根摘要 SKIP。"""
        from reelay.providers.storage.drive import share_check
        from reelay.providers.storage.selection import share_root_facts

        root = self.root / "F3"
        _write(root / "沙丘2 (2024)/沙丘2 (2024) - 1080p.strm", "https://example/dune")
        _write(root / "沙丘2 (2024)/沙丘2 (2024) - 1080p.nfo", _movie_nfo("沙丘2", 73001, 2024))
        await self._setup_roots([{"path": str(root), "type": "movie"}], movie_policy="skip_same_or_lower")

        decider = self.pl.reg.get_provider("decision", "subscription")

        # 场景 1：根目录仅有 Trailer.720p.mkv + 正片子目录（cid 无 fid）
        client_trailer = types.SimpleNamespace(share_snap=lambda _p: {
            "state": True,
            "data": {
                "shareinfo": {"forbid_reason": ""},
                "list": [
                    {"fid": "1", "n": "Dune.2.Trailer.720p.mkv", "s": 50_000_000, "vdi": 3},
                    {"cid": "10", "n": "正片目录"},
                ],
            },
        })
        err, entries, complete = share_check(client_trailer, "s1", None)
        self.assertIsNone(err)
        facts1 = share_root_facts(entries, complete)
        self.assertNotIn("resolution", facts1)
        ctx1 = self._movie_ctx("沙丘2", 73001, resolution=None, mode="auto", share_code="f3_1")
        ctx1.meta["share"] = {"status": "available", **facts1}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx1), Decision.ASK)

        # 场景 2：根目录有 720p 正片 + 4K 子目录（has_dirs=True → 不把根视频数 1 当成整份分享唯一视频）
        client_nested = types.SimpleNamespace(share_snap=lambda _p: {
            "state": True,
            "data": {
                "shareinfo": {"forbid_reason": ""},
                "list": [
                    {"fid": "1", "n": "Dune.2.720p.mkv", "s": 2_000_000_000, "vdi": 3},
                    {"cid": "20", "n": "4K原盘"},
                ],
            },
        })
        _, entries2, complete2 = share_check(client_nested, "s2", None)
        facts2 = share_root_facts(entries2, complete2)
        self.assertTrue((facts2.get("root") or {}).get("has_dirs"))
        ctx2 = self._movie_ctx("沙丘2", 73001, resolution=None, mode="auto", share_code="f3_2")
        ctx2.meta["share"] = {"status": "available", **facts2}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx2), Decision.ASK)

    async def test_f4_legacy_task_reorganize_never_reclaims_owner_from_newer_version(self):
        """F4: 升级前旧快照 A（不含 dedup_committed）通过真实 reorganize → execute_save 重整，不把 owner 从 B 改回 A。"""
        # 1) 旧版任务 A（1080p，与 done_task 同年 2026 / 同 dedup 键）：去掉 storage.dedup_committed 模拟升级前 NEED_MANUAL 快照
        task_a = self._tv_ctx("旧任务剧", 74001, [1], resolution="1080p", share_code="f4_a")
        task_a.parsed.year = 2026
        work = works.identity("旧任务剧", 2026, 74001, kind="tv")
        task_a.save_dir_alias, task_a.save_dir_cid = "剧集", "2"
        task_a.result = {"storage_verified": True, "verified": False}
        task_a.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"files": [{"id": "10", "name": "Show.S01E01.1080p.mkv", "size": 1000, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": "10", "name": "Show.S01E01.1080p.mkv", "size": 1000}],
            identity={"provider": "p115", "cid": "2", "share_code": "f4_a", "title": "旧任务剧",
                      "season": 1, "episodes": [1], "pairs": [[1, 1]], "work": work},
        )
        task_a.state = TaskState.STORED
        self.store.save_task(task_a)
        self.store.finish_transfer(task_a)
        # 剥掉新字段 dedup_committed 并转为 NEED_MANUAL，模拟升级前数据库里的旧快照
        task_a.ns("storage").pop("dedup_committed", None)
        task_a.state = TaskState.NEED_MANUAL
        self.store.save_task(task_a)

        # 2) 新任务 B（2160p）正常落地成为新 owner
        task_b = done_task(self.store, "f4_b", title="旧任务剧", media_type="tv", resolution="2160p", episodes=(1,), tmdbid=74001)
        self.assertEqual(self.store.stored_episode_owners(work, "2", "p115")[(1, 1)], {task_b.task_id})

        # 3) 对旧任务 A 执行真实 service.requeue_organize → execute_save（不经过任何测试旁路）
        await self.service.requeue_organize(task_a.task_id)
        requeued = self.store.get_task(task_a.task_id)
        self.assertEqual(requeued.state, TaskState.QUEUED)
        self.assertEqual(requeued.ns("task").get("action"), "organize_only")
        self.assertNotIn("dedup_committed", requeued.ns("storage"))
        await self.pl.execute_save(requeued)
        self.assertEqual(self.store.stored_episode_owners(work, "2", "p115")[(1, 1)], {task_b.task_id})

    async def test_f6_and_f11_disabled_probe_or_unready_storage_never_skips_and_preserves_upgrade(self):
        """F6 & F11: share_probe 关闭且存储未就绪时不联网也不跳过；share_probe 关闭且开洗版时 2160p 仍转人工 ASK。"""
        root = self.root / "F6"
        show = root / "追更剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("追更剧", 76001, 2024))
        _write(show / "Season 1/追更剧 - S01E01 - 1080p.strm", "https://example/1")
        await self._setup_roots([{"path": str(root), "type": "tv"}], upgrade_better_quality=True)

        # 显式关闭 share_probe
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["share_probe"] = {"enabled": False}
        self.configure(cfg)

        inspect_calls: list[str] = []

        class UnreadyStorage:
            name = "p115"
            def ready(self): return False
            def inspect_share(self, parsed, *, describe, tmdb_ns=None):
                inspect_calls.append(parsed.share_code)
                return {"status": "ok", "pairs": [[1, 1], [1, 2]]}

        decider = self.pl.reg.get_provider("decision", "subscription")

        # F6: 存储未就绪 + 关闭预读 + 同画质 E01 消息 → 零网络请求且不 SKIP（避免丢掉分享里隐藏的 E02）
        ctx_unready = self._tv_ctx("追更剧", 76001, [1], resolution="1080p", mode="manual", share_code="f6_u")
        with patch.dict(self.pl.reg.providers["storage"], {"p115": UnreadyStorage()}), self.pl.scope():
            self.assertEqual(await decider.decide(ctx_unready), Decision.ASK)
        self.assertEqual(inspect_calls, [])

        # F11: 存储就绪 + 关闭预读 + 消息 2160p + 开剧集洗版 → 绝不能静默 SAVE→SKIPPED，必须转人工 ASK 且带 ask_upgrade
        class ReadyStorage:
            name = "p115"
            def ready(self): return True
            def inspect_share(self, parsed, *, describe, tmdb_ns=None):
                inspect_calls.append(parsed.share_code)
                return {"status": "ok", "pairs": [[1, 1]]}

        ctx_up = self._tv_ctx("追更剧", 76001, [1], resolution="2160p", mode="auto", share_code="f11_up")
        with patch.dict(self.pl.reg.providers["storage"], {"p115": ReadyStorage()}), self.pl.scope():
            self.assertEqual(await decider.decide(ctx_up), Decision.ASK)
        self.assertEqual(inspect_calls, [])
        self.assertTrue((ctx_up.meta.get("external_library") or {}).get("ask_upgrade"))
        self.assertEqual((ctx_up.meta.get("external_library") or {}).get("upgrade_pairs"), [[1, 1]])

    def test_f10_large_pack_decodes_task_snapshot_once_not_per_episode(self):
        """F10: 150 集合集在 stored_series 与 stored_episode_owner_ranks 中对同一 task_id 仅解码 1 次快照。"""
        import json as _json
        from reelay.core.store import dedup as dedup_mod

        eps = list(range(1, 151))
        work = works.identity("百集大剧", 2024, 80001, kind="tv")
        ctx = self._tv_ctx("百集大剧", 80001, eps, resolution="1080p", share_code="f10_pack")
        ctx.save_dir_alias, ctx.save_dir_cid = "剧集", "2"
        ctx.result = {"storage_verified": True, "verified": True}
        ctx.ns("storage").update(
            provider="p115", phase="stored",
            manifest={
                "files": [{"id": str(i), "name": f"Show.S01E{i:03d}.1080p.mkv", "size": 1000, "season": 1, "episode": i}
                          for i in eps],
                "pairs": [[1, i] for i in eps], "season": 1, "episodes": eps,
            },
            identity={"provider": "p115", "cid": "2", "share_code": "f10_pack", "title": "百集大剧",
                      "season": 1, "episodes": eps, "pairs": [[1, i] for i in eps], "work": work},
        )
        ctx.state = TaskState.STORED
        self.store.save_task(ctx)
        self.store.finish_transfer(ctx)

        decode_calls = [0]
        orig_loads = _json.loads

        def counting_loads(s, *a, **kw):
            decode_calls[0] += 1
            return orig_loads(s, *a, **kw)

        self.store._read_cache.clear()
        with patch.object(dedup_mod.jsonlib, "loads", side_effect=counting_loads):
            series = self.store.stored_series()
            self.assertEqual(len(series[0]["episodes"]), 150)
            self.assertEqual(decode_calls[0], 1)

            decode_calls[0] = 0
            owners = self.store.stored_episode_owner_ranks(work, "2", "p115")
            self.assertEqual(len(owners), 150)
            self.assertEqual(decode_calls[0], 1)

    async def test_f12_organizer_conflict_skip_restores_previous_dedup_owner_and_rank(self):
        """F12: 真实 Organizer 冲突选「保留旧版（skip）」删除新版 2160p 后，SQLite 去重恢复为旧版 A（1080p）。"""
        # 构造最小内存网盘 Drive，支持真实 Organizer 建目录、改名、移动、冲突删除与读回核验
        class MemoryDrive:
            def __init__(self):
                self._next = 100
                self.nodes: dict[int, dict] = {
                    2: {"id": 2, "name": "剧集", "is_dir": True, "parent_id": 0, "size": None},
                }

            def add_dir(self, parent_id: int, name: str) -> int:
                self._next += 1
                nid = self._next
                self.nodes[nid] = {"id": nid, "name": name, "is_dir": True, "parent_id": parent_id, "size": None}
                return nid

            def add_file(self, parent_id: int, name: str, size: int) -> int:
                self._next += 1
                nid = self._next
                self.nodes[nid] = {"id": nid, "name": name, "is_dir": False, "parent_id": parent_id, "size": size}
                return nid

            def iterdir(self, cid: int):
                if cid not in self.nodes:
                    raise FileNotFoundError(cid)
                return [dict(v) for v in self.nodes.values() if v["parent_id"] == cid]

            def mkdir(self, pid: int, name: str) -> int:
                for v in self.nodes.values():
                    if v["parent_id"] == pid and v["is_dir"] and v["name"] == name:
                        return v["id"]
                return self.add_dir(pid, name)

            def get_attr(self, fid: int):
                return dict(self.nodes[fid])

            def rename(self, fid: int, new_name: str):
                self.nodes[fid]["name"] = new_name

            def move(self, fid: int, target_cid: int):
                self.nodes[fid]["parent_id"] = target_cid

            def delete(self, fids: list[int]):
                for fid in fids:
                    self.nodes.pop(int(fid), None)

        drive = MemoryDrive()

        class DriveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return drive

            async def prepare(self, task_ctx):
                res = task_ctx.parsed.resolution or "1080p"
                stage = drive.add_dir(2, f".stage-{task_ctx.task_id}")
                fname = f"冲突剧.S01E01.{res}.mkv"
                fid = drive.add_file(stage, fname, 4096 if res == "2160p" else 2048)
                return {
                    "staging_cid": stage,
                    "files": [{"id": str(fid), "name": fname, "size": 4096 if res == "2160p" else 2048,
                               "season": 1, "episode": 1}],
                    "pairs": [[1, 1]], "season": 1, "episodes": [1],
                }

            async def save(self, task_ctx):
                f = task_ctx.ns("storage")["manifest"]["files"][0]
                return {"landed": [{"id": int(f["id"]), "name": f["name"], "size": f["size"]}],
                        "storage_verified": True, "verified": True}

            async def discard(self, task_ctx):
                return None

        # 开启本地库（含 1080p E01）+ 启用 Organizer（conflict="skip" 保留旧版、layout="none"）
        root = self.root / "F12"
        show = root / "冲突剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("冲突剧", 82001, 2024))
        _write(show / "Season 1/冲突剧 - S01E01 - 1080p.strm", "https://example/1")
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {"enabled": True, "layout": "none", "conflict": "skip"}
        cfg["plugins"]["local_library"] = {
            **settings.DEFAULTS, "enabled": True,
            "roots": [{"path": str(root), "type": "tv"}],
            "upgrade_better_quality": True,
        }
        self.configure(cfg)
        with self.pl.scope():
            await self._local_lib_plugin().scan({"force": True})

        work = works.identity("冲突剧", 2024, 82001, kind="tv")
        storage = DriveStorage()

        # 1) A（1080p）正常转存并整理入库
        ctx_a = self._tv_ctx("冲突剧", 82001, [1], resolution="1080p", mode="auto", share_code="f12_a")
        ctx_a.state = TaskState.QUEUED
        ctx_a.ns("external_library").update(ask_upgrade=True, upgrade_pairs=[[1, 1]], upgrade_approved=True)
        # 先把外部库删掉或直接通过无外部库先存 A，再用真实流程测冲突
        ctx_a.save_dir_alias = "剧集"
        self.store.save_task(ctx_a)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": storage}):
            # 让 A 直接落盘整理（模拟早期 A 入库 1080p）
            ctx_a_real = self.store.get_task(ctx_a.task_id)
            manifest_a = await storage.prepare(ctx_a_real)
            ctx_a_real.save_dir_cid = "2"
            ctx_a_real.ns("storage").update(
                provider="p115", phase="stored", manifest=manifest_a,
                landed=[{"id": int(manifest_a["files"][0]["id"]), "name": manifest_a["files"][0]["name"], "size": 2048}],
                identity={"provider": "p115", "cid": "2", "share_code": "f12_a", "title": "冲突剧",
                          "season": 1, "episodes": [1], "pairs": [[1, 1]], "work": work},
            )
            ctx_a_real.result = {"storage_verified": True, "verified": True}
            ctx_a_real.state = TaskState.STORED
            self.store.save_task(ctx_a_real)
            self.store.finish_transfer(ctx_a_real)
            await self.pl.execute_save(self.store.get_task(ctx_a.task_id))
        self.assertEqual(self.store.get_task(ctx_a.task_id).state, TaskState.DONE)
        self.assertEqual(self.store.stored_episode_owners(work, "2", "p115")[(1, 1)], {ctx_a.task_id})

        # 2) B（2160p）获准洗版、转存落地，但 Organizer 冲突策略选 skip（删除 B 的新文件，保留 A 的 1080p）
        ctx_b = self._tv_ctx("冲突剧", 82001, [1], resolution="2160p", mode="auto", share_code="f12_b")
        ctx_b.meta["share"] = {"status": "ok", "season": 1, "episodes": [1], "pairs": [[1, 1]], "pair_ranks": {"1:1": 4}}
        decider = self.pl.reg.get_provider("decision", "subscription")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_b), Decision.ASK)
        ctx_b.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx_b)
        await self.service.approve(ctx_b.task_id)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": storage}):
            await self.pl.execute_save(self.store.get_task(ctx_b.task_id))

        done_b = self.store.get_task(ctx_b.task_id)
        self.assertEqual(done_b.state, TaskState.DONE)
        self.assertTrue(any(c.get("action") == "skip" for c in (done_b.meta.get("organize") or {}).get("conflicts") or ()))

        # 验证 SQLite dedup 已回滚为 A（1080p），绝不残留被删除的 B（2160p）
        self.assertEqual(self.store.stored_episode_owners(work, "2", "p115")[(1, 1)], {ctx_a.task_id})
        stored_s = self.store.stored_series()
        entry = next(s for s in stored_s if works.same(s["work"], work))
        self.assertEqual(entry["internal_episode_ranks"].get(1), 3)

        # 下一份真正的 2160p 分享 C 仍能触发洗版确认（不被已删除的 B 抑制）
        ctx_c = self._tv_ctx("冲突剧", 82001, [1], resolution="2160p", mode="auto", share_code="f12_c")
        ctx_c.meta["share"] = {"status": "ok", "season": 1, "episodes": [1], "pairs": [[1, 1]], "pair_ranks": {"1:1": 4}}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_c), Decision.ASK)

    async def test_f13_share_single_file_multi_episode_returns_issue_and_never_skips(self):
        """F13: 分享唯一文件 Show.S01E01-E02.mkv，本地仅 E01 → describe_share 返回 issue，决策不 SKIP，选集抛 NeedsManual。"""
        from reelay.core.contracts import NeedsManual
        from reelay.providers.storage.selection import _select_video_items, describe_share

        root = self.root / "F13"
        show = root / "双集剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("双集剧", 83001, 2024))
        _write(show / "Season 1/双集剧 - S01E01 - 1080p.strm", "https://example/1")
        await self._setup_roots([{"path": str(root), "type": "tv"}])

        parsed = ParsedResource(
            is_media=True, confidence=0.95, media_type="tv",
            title="双集剧", year=2024, season=1, episodes=[1],
            share_code="f13_s", raw_fields={"tmdbid": 83001},
        )
        fake_share = types.SimpleNamespace(
            iterdir=lambda cid: [{"id": 1, "name": "Show.S01E01-E02.1080p.mkv", "size": 4096, "is_dir": False}]
            if cid == 0 else []
        )
        desc = describe_share(fake_share, parsed, tmdb_ns={"kind": "tv"})
        self.assertEqual(desc["status"], "issue")
        self.assertIn("单文件多集", desc["note"])

        with self.assertRaises(NeedsManual):
            _select_video_items([{"id": "1", "name": "Show.S01E01-E02.1080p.mkv", "size": 4096}], parsed)

        ctx = self._tv_ctx("双集剧", 83001, [1], resolution="1080p", mode="manual", share_code="f13_s")
        ctx.meta["share"] = desc
        decider = self.pl.reg.get_provider("decision", "subscription")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)

    async def test_f14_movie_higher_quality_approval_blocks_actual_720p_feature_until_reconfirmed(self):
        """F14: 库 1080p、消息称 2160p 获批洗版后，实际唯一正片为 720p 时拦停退回人工再确认；再确认或无条件策略则放行。"""
        root = self.root / "F14"
        _write(root / "大片 (2024)/大片 (2024) - 1080p.strm", "https://example/1")
        _write(root / "大片 (2024)/大片 (2024) - 1080p.nfo", _movie_nfo("大片", 84001, 2024))
        await self._setup_roots([{"path": str(root), "type": "movie"}], movie_policy="skip_same_or_lower")

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._movie_ctx("大片", 84001, resolution="2160p", mode="auto", share_code="f14_m")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        self.assertEqual((ctx.meta.get("external_library") or {}).get("upgrade_basis"), "higher_quality")
        ctx.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx)
        await self.service.approve(ctx.task_id)

        saves: list[str] = []

        class LowResMovieStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [{"id": "9", "name": "Film.720p.mkv", "size": 2_000_000_000}],
                        "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {"landed": [{"id": "9", "name": "Film.720p.mkv", "size": 2_000_000_000}],
                        "storage_verified": True, "verified": True}
            async def discard(self, task_ctx):
                return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": LowResMovieStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
        # 实际正片 720p 未高于 1080p → 不发送，退回 PENDING_APPROVAL 等待明确再确认
        self.assertEqual(saves, [])
        bounced = self.store.get_task(ctx.task_id)
        self.assertEqual(bounced.state, TaskState.PENDING_APPROVAL)
        self.assertEqual((bounced.meta.get("external_library") or {}).get("upgrade_basis"), "mismatch_reconfirm")

        # 重放首次普通批准请求（无 confirm_mismatch=True）必须被拒，绝不发送 720p
        from reelay.core.service.base import ConflictError
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx.task_id)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)

        # 用户看到「实际 720p 未高于 1080p」独立第二轮提示后明确再次确认 → 放行发送
        round_num = int((bounced.meta.get("task") or {}).get("approval_round") or 0)
        await self.service.approve(ctx.task_id, confirm_mismatch=True, approval_round=round_num)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": LowResMovieStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
        self.assertEqual(saves, [ctx.task_id])

    async def test_f15_episode_upgrade_approval_binds_global_baseline_across_target_dirs(self):
        """F15: 外部 E01=720p、Reelay 目录 X 有 E01=1080p、分享宣称 2160p 获批到目录 Y 时，实际 1080p 文件不得发送。"""
        root = self.root / "F15"
        show = root / "跨目录剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("跨目录剧", 85001, 2024))
        _write(show / "Season 1/跨目录剧 - S01E01 - 720p.strm", "https://example/1")
        await self._setup_roots([{"path": str(root), "type": "tv"}], upgrade_better_quality=True)

        # Reelay 目录 X（"剧集" cid="2"）已有 1080p E01
        done_task(self.store, "f15_dir_x", title="跨目录剧", media_type="tv", resolution="1080p", episodes=(1,), tmdbid=85001)

        # 待审分享宣称 2160p → 决策提示已有 1080p 并记录 baseline_ranks["1:1"] = 3
        ctx = self._tv_ctx("跨目录剧", 85001, [1], resolution="2160p", mode="auto", share_code="f15_up")
        ctx.meta["share"] = {"status": "ok", "season": 1, "episodes": [1], "pairs": [[1, 1]], "pair_ranks": {"1:1": 4}}
        decider = self.pl.reg.get_provider("decision", "subscription")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        self.assertEqual((ctx.meta.get("external_library") or {}).get("existing_resolution"), "1080p")
        self.assertEqual((ctx.meta.get("external_library") or {}).get("baseline_ranks"), {"1:1": 3})

        ctx.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx)
        # 用户批准时改存到目录 Y（"默认" cid="3"）
        await self.service.approve(ctx.task_id, save_dir_alias="默认")

        saves: list[str] = []

        class Actual1080Storage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {
                    "files": [{"id": "1", "name": "Show.S01E01.1080p.mkv", "size": 2048, "season": 1, "episode": 1}],
                    "pairs": [[1, 1]], "season": 1, "episodes": [1],
                }
            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {"landed": [{"id": "1", "name": "Show.S01E01.1080p.mkv", "size": 2048}],
                        "storage_verified": True, "verified": True}
            async def discard(self, task_ctx):
                return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": Actual1080Storage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
        self.assertEqual(saves, [])
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.SKIPPED)

    async def test_p1_f14_independent_reconfirm_outbox_bot_card_http_replay_and_pinned_dir(self):
        """条目 1 + A③: 实测 720p 退回后产生独立 Outbox 投递与展示 720p 的第二张卡；重放旧 approve/ok 回调被拒；二次确认保留原固定目录 CID 2。"""
        from reelay.core import messages
        from reelay.core.service.base import ConflictError
        from tests.fakes import bot_for

        root = self.root / "P1"
        _write(root / "大片 (2024)/大片 (2024) - 1080p.strm", "https://example/1")
        _write(root / "大片 (2024)/大片 (2024) - 1080p.nfo", _movie_nfo("大片", 91001, 2024))
        await self._setup_roots([{"path": str(root), "type": "movie"}], movie_policy="skip_same_or_lower")

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._movie_ctx("大片", 91001, resolution="2160p", mode="auto", share_code="p1m001")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        ctx.state = TaskState.PENDING_APPROVAL
        await self.pl.notify_all(ctx, "pending_approval", persist=False)
        self.store.save_task(ctx)

        # 第一轮卡片与按钮 + Outbox
        card1_text = messages.approval_card(ctx)
        card1_btns = [btn for row in messages.approval_buttons(ctx) for btn in row]
        self.assertNotIn("720p", card1_text)
        self.assertTrue(any(cb == f"ok:{ctx.task_id}" for _, cb in card1_btns))
        first_deliveries = [r for r in self.store.claim_deliveries() if r["task_id"] == ctx.task_id]
        self.assertEqual(len(first_deliveries), 1)
        for row in first_deliveries:
            self.store.finish_delivery(row["id"])

        # 第一轮批准时用户明确改存到「剧集」（CID 2）
        await self.service.approve(ctx.task_id, save_dir_alias="剧集")

        saved_targets: list[tuple[str, str | None]] = []

        class LowResMovieStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [{"id": "9", "name": "Film.720p.mkv", "size": 2_000_000_000}],
                        "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                saved_targets.append((task_ctx.task_id, task_ctx.save_dir_cid))
                return {"landed": [{"id": "9", "name": "Film.720p.mkv", "size": 2_000_000_000}],
                        "storage_verified": True, "verified": True}
            async def discard(self, task_ctx):
                return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": LowResMovieStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))

        self.assertEqual(saved_targets, [])
        bounced = self.store.get_task(ctx.task_id)
        self.assertEqual(bounced.state, TaskState.PENDING_APPROVAL)
        round2 = int((bounced.meta.get("task") or {}).get("approval_round") or 0)
        self.assertGreaterEqual(round2, 1)

        # 1) Outbox 必须有全新的第二轮待投递项（独立 generation）
        second_deliveries = [r for r in self.store.claim_deliveries() if r["task_id"] == ctx.task_id]
        self.assertEqual(len(second_deliveries), 1)

        # 2) 第二张卡正文与按钮必须展示实际 720p、库中 1080p、保留目标「剧集」，且按钮动作独立为 okf:<tid>:<round>
        card2_text = messages.approval_card(bounced)
        card2_btns = [btn for row in messages.approval_buttons(bounced) for btn in row]
        self.assertIn("720p", card2_text)
        self.assertIn("1080p", card2_text)
        self.assertIn("Film.720p.mkv", card2_text)
        self.assertIn("剧集", card2_text)
        self.assertNotEqual(card1_text, card2_text)
        self.assertFalse(any(cb == f"ok:{ctx.task_id}" for _, cb in card2_btns))
        self.assertTrue(any(cb == f"okf:{ctx.task_id}:{round2}" for _, cb in card2_btns))

        # 收件箱同样展示实测画质不符
        inbox_item = self.service.inbox()["items"][0]
        self.assertEqual(inbox_item["mismatch_reconfirm"]["actual_resolution"], "720p")
        self.assertEqual(inbox_item["mismatch_reconfirm"]["approval_round"], round2)
        self.assertIn("720p", inbox_item["advice"]["text"])

        # 3) 重放首次普通 approve / 批量 approve / 旧卡片 ok:<tid> 回调 / 错轮次 okf 回调 → 全部拒绝，零发送
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx.task_id)
        bulk_res = await self.service.bulk("approve", [ctx.task_id])
        self.assertFalse(bulk_res[0]["ok"])

        bot = bot_for(self.service)
        replay_text, _, _ = await bot.callback(f"ok:{ctx.task_id}", card1_text)
        self.assertIn("720p", replay_text)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)

        wrong_round_text, _, _ = await bot.callback(f"okf:{ctx.task_id}:{round2 + 9}", card2_text)
        self.assertIn("轮次已失效", wrong_round_text)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)

        # 4) 通过第二张卡独立按钮 okf:<tid>:<round2> 确认且不改目录 → 保留首次选定的「剧集」（CID 2），绝不漂移回「电影」（CID 5）
        ok2_text, _, _ = await bot.callback(f"okf:{ctx.task_id}:{round2}", card2_text)
        self.assertIn("已批准", ok2_text)
        approved2 = self.store.get_task(ctx.task_id)
        self.assertEqual(approved2.state, TaskState.QUEUED)
        self.assertEqual(approved2.save_dir_alias, "剧集")
        self.assertEqual((approved2.meta.get("library") or {}).get("pinned"), "剧集")

        with patch.dict(self.pl.reg.providers["storage"], {"p115": LowResMovieStorage()}):
            await self.pl.execute_save(approved2)
        self.assertEqual(saved_targets, [(ctx.task_id, "2")])

    async def test_p1_a1_correct_parsed_2160p_to_4k_still_enforces_movie_upgrade_reconfirm(self):
        """交叉核查 A①: 待批电影把「2160p」修正为等价「4K」后再批准，approve 重算电影洗版依据，实际 720p 仍被拦停。"""
        root = self.root / "A1"
        _write(root / "洗版影 (2024)/洗版影 (2024) - 1080p.strm", "https://example/1")
        _write(root / "洗版影 (2024)/洗版影 (2024) - 1080p.nfo", _movie_nfo("洗版影", 91101, 2024))
        await self._setup_roots([{"path": str(root), "type": "movie"}], movie_policy="skip_same_or_lower")

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._movie_ctx("洗版影", 91101, resolution="2160p", mode="auto", share_code="a1m001")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        ctx.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx)

        # 修正分辨率为等价写法 4K（patch_parsed 会清掉 external_library）
        await self.service.correct_parsed(ctx.task_id, {"resolution": "4K"})
        self.assertNotIn("external_library", self.store.get_task(ctx.task_id).meta)

        # 首次批准：必须自动重算 movie_upgrade_approved 与 movie_baseline_rank=3
        await self.service.approve(ctx.task_id)
        queued = self.store.get_task(ctx.task_id)
        ext = queued.meta.get("external_library") or {}
        self.assertTrue(ext.get("movie_upgrade_approved"))
        self.assertEqual(ext.get("movie_baseline_rank"), 3)

        saves: list[str] = []

        class LowResStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [{"id": "1", "name": "Movie.720p.mkv", "size": 2_000_000_000}],
                        "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {"landed": [{"id": "1", "name": "Movie.720p.mkv", "size": 2_000_000_000}],
                        "storage_verified": True, "verified": True}
            async def discard(self, task_ctx): return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": LowResStorage()}):
            await self.pl.execute_save(queued)
        self.assertEqual(saves, [])
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)

    async def test_p1_a2_approved_pack_index_loss_never_expands_to_unauthorized_episodes(self):
        """交叉核查 A②: 仅授权 E01 洗版（E02 已是 2160p 应排除），批准后本地索引丢失，执行前绝不把范围扩大为 [1, 2]。"""
        from reelay.plugins import local_library as ll_mod

        root = self.root / "A2"
        show = root / "范围剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("范围剧", 91201, 2024))
        _write(show / "Season 1/范围剧 - S01E01 - 1080p.strm", "https://example/1")
        _write(show / "Season 1/范围剧 - S01E02 - 2160p.strm", "https://example/2")
        plugin, meta = await self._setup_roots([{"path": str(root), "type": "tv"}], upgrade_better_quality=True)

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._tv_ctx("范围剧", 91201, [1, 2], resolution="2160p", mode="auto", share_code="a2_tv")
        ctx.meta["share"] = {
            "status": "ok", "season": 1, "episodes": [1, 2], "pairs": [[1, 1], [1, 2]],
            "pair_ranks": {"1:1": 4, "1:2": 4},
        }
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        self.assertEqual((ctx.meta.get("external_library") or {}).get("upgrade_pairs"), [[1, 1]])
        ctx.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx)
        self.store.save_task(ctx)
        await self.service.approve(ctx.task_id)

        # 批准后，该代本地索引文件丢失并清空缓存 → 变为不可用
        ll_mod._index_gen_path(self.pl.services.data_dir(), meta["version"]).unlink(missing_ok=True)
        plugin._loaded_cache.clear()

        saved_eps: list[list[int]] = []

        class RecordingPackStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                stored = {tuple(p) for p in (task_ctx.ns("storage").get("stored_episodes") or [])}
                files = [
                    f for f in [
                        {"id": "1", "name": "Show.S01E01.2160p.mkv", "size": 4096, "season": 1, "episode": 1},
                        {"id": "2", "name": "Show.S01E02.2160p.mkv", "size": 4096, "season": 1, "episode": 2},
                    ]
                    if (f["season"], f["episode"]) not in stored
                ]
                return {"files": files, "pairs": [[f["season"], f["episode"]] for f in files],
                        "season": 1, "episodes": [f["episode"] for f in files]}
            async def save(self, task_ctx):
                saved_eps.append(list(task_ctx.ns("storage")["manifest"]["episodes"]))
                return {"landed": list(task_ctx.ns("storage")["manifest"]["files"]),
                        "storage_verified": True, "verified": True}
            async def discard(self, task_ctx): return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": RecordingPackStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))

        # 必须拦停退回人工，绝不发送未授权的 E02（[1, 2]）
        self.assertEqual(saved_eps, [])
        bounced = self.store.get_task(ctx.task_id)
        self.assertEqual(bounced.state, TaskState.PENDING_APPROVAL)
        self.assertTrue((bounced.meta.get("external_library") or {}).get("unavailable"))

    async def test_p2_and_b_multi_pending_conflicts_both_orders_replace_handover_and_uncommitted_retry(self):
        """条目 2 + 交叉核查 B: 多待决冲突（A=720p, B=1080p, C=2160p）两种裁决顺序均回到真正在盘的 A；旧 A replace 新 B 移交所有权；首次 finish_transfer SQLite 中断后重试仍覆盖。"""
        import sqlite3

        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {"enabled": True, "layout": "none", "conflict": "manual"}
        self.configure(cfg)

        async def run_double_skip(order: tuple[str, str], suffix: str):
            drive = self._make_memory_drive()
            tmdbid = 92001 if suffix == "bc" else 92002
            title = f"三版本剧{suffix}"
            work = works.identity(title, 2024, tmdbid, kind="tv")

            class DriveStorage:
                name = "p115"
                def ready(self): return True
                def library(self): return drive

            def land_in_stage(res: str, size: int, sc: str) -> PipelineContext:
                ctx = self._tv_ctx(title, tmdbid, [1], resolution=res, mode="auto", share_code=sc)
                stage = drive.add_dir(2, f".stage-{ctx.task_id}")
                fname = f"{title}.S01E01.{res}.mkv"
                fid = drive.add_file(stage, fname, size)
                ctx.save_dir_alias, ctx.save_dir_cid = "剧集", "2"
                ctx.result = {"storage_verified": True, "verified": True}
                ctx.ns("storage").update(
                    provider="p115", phase="stored",
                    manifest={"staging_cid": stage, "files": [{"id": str(fid), "name": fname, "size": size, "season": 1, "episode": 1}],
                              "pairs": [[1, 1]], "season": 1, "episodes": [1]},
                    landed=[{"id": fid, "name": fname, "size": size}],
                    identity={"provider": "p115", "cid": "2", "share_code": sc, "title": title,
                              "season": 1, "episodes": [1], "pairs": [[1, 1]], "work": work},
                )
                ctx.state = TaskState.STORED
                self.store.save_task(ctx)
                self.store.finish_transfer(ctx)
                return ctx

            with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
                # A=720p 入盘完成
                ctx_a = land_in_stage("720p", 1024, f"p2_{suffix}_a")
                await self.pl.execute_save(self.store.get_task(ctx_a.task_id))
                self.assertEqual(self.store.get_task(ctx_a.task_id).state, TaskState.DONE)

                # B=1080p 与 C=2160p 先后落地并取得 dedup 所有权，均停在 NEED_MANUAL 等冲突裁决
                ctx_b = land_in_stage("1080p", 2048, f"p2_{suffix}_b")
                await self.pl.execute_save(self.store.get_task(ctx_b.task_id))
                self.assertEqual(self.store.get_task(ctx_b.task_id).state, TaskState.NEED_MANUAL)

                ctx_c = land_in_stage("2160p", 4096, f"p2_{suffix}_c")
                await self.pl.execute_save(self.store.get_task(ctx_c.task_id))
                self.assertEqual(self.store.get_task(ctx_c.task_id).state, TaskState.NEED_MANUAL)

                by_label = {"b": ctx_b, "c": ctx_c}
                for key in order:
                    target_ctx = by_label[key]
                    await self.service.requeue_organize(target_ctx.task_id, conflict="skip")
                    await self.pl.execute_save(self.store.get_task(target_ctx.task_id))
                    self.assertEqual(self.store.get_task(target_ctx.task_id).state, TaskState.DONE)

            # 盘上只剩 A=720p → SQLite 去重所有者必须恢复为 A（rank=2），绝不指向已删的 B（1080p）
            self.assertEqual(self.store.stored_episode_owners(work, "2", "p115")[(1, 1)], {ctx_a.task_id})
            entry = next(s for s in self.store.stored_series() if works.same(s["work"], work))
            self.assertEqual(entry["internal_episode_ranks"].get(1), 2)

        await run_double_skip(("b", "c"), "bc")
        await run_double_skip(("c", "b"), "cb")

        # 交叉核查 B1: 旧 A（720p）仍在暂存、新 B（2160p）已是盘上 owner；对 A 选 replace 后盘上只剩 A，SQLite 移交 A
        drive_r = self._make_memory_drive()
        work_r = works.identity("覆盖移交剧", 2024, 92003, kind="tv")

        class DriveRStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return drive_r

        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveRStorage()}):
            # 旧 A 落地但暂未整理（模拟仍在暂存）
            ctx_old = self._tv_ctx("覆盖移交剧", 92003, [1], resolution="720p", share_code="b1_old")
            stage_old = drive_r.add_dir(2, ".stage-old")
            fid_old = drive_r.add_file(stage_old, "覆盖移交剧.S01E01.720p.mkv", 1024)
            ctx_old.save_dir_alias, ctx_old.save_dir_cid = "剧集", "2"
            ctx_old.result = {"storage_verified": True, "verified": True}
            ctx_old.ns("storage").update(
                provider="p115", phase="stored",
                manifest={"staging_cid": stage_old, "files": [{"id": str(fid_old), "name": "覆盖移交剧.S01E01.720p.mkv", "size": 1024, "season": 1, "episode": 1}],
                          "pairs": [[1, 1]], "season": 1, "episodes": [1]},
                landed=[{"id": fid_old, "name": "覆盖移交剧.S01E01.720p.mkv", "size": 1024}],
                identity={"provider": "p115", "cid": "2", "share_code": "b1_old", "title": "覆盖移交剧",
                          "season": 1, "episodes": [1], "pairs": [[1, 1]], "work": work_r},
            )
            ctx_old.state = TaskState.STORED
            self.store.save_task(ctx_old)
            self.store.finish_transfer(ctx_old)

            # 新 B（2160p）落地并整理完成，成为当前盘上与 dedup 所有者
            ctx_new = self._tv_ctx("覆盖移交剧", 92003, [1], resolution="2160p", share_code="b1_new")
            stage_new = drive_r.add_dir(2, ".stage-new")
            fid_new = drive_r.add_file(stage_new, "覆盖移交剧.S01E01.2160p.mkv", 4096)
            ctx_new.save_dir_alias, ctx_new.save_dir_cid = "剧集", "2"
            ctx_new.result = {"storage_verified": True, "verified": True}
            ctx_new.ns("storage").update(
                provider="p115", phase="stored",
                manifest={"staging_cid": stage_new, "files": [{"id": str(fid_new), "name": "覆盖移交剧.S01E01.2160p.mkv", "size": 4096, "season": 1, "episode": 1}],
                          "pairs": [[1, 1]], "season": 1, "episodes": [1]},
                landed=[{"id": fid_new, "name": "覆盖移交剧.S01E01.2160p.mkv", "size": 4096}],
                identity={"provider": "p115", "cid": "2", "share_code": "b1_new", "title": "覆盖移交剧",
                          "season": 1, "episodes": [1], "pairs": [[1, 1]], "work": work_r},
            )
            ctx_new.state = TaskState.STORED
            self.store.save_task(ctx_new)
            self.store.finish_transfer(ctx_new)
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))
            self.assertEqual(self.store.get_task(ctx_new.task_id).state, TaskState.DONE)
            self.assertEqual(self.store.stored_episode_owners(work_r, "2", "p115")[(1, 1)], {ctx_new.task_id})

            # 现在执行旧 A 整理 → 撞冲突 → 明确选 replace 覆盖掉 B
            await self.pl.execute_save(self.store.get_task(ctx_old.task_id))
            self.assertEqual(self.store.get_task(ctx_old.task_id).state, TaskState.NEED_MANUAL)
            await self.service.requeue_organize(ctx_old.task_id, conflict="replace")
            await self.pl.execute_save(self.store.get_task(ctx_old.task_id))
            self.assertEqual(self.store.get_task(ctx_old.task_id).state, TaskState.DONE)

        # 盘上只剩旧 A，SQLite 所有权必须移交为 old A（rank=2）
        self.assertEqual(self.store.stored_episode_owners(work_r, "2", "p115")[(1, 1)], {ctx_old.task_id})
        entry_r = next(s for s in self.store.stored_series() if works.same(s["work"], work_r))
        self.assertEqual(entry_r["internal_episode_ranks"].get(1), 2)

        # 交叉核查 B2: 首次 finish_transfer 遇 SQLite 错误失败（pending_dedup_commit=True）后从 STORED 重试，仍覆盖旧 owner
        work_u = works.identity("补交剧", 2024, 92004, kind="tv")
        task_old_u = self._tv_ctx("补交剧", 92004, [1], resolution="1080p", share_code="b2_old")
        task_old_u.save_dir_alias, task_old_u.save_dir_cid = "剧集", "2"
        task_old_u.result = {"storage_verified": True, "verified": True}
        task_old_u.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"files": [{"id": "1", "name": "S.S01E01.1080p.mkv", "size": 1000, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": 1, "name": "S.S01E01.1080p.mkv", "size": 1000}],
            identity={"provider": "p115", "cid": "2", "share_code": "b2_old", "title": "补交剧",
                      "season": 1, "episodes": [1], "pairs": [[1, 1]], "work": work_u},
        )
        task_old_u.state = TaskState.STORED
        self.store.save_task(task_old_u)
        self.store.finish_transfer(task_old_u)

        task_new_u = self._tv_ctx("补交剧", 92004, [1], resolution="2160p", share_code="b2_new")
        task_new_u.save_dir_alias, task_new_u.save_dir_cid = "剧集", "2"
        task_new_u.result = {"storage_verified": True, "verified": True}
        task_new_u.ns("storage").update(
            provider="p115", phase="stored", pending_dedup_commit=True,
            manifest={"files": [{"id": "2", "name": "S.S01E01.2160p.mkv", "size": 4000, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": 2, "name": "S.S01E01.2160p.mkv", "size": 4000}],
            identity={"provider": "p115", "cid": "2", "share_code": "b2_new", "title": "补交剧",
                      "season": 1, "episodes": [1], "pairs": [[1, 1]], "work": work_u},
        )
        task_new_u.state = TaskState.STORED
        self.store.save_task(task_new_u)

        # 模拟首次 finish_transfer 抛 SQLite 锁错误 → 保留 pending_dedup_commit=True
        orig_write_task = self.store._write_task
        with patch.object(self.store, "_write_task", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.finish_transfer(task_new_u)
        self.assertTrue(task_new_u.ns("storage").get("pending_dedup_commit"))
        self.assertNotIn("dedup_committed", task_new_u.ns("storage"))
        self.assertEqual(self.store.stored_episode_owners(work_u, "2", "p115")[(1, 1)], {task_old_u.task_id})

        # 重试进入 _organize → 识别 pending_dedup_commit=True，按覆盖模式补交，所有权成功移交为 B
        self.store._write_task = orig_write_task
        await self.pl.execute_save(task_new_u)
        self.assertEqual(self.store.stored_episode_owners(work_u, "2", "p115")[(1, 1)], {task_new_u.task_id})
        self.assertNotIn("pending_dedup_commit", self.store.get_task(task_new_u.task_id).ns("storage"))

    async def test_p3_f12_library_and_mcp_exclude_skip_deleted_files_full_and_partial(self):
        """条目 3: 单集 skip 删除 2160p 与合集部分 skip（E01 2160p 删、E02 1080p 留）后，媒体库与 MCP 均按实存文件计算画质、文件、容量与季集。"""
        drive = self._make_memory_drive()
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {"enabled": True, "layout": "none", "conflict": "skip"}
        self.configure(cfg)

        class DriveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return drive

        # 场景 1: 单集 A=1080p，B=2160p 撞冲突选 skip → 媒体库与 MCP min_resolution='2160p' 返回空
        work1 = works.identity("展示剧", 2024, 93001, kind="tv")
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            def run_ep_task(title, tmdbid, work, items_spec, res, sc):
                ctx = self._tv_ctx(title, tmdbid, [e for _, e, _, _ in items_spec], resolution=res, share_code=sc)
                stage = drive.add_dir(2, f".stage-{ctx.task_id}")
                m_files, landed = [], []
                for s, e, fname, sz in items_spec:
                    fid = drive.add_file(stage, fname, sz)
                    m_files.append({"id": str(fid), "name": fname, "size": sz, "season": s, "episode": e})
                    landed.append({"id": fid, "name": fname, "size": sz})
                ctx.save_dir_alias, ctx.save_dir_cid = "剧集", "2"
                ctx.result = {"storage_verified": True, "verified": True}
                ctx.ns("storage").update(
                    provider="p115", phase="stored",
                    manifest={"staging_cid": stage, "files": m_files, "pairs": [[s, e] for s, e, _, _ in items_spec],
                              "season": 1, "episodes": [e for _, e, _, _ in items_spec]},
                    landed=landed,
                    identity={"provider": "p115", "cid": "2", "share_code": sc, "title": title,
                              "season": 1, "episodes": [e for _, e, _, _ in items_spec],
                              "pairs": [[s, e] for s, e, _, _ in items_spec], "work": work},
                )
                ctx.state = TaskState.STORED
                self.store.save_task(ctx)
                self.store.finish_transfer(ctx)
                return ctx

            t_a = run_ep_task("展示剧", 93001, work1, [(1, 1, "展示剧.S01E01.1080p.mkv", 2000)], "1080p", "p3_a")
            await self.pl.execute_save(self.store.get_task(t_a.task_id))
            t_b = run_ep_task("展示剧", 93001, work1, [(1, 1, "展示剧.S01E01.2160p.mkv", 5000)], "2160p", "p3_b")
            await self.pl.execute_save(self.store.get_task(t_b.task_id))

        tools = AgentTools(self.service)
        res_4k = await tools.call("search_library", {"source": "reelay", "min_resolution": "2160p"})
        self.assertEqual(res_4k["items"], [])
        res_all = self.service.library_query(source="reelay", query="展示剧")
        self.assertEqual(len(res_all["items"]), 1)
        self.assertEqual(res_all["items"][0]["resolution"], "1080p")
        self.assertEqual(res_all["items"][0]["file_count"], 1)
        self.assertEqual(res_all["items"][0]["bytes"], 2000)

        # 场景 2: 部分合集（E01 2160p skip 删除、E02 1080p 保留）→ E02 计入，E01 2160p 不污染画质/容量/文件
        work2 = works.identity("合集剧", 2024, 93002, kind="tv")
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            p_a = run_ep_task("合集剧", 93002, work2, [(1, 1, "合集剧.S01E01.1080p.mkv", 1500)], "1080p", "p3_pa")
            await self.pl.execute_save(self.store.get_task(p_a.task_id))
            p_b = run_ep_task(
                "合集剧", 93002, work2,
                [(1, 1, "合集剧.S01E01.2160p.mkv", 6000), (1, 2, "合集剧.S01E02.1080p.mkv", 1800)],
                "2160p", "p3_pb",
            )
            await self.pl.execute_save(self.store.get_task(p_b.task_id))

        res_p_4k = await tools.call("search_library", {"source": "reelay", "query": "合集剧", "min_resolution": "2160p"})
        self.assertEqual(res_p_4k["items"], [])
        res_p = self.service.library_query(source="reelay", query="合集剧")["items"][0]
        self.assertEqual(res_p["resolution"], "1080p")
        self.assertEqual(res_p["episodes"], [1, 2])
        self.assertEqual(res_p["file_count"], 2)
        self.assertEqual(res_p["bytes"], 3300)
        self.assertFalse(any("2160p" in fn for fn in res_p["files"]))

    async def test_p7_f11_prepare_discovers_2160p_upgrade_when_probe_off_and_message_unranked(self):
        """条目 7 (F11): 关 share_probe、消息不写分辨率、外部 E01=1080p，正式 prepare 选中 2160p 文件时退回人工洗版而非静默 SKIPPED。"""
        root = self.root / "P7"
        show = root / "暗洗剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("暗洗剧", 97001, 2024))
        _write(show / "Season 1/暗洗剧 - S01E01 - 1080p.strm", "https://example/1")
        await self._setup_roots([{"path": str(root), "type": "tv"}], upgrade_better_quality=True)

        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["share_probe"] = {"enabled": False}
        self.configure(cfg)

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._tv_ctx("暗洗剧", 97001, [1], resolution=None, mode="auto", share_code="p7_sc")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.SAVE)
        ctx.state = TaskState.QUEUED
        self.pl.stamp_config(ctx)
        self.store.save_task(ctx)

        staged_dirs: list[str] = []
        saves: list[str] = []

        class ProbeOffShareStorage(ShareStorage):
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                listing = [{"id": "10", "name": "Show.S01E01.2160p.mkv", "size": 8192}]
                selection = await self.select(task_ctx, listing)
                staged_dirs.append(task_ctx.task_id)
                return selection
            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {"landed": [], "storage_verified": True, "verified": True}

        with patch.dict(self.pl.reg.providers["storage"], {"p115": ProbeOffShareStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))

        self.assertEqual(staged_dirs, [])
        self.assertEqual(saves, [])
        after = self.store.get_task(ctx.task_id)
        self.assertEqual(after.state, TaskState.PENDING_APPROVAL)
        ext = after.meta.get("external_library") or {}
        self.assertTrue(ext.get("ask_upgrade"))
        self.assertEqual(ext.get("upgrade_pairs"), [[1, 1]])
        self.assertEqual(ext.get("baseline_ranks"), {"1:1": 3})

    async def test_cross_c_reparse_clears_stale_share_and_inbox_reviews_unverified_share(self):
        """交叉核查 C: reparse 清除旧 meta.share 防止关预读时沿用旧 pairs 跳过新集；scope=share 未探测清单时收件箱建议 review 而非 reject。"""
        from reelay.core.media import planned_pairs

        root = self.root / "CrossC"
        show = root / "重析剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("重析剧", 99001, 2024))
        _write(show / "Season 1/重析剧 - S01E01 - 1080p.strm", "https://example/1")
        await self._setup_roots([{"path": str(root), "type": "tv"}])

        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["share_probe"] = {"enabled": False}
        self.configure(cfg)

        # 1) 旧任务带旧 share.pairs=[[1, 1]] → reparse 必须清掉 meta.share
        ctx = self._tv_ctx("重析剧", 99001, [1], resolution="1080p", mode="manual", share_code="cc_1")
        ctx.meta["share"] = {"status": "ok", "season": 1, "episodes": [1], "pairs": [[1, 1]]}
        ctx.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx)
        await self.service.reparse(ctx.task_id)
        reparsed = self.store.get_task(ctx.task_id)
        self.assertNotIn("share", reparsed.meta)
        # 模拟重新解析得出 E02（share_probe 关闭无新 share）：planned_pairs 必须取新 E02，决策不 SKIP
        reparsed.parsed = ParsedResource(
            is_media=True, confidence=0.95, media_type="tv",
            title="重析剧", year=2024, season=1, episodes=[2], resolution="1080p",
            share_code="cc_1", raw_fields={"tmdbid": 99001},
        )
        reparsed.meta["tmdb"] = {"matched": True, "tmdbid": 99001, "kind": "tv"}
        self.assertEqual(planned_pairs(reparsed), [(1, 2)])
        decider = self.pl.reg.get_provider("decision", "subscription")
        with self.pl.scope():
            self.assertEqual(await decider.decide(reparsed), Decision.ASK)

        # 2) scope=share、无完整 share 清单、消息仅提已入库 E01 → 决策 ASK，且收件箱建议 review（绝不建议 reject）
        ctx_unv = self._tv_ctx("重析剧", 99001, [1], resolution="1080p", mode="manual", share_code="cc_unv")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_unv), Decision.ASK)
        ctx_unv.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx_unv)
        item = next(i for i in self.service.inbox()["items"] if i["task_id"] == ctx_unv.task_id)
        self.assertEqual(item["advice"]["action"], "review")
        self.assertIn("清单", item["advice"]["text"])

    async def test_s1_unavailable_bounce_rejects_old_approve_and_requires_independent_oku_action(self):
        """S1: 首次仅批准 [[1,1]] 洗版后索引失联退回待审；普通 approve/bulk/旧 ok 按钮/缺轮次一律拒绝，独立 oku:<tid>:<round> 放行且保留原目录。"""
        from reelay.control.bot import ControlBot
        from reelay.core import messages

        root = self.root / "S1_unav"
        show = root / "范围剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("范围剧", 96001, 2024))
        _write(show / "Season 1/范围剧 - S01E01 - 1080p.strm", "https://example/1")
        _write(show / "Season 1/范围剧 - S01E02 - 2160p.strm", "https://example/2")
        plugin, _ = await self._setup_roots([{"path": str(root), "type": "tv"}], upgrade_better_quality=True)

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._tv_ctx("范围剧", 96001, [1, 2], resolution="2160p", mode="auto", share_code="s1_sc")
        ctx.ns("share").update(status="ok", season=1, episodes=[1, 2], pairs=[[1, 1], [1, 2]],
                               pair_ranks={"1:1": 4, "1:2": 4})
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        self.assertEqual((ctx.meta.get("external_library") or {}).get("upgrade_pairs"), [[1, 1]])
        ctx.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx)
        self.store.save_task(ctx)

        # 首轮批准并固定目录「默认」（CID 1），只授权 [[1, 1]] 洗版
        await self.service.approve(ctx.task_id, save_dir_alias="默认")

        # 模拟索引失联（清理已发布元数据与内存缓存 → snapshot 返回 unavailable=True）
        self.pl.services.state("local_library").delete("meta")
        plugin._loaded_cache.clear()
        with self.pl.scope():
            self.assertTrue(plugin.snapshot()["unavailable"])

        saved_eps: list[list[int]] = []

        class RecordingPackStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                stored = {tuple(p) for p in (task_ctx.ns("storage").get("stored_episodes") or [])}
                files = [
                    f for f in [
                        {"id": "1", "name": "Show.S01E01.2160p.mkv", "size": 4096, "season": 1, "episode": 1},
                        {"id": "2", "name": "Show.S01E02.2160p.mkv", "size": 4096, "season": 1, "episode": 2},
                    ]
                    if (f["season"], f["episode"]) not in stored
                ]
                return {"files": files, "pairs": [[f["season"], f["episode"]] for f in files],
                        "season": 1, "episodes": [f["episode"] for f in files]}
            async def save(self, task_ctx):
                saved_eps.append(list(task_ctx.ns("storage")["manifest"]["episodes"]))
                return {"landed": list(task_ctx.ns("storage")["manifest"]["files"]),
                        "storage_verified": True, "verified": True}
            async def discard(self, task_ctx): return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": RecordingPackStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))

        self.assertEqual(saved_eps, [])
        bounced = self.store.get_task(ctx.task_id)
        self.assertEqual(bounced.state, TaskState.PENDING_APPROVAL)
        round1 = int((bounced.meta.get("task") or {}).get("approval_round") or 0)
        self.assertGreaterEqual(round1, 1)

        # 第二张卡使用独立 oku:<tid>:<round> 动作，绝不使用普通 ok:<tid>
        btns = [btn for row in messages.approval_buttons(bounced) for btn in row]
        self.assertTrue(any(cb == f"oku:{ctx.task_id}:{round1}" for _, cb in btns))
        self.assertFalse(any(cb == f"ok:{ctx.task_id}" for _, cb in btns))
        card2 = messages.approval_card(bounced)
        self.assertIn("忽略核对仍转存", card2)

        inbox_item = next(i for i in self.service.inbox()["items"] if i["task_id"] == ctx.task_id)
        self.assertEqual(inbox_item["unavailable_reconfirm"], {"approval_round": round1})
        self.assertEqual(inbox_item["advice"]["action"], "review")

        bot = ControlBot(self.service)
        # 普通 approve / 批量 approve / 缺轮次 / 错轮次 / 错动作(confirm_mismatch) / 旧卡片 ok 回调 → 全部拒绝
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx.task_id)
        bulk_res = await self.service.bulk("approve", [ctx.task_id])
        self.assertFalse(bulk_res[0]["ok"])
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx.task_id, confirm_unavailable=True)
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx.task_id, confirm_unavailable=True, approval_round=0)
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx.task_id, confirm_mismatch=True, approval_round=round1)
        old_cb_text, _, _ = await bot.callback(f"ok:{ctx.task_id}", card2)
        self.assertIn("不可用", old_cb_text)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)

        # 通过独立回调 oku:<tid>:<round1> 确认 → 放行并保留首次固定的「默认」目录
        ok_text, _, _ = await bot.callback(f"oku:{ctx.task_id}:{round1}", card2)
        self.assertIn("已批准", ok_text)
        queued = self.store.get_task(ctx.task_id)
        self.assertEqual(queued.state, TaskState.QUEUED)
        self.assertEqual(queued.save_dir_alias, "默认")
        self.assertEqual((queued.meta.get("library") or {}).get("pinned"), "默认")
        self.assertTrue((queued.meta.get("external_library") or {}).get("unavailable_approved"))

    async def test_s2_and_s8_movie_force_confirm_binds_feature_and_library_prefers_actual_resolution(self):
        """S2 + S8: 电影二次确认绑定具体正片签名（分享换成 Different.480p.mkv 必须停发并重询）；同一 Film.720p.mkv 入库后媒体库按实测 720p 汇总而非消息 2160p。"""
        root = self.root / "S2_S8"
        _write(root / "大片 (2024)/movie.nfo", _movie_nfo("大片", 96002, 2024))
        _write(root / "大片 (2024)/大片 (2024) - 1080p.strm", "https://example/m1080")
        await self._setup_roots([{"path": str(root), "type": "movie"}], movie_policy="skip_same_or_lower")
        cfg_no_org = copy.deepcopy(self.pl.cfg)
        cfg_no_org["plugins"]["organizer"] = {"enabled": False}
        self.configure(cfg_no_org)

        decider = self.pl.reg.get_provider("decision", "default")
        ctx = self._movie_ctx("大片", 96002, resolution="2160p", share_code="s2_sc")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        ctx.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx)
        self.store.save_task(ctx)
        await self.service.approve(ctx.task_id)

        current_feature = {"id": "9", "name": "Film.720p.mkv", "size": 4096, "sha1": "AAAA"}
        saves: list[dict] = []
        discards: list[str] = []

        class MutatingMovieStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [dict(current_feature)], "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                f = dict(task_ctx.ns("storage")["manifest"]["files"][0])
                saves.append(f)
                return {"landed": [f], "storage_verified": True, "verified": True}
            async def discard(self, task_ctx):
                discards.append(task_ctx.task_id)

        with patch.dict(self.pl.reg.providers["storage"], {"p115": MutatingMovieStorage()}):
            # 第 1 次执行：发现 Film.720p.mkv 未高于 1080p → 退回二次确认 round=1
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
            self.assertEqual(saves, [])
            b1 = self.store.get_task(ctx.task_id)
            self.assertEqual(b1.state, TaskState.PENDING_APPROVAL)
            r1 = int((b1.meta.get("task") or {}).get("approval_round") or 0)
            self.assertEqual((b1.meta.get("external_library") or {}).get("actual_file"), "Film.720p.mkv")

            # 缺轮次强制确认也必须被拒（S1 补充）
            with self.assertRaises(ConflictError):
                await self.service.approve(ctx.task_id, confirm_mismatch=True)

            # 用户用正确轮次确认 Film.720p.mkv
            await self.service.approve(ctx.task_id, confirm_mismatch=True, approval_round=r1)

            # S2 核心反例：重建清单时分享已换成不同 ID 的 Different.480p.mkv → 必须拦停并进入 round=2，绝不发送！
            current_feature.update(id="99", name="Different.480p.mkv", size=2048, sha1="BBBB")
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
            self.assertEqual(saves, [])
            b2 = self.store.get_task(ctx.task_id)
            self.assertEqual(b2.state, TaskState.PENDING_APPROVAL)
            r2 = int((b2.meta.get("task") or {}).get("approval_round") or 0)
            self.assertGreater(r2, r1)
            ext2 = b2.meta.get("external_library") or {}
            self.assertEqual(ext2.get("actual_file"), "Different.480p.mkv")
            self.assertEqual(ext2.get("actual_resolution"), "标清")

            # 确认新的 Film.720p.mkv（切回同文件）并在发送前模拟重试：先确认 round 2 的 Different.480p.mkv 还是让切回 Film.720p.mkv 再确认
            # 此处直接确认 round 2 的 Different.480p.mkv，随后再测试同文件正常完成并验证 S8 实测画质汇总
            current_feature.update(id="9", name="Film.720p.mkv", size=4096, sha1="AAAA")
            # 确认 round 2（当时看的是 Different.480p.mkv），再次切回 Film.720p.mkv 也会触发变更重询 round 3
            await self.service.approve(ctx.task_id, confirm_mismatch=True, approval_round=r2)
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
            self.assertEqual(saves, [])
            b3 = self.store.get_task(ctx.task_id)
            r3 = int((b3.meta.get("task") or {}).get("approval_round") or 0)
            self.assertEqual((b3.meta.get("external_library") or {}).get("actual_file"), "Film.720p.mkv")

            # 确认 round 3 的 Film.720p.mkv 且文件不变 → 直接完成入库（不重复打扰用户）
            await self.service.approve(ctx.task_id, confirm_mismatch=True, approval_round=r3)
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
            self.assertEqual(len(saves), 1)
            self.assertEqual(saves[0]["name"], "Film.720p.mkv")

        done = self.store.get_task(ctx.task_id)
        self.assertEqual(done.state, TaskState.DONE)

        # S8: 即使 parsed.resolution 仍是 2160p 且无文件被剔除，Reelay 媒体库汇总必须以实测 Film.720p.mkv 为准
        q2160 = self.service.library_query(source="reelay", min_resolution="2160p")
        self.assertEqual(q2160["total"], 0)
        q720 = self.service.library_query(source="reelay", min_resolution="720p")
        self.assertEqual(q720["total"], 1)
        self.assertEqual(q720["items"][0]["resolution"], "720p")

    async def test_s3_replace_reconcile_cleans_same_tmdb_renamed_and_year_changed_keys(self):
        """S3: 同一 TMDB 作品旧中文名/新英文名及缺失年份历史去重键，在真实 Organizer 覆盖后对账不报 AttributeError 且清理旧键。"""
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {
            "enabled": True, "layout": "none", "conflict": "upgrade",
            "naming": {"tv": "tmdb-{{tmdbid}}/{{season_episode}}{{fileExt}}"},
        }
        self.configure(cfg)
        drive = self._make_memory_drive()

        class DriveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return drive

        # 1) 旧任务 A（中文片名、无年份历史键 + 有年份旧键）已落地并入库
        ctx_old = self._tv_ctx("旧中文剧", 96003, [1], resolution="720p", mode="auto", share_code="s3_old")
        stage_a = drive.add_dir(2, f".stage-{ctx_old.task_id}")
        fid_a = drive.add_file(stage_a, "Old.S01E01.720p.mkv", 2048)
        ctx_old.save_dir_alias, ctx_old.save_dir_cid = "剧集", "2"
        ctx_old.result = {"storage_verified": True, "verified": True}
        ctx_old.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": stage_a, "files": [{"id": str(fid_a), "name": "Old.S01E01.720p.mkv", "size": 2048, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fid_a), "name": "Old.S01E01.720p.mkv", "size": 2048}],
            identity={"provider": "p115", "cid": "2", "share_code": "s3_old", "title": "旧中文剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": works.identity("旧中文剧", 2024, 96003, kind="tv")},
        )
        ctx_old.state = TaskState.STORED
        self.pl.stamp_config(ctx_old)
        self.store.finish_transfer(ctx_old)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_old.task_id))
        self.assertEqual(self.store.get_task(ctx_old.task_id).state, TaskState.DONE)

        # 再人为写入一条缺失年份的历史同 TMDB 去重键（旧中文剧||tmdb:tv:96003|S01|E01）
        legacy_no_year_key = f"p115:2:{self.store.episode_key(works.identity('旧中文剧', None, 96003, kind='tv'), 1, 1)}"
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "INSERT OR REPLACE INTO dedup VALUES ('episode', ?, ?, ?)",
                (legacy_no_year_key, ctx_old.task_id, time.time()),
            )

        # 2) 新任务 B（同 TMDB=96003，英文新片名 NewShow）经真实 Organizer 覆盖旧文件
        ctx_new = self._tv_ctx("NewShow", 96003, [1], resolution="2160p", mode="auto", share_code="s3_new")
        stage_b = drive.add_dir(2, f".stage-{ctx_new.task_id}")
        fid_b = drive.add_file(stage_b, "NewShow.S01E01.2160p.mkv", 8192)
        ctx_new.save_dir_alias, ctx_new.save_dir_cid = "剧集", "2"
        ctx_new.result = {"storage_verified": True, "verified": True}
        ctx_new.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": stage_b, "files": [{"id": str(fid_b), "name": "NewShow.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fid_b), "name": "NewShow.S01E01.2160p.mkv", "size": 8192}],
            identity={"provider": "p115", "cid": "2", "share_code": "s3_new", "title": "NewShow", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": works.identity("NewShow", 2024, 96003, kind="tv")},
        )
        ctx_new.state = TaskState.STORED
        self.pl.stamp_config(ctx_new)
        self.store.finish_transfer(ctx_new)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))

        self.assertEqual(self.store.get_task(ctx_new.task_id).state, TaskState.DONE)
        with self.store._lock:
            rows = self.store._conn.execute("SELECT key, task_id FROM dedup WHERE kind='episode'").fetchall()
        keys_by_task = [(r["key"], r["task_id"]) for r in rows]
        self.assertEqual(len(keys_by_task), 1)
        self.assertEqual(keys_by_task[0][1], ctx_new.task_id)

    async def test_s4_provider_namespace_isolates_owner_recovery_and_deleted_library_items(self):
        """S4: 两个存储 Provider P 与 Q 存在相同 file_id=42 和 77 时，P 的 skip/replace 绝不把所有权错配给 Q，也不隐藏 Q 上的电影 77。"""
        # 1) P 与 Q 均有 file_id=42（剧集）和 file_id=77（电影）
        w_p = works.identity("P盘剧", 2024, 96041, kind="tv")
        w_q = works.identity("Q盘剧", 2024, 96042, kind="tv")

        t_p_old = self._tv_ctx("P盘剧", 96041, [1], resolution="1080p", share_code="sp1")
        t_p_old.save_dir_alias, t_p_old.save_dir_cid = "剧集", "2"
        t_p_old.result = {"storage_verified": True, "verified": True}
        t_p_old.ns("storage").update(
            provider="prov_p", phase="stored",
            manifest={"files": [{"id": "42", "name": "P.S01E01.1080p.mkv", "size": 4096, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": "42", "name": "P.S01E01.1080p.mkv", "size": 4096}],
            identity={"provider": "prov_p", "cid": "2", "share_code": "sp1", "title": "P盘剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_p},
        )
        t_p_old.state = TaskState.DONE
        self.store.finish_transfer(t_p_old)
        self.store.save_task(t_p_old)

        # Q 的任务时间更新，且同样有 file_id="42"
        t_q = self._tv_ctx("Q盘剧", 96042, [1], resolution="2160p", share_code="sq1")
        t_q.save_dir_alias, t_q.save_dir_cid = "剧集", "2"
        t_q.result = {"storage_verified": True, "verified": True}
        t_q.ns("storage").update(
            provider="prov_q", phase="stored",
            manifest={"files": [{"id": "42", "name": "Q.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": "42", "name": "Q.S01E01.2160p.mkv", "size": 8192}],
            identity={"provider": "prov_q", "cid": "2", "share_code": "sq1", "title": "Q盘剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_q},
        )
        t_q.state = TaskState.DONE
        self.store.finish_transfer(t_q)
        self.store.save_task(t_q)

        # P 上新任务对 42 执行 skip（保留 P 的 42）
        t_p_new = self._tv_ctx("P盘剧", 96041, [1], resolution="2160p", share_code="sp2")
        t_p_new.save_dir_alias, t_p_new.save_dir_cid = "剧集", "2"
        t_p_new.result = {"storage_verified": True, "verified": True}
        t_p_new.ns("storage").update(
            provider="prov_p", phase="stored",
            manifest={"files": [{"id": "43", "name": "P.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": "43", "name": "P.S01E01.2160p.mkv", "size": 8192}],
            identity={"provider": "prov_p", "cid": "2", "share_code": "sp2", "title": "P盘剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_p},
        )
        self.store.finish_transfer(t_p_new)
        t_p_new.ns("organize").update(
            skipped_ids=["43"],
            conflicts=[{"target": "/P.S01E01.mkv", "action": "skip", "existing_id": "42", "season": 1, "episode": 1}],
        )
        self.store.reconcile_organize_conflicts(t_p_new)
        ep_key_p = f"prov_p:2:{self.store.episode_key(w_p, 1, 1)}"
        with self.store._lock:
            row = self.store._conn.execute("SELECT task_id FROM dedup WHERE kind='episode' AND key=?", (ep_key_p,)).fetchone()
        self.assertEqual(row["task_id"], t_p_old.task_id)

        # 2) 电影 file_id=77 同时在 P 和 Q：P 删除 77 不得影响 Q 上电影 77 在媒体库中的展示
        m_p = self._movie_ctx("P电影", 96071, resolution="1080p", share_code="mp1")
        m_p.ns("storage").update(provider="prov_p", landed=[{"id": "77", "name": "PFilm.1080p.mkv", "size": 4096}])
        m_p.state = TaskState.DONE
        self.store.save_task(m_p)

        m_q = self._movie_ctx("Q电影", 96072, resolution="2160p", share_code="mq1")
        m_q.ns("storage").update(provider="prov_q", landed=[{"id": "77", "name": "QFilm.2160p.mkv", "size": 8192}])
        m_q.state = TaskState.DONE
        self.store.save_task(m_q)

        m_p_rep = self._movie_ctx("P电影", 96071, resolution="2160p", share_code="mp2")
        m_p_rep.ns("storage").update(provider="prov_p", landed=[{"id": "88", "name": "PFilm.2160p.mkv", "size": 8192}])
        m_p_rep.ns("organize").update(conflicts=[{"target": "/PFilm.mkv", "action": "replace", "existing_id": "77"}])
        m_p_rep.state = TaskState.DONE
        self.store.save_task(m_p_rep)

        lib = self.service.library_query(source="reelay", media_type="movie")
        titles = {item["title"]: item["resolution"] for item in lib["items"]}
        self.assertEqual(titles.get("Q电影"), "2160p")
        self.assertEqual(titles.get("P电影"), "2160p")

    async def test_s5_and_s6_manual_source_prepare_upgrade_discovery_and_no_stale_upgrade_check_loop(self):
        """S5 + S6: 人工来源关闭预读且消息未标画质，批准后 prepare 仍发现 2160p 洗版退回；待审快照绝不残留 upgrade_check，期间升至 2160p 后再批干净 SKIPPED。"""
        root = self.root / "S5_S6"
        show = root / "手批洗版剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("手批洗版剧", 96005, 2024))
        _write(show / "Season 1/手批洗版剧 - S01E01 - 1080p.strm", "https://example/1")
        await self._setup_roots([{"path": str(root), "type": "tv"}], upgrade_better_quality=True)

        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["share_probe"] = {"enabled": False}
        self.configure(cfg)

        decider = self.pl.reg.get_provider("decision", "default")
        ctx = self._tv_ctx("手批洗版剧", 96005, [1], resolution=None, mode="manual", share_code="s5_sc")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        ctx.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx)
        self.store.save_task(ctx)

        # 首轮人工批准消息（仅批准接收消息，尚未裁决 E01 洗版）
        await self.service.approve(ctx.task_id)

        staged: list[str] = []
        saves: list[str] = []

        class ProbeOffShareStorage(ShareStorage):
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                listing = [{"id": "10", "name": "Show.S01E01.2160p.mkv", "size": 8192}]
                sel = await self.select(task_ctx, listing)
                staged.append(task_ctx.task_id)
                return sel
            async def save(self, task_ctx):
                saves.append(task_ctx.task_id)
                return {"landed": [], "storage_verified": True, "verified": True}

        with patch.dict(self.pl.reg.providers["storage"], {"p115": ProbeOffShareStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))

        # S5: 必须退回人工洗版而非直接 SKIPPED，且未建暂存目录、未转存
        from reelay.control.bot import ControlBot
        from reelay.core import messages

        self.assertEqual(staged, [])
        self.assertEqual(saves, [])
        bounced = self.store.get_task(ctx.task_id)
        self.assertEqual(bounced.state, TaskState.PENDING_APPROVAL)
        self.assertTrue((bounced.meta.get("external_library") or {}).get("ask_upgrade"))
        self.assertEqual((bounced.meta.get("external_library") or {}).get("upgrade_pairs"), [[1, 1]])
        r1 = int((bounced.meta.get("task") or {}).get("approval_round") or 0)
        self.assertGreaterEqual(r1, 1)
        # 原则①：退回新轮次的洗版确认必须绑定轮次（旧 ok/dir 按钮、无轮次 approve 与批量 approve 一律拒绝）
        btns = [btn for row in messages.approval_buttons(bounced) for btn in row]
        self.assertTrue(any(cb == f"okr:{ctx.task_id}:{r1}" for _, cb in btns))
        self.assertFalse(any(cb == f"ok:{ctx.task_id}" for _, cb in btns))
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx.task_id)
        self.assertFalse((await self.service.bulk("approve", [ctx.task_id]))[0]["ok"])
        bot = ControlBot(self.service)
        old_ok_text, _, _ = await bot.callback(f"ok:{ctx.task_id}")
        self.assertIn("轮次", old_ok_text)
        old_dir_text, _, _ = await bot.callback(f"dir:{ctx.task_id}")
        self.assertIn("轮次", old_dir_text)
        # S6: 待审快照的 storage 中绝不能残留临时的 upgrade_check 或 stored_episodes
        bounced_storage = bounced.meta.get("storage") or {}
        self.assertNotIn("upgrade_check", bounced_storage)
        self.assertNotIn("stored_episodes", bounced_storage)

        # S6: 待用户处理期间本地库已升到 2160p
        _write(show / "Season 1/手批洗版剧 - S01E01 - 2160p.strm", "https://example/1-4k")
        plugin = self._local_lib_plugin()
        with self.pl.scope():
            await plugin.scan({"force": True})

        # 携带当前轮次批准后应按同画质直接 SKIPPED，绝不陷入反复 PENDING_APPROVAL 循环
        await self.service.approve(ctx.task_id, approval_round=r1)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": ProbeOffShareStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
        final = self.store.get_task(ctx.task_id)
        self.assertEqual(final.state, TaskState.SKIPPED)
        self.assertEqual(saves, [])

    async def test_cross_a_failed_replace_then_skip_remake_isolation_and_dir_change_reconcile(self):
        """交叉复核 A: (1) replace 删除生效前报错后改 skip，A 仍在媒体库与去重表；(2) 不同 TMDB 翻拍撞名 skip 不转授去重键；(3) 改目录重整按新 CID 记替换。"""
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {"enabled": True, "layout": "none", "conflict": "manual"}
        self.configure(cfg)
        drive = self._make_memory_drive()

        class FlakyDeleteDrive:
            def __init__(self, inner):
                self._inner = inner
                self.fail_delete_before_effect = False
            def __getattr__(self, name):
                return getattr(self._inner, name)
            def delete(self, ids):
                if self.fail_delete_before_effect:
                    self.fail_delete_before_effect = False
                    raise RuntimeError("remote 500 before delete took effect")
                return self._inner.delete(ids)

        fdrive = FlakyDeleteDrive(drive)

        class DriveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return fdrive

        # --- A1: 现有 A(720p)，新任务 B(1080p) 先 replace 但删除未生效就报错，重试改 skip 保留 A ---
        w_a1 = works.identity("反悔剧", 2024, 96101, kind="tv")
        ctx_a = self._tv_ctx("反悔剧", 96101, [1], resolution="720p", mode="auto", share_code="ca_a")
        sa = drive.add_dir(2, f".stage-{ctx_a.task_id}")
        fid_a = drive.add_file(sa, "反悔剧.S01E01.720p.mkv", 2048)
        ctx_a.save_dir_alias, ctx_a.save_dir_cid = "剧集", "2"
        ctx_a.result = {"storage_verified": True, "verified": True}
        ctx_a.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": sa, "files": [{"id": str(fid_a), "name": "反悔剧.S01E01.720p.mkv", "size": 2048, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fid_a), "name": "反悔剧.S01E01.720p.mkv", "size": 2048}],
            identity={"provider": "p115", "cid": "2", "share_code": "ca_a", "title": "反悔剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_a1},
        )
        ctx_a.state = TaskState.STORED
        self.pl.stamp_config(ctx_a)
        self.store.finish_transfer(ctx_a)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_a.task_id))
        self.assertEqual(self.store.get_task(ctx_a.task_id).state, TaskState.DONE)

        ctx_b = self._tv_ctx("反悔剧", 96101, [1], resolution="1080p", mode="auto", share_code="ca_b")
        sb = drive.add_dir(2, f".stage-{ctx_b.task_id}")
        fid_b = drive.add_file(sb, "反悔剧.S01E01.1080p.mkv", 4096)
        ctx_b.save_dir_alias, ctx_b.save_dir_cid = "剧集", "2"
        ctx_b.result = {"storage_verified": True, "verified": True}
        ctx_b.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": sb, "files": [{"id": str(fid_b), "name": "反悔剧.S01E01.1080p.mkv", "size": 4096, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fid_b), "name": "反悔剧.S01E01.1080p.mkv", "size": 4096}],
            identity={"provider": "p115", "cid": "2", "share_code": "ca_b", "title": "反悔剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_a1},
        )
        ctx_b.state = TaskState.STORED
        self.pl.stamp_config(ctx_b)
        self.store.finish_transfer(ctx_b)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_b.task_id))
        self.assertEqual(self.store.get_task(ctx_b.task_id).state, TaskState.NEED_MANUAL)

        # 选 replace，但远端删除生效前报错 → A、B 均在盘上
        await self.service.requeue_organize(ctx_b.task_id, conflict="replace")
        fdrive.fail_delete_before_effect = True
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_b.task_id))
        self.assertEqual(self.store.get_task(ctx_b.task_id).state, TaskState.NEED_MANUAL)
        self.assertIn(fid_a, drive.nodes)
        self.assertIn(fid_b, drive.nodes)

        # 重试改为 skip（删除 B、保留 A）
        b_manual = self.store.get_task(ctx_b.task_id)
        b_manual.ns("organize")["resolve"] = "skip"
        b_manual.state = TaskState.STORED
        self.store.save_task(b_manual)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_b.task_id))
        b_done = self.store.get_task(ctx_b.task_id)
        self.assertEqual(b_done.state, TaskState.DONE)
        self.assertIn(fid_a, drive.nodes)
        self.assertNotIn(fid_b, drive.nodes)
        # 冲突记录只保留 skip，绝不残留失败的 replace 墓碑
        self.assertEqual([c["action"] for c in b_done.ns("organize").get("conflicts") or []], ["skip"])
        # 媒体库仍能查到 A（720p），且去重表拥有方回到 A
        lib_a1 = self.service.library_query(source="reelay", query="反悔剧")
        self.assertEqual(lib_a1["total"], 1)
        self.assertEqual(lib_a1["items"][0]["resolution"], "720p")
        owners = self.store.stored_episode_owner_ranks(w_a1, "2", "p115")
        self.assertEqual(owners[(1, 1)][0][0], ctx_a.task_id)

        # --- A2: 不同 TMDB 的同名翻拍撞名选择 skip → 不得把新作去重键转授给旧作 ---
        w_remake = works.identity("反悔剧", 2026, 96199, kind="tv")
        ctx_r = self._tv_ctx("反悔剧", 96199, [1], resolution="2160p", mode="auto", share_code="ca_remake")
        ctx_r.parsed.year = 2026
        ctx_r.save_dir_alias, ctx_r.save_dir_cid = "剧集", "2"
        ctx_r.result = {"storage_verified": True, "verified": True}
        ctx_r.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"files": [{"id": "999", "name": "反悔剧.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": "999", "name": "反悔剧.S01E01.2160p.mkv", "size": 8192}],
            identity={"provider": "p115", "cid": "2", "share_code": "ca_remake", "title": "反悔剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_remake},
        )
        self.store.finish_transfer(ctx_r)
        ctx_r.ns("organize").update(
            skipped_ids=["999"],
            conflicts=[{"target": "/反悔剧.S01E01.mkv", "action": "skip", "existing_id": str(fid_a), "season": 1, "episode": 1}],
        )
        self.store.reconcile_organize_conflicts(ctx_r)
        self.assertEqual(self.store.stored_episode_owner_ranks(w_remake, "2", "p115"), {})

        # --- A3: 改目录重整（从 CID 2 改到 CID 5 并替换 CID 5 的旧文件）→ 必须记在 CID 5 而非 CID 2 ---
        cfg_rep = copy.deepcopy(cfg)
        cfg_rep["plugins"]["organizer"]["conflict"] = "upgrade"
        self.configure(cfg_rep)
        w_m = works.identity("迁移剧", 2024, 96103, kind="tv")
        # CID 5 里先有旧文件（任务 old_y）
        ctx_y = self._tv_ctx("迁移剧", 96103, [1], resolution="720p", mode="auto", share_code="cy_old")
        sy = drive.add_dir(5, f".stage-{ctx_y.task_id}")
        fid_y = drive.add_file(sy, "迁移剧.S01E01.720p.mkv", 2048)
        ctx_y.save_dir_alias, ctx_y.save_dir_cid = "电影", "5"
        ctx_y.result = {"storage_verified": True, "verified": True}
        ctx_y.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": sy, "files": [{"id": str(fid_y), "name": "迁移剧.S01E01.720p.mkv", "size": 2048, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fid_y), "name": "迁移剧.S01E01.720p.mkv", "size": 2048}],
            identity={"provider": "p115", "cid": "5", "share_code": "cy_old", "title": "迁移剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_m},
        )
        ctx_y.state = TaskState.STORED
        self.pl.stamp_config(ctx_y)
        self.store.finish_transfer(ctx_y)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_y.task_id))

        # 新任务先落在 CID 2，再 requeue_organize 改到「电影」（CID 5）覆盖旧文件
        ctx_mv = self._tv_ctx("迁移剧", 96103, [1], resolution="2160p", mode="auto", share_code="cmv")
        smv = drive.add_dir(2, f".stage-{ctx_mv.task_id}")
        fid_mv = drive.add_file(smv, "迁移剧.S01E01.2160p.mkv", 8192)
        ctx_mv.save_dir_alias, ctx_mv.save_dir_cid = "剧集", "2"
        ctx_mv.result = {"storage_verified": True, "verified": True}
        ctx_mv.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": smv, "files": [{"id": str(fid_mv), "name": "迁移剧.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fid_mv), "name": "迁移剧.S01E01.2160p.mkv", "size": 8192}],
            identity={"provider": "p115", "cid": "2", "share_code": "cmv", "title": "迁移剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_m},
        )
        ctx_mv.state = TaskState.NEED_MANUAL
        self.pl.stamp_config(ctx_mv)
        self.store.finish_transfer(ctx_mv)
        await self.service.requeue_organize(ctx_mv.task_id, save_dir_alias="电影")
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_mv.task_id))
        self.assertEqual(self.store.get_task(ctx_mv.task_id).state, TaskState.DONE)
        # CID 5 的所有者更新为 ctx_mv，CID 2 不再残留指向 ctx_mv 的旧记录
        self.assertEqual(self.store.stored_episode_owner_ranks(w_m, "5", "p115")[(1, 1)][0][0], ctx_mv.task_id)
        self.assertEqual(self.store.stored_episode_owner_ranks(w_m, "2", "p115"), {})

    async def test_combination_target_binding_failed_skip_switch_replace_unreadable_bdmv_and_unlabelled_force(self):
        """三条原则组合验收：(1) 二次确认绑定目标目录 CID，改配 CID 后停发重询；(2) 无清晰度正片强确后不回退虚标 2160p；
        (3) skip 删除未生效就报错后改口 replace，新文件顺利落库且不被旧 skipped_ids 隐藏；(4) BDMV 目录本身不可读不上报空库，恢复后热扫修复。"""
        # --- 组合 1 + 2: 目标 CID 变更拦截 + 无清晰度正片强确后不回退虚标 2160p ---
        root_m = self.root / "Comb_M"
        _write(root_m / "目标影 (2024)/movie.nfo", _movie_nfo("目标影", 96301, 2024))
        _write(root_m / "目标影 (2024)/目标影 (2024) - 1080p.strm", "https://example/m")
        await self._setup_roots([{"path": str(root_m), "type": "movie"}], movie_policy="skip_same_or_lower")
        cfg_m = copy.deepcopy(self.pl.cfg)
        cfg_m["plugins"]["organizer"] = {"enabled": False}
        self.configure(cfg_m)

        decider = self.pl.reg.get_provider("decision", "default")
        ctx_m = self._movie_ctx("目标影", 96301, resolution="2160p", share_code="cm_sc")
        ctx_m.parsed.release = {"source": "remux", "hdr": ["dolby_vision"]}
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_m), Decision.ASK)
        ctx_m.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx_m)
        self.store.save_task(ctx_m)
        await self.service.approve(ctx_m.task_id)

        saves_m: list[dict] = []

        class UnlabelledMovieStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [{"id": "77", "name": "Unlabelled.mkv", "size": 4096, "sha1": "CCCC"}],
                        "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                f = task_ctx.ns("storage")["manifest"]["files"][0]
                saves_m.append(dict(f))
                return {"landed": [dict(f)], "storage_verified": True, "verified": True}
            async def discard(self, task_ctx): return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": UnlabelledMovieStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_m.task_id))
            b1 = self.store.get_task(ctx_m.task_id)
            self.assertEqual(b1.state, TaskState.PENDING_APPROVAL)
            r1 = int((b1.meta.get("task") or {}).get("approval_round") or 0)
            await self.service.approve(ctx_m.task_id, confirm_mismatch=True, approval_round=r1)

            # 确认后目标目录「电影」的 CID 从 5 改成了 55 → 必须因目标变更拦停进入下一轮
            cfg_moved = copy.deepcopy(self.pl.cfg)
            cfg_moved["save_dirs"]["电影"] = "55"
            self.configure(cfg_moved)
            await self.pl.execute_save(self.store.get_task(ctx_m.task_id))
            self.assertEqual(saves_m, [])
            b2 = self.store.get_task(ctx_m.task_id)
            self.assertEqual(b2.state, TaskState.PENDING_APPROVAL)
            r2 = int((b2.meta.get("task") or {}).get("approval_round") or 0)
            self.assertGreater(r2, r1)
            self.assertTrue((b2.meta.get("external_library") or {}).get("mismatch_changed"))

            # 重新确认新目标后放行
            await self.service.approve(ctx_m.task_id, confirm_mismatch=True, approval_round=r2)
            await self.pl.execute_save(self.store.get_task(ctx_m.task_id))
        self.assertEqual(len(saves_m), 1)
        self.assertEqual(self.store.get_task(ctx_m.task_id).state, TaskState.DONE)
        # 无清晰度正片强确后，媒体库与 MCP 绝不回退虚标消息的 2160p/REMUX
        tools = AgentTools(self.service)
        self.assertEqual((await tools.call("search_library", {"source": "reelay", "query": "目标影", "min_resolution": "2160p"}))["items"], [])
        lib_m = self.service.library_query(source="reelay", query="目标影")["items"][0]
        self.assertIsNone(lib_m["resolution"])
        self.assertEqual(lib_m["release"], [])

        # --- 组合 3: Organizer skip 删除入件未生效就报错 → 改口 replace 成功，且新文件不被旧 skipped_ids 隐藏 ---
        cfg_org = copy.deepcopy(self.pl.cfg)
        cfg_org["plugins"]["organizer"] = {"enabled": True, "layout": "none", "conflict": "manual"}
        self.configure(cfg_org)
        drive = self._make_memory_drive()

        class FlakySkipDrive:
            def __init__(self, inner):
                self._inner = inner
                self.fail_next_delete = False
            def __getattr__(self, name):
                return getattr(self._inner, name)
            def delete(self, ids):
                if self.fail_next_delete:
                    self.fail_next_delete = False
                    raise RuntimeError("remote 500 before skip delete took effect")
                return self._inner.delete(ids)

        fdrive = FlakySkipDrive(drive)

        class DriveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return fdrive

        w_s = works.identity("改口剧", 2024, 96302, kind="tv")
        ctx_old = self._tv_ctx("改口剧", 96302, [1], resolution="720p", share_code="gk_old")
        so = drive.add_dir(2, f".stage-{ctx_old.task_id}")
        fid_old = drive.add_file(so, "改口剧.S01E01.720p.mkv", 2048)
        ctx_old.save_dir_alias, ctx_old.save_dir_cid = "剧集", "2"
        ctx_old.result = {"storage_verified": True, "verified": True}
        ctx_old.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": so, "files": [{"id": str(fid_old), "name": "改口剧.S01E01.720p.mkv", "size": 2048, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fid_old), "name": "改口剧.S01E01.720p.mkv", "size": 2048}],
            identity={"provider": "p115", "cid": "2", "share_code": "gk_old", "title": "改口剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_s},
        )
        ctx_old.state = TaskState.STORED
        self.pl.stamp_config(ctx_old)
        self.store.finish_transfer(ctx_old)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_old.task_id))

        ctx_new = self._tv_ctx("改口剧", 96302, [1], resolution="2160p", share_code="gk_new")
        sn = drive.add_dir(2, f".stage-{ctx_new.task_id}")
        fid_new = drive.add_file(sn, "改口剧.S01E01.2160p.mkv", 8192)
        ctx_new.save_dir_alias, ctx_new.save_dir_cid = "剧集", "2"
        ctx_new.result = {"storage_verified": True, "verified": True}
        ctx_new.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": sn, "files": [{"id": str(fid_new), "name": "改口剧.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fid_new), "name": "改口剧.S01E01.2160p.mkv", "size": 8192}],
            identity={"provider": "p115", "cid": "2", "share_code": "gk_new", "title": "改口剧", "season": 1, "episodes": [1],
                      "pairs": [[1, 1]], "work": w_s},
        )
        ctx_new.state = TaskState.STORED
        self.pl.stamp_config(ctx_new)
        self.store.finish_transfer(ctx_new)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))
        self.assertEqual(self.store.get_task(ctx_new.task_id).state, TaskState.NEED_MANUAL)

        # 先选 skip，但删除入件未生效就报错 → 新旧文件都在盘上，pending_conflict 仍可用，允许直接改口 replace
        await self.service.requeue_organize(ctx_new.task_id, conflict="skip")
        fdrive.fail_next_delete = True
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))
        self.assertEqual(self.store.get_task(ctx_new.task_id).state, TaskState.NEED_MANUAL)
        self.assertIn(fid_old, drive.nodes)
        self.assertIn(fid_new, drive.nodes)

        # 改口 replace → 正常删除旧文件、保留新 2160p，媒体库与去重表均为新 2160p
        await self.service.requeue_organize(ctx_new.task_id, conflict="replace")
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))
        done_new = self.store.get_task(ctx_new.task_id)
        self.assertEqual(done_new.state, TaskState.DONE)
        self.assertNotIn(fid_old, drive.nodes)
        self.assertIn(fid_new, drive.nodes)
        self.assertFalse(done_new.ns("organize").get("skipped_ids"))
        self.assertEqual([c["action"] for c in done_new.ns("organize").get("conflicts") or []], ["replace"])
        lib_gk = self.service.library_query(source="reelay", query="改口剧")["items"][0]
        self.assertEqual(lib_gk["resolution"], "2160p")
        self.assertEqual(self.store.stored_episode_owner_ranks(w_s, "2", "p115")[(1, 1)][0][0], ctx_new.task_id)

        # --- 组合 4: BDMV 目录本身 chmod 0（无读取权限）→ complete=False & unavailable=True；恢复权限后热扫立即可用 ---
        root_bd = self.root / "Comb_BD"
        bd_dir = root_bd / "禁读原盘 (2024)/BDMV"
        _write(bd_dir / "index.bdmv", "bdmv")
        _write(bd_dir / "STREAM/00001.m2ts", "playable-stream")
        _write(root_bd / "禁读原盘 (2024)/movie.nfo", _movie_nfo("禁读原盘", 96303, 2024))
        os.chmod(bd_dir, 0)
        try:
            plugin_bd, _ = await self._setup_roots([{"path": str(root_bd), "type": "movie"}])
            with self.pl.scope():
                snap_err = plugin_bd.snapshot()
                st_err = plugin_bd.status({})["stats"]
            self.assertFalse(snap_err["complete"])
            self.assertTrue(snap_err["unavailable"])
            self.assertGreaterEqual(st_err["unrecovered_errors"], 1)
        finally:
            os.chmod(bd_dir, 0o755)
        with self.pl.scope():
            await plugin_bd.scan({"force": False})
            snap_ok = plugin_bd.snapshot()
            st_ok = plugin_bd.status({})["stats"]
        self.assertTrue(snap_ok["complete"])
        self.assertFalse(snap_ok["unavailable"])
        self.assertEqual(st_ok["works"], 1)

    async def test_b1_single_conflict_resolution_never_deletes_unshown_second_episode(self):
        """阻断 #1: 冲突面板只展示 E01（旧 ID 102），确认覆盖一次只删 102，绝不连删未展示的 E02（旧 ID 103）。"""
        root = self.root / "B1"
        show = root / "双冲突剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("双冲突剧", 97001, 2024))
        _write(show / "Season 1/双冲突剧 - S01E01 - 1080p.strm", "https://example/e1")
        await self._setup_roots([{"path": str(root), "type": "tv"}], upgrade_better_quality=True)

        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {
            "enabled": True,
            "layout": "none",
            "conflict": "manual",
            "naming": {"tv": "{{title}} - {{season_episode}}{{fileExt}}"},
        }
        self.configure(cfg)
        drive = self._make_memory_drive()

        class DriveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return drive

        # 目标目录 CID 2 中已有 E01（102）和 E02（103）两个旧文件
        old_e1 = drive.add_file(2, "双冲突剧 - S01E01.mkv", 2048)
        old_e2 = drive.add_file(2, "双冲突剧 - S01E02.mkv", 2048)

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx = self._tv_ctx("双冲突剧", 97001, [1, 2], resolution="2160p", mode="auto", share_code="b1_sc")
        ctx.ns("share").update(status="ok", season=1, episodes=[1, 2], pairs=[[1, 1], [1, 2]],
                               pair_ranks={"1:1": 4, "1:2": 4})
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx), Decision.ASK)
        self.assertEqual((ctx.meta.get("external_library") or {}).get("upgrade_pairs"), [[1, 1]])

        stage = drive.add_dir(2, f".stage-{ctx.task_id}")
        new_e1 = drive.add_file(stage, "双冲突剧.S01E01.2160p.mkv", 8192)
        new_e2 = drive.add_file(stage, "双冲突剧.S01E02.2160p.mkv", 8192)
        ctx.save_dir_alias, ctx.save_dir_cid = "剧集", "2"
        ctx.result = {"storage_verified": True, "verified": True}
        ctx.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": stage, "files": [
                {"id": str(new_e1), "name": "双冲突剧.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1},
                {"id": str(new_e2), "name": "双冲突剧.S01E02.2160p.mkv", "size": 8192, "season": 1, "episode": 2},
            ], "pairs": [[1, 1], [1, 2]], "season": 1, "episodes": [1, 2]},
            landed=[
                {"id": str(new_e1), "name": "双冲突剧.S01E01.2160p.mkv", "size": 8192},
                {"id": str(new_e2), "name": "双冲突剧.S01E02.2160p.mkv", "size": 8192},
            ],
            identity={"provider": "p115", "cid": "2", "share_code": "b1_sc", "title": "双冲突剧", "season": 1,
                      "episodes": [1, 2], "pairs": [[1, 1], [1, 2]], "work": works.identity("双冲突剧", 2024, 97001, kind="tv")},
        )
        ctx.state = TaskState.STORED
        self.pl.stamp_config(ctx)
        self.store.finish_transfer(ctx)

        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
            m1 = self.store.get_task(ctx.task_id)
            self.assertEqual(m1.state, TaskState.NEED_MANUAL)
            pc1 = m1.ns("organize")["pending_conflict"]
            self.assertEqual(pc1["existing"]["id"], str(old_e1))

            # 仅批准覆盖 E01 → 必须只删 old_e1，保留 old_e2 并再次停下展示 E02 冲突
            await self.service.requeue_organize(ctx.task_id, conflict="replace")
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
            m2 = self.store.get_task(ctx.task_id)
            self.assertEqual(m2.state, TaskState.NEED_MANUAL)
            self.assertNotIn(old_e1, drive.nodes)
            self.assertIn(old_e2, drive.nodes)
            pc2 = m2.ns("organize")["pending_conflict"]
            self.assertEqual(pc2["existing"]["id"], str(old_e2))

            # 第二次明确覆盖 E02 → 才删除 old_e2 并完成
            await self.service.requeue_organize(ctx.task_id, conflict="replace")
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
            done = self.store.get_task(ctx.task_id)
            self.assertEqual(done.state, TaskState.DONE)
            self.assertNotIn(old_e2, drive.nodes)

    async def test_b2_modify_pending_or_failed_task_invalidates_stale_approval_and_binds_movie_upgrade_cid(self):
        """阻断 #2: (a) 待审改分享链接作废旧轮次与旧 confirm_mismatch；(b) FAILED 改 2160p→4K 后重试仍拦 720p；(c) 首次电影洗版绑定目标 CID。"""
        root = self.root / "B2"
        _write(root / "变片 (2024)/movie.nfo", _movie_nfo("变片", 97002, 2024))
        _write(root / "变片 (2024)/变片 (2024) - 1080p.strm", "https://example/m1080")
        await self._setup_roots([{"path": str(root), "type": "movie"}], movie_policy="skip_same_or_lower")
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {"enabled": False}
        self.configure(cfg)
        decider = self.pl.reg.get_provider("decision", "default")

        # --- (a) 轮次 1 mismatch_reconfirm 时修改分享链接 → 轮次推进且旧 confirm_mismatch 一律拒绝 ---
        ctx_a = self._movie_ctx("变片", 97002, resolution="2160p", share_code="oldsc001")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_a), Decision.ASK)
        ctx_a.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx_a)
        self.store.save_task(ctx_a)
        await self.service.approve(ctx_a.task_id)

        class OldLowResStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [{"id": "1", "name": "old-film.720p.mkv", "size": 4096}], "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx): raise AssertionError("should not save")
            async def discard(self, task_ctx): return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": OldLowResStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_a.task_id))
        b1 = self.store.get_task(ctx_a.task_id)
        r1 = int(b1.ns("task")["approval_round"])
        self.assertEqual(r1, 1)

        # 另一视图修改分享链接
        self.service.patch_parsed(ctx_a.task_id, {"share_code": "newsc002"})
        after_patch = self.store.get_task(ctx_a.task_id)
        r2 = int(after_patch.ns("task")["approval_round"])
        self.assertGreater(r2, r1)
        # 迟到的旧卡 confirm_mismatch+r1、或携带 r2 的 confirm_mismatch、或无轮次 approve 全部拒绝
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx_a.task_id, confirm_mismatch=True, approval_round=r1)
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx_a.task_id, confirm_mismatch=True, approval_round=r2)
        with self.assertRaises(ConflictError):
            await self.service.approve(ctx_a.task_id)
        # 携带新轮次 r2 的普通批准可放行，且仍按洗版规则绑定校验
        await self.service.approve(ctx_a.task_id, approval_round=r2)
        self.assertEqual(self.store.get_task(ctx_a.task_id).state, TaskState.QUEUED)

        # --- (b) 批准 2160p 升级后 prepare 失败 → 改 2160p→4K 再 retry → 实际 720p 仍拦截不发 ---
        ctx_b = self._movie_ctx("变片", 97002, resolution="2160p", share_code="b2bsc01")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_b), Decision.ASK)
        ctx_b.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx_b)
        self.store.save_task(ctx_b)
        await self.service.approve(ctx_b.task_id)

        saves_b: list[str] = []
        fail_once = {"flag": True}

        class FailThen720Storage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                if fail_once["flag"]:
                    fail_once["flag"] = False
                    raise RuntimeError("transient prepare failure")
                return {"files": [{"id": "2", "name": "Film.720p.mkv", "size": 4096}], "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                saves_b.append(task_ctx.task_id)
                return {"landed": [], "storage_verified": True, "verified": True}
            async def discard(self, task_ctx): return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": FailThen720Storage()}):
            await self.pl.execute_save(self.store.get_task(ctx_b.task_id))
            self.assertEqual(self.store.get_task(ctx_b.task_id).state, TaskState.FAILED)
            self.service.patch_parsed(ctx_b.task_id, {"resolution": "4K"})
            await self.service.retry(ctx_b.task_id)
            await self.pl.execute_save(self.store.get_task(ctx_b.task_id))
        self.assertEqual(saves_b, [])
        self.assertEqual(self.store.get_task(ctx_b.task_id).state, TaskState.PENDING_APPROVAL)

        # --- (c) 首次电影洗版批准存到「剧集」(CID 2)，发送前别名改映射到 CID 202 → 拦停重询 ---
        ctx_c = self._movie_ctx("变片", 97002, resolution="2160p", share_code="b2csc01")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_c), Decision.ASK)
        ctx_c.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx_c)
        self.store.save_task(ctx_c)
        await self.service.approve(ctx_c.task_id, save_dir_alias="剧集")

        cfg_remapped = copy.deepcopy(self.pl.cfg)
        cfg_remapped["save_dirs"]["剧集"] = "202"
        self.configure(cfg_remapped)

        saves_c: list[str] = []

        class HighResStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                return {"files": [{"id": "3", "name": "Film.2160p.mkv", "size": 8192}], "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                saves_c.append(task_ctx.save_dir_cid)
                return {"landed": [], "storage_verified": True, "verified": True}
            async def discard(self, task_ctx): return None

        with patch.dict(self.pl.reg.providers["storage"], {"p115": HighResStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_c.task_id))
        self.assertEqual(saves_c, [])
        self.assertEqual(self.store.get_task(ctx_c.task_id).state, TaskState.PENDING_APPROVAL)

    async def test_b3_unavailable_bound_file_signature_still_checked_after_index_recovers(self):
        """阻断 #3: 清单阶段索引失联并绑定 A/Film.1080p.mkv 签名；索引恢复后分享换成 B/Other.480p.mkv，绝不发送 B。"""
        # 初始库仅含无关作品（非空、complete=True），让 _prepare_transfer 顺利进入 prepare()
        lib_root = self.root / "B3"
        _write(lib_root / "别的片 (2024)/movie.nfo", _movie_nfo("别的片", 97999, 2024))
        _write(lib_root / "别的片 (2024)/别的片 (2024) - 1080p.strm", "https://example/other")
        plugin, _ = await self._setup_roots([{"path": str(lib_root), "type": "movie"}], movie_policy="skip_all")
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {"enabled": False}
        self.configure(cfg)

        saves: list[dict] = []
        current_file = {"id": "A", "name": "Film.1080p.mkv", "size": 4096, "sha1": "AAAA"}
        pl_state = self.pl.services.state("local_library")

        class SwapStorage:
            name = "p115"
            def ready(self): return True
            async def prepare(self, task_ctx):
                # 模拟在 prepare 期间索引丢失，使 _recheck_manifest 看到 unavailable=True 并记录 A 签名
                if current_file["id"] == "A":
                    pl_state.delete("meta")
                    plugin._loaded_cache.clear()
                return {"files": [dict(current_file)], "episodes": [], "season": None, "pairs": []}
            async def save(self, task_ctx):
                saves.append(dict(task_ctx.ns("storage")["manifest"]["files"][0]))
                return {"landed": [dict(current_file)], "storage_verified": True, "verified": True}
            async def discard(self, task_ctx): return None

        st_inst = SwapStorage()

        ctx = self._movie_ctx("恢复影", 97003, resolution="1080p", mode="manual", share_code="b3sc002")
        ctx.state = TaskState.PENDING_APPROVAL
        self.pl.stamp_config(ctx)
        self.store.save_task(ctx)
        await self.service.approve(ctx.task_id)

        with patch.dict(self.pl.reg.providers["storage"], {"p115": st_inst}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
        b1 = self.store.get_task(ctx.task_id)
        self.assertEqual(b1.state, TaskState.PENDING_APPROVAL)
        self.assertTrue((b1.meta.get("external_library") or {}).get("unavailable"))
        self.assertEqual((b1.meta.get("external_library") or {}).get("unavailable_files")[0]["id"], "A")
        r1 = int(b1.ns("task")["approval_round"])

        # 用户明确确认忽略核对（绑定 A / Film.1080p.mkv）
        await self.service.approve(ctx.task_id, confirm_unavailable=True, approval_round=r1)
        q1 = self.store.get_task(ctx.task_id)
        self.assertEqual((q1.meta.get("external_library") or {}).get("unavailable_approved_files")[0]["id"], "A")

        # 等候期间索引恢复（目录里现已有 2160p 且策略 skip_all），同时分享换片为 B / Other.480p.mkv
        _write(lib_root / "恢复影 (2024)/movie.nfo", _movie_nfo("恢复影", 97003, 2024))
        _write(lib_root / "恢复影 (2024)/恢复影 (2024) - 2160p.strm", "https://example/4k")
        with self.pl.scope():
            await plugin.scan({"force": True})
        current_file.update(id="B", name="Other.480p.mkv", size=1024, sha1="BBBB")

        with patch.dict(self.pl.reg.providers["storage"], {"p115": st_inst}):
            await self.pl.execute_save(self.store.get_task(ctx.task_id))
        self.assertEqual(saves, [])
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.PENDING_APPROVAL)

    async def test_b4_cross_tmdb_remake_overwrite_revokes_deleted_old_work_dedup_and_prevents_false_finish(self):
        """阻断 #4: 同名不同 TMDB 翻拍（78101 vs 78102）发生覆盖后，撤销被删旧作 78101 的 E01 去重，巡检绝不误标 finished=1。"""
        from reelay.plugins.episode_tracker import EpisodeTracker

        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["organizer"] = {
            "enabled": True, "layout": "none", "conflict": "manual",
            "naming": {"tv": "{{title}}/{{season_episode}}{{fileExt}}"},
        }
        self.configure(cfg)
        drive = self._make_memory_drive()

        class DriveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return drive

        w_old = works.identity("同名翻拍", 2020, 78101, kind="tv")
        w_new = works.identity("同名翻拍", 2025, 78102, kind="tv")

        ctx_old = self._tv_ctx("同名翻拍", 78101, [1], resolution="1080p", share_code="b4_old")
        ctx_old.parsed.year = 2020
        s1 = drive.add_dir(2, f".stage-{ctx_old.task_id}")
        f_old = drive.add_file(s1, "同名翻拍.S01E01.1080p.mkv", 2048)
        ctx_old.save_dir_alias, ctx_old.save_dir_cid = "剧集", "2"
        ctx_old.result = {"storage_verified": True, "verified": True}
        ctx_old.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": s1, "files": [{"id": str(f_old), "name": "同名翻拍.S01E01.1080p.mkv", "size": 2048, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(f_old), "name": "同名翻拍.S01E01.1080p.mkv", "size": 2048}],
            identity={"provider": "p115", "cid": "2", "share_code": "b4_old", "title": "同名翻拍", "season": 1,
                      "episodes": [1], "pairs": [[1, 1]], "work": w_old},
        )
        ctx_old.state = TaskState.STORED
        self.pl.stamp_config(ctx_old)
        self.store.finish_transfer(ctx_old)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_old.task_id))

        ctx_new = self._tv_ctx("同名翻拍", 78102, [1], resolution="2160p", share_code="b4_new")
        ctx_new.parsed.year = 2025
        s2 = drive.add_dir(2, f".stage-{ctx_new.task_id}")
        f_new = drive.add_file(s2, "同名翻拍.S01E01.2160p.mkv", 8192)
        ctx_new.save_dir_alias, ctx_new.save_dir_cid = "剧集", "2"
        ctx_new.result = {"storage_verified": True, "verified": True}
        ctx_new.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": s2, "files": [{"id": str(f_new), "name": "同名翻拍.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(f_new), "name": "同名翻拍.S01E01.2160p.mkv", "size": 8192}],
            identity={"provider": "p115", "cid": "2", "share_code": "b4_new", "title": "同名翻拍", "season": 1,
                      "episodes": [1], "pairs": [[1, 1]], "work": w_new},
        )
        ctx_new.state = TaskState.STORED
        self.pl.stamp_config(ctx_new)
        self.store.finish_transfer(ctx_new)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))
            self.assertEqual(self.store.get_task(ctx_new.task_id).state, TaskState.NEED_MANUAL)
            await self.service.requeue_organize(ctx_new.task_id, conflict="replace")
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))

        self.assertNotIn(f_old, drive.nodes)
        self.assertIn(f_new, drive.nodes)
        # SQLite 去重表绝不能残留已删旧作 78101 的 E01
        self.assertEqual(self.store.stored_episode_owner_ranks(w_old, "2", "p115"), {})
        self.assertEqual(self.store.stored_episode_owner_ranks(w_new, "2", "p115")[(1, 1)][0][0], ctx_new.task_id)

        # 仅订阅旧作 78101（总数 1），无 TMDB 密钥运行真实每日巡检 → 绝不标记 finished=1
        await self.service.add_subscription({"title": "同名翻拍", "season": 1, "tmdbid": 78101, "total": 1})
        tracker = EpisodeTracker()
        with self.pl.scope():
            await tracker.handle(message(text="daily", msg_id="b4_daily"))
        sub_old = next(s for s in self.store.subscriptions() if s["tmdbid"] == 78101)
        self.assertFalse(sub_old["finished"])

    async def test_b5_disabled_organizer_dir_change_and_partial_pack_predecessor_check(self):
        """阻断 #5: (a) 关整理插件后改目录重整不得标 DONE 也不得写新 CID 去重；(b) 部分合集删掉 E01 后迁往 Y，X 仅留 E02 绝不恢复已删 E01。"""
        drive = self._make_memory_drive()

        class DriveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return drive

        # --- (a) 关闭 Organizer 后改目录重整 → 留在 NEED_MANUAL，CID 5 不得登记去重 ---
        cfg_off = copy.deepcopy(self.pl.cfg)
        cfg_off["plugins"]["organizer"] = {"enabled": False}
        self.configure(cfg_off)
        w_a = works.identity("无整理剧", 2024, 97051, kind="tv")
        ctx_a = self._tv_ctx("无整理剧", 97051, [1], resolution="1080p", share_code="b5a_sc")
        sa = drive.add_dir(2, f".stage-{ctx_a.task_id}")
        fa = drive.add_file(sa, "无整理剧.S01E01.1080p.mkv", 2048)
        ctx_a.save_dir_alias, ctx_a.save_dir_cid = "剧集", "2"
        ctx_a.result = {"storage_verified": True, "verified": True}
        ctx_a.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": sa, "files": [{"id": str(fa), "name": "无整理剧.S01E01.1080p.mkv", "size": 2048, "season": 1, "episode": 1}],
                      "pairs": [[1, 1]], "season": 1, "episodes": [1]},
            landed=[{"id": str(fa), "name": "无整理剧.S01E01.1080p.mkv", "size": 2048}],
            identity={"provider": "p115", "cid": "2", "share_code": "b5a_sc", "title": "无整理剧", "season": 1,
                      "episodes": [1], "pairs": [[1, 1]], "work": w_a},
        )
        ctx_a.state = TaskState.NEED_MANUAL
        self.pl.stamp_config(ctx_a)
        self.store.finish_transfer(ctx_a)

        await self.service.requeue_organize(ctx_a.task_id, save_dir_alias="电影")
        with patch.dict(self.pl.reg.providers["storage"], {"p115": DriveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_a.task_id))
        self.assertEqual(self.store.get_task(ctx_a.task_id).state, TaskState.NEED_MANUAL)
        self.assertEqual(drive.nodes[fa]["parent_id"], sa)
        self.assertEqual(self.store.stored_episode_owner_ranks(w_a, "5", "p115"), {})
        self.assertEqual(self.store.stored_episode_owner_ranks(w_a, "2", "p115")[(1, 1)][0][0], ctx_a.task_id)

        # --- (b) 部分合集：旧任务在 X 有 E01+E02，新任务(E01+E03) 替换 E01 后移 E03 失败，再改到 Y 重整 → X 只剩 E02 ---
        cfg_on = copy.deepcopy(self.pl.cfg)
        cfg_on["plugins"]["organizer"] = {"enabled": True, "layout": "none", "conflict": "upgrade"}
        self.configure(cfg_on)

        class FailMoveOnceDrive:
            def __init__(self, inner):
                self._inner = inner
                self.fail_file_id: int | None = None
            def __getattr__(self, name): return getattr(self._inner, name)
            def move(self, fid, target_cid):
                if self.fail_file_id is not None and fid == self.fail_file_id:
                    self.fail_file_id = None
                    raise RuntimeError("move E03 failed")
                return self._inner.move(fid, target_cid)

        fdrive = FailMoveOnceDrive(drive)

        class FlakyMoveStorage:
            name = "p115"
            def ready(self): return True
            def library(self): return fdrive

        w_b = works.identity("半包迁移剧", 2024, 97052, kind="tv")
        ctx_old = self._tv_ctx("半包迁移剧", 97052, [1, 2], resolution="720p", share_code="b5b_old")
        so = drive.add_dir(2, f".stage-{ctx_old.task_id}")
        f_old1 = drive.add_file(so, "半包迁移剧.S01E01.720p.mkv", 2048)
        f_old2 = drive.add_file(so, "半包迁移剧.S01E02.720p.mkv", 2048)
        ctx_old.save_dir_alias, ctx_old.save_dir_cid = "剧集", "2"
        ctx_old.result = {"storage_verified": True, "verified": True}
        ctx_old.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": so, "files": [
                {"id": str(f_old1), "name": "半包迁移剧.S01E01.720p.mkv", "size": 2048, "season": 1, "episode": 1},
                {"id": str(f_old2), "name": "半包迁移剧.S01E02.720p.mkv", "size": 2048, "season": 1, "episode": 2},
            ], "pairs": [[1, 1], [1, 2]], "season": 1, "episodes": [1, 2]},
            landed=[
                {"id": str(f_old1), "name": "半包迁移剧.S01E01.720p.mkv", "size": 2048},
                {"id": str(f_old2), "name": "半包迁移剧.S01E02.720p.mkv", "size": 2048},
            ],
            identity={"provider": "p115", "cid": "2", "share_code": "b5b_old", "title": "半包迁移剧", "season": 1,
                      "episodes": [1, 2], "pairs": [[1, 1], [1, 2]], "work": w_b},
        )
        ctx_old.state = TaskState.STORED
        self.pl.stamp_config(ctx_old)
        self.store.finish_transfer(ctx_old)
        with patch.dict(self.pl.reg.providers["storage"], {"p115": FlakyMoveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_old.task_id))

        ctx_new = self._tv_ctx("半包迁移剧", 97052, [1, 3], resolution="2160p", share_code="b5b_new")
        sn = drive.add_dir(2, f".stage-{ctx_new.task_id}")
        f_new1 = drive.add_file(sn, "半包迁移剧.S01E01.2160p.mkv", 8192)
        f_new3 = drive.add_file(sn, "半包迁移剧.S01E03.2160p.mkv", 8192)
        ctx_new.save_dir_alias, ctx_new.save_dir_cid = "剧集", "2"
        ctx_new.result = {"storage_verified": True, "verified": True}
        ctx_new.ns("storage").update(
            provider="p115", phase="stored",
            manifest={"staging_cid": sn, "files": [
                {"id": str(f_new1), "name": "半包迁移剧.S01E01.2160p.mkv", "size": 8192, "season": 1, "episode": 1},
                {"id": str(f_new3), "name": "半包迁移剧.S01E03.2160p.mkv", "size": 8192, "season": 1, "episode": 3},
            ], "pairs": [[1, 1], [1, 3]], "season": 1, "episodes": [1, 3]},
            landed=[
                {"id": str(f_new1), "name": "半包迁移剧.S01E01.2160p.mkv", "size": 8192},
                {"id": str(f_new3), "name": "半包迁移剧.S01E03.2160p.mkv", "size": 8192},
            ],
            identity={"provider": "p115", "cid": "2", "share_code": "b5b_new", "title": "半包迁移剧", "season": 1,
                      "episodes": [1, 3], "pairs": [[1, 1], [1, 3]], "work": w_b},
        )
        ctx_new.state = TaskState.STORED
        self.pl.stamp_config(ctx_new)
        self.store.finish_transfer(ctx_new)
        fdrive.fail_file_id = f_new3
        with patch.dict(self.pl.reg.providers["storage"], {"p115": FlakyMoveStorage()}):
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))
            self.assertEqual(self.store.get_task(ctx_new.task_id).state, TaskState.NEED_MANUAL)
            self.assertNotIn(f_old1, drive.nodes)  # X 中的旧 E01 已被删
            await self.service.requeue_organize(ctx_new.task_id, save_dir_alias="电影")
            await self.pl.execute_save(self.store.get_task(ctx_new.task_id))

        self.assertEqual(self.store.get_task(ctx_new.task_id).state, TaskState.DONE)
        x_owners = self.store.stored_episode_owner_ranks(w_b, "2", "p115")
        y_owners = self.store.stored_episode_owner_ranks(w_b, "5", "p115")
        self.assertEqual(set(x_owners), {(1, 2)})  # X 只有存活的 E02，绝不把已删的 E01 恢复给旧任务
        self.assertEqual(set(y_owners), {(1, 1), (1, 3)})


if __name__ == "__main__":
    unittest.main()
