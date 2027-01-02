"""手动链接/文本投递全链路测试：输入校验、管线流转、自动放行护栏与裸链接回填 + TMDB 补全。"""
from __future__ import annotations

import types
import unittest
from typing import Any, ClassVar
from unittest.mock import patch

from reelay.core import secret_store, tmdb
from reelay.core.contracts import Decision, TaskState
from reelay.core.pipeline import Pipeline
from reelay.core.registry import discover

from tests.fakes import FakeAI, ServiceCase, done_task

SHARE_115 = "https://115cdn.com/s/swmanual123?password=abcd"
ED2K_MOVIE = (
    "ed2k://|file|流浪地球2.2023.2160p.WEB-DL.mkv|2147483648|"
    "0123456789abcdef0123456789abcdef|/"
)
ED2K_TV_1 = (
    "ed2k://|file|繁花.2023.S01E01.2160p.WEB-DL.mkv|1073741824|"
    "11111111111111111111111111111111|/"
)
ED2K_TV_2 = (
    "ed2k://|file|繁花.2023.S01E02.2160p.WEB-DL.mkv|1073741824|"
    "22222222222222222222222222222222|/"
)


class _ExternalLibraryStub:
    """外部影视库替身插件，提供 external_library 能力快照以验证 InventoryGate 护栏。"""

    name = "ext_lib_stub"
    provides: ClassVar[dict[str, str]] = {"external_library": "snapshot"}

    def __init__(self, snap: dict[str, Any]) -> None:
        self._snap = snap

    def snapshot(self) -> dict[str, Any]:
        return self._snap


class TestManualSubmitValidation(ServiceCase):
    async def test_rejects_empty_non_str_overlong_and_missing_links(self):
        for bad, pattern in (
            ("", "请输入"),
            ("   \n\t  ", "请输入"),
            (123, "文本"),
            ("a" * 16001, "16000"),
            ("这是一段没有有效网盘链接的文字 https://example.com/hello", "未检测到有效的 115 分享链接或 ed2k 链接"),
        ):
            with self.subTest(bad=str(bad)[:20]), self.assertRaisesRegex(ValueError, pattern):
                await self.service.submit_manual(bad)  # type: ignore[arg-type]
        self.assertEqual(self.store.list_tasks(), [])

    async def test_accepts_115_bare_domain_and_ed2k_and_pins_save_dir(self):
        res1 = await self.service.submit_manual(
            "流浪地球2 (2023) 4K 115cdn.com/s/swbare001?password=xy12",
            save_dir_alias="动漫",
            auto_approve=True,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["state"], TaskState.RECEIVED.value)
        ctx1 = self.store.get_task(res1["task_id"])
        self.assertEqual(ctx1.raw.source, "manual")
        self.assertIn("https://115cdn.com/s/swbare001?password=xy12", ctx1.raw.urls)
        self.assertEqual(ctx1.save_dir_alias, "动漫")
        self.assertEqual(ctx1.meta["library"]["pinned"], "动漫")
        self.assertTrue(ctx1.meta["task"]["manual_auto_approve"])

        res2 = await self.service.submit_manual(ED2K_MOVIE)
        ctx2 = self.store.get_task(res2["task_id"])
        self.assertEqual(ctx2.raw.source, "manual")
        self.assertTrue(any(u.startswith("ed2k://|file|") for u in ctx2.raw.urls))

        with self.assertRaisesRegex(ValueError, "目录别名不存在"):
            await self.service.submit_manual(SHARE_115, save_dir_alias="不存在的目录")

    async def test_uses_custom_storage_extract_links_when_available(self):
        custom = types.SimpleNamespace(
            name="quark",
            extract_links=lambda text, urls: {"share_code": "qk99"} if "pan.quark.cn/s/qk99" in text else {},
            validate_dir_id=lambda cid: cid,
            library=lambda: None,
        )
        self.pl.reg.add_provider("storage", custom)
        self.configure({
            **self.CFG,
            "defaults": {**self.CFG["defaults"], "storage": "quark"},
        })
        with self.assertRaisesRegex(ValueError, "未检测到有效的分享链接"):
            await self.service.submit_manual(SHARE_115)
        res = await self.service.submit_manual("https://pan.quark.cn/s/qk99")
        self.assertTrue(res["ok"])


