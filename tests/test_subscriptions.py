"""剧集订阅：订阅放行、订阅管理、订阅建议。"""
from __future__ import annotations

import unittest
import json
from unittest.mock import patch
from typing import Any, ClassVar

from reelay.control import manage
from reelay.core import messages, secret_store, subscriptions
from reelay.core.contracts import Decision, TaskState, trail_message
from reelay.core.service import ConflictError
from reelay.providers.decision import LLMDecision, SubscriptionDecision

from tests.fakes import FakeAI, ServiceCase, bot_for, tv_ctx


class TestSubscriptionDecision(ServiceCase):
    SUBSCRIPTIONS: ClassVar[list[dict[str, Any]]] = [{"title": "剧", "season": 1, "tmdbid": 100}, {"title": "别的剧", "season": 2, "auto": False}]

    async def decide(self, ctx, provider=None):
        with self.pl.scope(self.pl.cfg):
            return await (provider or SubscriptionDecision()).decide(ctx)

    async def test_new_episodes_of_a_subscribed_season_skip_manual_approval(self):
        ctx = tv_ctx()
        self.assertEqual(await self.decide(ctx), Decision.SAVE)
        self.assertEqual(ctx.meta["subscription"]["tmdbid"], 100)
        self.assertTrue(any("新集自动放行" in line for line in ctx.trail))

    async def test_finished_subscription_no_longer_auto_releases_and_can_be_reopened(self):
        first = self.store.subscriptions()[0]
        self.store.set_subscription_finished(first["id"], {"date": "2026-10-01", "episodes": 30})
        self.assertEqual(await self.decide(tv_ctx()), Decision.ASK)
        service = self.service
        listed = {i["title"]: i for i in service.list_subscriptions()["items"]}
        self.assertEqual((listed["剧"]["finished"]["episodes"], listed["剧"]["category"]), (30, "电视剧"))
        service.reopen_subscription({"title": "剧", "season": 1, "tmdbid": 100})
        self.assertEqual(await self.decide(tv_ctx(msg_id="2")), Decision.SAVE)

    async def test_gates_still_apply(self):
        cases = {
            "其他季": tv_ctx(season=2),
            "TMDB 未匹配": tv_ctx(matched=False),
            "其他条目": tv_ctx(tmdbid=999),
            "置信度低": tv_ctx(confidence=0.3),
            "只提醒不放行": tv_ctx(title="别的剧", tmdbid=None, season=2),
        }
        fallback = tv_ctx()
        fallback.ns("parse")["fallback"] = True
        cases["降级"] = fallback
        for name, ctx in cases.items():
            with self.subTest(name):
                self.assertEqual(await self.decide(ctx), Decision.ASK)
        self.assertEqual(await self.decide(tv_ctx(is_ad=True)), Decision.SKIP)

    async def test_already_stored_episodes_are_skipped(self):
        """消息里的集都已入库：批准了也会在转存前被去重拦下，直接跳过，不交给你确认，也不调用 AI。"""
        stored = tv_ctx(episodes=(3,))
        stored.state = TaskState.STORED
        stored.save_dir_cid = "2"
        stored.result = {"storage_verified": True}
        stored.ns("storage")["identity"] = {"cid": "2", "share_code": stored.parsed.share_code,
                                            "title": stored.parsed.title, "season": 1, "episodes": [3]}
        self.store.save_task(stored)
        stored.ns("storage")["provider"] = "p115"
        self.store.finish_transfer(stored)
        duplicate = tv_ctx(msg_id="2", episodes=(3,))
        duplicate.source_rule["preferences"] = "只要 4K"
        duplicate.meta["share"] = {"status": "ok", "season": 1, "episodes": [3], "pairs": [[1, 3]]}
        provider = LLMDecision()
        provider._client = FakeAI({"decision": "save", "reason": "不该问到这里"})
        self.assertEqual(await self.decide(duplicate, provider), Decision.SKIP)
        self.assertEqual(trail_message(duplicate.trail[-1]), "去重命中：消息里的 S01 E03 都已入库，跳过")
        self.assertEqual(provider._client.calls, [])
        self.assertEqual(await self.decide(tv_ctx(msg_id="3", episodes=(3, 4))), Decision.SAVE)  # E04 是新的
        # TMDB 没匹配上时拿不准是不是同一部，仍交给你确认
        self.assertEqual(await self.decide(tv_ctx(msg_id="4", episodes=(3,), matched=False)), Decision.ASK)

    async def test_episodes_of_a_same_title_remake_do_not_count_as_stored(self):
        remake = tv_ctx(episodes=(3,), tmdbid=999)  # 同名的另一部剧
        remake.state = TaskState.STORED
        remake.save_dir_cid = "2"
        remake.result = {"storage_verified": True}
        remake.ns("storage")["identity"] = {"cid": "2", "share_code": remake.parsed.share_code,
                                            "title": remake.parsed.title, "season": 1, "episodes": [3]}
        self.store.save_task(remake)
        remake.ns("storage")["provider"] = "p115"
        self.store.finish_transfer(remake)
        self.assertEqual(await self.decide(tv_ctx(msg_id="2", episodes=(3,))), Decision.SAVE)
        self.assertEqual([item["have"] for item in self.service.list_subscriptions()["items"]][0], [])

    async def test_preferences_can_still_veto_a_subscription(self):
        provider = LLMDecision()
        provider._client = FakeAI({"decision": "skip", "reason": "不要 1080p"})
        ctx = tv_ctx()
        ctx.source_rule["preferences"] = "只要 4K"
        self.assertEqual(await self.decide(ctx, provider), Decision.SKIP)
        # 处理过程里写明 AI 的结论与理由、撤回了订阅放行，不再是「新集自动放行」之后直接「决策 = ask」
        provider._client = FakeAI({"decision": "ask", "reason": "拿不准，\n需要确认"})
        ctx = tv_ctx(msg_id="2")
        ctx.source_rule["preferences"] = "只要 4K"
        self.assertEqual(await self.decide(ctx, provider), Decision.ASK)
        self.assertEqual([trail_message(line) for line in ctx.trail[-3:]],
                         ["订阅《剧》第 1 季：新集自动放行", "AI 按偏好判断：交给你确认（拿不准， 需要确认）",
                          "偏好判断没有放行，撤回订阅《剧》的自动放行"])

    async def test_preference_ai_is_told_about_the_subscription(self):
        """AI 知道这部剧已经订阅：不会再因为历史里忽略过单集而交给你确认；没订阅的不带这一项。"""
        provider = LLMDecision()
        provider._client = FakeAI({"decision": "save", "reason": "已订阅"})
        ctx = tv_ctx()
        ctx.source_rule["preferences"] = "只要 4K"
        self.assertEqual(await self.decide(ctx, provider), Decision.SAVE)
        request = provider._client.calls[0]["messages"]
        self.assertEqual(json.loads(request[1]["content"])["subscribed"], {"title": "剧", "season": 1})
        self.assertIn("subscribed", request[0]["content"])
        other = tv_ctx(msg_id="2", tmdbid=999)  # 没订阅的剧
        other.source_rule["preferences"] = "只要 4K"
        await self.decide(other, provider)
        self.assertNotIn("subscribed", json.loads(provider._client.calls[1]["messages"][1]["content"]))

    async def test_subscription_input_is_validated_and_duplicates_are_rejected(self):
        for bad in ({"title": "剧", "tmdbid": "100"}, {"title": "剧", "auto": "yes"}, {"title": " "}, {"season": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await self.service.add_subscription(bad)
        # 同一 tmdbid 同一季只有一条，片名写法不同也算同一部
        with self.assertRaises(ConflictError):
            await self.service.add_subscription({"title": "另名", "season": 1, "tmdbid": 100})

    def test_request_sentences_are_understood_without_ai(self):
        self.assertEqual(subscriptions.parse_request("我在追《一瓯春》第二季")["title"], "一瓯春")
        self.assertEqual(subscriptions.parse_request("我在追《一瓯春》第二季")["season"], 2)
        self.assertEqual(subscriptions.parse_request("在追 繁花 S01"), {"title": "繁花", "season": 1, "year": None})


class TestAiredGaps(unittest.TestCase):
    def test_missing_episodes_are_aired_and_not_stored(self):
        """订阅页的缺集按当前入库现算：刚入库的集不再算缺，还没播出的集不算缺。"""
        from reelay.core.service.follow import aired_gaps
        self.assertEqual(aired_gaps(list(range(1, 30)), 29), [])  # 已播 29 集都入库，第 30–40 集没播
        self.assertEqual(aired_gaps([1, 2, 3, 4], 9), [5, 6, 7, 8, 9])
        self.assertEqual(aired_gaps([1, 3, 5], None), [2, 4])  # 不知道播出进度：只算已入库集之间的断档
        self.assertEqual(aired_gaps([], None), [])


class TestSubscriptionService(ServiceCase):
    async def pending_tv(self, msg_id, tmdbid=100, title="剧", season=1):
        ctx = tv_ctx(msg_id=msg_id, tmdbid=tmdbid, title=title, season=season, episodes=(int(msg_id),))
        ctx.state = TaskState.PENDING_APPROVAL
        self.store.save_task(ctx)
        return ctx

    async def test_subscriptions_show_the_artwork_of_recognised_episodes(self):
        self.subscribe({"title": "剧", "season": 1, "tmdbid": 100})
        self.subscribe({"title": "没识别过", "season": 1, "tmdbid": 200})
        ctx = await self.pending_tv("3")
        ctx.parsed.raw_fields.update(poster_path="/p.jpg", backdrop_path="/b.jpg")
        self.store.save_task(ctx)
        items = {item["title"]: item for item in self.service.list_subscriptions()["items"]}
        self.assertEqual((items["剧"]["poster_path"], items["剧"]["backdrop_path"]), ("/p.jpg", "/b.jpg"))
        self.assertEqual((items["没识别过"]["poster_path"], items["没识别过"]["backdrop_path"]), (None, None))

    async def test_add_returns_matching_pending_tasks_and_rejects_duplicates(self):
        a, b = await self.pending_tv("1"), await self.pending_tv("2")
        await self.pending_tv("3", tmdbid=7)
        result = await self.service.add_subscription({"title": "剧", "season": 1, "tmdbid": 100})
        self.assertEqual(sorted(result["pending"]), sorted([a.task_id, b.task_id]))
        self.assertEqual([(s["title"], s["season"], s["tmdbid"], s["auto"]) for s in self.store.subscriptions()],
                         [("剧", 1, 100, True)])
        self.assertNotIn("subscriptions", self.service.get_config())  # 订阅不在配置里
        with self.assertRaises(ConflictError):
            await self.service.add_subscription({"title": "剧 ", "season": 1, "tmdbid": 100})
        listed = self.service.list_subscriptions()
        self.assertEqual(listed["items"][0]["title"], "剧")
        self.assertEqual(listed["inactive"], [])
        await self.service.remove_subscription({"title": "剧", "season": 1, "tmdbid": 100})
        self.assertEqual(self.service.list_subscriptions()["items"], [])

    async def test_subscribe_from_inbox_uses_the_tasks_tmdb_entry(self):
        ctx = await self.pending_tv("1")
        result = await self.service.subscribe_from_task(ctx.task_id)
        self.assertEqual({k: result["subscription"][k] for k in ("title", "season", "tmdbid")},
                         {"title": "剧", "season": 1, "tmdbid": 100})
        self.assertEqual(result["pending"], [ctx.task_id])
        movie = tv_ctx(msg_id="9", media_type="movie", episodes=())
        movie.state = TaskState.PENDING_APPROVAL
        self.store.save_task(movie)
        with self.assertRaises(ConflictError):
            await self.service.subscribe_from_task(movie.task_id)

    async def test_rule_only_sources_are_reported_as_inactive(self):
        self.configure({**self.CFG, "sources": [{"bot": "@strict", "decision": "default"}]})
        self.assertEqual(self.service.list_subscriptions()["inactive"], ["@strict"])
        # defaults 只是来源没写时的兜底：来源都写了订阅放行就不提示
        self.configure({**self.CFG, "defaults": {**self.CFG["defaults"], "decision": "default"},
                        "sources": [{"bot": "@a", "decision": "subscription"}]})
        self.assertEqual(self.service.list_subscriptions()["inactive"], [])

    async def test_suggestions_come_from_repeated_approvals(self):
        for i in range(1, 4):
            ctx = await self.pending_tv(str(i), title="繁花", tmdbid=55)
            await self.service.approve(ctx.task_id)
        suggestion = self.service.list_subscriptions()["suggestions"][0]
        self.assertEqual((suggestion["title"], suggestion["tmdbid"], suggestion["count"]), ("繁花", 55, 3))
        self.assertIn("你已批准《繁花》第 1 季 3 条（E01-E03），都是 1080p", suggestion["text"])
        await self.service.add_subscription({"title": "繁花", "season": 1, "tmdbid": 55})
        self.assertEqual(self.service.list_subscriptions()["suggestions"], [])

    async def test_resolve_maps_a_sentence_to_tmdb_candidates(self):
        self.parser._client = FakeAI({"title": "一瓯春", "season": 2, "year": None})
        hits = [{"id": 1, "name": "完全不同", "first_air_date": "2020-01-01"},
                {"id": 2, "name": "一瓯春", "first_air_date": "2025-01-01", "poster_path": "/p.jpg"}]
        details = {"seasons": [{"season": 0, "episodes": 3}, {"season": 1, "episodes": 36}, {"season": 2, "episodes": 30}]}
        with secret_store.override(tmdb_api_key="k"), \
                patch("reelay.core.tmdb.search", return_value=hits), \
                patch("reelay.core.tmdb.tv_details", return_value=details):
            result = await self.service.resolve_subscription("我最近在追一瓯春第二季")
        self.assertEqual(result["query"], {"title": "一瓯春", "season": 2, "year": None})
        self.assertEqual(result["candidates"][0]["tmdbid"], 2)
        self.assertEqual([s["season"] for s in result["candidates"][0]["seasons"]], [1, 2])
        self.parser._client = None
        result = await self.service.resolve_subscription("我在追《繁花》")
        self.assertEqual((result["query"]["title"], result["candidates"]), ("繁花", []))


class TestSubscriptionSuggestions(ServiceCase):
    def notices(self):
        return [json.loads(r[0]) for r in self.store._conn.execute(
            "SELECT snapshot FROM outbox WHERE kind='notice' AND delivery_key LIKE 'notice:subscription_suggestion:%'")]

    async def test_asked_once_on_the_third_approval_then_handled_in_telegram(self):
        tasks = [await self.pending(str(i)) for i in range(1, 5)]
        for task in tasks[:2]:
            await self.service.approve(task.task_id)
        self.assertEqual(self.notices(), [])
        await self.service.approve(tasks[2].task_id)
        await self.service.approve(tasks[3].task_id)  # 第 4 条不再问
        [notice] = self.notices()
        self.assertTrue(notice["html"])
        self.assertIn("你已批准《剧》第 1 季 3 条", notice["text"])
        key = messages.short_key(subscriptions.key({"title": "剧", "season": 1}))
        self.assertEqual(notice["buttons"], [[["🔔 订阅第 1 季", f"ss:{key}"], ["🙅 不用了", f"sd:{key}"]]])
        # /subs 里也能看到
        text, buttons = manage.subs_list(self.service)
        self.assertIn("💡 <b>订阅建议</b>", text)
        self.assertEqual(buttons, [[("🔔 订阅 剧 S01", f"ss:{key}:l"), ("🙅 不用了", f"sd:{key}:l")]])
        bot = bot_for(self.service)
        text, _, _ = await bot.callback(f"ss:{key}", "建议")
        self.assertTrue(text.startswith("建议\n\n🔔 <b>已订阅</b>《剧》第 1 季"))
        self.assertEqual([(s["title"], s["season"]) for s in self.store.subscriptions()], [("剧", 1)])
        self.assertEqual((await bot.callback(f"ss:{key}", "建议"))[2], "这条建议已经处理过了")

    async def test_dismissed_suggestions_stay_hidden(self):
        for i in range(1, 4):
            await self.service.approve((await self.pending(str(i))).task_id)
        key = messages.short_key(subscriptions.key({"title": "剧", "season": 1}))
        text, buttons, _ = await bot_for(self.service).callback(f"sd:{key}:l")
        self.assertTrue(text.startswith("🙅 不再建议订阅《剧》第 1 季"))
        self.assertEqual(self.service.subscription_suggestions(), [])
        self.assertNotIn("订阅建议", text)


if __name__ == "__main__":
    unittest.main()