class TestManualPipelineAndGuardrails(ServiceCase):
    async def _submit_and_process(self, text: str, *, auto_approve: bool = False,
                                  save_dir_alias: str | None = None):
        res = await self.service.submit_manual(text, save_dir_alias=save_dir_alias, auto_approve=auto_approve)
        ctx = self.store.get_task(res["task_id"])
        await self.pl.process_received(ctx)
        return self.store.get_task(res["task_id"])

    async def test_bypasses_subscriptions_only_ignored_works_and_channel_filters(self):
        self.configure({
            **self.CFG,
            "defaults": {
                **self.CFG["defaults"],
                "parser": "regex",
                "approval_mode": "auto",
                "subscriptions_only": True,
                "filters": {
                    "block_keywords": ["禁止词"],
                    "must_have": ["必须包含词"],
                    "min_resolution": "2160p",
                },
            },
        })
        self.store.add_ignored_work("title:流浪地球2", {"title": "流浪地球2", "tmdbid": None, "kind": "movie"})
        ctx = await self._submit_and_process(
            f"🎬 流浪地球2 (2023) 1080p 禁止词 {SHARE_115}",
            auto_approve=False,
        )
        self.assertEqual(ctx.state, TaskState.PENDING_APPROVAL)
        self.assertEqual(ctx.parsed.title, "流浪地球2")

    async def test_default_auto_approve_false_stays_pending_even_when_global_auto_or_subscribed(self):
        self.configure({
            **self.CFG,
            "defaults": {
                **self.CFG["defaults"],
                "approval_mode": "auto",
                "decision": "subscription",
            },
        })
        self.subscribe({"title": "繁花", "season": 1})
        ctx = await self._submit_and_process(f"📺 繁花 (2023) 第1季 第3集 4K {SHARE_115}", auto_approve=False)
        self.assertEqual(ctx.state, TaskState.PENDING_APPROVAL)
        self.assertNotIn("approved_by_user", ctx.meta.get("task", {}))

    async def test_auto_approve_true_queues_when_all_guardrails_pass(self):
        ctx = await self._submit_and_process(f"📺 繁花 (2023) 第1季 第3集 4K {SHARE_115}", auto_approve=True)
        self.assertEqual(ctx.state, TaskState.QUEUED)
        self.assertEqual(ctx.decision, Decision.SAVE)
        self.assertTrue(ctx.meta["task"]["approved_by_user"])

    async def test_auto_approve_blocks_on_llm_fallback_low_confidence_and_share_unavailable(self):
        # 1) LLM 降级：即使高字段也必须停留在 PENDING_APPROVAL
        self.configure({
            **self.CFG,
            "defaults": {**self.CFG["defaults"], "parser": "llm"},
        })
        self.parser._client = None
        fallback_ctx = await self._submit_and_process(
            f"📺 繁花 (2023) 第1季 第3集 4K {SHARE_115}",
            auto_approve=True,
        )
        self.assertEqual(fallback_ctx.state, TaskState.PENDING_APPROVAL)
        self.assertTrue(fallback_ctx.meta["parse"]["fallback"])
        self.assertNotIn("approved_by_user", fallback_ctx.meta.get("task", {}))

        # 2) 低置信度（缺少标题与年份，无法回填时 confidence < 0.5）
        self.configure({
            **self.CFG,
            "defaults": {**self.CFG["defaults"], "parser": "regex"},
            "plugins": {"share_probe": {"enabled": False}},
        })
        low_conf_ctx = await self._submit_and_process(SHARE_115, auto_approve=True)
        self.assertEqual(low_conf_ctx.state, TaskState.PENDING_APPROVAL)

        # 3) 分享失效（share.status == "unavailable"）
        storage = types.SimpleNamespace(
            name="p115",
            ready=lambda: True,
            library=lambda: None,
            inspect_share=lambda parsed, *, describe: {"status": "unavailable", "note": "分享无法访问：链接已过期"},
        )
        self.pl.reg.add_provider("storage", storage)
        self.configure({
            **self.CFG,
            "defaults": {**self.CFG["defaults"], "parser": "regex", "storage": "p115"},
            "plugins": {"share_probe": {"enabled": True}},
        })
        gone_ctx = await self._submit_and_process(
            f"📺 繁花 (2023) 第1季 第3集 4K {SHARE_115}",
            auto_approve=True,
        )
        self.assertEqual(gone_ctx.state, TaskState.PENDING_APPROVAL)
        self.assertEqual(gone_ctx.meta["share"]["status"], "unavailable")

    async def test_auto_approve_respects_external_library_guardrails(self):
        cases = [
            (
                "external_movie_same_quality",
                f"🎬 流浪地球2 (2023) 1080p {SHARE_115}",
                {
                    "unavailable": False,
                    "policy": {"movie_policy": "skip_same_or_lower", "dedup_episodes": True},
                    "movies": [{"name": "流浪地球2", "best_rank": 3, "resolution": "1080p",
                                "work": {"tmdbid": 842675, "title": "流浪地球2", "year": 2023}}],
                    "series": [],
                },
                "movie",
                {"id": 842675, "title": "流浪地球2", "release_date": "2023-01-22", "_kind": "movie", "_score": 1.0},
            ),
            (
                "external_movie_upgrade_review",
                f"🎬 流浪地球2 (2023) 4K {SHARE_115}",
                {
                    "unavailable": False,
                    "policy": {"movie_policy": "skip_same_or_lower", "dedup_episodes": True},
                    "movies": [{"name": "流浪地球2", "best_rank": 3, "resolution": "1080p",
                                "work": {"tmdbid": 842675, "title": "流浪地球2", "year": 2023}}],
                    "series": [],
                },
                "movie",
                {"id": 842675, "title": "流浪地球2", "release_date": "2023-01-22", "_kind": "movie", "_score": 1.0},
            ),
            (
                "external_library_unavailable_movie",
                f"🎬 流浪地球2 (2023) 4K {SHARE_115}",
                {
                    "unavailable": True,
                    "policy": {"movie_policy": "skip_same_or_lower", "dedup_episodes": True},
                    "movies": [],
                    "series": [],
                },
                "movie",
                {"id": 842675, "title": "流浪地球2", "release_date": "2023-01-22", "_kind": "movie", "_score": 1.0},
            ),
            (
                "external_library_unavailable_tv",
                f"📺 繁花 (2023) 第1季 第3集 4K {SHARE_115}",
                {
                    "unavailable": True,
                    "policy": {"movie_policy": "skip_same_or_lower", "dedup_episodes": True},
                    "movies": [],
                    "series": [],
                },
                "tv",
                {"id": 209867, "name": "繁花", "first_air_date": "2023-12-27", "_kind": "tv", "_score": 1.0},
            ),
        ]

        for label, text, snap, expected_kind, hit in cases:
            with self.subTest(case=label):
                reg = discover()
                reg.add_provider("ext_lib", _ExternalLibraryStub(snap))
                pl = Pipeline(reg, self.store, self.pl.cfg)
                self.service.pipeline = pl
                with secret_store.override(tmdb_api_key="test-tmdb-key"), \
                        patch.object(tmdb, "best_match", lambda kind, title, year, _h=hit, _k=expected_kind, **kw: (
                            (_h, [_h]) if kind == _k else (None, [])
                        )), \
                        patch.object(tmdb, "details", lambda *a, **kw: {}):
                    res = await self.service.submit_manual(text, auto_approve=True)
                    ctx = self.store.get_task(res["task_id"])
                    await pl.process_received(ctx)
                    saved = self.store.get_task(res["task_id"])
                    self.assertEqual(saved.state, TaskState.PENDING_APPROVAL)
                    self.assertNotIn("approved_by_user", saved.meta.get("task", {}))

    async def test_auto_approve_blocks_when_tv_episode_already_in_library(self):
        done_task(self.store, "done-ep", title="繁花", episodes=(3,), season=1, tmdbid=209867)
        hit = {"id": 209867, "name": "繁花", "first_air_date": "2023-12-27", "_kind": "tv", "_score": 1.0}
        with secret_store.override(tmdb_api_key="test-tmdb-key"), \
                patch.object(tmdb, "best_match", lambda kind, title, year, **kw: (
                    (hit, [hit]) if kind == "tv" else (None, [])
                )), \
                patch.object(tmdb, "details", lambda *a, **kw: {}):
            ctx = await self._submit_and_process(f"📺 繁花 (2023) 第1季 第3集 4K {SHARE_115}", auto_approve=True)
        self.assertEqual(ctx.state, TaskState.PENDING_APPROVAL)
        self.assertNotIn("approved_by_user", ctx.meta.get("task", {}))


class TestBareLinkBackfillAndTmdb(ServiceCase):
    async def test_bare_ed2k_backfills_and_enriches_tmdb_even_without_share_probe(self):
        self.configure({
            **self.CFG,
            "defaults": {**self.CFG["defaults"], "parser": "regex"},
            "plugins": {"share_probe": {"enabled": False}},
        })
        hit = {
            "id": 842675,
            "title": "流浪地球2",
            "release_date": "2023-01-22",
            "genre_ids": [878, 12],
            "poster_path": "/earth2.jpg",
            "_kind": "movie",
            "_score": 0.99,
        }
        with secret_store.override(tmdb_api_key="test-tmdb-key"), \
                patch.object(tmdb, "best_match", lambda kind, title, year, **kw: (
                    (hit, [hit]) if kind == "movie" and "流浪地球2" in title else (None, [])
                )), \
                patch.object(tmdb, "details", lambda *a, **kw: {"rating": 8.1}):
            res = await self.service.submit_manual(ED2K_MOVIE, auto_approve=True)
            ctx = self.store.get_task(res["task_id"])
            await self.pl.process_received(ctx)
        saved = self.store.get_task(res["task_id"])
        self.assertEqual(saved.parsed.title, "流浪地球2")
        self.assertEqual(saved.parsed.year, 2023)
        self.assertEqual(saved.parsed.media_type, "movie")
        self.assertEqual(saved.parsed.resolution, "2160p")
        self.assertEqual(saved.parsed.raw_fields.get("tmdbid"), 842675)
        self.assertTrue(saved.meta["tmdb"]["matched"])
        self.assertEqual(saved.state, TaskState.QUEUED)

    async def test_bare_ed2k_tv_pack_backfills_season_and_episodes(self):
        self.configure({
            **self.CFG,
            "defaults": {**self.CFG["defaults"], "parser": "regex"},
            "plugins": {"share_probe": {"enabled": False}},
        })
        res = await self.service.submit_manual(f"{ED2K_TV_1}\n{ED2K_TV_2}")
        ctx = self.store.get_task(res["task_id"])
        await self.pl.process_received(ctx)
        saved = self.store.get_task(res["task_id"])
        self.assertEqual(saved.parsed.title, "繁花")
        self.assertEqual(saved.parsed.year, 2023)
        self.assertEqual(saved.parsed.media_type, "tv")
        self.assertEqual(saved.parsed.season, 1)
        self.assertEqual(saved.parsed.episodes, [1, 2])
        self.assertEqual(saved.parsed.resolution, "2160p")
        self.assertEqual(saved.state, TaskState.PENDING_APPROVAL)

    async def test_bare_115_share_backfills_from_share_probe_and_triggers_tmdb_and_auto_approve(self):
        describe_calls: list[bool] = []
        storage = types.SimpleNamespace(
            name="p115",
            ready=lambda: True,
            library=lambda: None,
            inspect_share=lambda parsed, *, describe: (
                describe_calls.append(describe) or {
                    "status": "ok",
                    "videos": 2,
                    "size": 2 << 30,
                    "season": 1,
                    "episodes": [1, 2],
                    "pairs": [[1, 1], [1, 2]],
                    "files": [
                        "繁花.2023.S01E01.2160p.WEB-DL.mkv",
                        "繁花.2023.S01E02.2160p.WEB-DL.mkv",
                    ],
                }
            ),
        )
        self.pl.reg.add_provider("storage", storage)
        self.configure({
            **self.CFG,
            "defaults": {**self.CFG["defaults"], "parser": "llm", "storage": "p115"},
        })
        fake_llm = FakeAI({"is_media": False, "is_ad": False, "confidence": 0.1})
        self.parser._client = fake_llm

        hit = {
            "id": 209867,
            "name": "繁花",
            "first_air_date": "2023-12-27",
            "genre_ids": [18],
            "origin_country": ["CN"],
            "poster_path": "/blossoms.jpg",
            "_kind": "tv",
            "_score": 0.98,
        }
        with secret_store.override(tmdb_api_key="test-tmdb-key"), \
                patch.object(tmdb, "best_match", lambda kind, title, year, **kw: (
                    (hit, [hit]) if kind == "tv" and "繁花" in title else (None, [])
                )), \
                patch.object(tmdb, "details", lambda *a, **kw: {"rating": 8.7}):
            res = await self.service.submit_manual(SHARE_115, auto_approve=True)
            ctx = self.store.get_task(res["task_id"])
            await self.pl.process_received(ctx)

        saved = self.store.get_task(res["task_id"])
        self.assertEqual(fake_llm.calls, [])  # 纯裸链接跳过无意义的 LLM 调用
        self.assertEqual(describe_calls, [True])
        self.assertEqual(saved.parsed.title, "繁花")
        self.assertEqual(saved.parsed.year, 2023)
        self.assertEqual(saved.parsed.media_type, "tv")
        self.assertEqual(saved.parsed.season, 1)
        self.assertEqual(saved.parsed.episodes, [1, 2])
        self.assertEqual(saved.parsed.resolution, "2160p")
        self.assertEqual(saved.parsed.raw_fields.get("tmdbid"), 209867)
        self.assertTrue(saved.meta["tmdb"]["matched"])
        self.assertEqual(saved.state, TaskState.QUEUED)
        self.assertTrue(saved.meta["task"]["approved_by_user"])


if __name__ == "__main__":
    unittest.main()
