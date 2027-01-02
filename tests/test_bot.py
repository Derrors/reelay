"""控制 Bot：修正识别结果、列表与批量操作。"""
from __future__ import annotations

import asyncio
import gc
import re
import struct
import time
import types
import unittest
from unittest.mock import AsyncMock, patch
from typing import Any, ClassVar

from telethon.errors import InvalidBufferError, MessageIdInvalidError

from reelay.control import manage
from reelay.control.bot import ControlBot
from reelay.core import messages, secret_store
from reelay.core.messages import parse_callback
from reelay.core.contracts import TaskState

from tests.fakes import ServiceCase, bot_for, deliver_all, tv_ctx


class TestParseCorrection(unittest.TestCase):
    def test_phrases(self):
        parse = manage.parse_correction
        self.assertEqual(parse("繁花 2023 剧集 S01E03"),
                         {"title": "繁花", "year": 2023, "media_type": "tv", "season": 1, "episodes": [3]})
        self.assertEqual(parse("片名 繁花"), {"title": "繁花"})
        self.assertEqual(parse("第 2 季 E01-E05"), {"season": 2, "episodes": [1, 2, 3, 4, 5]})
        self.assertEqual(parse("《Doctor X：白色黑手党时代》 第1-5集"),
                         {"title": "Doctor X：白色黑手党时代", "episodes": [1, 2, 3, 4, 5]})
        self.assertEqual(parse("类型：电影"), {"media_type": "movie", "season": None, "episodes": []})
        self.assertEqual(parse("Doctor X 4K"), {"title": "Doctor X", "resolution": "2160p"})
        self.assertEqual(parse("  "), {})
        with self.assertRaises(ValueError):
            parse("第 9-3 集")


class TestCorrection(ServiceCase):
    async def test_correct_a_pending_task_from_telegram(self):
        task = await self.pending("3")
        bot = bot_for(self.service)
        self.assertIn(("✏️ 修正", f"fx:{task.task_id}"), [b for row in messages.approval_buttons(task) for b in row])
        prompt, buttons, _, toast = await bot.open(f"fx:{task.task_id}", chat="c")
        self.assertIn(task.task_id, prompt)
        self.assertEqual(buttons, messages.correction_buttons(task.task_id))
        # 回复了提示，或点「修正」后直接发的下一条消息，都当作修正内容
        self.assertEqual(bot.correction_target("x", messages.plain(prompt)), task.task_id)
        self.assertEqual(bot.correction_target("c", None), task.task_id)
        self.assertIsNone(bot.correction_target("c", None))  # 只算一次
        text, buttons, _ = await bot.correct(task.task_id, "片名 繁花 第 2 季 E05")
        parsed = self.store.get_task(task.task_id).parsed
        self.assertEqual((parsed.title, parsed.season, parsed.episodes), ("繁花", 2, [5]))
        self.assertIn("✏️ <b>已修正</b>：片名：剧 → 繁花；季：1 → 2；集：E03 → E05", text)
        self.assertEqual(buttons, messages.approval_buttons(self.store.get_task(task.task_id)))
        self.assertIn("没看出要改什么", (await bot.correct(task.task_id, "…"))[0])
        await self.service.approve(task.task_id)  # 已经批准、排队转存：不能再改
        self.assertIn("没有修改：排队中", (await bot.correct(task.task_id, "片名 甲"))[0])
        self.assertEqual((await bot.open(f"fx:{task.task_id}"))[3], "现在不能修正（当前：queued）")

    async def test_failed_task_can_be_corrected_then_retried(self):
        task = await self.pending("4")
        task.state = TaskState.FAILED
        task.trail.append("10:00:00 转存前校验未通过，需人工处理：无法从文件名识别集号：a.mp4")
        self.store.save_task(task)
        text, buttons, _ = messages.task_card(task)
        self.assertIn("先点「修正」，再重试", text)
        self.assertIn([("✏️ 修正", f"fx:{task.task_id}")], buttons)
        await bot_for(self.service).correct(task.task_id, "第 4 集")
        self.assertEqual(self.store.get_task(task.task_id).parsed.episodes, [4])
        await self.service.retry(task.task_id)

    async def test_reparse_button(self):
        task = await self.pending("5")
        text, _, _ = await bot_for(self.service).callback(f"rp:{task.task_id}", "提示")
        self.assertIn("已重新识别", text)
        self.assertEqual(self.store.get_task(task.task_id).state, TaskState.RECEIVED)


class TestLists(ServiceCase):
    async def test_pending_list_reopens_cards_and_approves_everything(self):
        tasks = [await self.pending(str(i)) for i in range(1, 11)]
        bot = bot_for(self.service)
        text, buttons = manage.pending_list(self.service)
        self.assertIn("待审批 10", text)
        self.assertEqual(buttons[0], [("📺 剧 S01 E03", f"cd:{tasks[0].task_id}")])
        self.assertEqual(buttons[-2], [("下一页 ➡️", "pl:8")])
        self.assertEqual(buttons[-1], [("✅ 全部批准（10）", "pa"), ("🚫 全部忽略（10）", "pr")])
        self.assertEqual(len((await bot.callback("pl:8"))[1]), 2 + 2)  # 第二页 2 条 + 翻页 + 一键操作
        self.assertTrue(all(len(data.encode()) <= 64 for row in buttons for _, data in row))
        card, card_buttons, _, _ = await bot.open(f"cd:{tasks[0].task_id}")
        self.assertEqual(card, messages.approval_card(tasks[0]))
        text, confirm, _ = await bot.callback("pa")
        self.assertIn("这 <b>10</b> 条", text)
        label, data = confirm[0][0]
        self.assertEqual((label, data.split(":")[0]), ("确认批准转存", "pay"))
        later = await self.pending("11")  # 确认前又到了一条：不在这次的计划里
        text, _, _ = await bot.callback(data)
        self.assertIn("已批准，正在转存，完成后逐条通知 10 条", text)
        self.assertEqual({self.store.get_task(t.task_id).state for t in tasks}, {TaskState.QUEUED})
        self.assertEqual(self.store.get_task(later.task_id).state, TaskState.PENDING_APPROVAL)
        self.assertIn("已经过期或处理过了", (await bot.callback(data))[0])  # 同一个确认按钮不能再用
        await self.service.reject(later.task_id)
        text, buttons = manage.pending_list(self.service)
        self.assertTrue(text.startswith("📋 <b>待处理</b>\n\n✅ 没有需要你确认或处理的资源"))
        self.assertEqual(buttons, [[("📊 运行概况", "st")]])

    async def test_status_and_help(self):
        await self.pending("1")
        text, buttons = manage.status_view(self.service)
        self.assertTrue(text.startswith("📊 <b>运行概况</b>"))
        self.assertIn("📌 <b>待处理</b>\n待审批 1 · 待人工 0 · 失败 0", text)
        self.assertEqual(buttons, [[("📋 待处理 1", "pl:0")], [("🔄 刷新", "st")]])
        self.assertEqual((await bot_for(self.service).callback("st"))[0], text)
        self.assertIn("⚫ 115", text)  # 默认存储 115 还没配置
        text, _ = manage.help_view(self.service)
        self.assertIn("/pending　待审批与待人工", text)
        self.assertNotIn("/help", text)

    async def test_status_shows_the_configured_default_storage(self):
        drive = types.SimpleNamespace(name="gdrive", display_name="Google Drive", ready=lambda: True)
        self.registry.add_provider("storage", drive)
        self.configure({**self.CFG, "defaults": {**self.CFG["defaults"], "storage": "gdrive"},
                        "plugins": {"organizer": {"enabled": False}}})  # 媒体库整理要 115 的网盘接口
        text, _ = manage.status_view(self.service)
        self.assertIn("⚪ Google Drive", text)  # 按默认存储的展示名列出，不写死 115
        self.assertNotIn("⚫ 115", text)

    def test_status_problems_are_escaped_and_translated(self):
        """/status 以 HTML 发出：说明里的「<...>」要转义（否则被当成标签吞掉或整条发不出），状态要译成中文。"""
        self.assertEqual(manage._health("监听", "not_logged_in", "执行 python -m reelay.login <会话>"),
                         ("🔴 监听", "监听：未登录（执行 python -m reelay.login &lt;会话&gt;）"))
        self.assertEqual(manage._health("A<B>", "error"), ("🔴 A&lt;B&gt;", "A&lt;B&gt;：出错"))
        self.assertEqual(manage._health("115", "unknown")[1], "115：状态未知")

    async def test_digest_and_backfill_notices_carry_the_button(self):
        sent = []

        async def sender(**kwargs):
            sent.append(kwargs)

        console = self.registry.get_provider("notify", "console")
        console.configure(sender=sender)
        self.addCleanup(console.configure)
        self.store.stage_notice("approval_digest", "⏳ 2 条资源等待审批", ["console"], buttons=messages.PENDING_BUTTONS)
        await deliver_all(self.pl)
        self.assertEqual(sent[-1]["buttons"], [[["📋 查看待审批", "pl:0"]]])

    async def test_subscriptions_and_ignored_works(self):
        item = self.subscribe({"title": "繁花", "season": 1, "tmdbid": 9})
        self.store.add_ignored_work("title:广告剧", {"title": "广告剧"})
        bot = bot_for(self.service)
        text, buttons = manage.subs_list(self.service)
        self.assertEqual(buttons, [[("🗑 取消订阅 繁花 S01", f"us:{item['id']}")]])
        text, confirm, _ = await bot.callback(f"us:{item['id']}")
        self.assertIn("取消订阅《繁花》第 1 季", text)
        text, _, _ = await bot.callback(f"usy:{item['id']}")
        self.assertIn("🗑 已取消订阅《繁花》第 1 季", text)
        self.assertEqual(self.store.subscriptions(), [])
        self.assertEqual((await bot.callback(f"usy:{item['id']}"))[2], "这条订阅已经不在了")
        # 已播完、自动结束的订阅不在列表里；播完时通知上的「继续订阅」照常可用
        item = self.subscribe({"title": "繁花", "season": 1, "tmdbid": 9})
        self.store.set_subscription_finished(item["id"], {"date": "2026-10-01", "episodes": 30})
        text, buttons = manage.subs_list(self.service)
        self.assertNotIn("繁花", text)
        self.assertIn("没有在追的剧", text)
        self.assertNotIn(f"so:{item['id']}", [data for row in buttons for _, data in row])
        await bot.callback(f"so:{item['id']}")
        self.assertIn("繁花", manage.subs_list(self.service)[0])  # 继续订阅后回到列表
        self.assertIsNone(self.store.subscription(item["id"])["finished"])
        text, buttons = manage.ignored_list(self.service)
        self.assertIn("广告剧", text)
        text, _, _ = await bot.callback(buttons[0][0][1])
        self.assertIn("已恢复接收《广告剧》", text)
        self.assertEqual(self.store.ignored_works(), [])



class TestBulkPlans(ServiceCase):
    """「全部批准 / 全部忽略」先列出计划，确认时只处理计划里的任务，且只执行一次。"""

    def plan(self, action):
        text, buttons = manage.bulk_confirm(self.service, action)
        name, (plan_id,) = parse_callback(buttons[0][0][1])
        self.assertEqual(name, f"{action}y")
        return text, plan_id

    async def test_only_tasks_listed_at_confirmation_are_handled_once(self):
        first = await self.pending("1")
        text, plan_id = self.plan("pa")
        self.assertIn("<b>1</b> 条", text)
        later = await self.pending("2")  # 确认之后才到的任务不在计划里
        self.assertIn("已批准，正在转存，完成后逐条通知 1 条", await manage.bulk_run(self.service, plan_id))
        self.assertEqual(self.store.get_task(first.task_id).state, TaskState.QUEUED)
        self.assertEqual(self.store.get_task(later.task_id).state, TaskState.PENDING_APPROVAL)
        self.assertIn("已经过期或处理过了", await manage.bulk_run(self.service, plan_id))

    async def test_tasks_handled_meanwhile_are_reported_not_failed(self):
        first, _ = await self.pending("1"), await self.pending("2")
        _, plan_id = self.plan("pr")
        await self.service.approve(first.task_id)
        self.assertEqual(await manage.bulk_run(self.service, plan_id), "✅ 已忽略 1 条，1 条期间已被处理")
        self.assertEqual(self.store.get_task(first.task_id).state, TaskState.QUEUED)

    async def test_expired_plans_do_nothing(self):
        task = await self.pending("1")
        _, plan_id = self.plan("pa")
        with patch("reelay.control.manage.time.time", return_value=time.time() + manage.BULK_TTL + 1):
            self.assertIn("过期", await manage.bulk_run(self.service, plan_id))
        self.assertEqual(self.store.get_task(task.task_id).state, TaskState.PENDING_APPROVAL)



class TestCardSync(ServiceCase):
    """审批卡片在别处（管理台、批量操作、「不再接收」……）处理后，Bot 把卡片改成处理结果。"""

    def bot(self):
        sent, edits = [], []

        class Client:
            fail = None
            chats: ClassVar[list[Any]] = []

            async def send_message(self, chat, text, **kwargs):
                if isinstance(chat, str) and chat.lstrip("-").isdigit():  # 与 Telethon 一样：数字字符串当成电话号码
                    raise ValueError(f"Cannot find any entity corresponding to \"{chat}\"")
                self.chats.append(chat)
                sent.append(text)
                return types.SimpleNamespace(id=len(sent))

            async def edit_message(self, chat, message_id, text, **kwargs):
                if self.fail:
                    raise self.fail
                edits.append((chat, message_id, text, kwargs["buttons"]))

        bot = bot_for(self.service)
        bot._client, bot._owner = Client(), "42"
        bot._Button = types.SimpleNamespace(inline=lambda label, data: (label, data.decode()), url=lambda label, url: (label, url))
        return bot, edits

    async def test_cards_follow_tasks_handled_elsewhere(self):
        first, second, third = [await self.pending(str(i)) for i in (1, 2, 3)]
        bot, edits = self.bot()
        for task in (first, second, third):
            await bot.send(messages.approval_card(task), messages.approval_buttons(task), html=True, card=task.task_id)
        await bot.send("不是审批卡片", html=True)
        self.assertEqual(await bot.sync_cards(), 0)  # 都还在待审批
        await self.service.approve(first.task_id)  # 在管理台批准
        self.assertEqual(await bot.sync_cards(), 1)
        chat, message_id, text, buttons = edits[-1]
        self.assertEqual((chat, message_id), (42, 1))
        self.assertEqual(text, messages.approval_result(messages.approval_card(self.store.get_task(first.task_id)),
                                                        "approved"))
        self.assertIsNone(buttons)  # 审批按钮去掉了
        self.assertEqual(await bot.sync_cards(), 0)  # 只改一次
        await self.service.ignore_work(second.task_id)  # 「不再接收」：同一部作品的其他卡片一并改掉
        self.assertEqual(await bot.sync_cards(), 2)
        self.assertEqual([m for _, m, _, _ in edits[-2:]], [2, 3])
        self.assertTrue(all(text.endswith("⛔ <b>已忽略</b>，之后《剧》的消息不再处理") for _, _, text, _ in edits[-2:]))

    async def test_numeric_chat_ids_written_as_text_are_sent_as_ids(self):
        """转发目标、卡片记录里的会话 ID 是字符串（如频道「-1001234567890」）：发出前转成 int。"""
        bot, _ = self.bot()
        await bot.send("转发", chat="-1001234567890")
        await bot.send("给 owner")
        await bot.send("给用户名", chat="@example_channel")
        self.assertEqual(bot._client.chats, [-1001234567890, 42, "@example_channel"])

    async def test_cards_answered_on_telegram_or_gone_are_dropped(self):
        first, second = await self.pending("1"), await self.pending("2")
        bot, edits = self.bot()
        await bot.send("卡片", html=True, card=first.task_id)
        await bot.send("卡片", html=True, card=second.task_id)
        self.store.card_drop("42", 1, settled_only=True)  # 点了卡片上的按钮，但任务还在待审批：继续跟踪
        await self.service.approve(first.task_id)
        self.store.card_drop("42", 1, settled_only=True)  # 卡片上点了「转存」：结果已写在卡片上
        await self.service.reject(second.task_id)
        bot._client.fail = ConnectionError("断开")
        with self.assertRaises(ConnectionError):  # 连不上 Telegram：下次再改
            await bot.sync_cards()
        bot._client.fail = MessageIdInvalidError(request=None)  # 卡片被删了：不再重试
        self.assertEqual(await bot.sync_cards(), 0)
        bot._client.fail = None
        self.assertEqual(await bot.sync_cards(), 0)
        self.assertEqual(edits, [])


class TestReconnect(ServiceCase):
    """控制 Bot 与 Telegram 断开后在进程里重新连接；启动时连不上、还没配置、Token 或 API ID / Hash 被拒绝都不退出，
    改好设置后自动接上。"""

    TOKEN = "123:abc"

    def setUp(self):
        super().setUp()
        self.configure({**self.CFG, "telegram": {"owner_id": "42"}})
        self.secrets = secret_store.override(control_bot_token=self.TOKEN, telegram_api_id="1", telegram_api_hash="h")
        self.store_secrets = self.secrets.__enter__()
        self.addCleanup(self.secrets.__exit__, None, None, None)
        for patcher in (patch("reelay.providers.telegram.client.RECONNECT_SEC", 0.01), patch("reelay.control.bot.RETRY_SECONDS", 0.01),
                        patch("reelay.providers.telegram.client.SETTINGS_POLL_SEC", 0.005)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.clients, self.failures = [], []
        self.session = {"bot": None}  # 会话文件里登录着哪个 Bot（Bot ID）
        self.session_locked = False  # 会话文件删不掉
        self.logout_ok = True  # Telegram 是否接受退出登录（RPCError 时 Telethon 的 log_out 返回 False）
        self.hang = None  # 卡在登录的哪一步（"start" 或 "get_me"），模拟没有回应的连接
        self.telethon = self.fake_telethon()
        self.telethon.start()
        self.addCleanup(self.telethon.stop)
        self.runner = None
        self.addCleanup(self.stop_runner)

    async def stop_runner(self):
        if self.runner:
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)

    def fake_telethon(self):
        test = self

        class Client:
            """Telethon 客户端的替身：start 与 Telethon 一样，会话里已登录某个 Bot 时沿用它、不用新 Token 登录。"""

            def __init__(self, *args, **kwargs):
                self.args, self.options, self.connected, self.gone, self.disconnects = args, kwargs, False, None, 0
                self.session = types.SimpleNamespace(
                    delete=lambda: False if test.session_locked else test.session.update(bot=None) or True)
                test.clients.append(self)

            def on(self, event):
                return lambda handler: handler

            async def start(self, bot_token):
                if test.failures:
                    raise test.failures.pop(0)
                if test.hang == "start":
                    await asyncio.Event().wait()
                if test.session["bot"] is None:
                    test.session["bot"] = bot_token.split(":")[0]
                self.connected = True

            async def get_me(self, input_peer=False):
                if test.hang == "get_me":
                    await asyncio.Event().wait()
                return types.SimpleNamespace(user_id=int(test.session["bot"]))

            async def log_out(self):
                """与 Telethon 一致：成功时断开并删除会话文件、返回 True；被拒绝（RPCError）时什么都不做、返回 False。"""
                if not test.logout_ok:
                    return False
                await self.disconnect()
                self.session.delete()
                self.session = None
                return True

            async def __call__(self, request):  # 命令菜单
                return None

            def is_connected(self):
                return self.connected

            async def run_until_disconnected(self):
                self.gone = asyncio.get_running_loop().create_future()
                await self.gone

            def drop(self, error=None):
                self.connected = False
                self.gone.set_exception(error) if error else self.gone.set_result(None)

            async def disconnect(self):
                self.connected = False
                self.disconnects += 1
                if self.gone and not self.gone.done():
                    self.gone.set_result(None)

        module = types.ModuleType("telethon")
        module.TelegramClient, module.Button = Client, None
        module.events = types.SimpleNamespace(NewMessage=lambda **kwargs: None, CallbackQuery=lambda **kwargs: None)
        module.functions = types.SimpleNamespace(bots=types.SimpleNamespace(SetBotCommandsRequest=lambda **kw: kw))
        module.types = types.SimpleNamespace(BotCommandScopeDefault=lambda: None, BotCommand=lambda **kw: kw)
        return patch.dict("sys.modules", {"telethon": module})

    async def until(self, check, timeout=2):
        async def poll():
            while not check():
                await asyncio.sleep(0.005)
        await asyncio.wait_for(poll(), timeout)

    async def started(self) -> ControlBot:
        """像主进程那样：先 start（不抛出），再让 run_forever 常驻。"""
        bot = ControlBot(self.service)
        await bot.start()
        self.runner = asyncio.create_task(bot.run_forever())
        return bot

    async def test_bot_reconnects_instead_of_exiting(self):
        self.failures.append(ConnectionError("blocked"))  # 启动时代理不通
        bot = ControlBot(self.service)
        await bot.start()  # 启动时连不上：不退出，稍后自己连
        self.assertEqual(bot.health(), {"status": "disconnected", "error": "连不上 Telegram：blocked"})
        self.runner = asyncio.create_task(bot.run_forever())
        await self.until(lambda: bot.health()["status"] == "connected")
        self.assertIs(self.clients[-1].options["auto_reconnect"], False)  # 断线由 Bot 自己重连

        def throttled():
            return InvalidBufferError(struct.pack("<i", -429))

        self.failures.append(throttled())  # 恢复时被 Telegram 限流：稍后再连
        self.clients[-1].drop(throttled())
        await self.until(lambda: bot.health()["status"] == "connected" and not self.failures)
        self.clients[-1].drop()  # 心跳没有回应：run_until_disconnected 正常结束，同样重连
        await self.until(lambda: len(self.clients) == 5 and bot.health()["status"] == "connected")
        self.assertFalse(self.runner.done())

    async def test_token_revoked_at_runtime_is_reported_and_picked_up_once_fixed(self):
        from telethon.errors import AccessTokenInvalidError
        bot = await self.started()
        await self.until(lambda: self.clients[-1].gone is not None)  # 连上并在收消息
        with patch("reelay.control.bot.RETRY_SECONDS", 60):  # 被拒绝后要等很久：改好设置后不用等满
            self.session["bot"] = None  # 在 BotFather 撤销了 Token：会话失效，旧 Token 登录被拒绝
            self.failures.append(AccessTokenInvalidError(request=None))
            self.clients[-1].drop()
            await self.until(lambda: bot.health()["status"] == "error")
            health = bot.health()
            self.assertIn("控制 Bot Token 无效或已被撤销", health["error"])
            self.assertIn("设置 → Telegram", health["error"])
            self.assertFalse(self.runner.done())  # 进程里的常驻任务照常运行
            with self.assertRaises(ConnectionError):  # 发不出的通知交给通知队列稍后重发，不当作已送达
                await bot.send("告警")
            self.store_secrets.update({"control_bot_token": "456:new"})
            await self.until(lambda: bot.health()["status"] == "connected", timeout=1)
        self.assertEqual(self.session["bot"], "456")

    async def test_invalid_token_at_start_does_not_raise(self):
        from telethon.errors import AccessTokenInvalidError
        self.failures.append(AccessTokenInvalidError(request=None))
        bot = await self.started()
        self.assertEqual(bot.health()["status"], "error")
        self.assertIn("AccessTokenInvalidError", bot.health()["error"])
        await self.until(lambda: bot.health()["status"] == "connected")  # 下次重试成功
        self.assertFalse(self.runner.done())

    async def test_missing_or_rejected_api_id_is_reported_not_raised(self):
        from telethon.errors import ApiIdInvalidError
        self.store_secrets.update({"telegram_api_id": None, "telegram_api_hash": None})  # 只填了 Token 与 owner
        bot = await self.started()
        self.assertEqual(bot.health()["status"], "not_configured")
        self.assertIn("API ID / API Hash", bot.health()["error"])
        self.assertEqual(self.clients, [])  # 没有凭证不建客户端
        self.failures.append(ApiIdInvalidError(request=None))
        self.store_secrets.update({"telegram_api_id": "1", "telegram_api_hash": "wrong"})
        await self.until(lambda: bot.health()["status"] == "error")
        self.assertIn("API ID / API Hash 不可用", bot.health()["error"])
        self.store_secrets.update({"telegram_api_id": "1", "telegram_api_hash": "right"})
        await self.until(lambda: bot.health()["status"] == "connected")
        self.assertFalse(self.runner.done())

    async def test_unconfigured_bot_waits_for_settings(self):
        self.store_secrets.update({"control_bot_token": None})
        bot = await self.started()
        self.assertEqual(bot.health()["status"], "not_configured")
        self.assertFalse(bot.enabled)
        with self.assertLogs("reelay.control.bot", "INFO"):
            await bot.send("没配置控制 Bot：只记日志")
        self.store_secrets.update({"control_bot_token": self.TOKEN})  # 在管理台填好：不用重启
        await self.until(lambda: bot.health()["status"] == "connected")
        self.assertTrue(bot.enabled)

    async def test_changed_token_replaces_the_bot_kept_in_the_session(self):
        self.session["bot"] = "999"  # 会话文件里还登录着换 Token 之前的 Bot
        bot = await self.started()
        self.assertEqual(bot.health()["status"], "connected")
        self.assertEqual(self.session["bot"], "123")  # 退出旧 Bot 后用新 Token 登录
        self.assertEqual(len(self.clients), 2)
        self.assertIs(bot._client, self.clients[1])
        self.assertEqual(self.clients[0].disconnects, 1)  # 退出时已断开，不再重复断开

    async def test_refused_logout_still_switches_to_the_new_bot(self):
        """Telegram 拒绝退出旧 Bot（log_out 返回 False，不断开也不删会话文件）：断开旧客户端、删掉会话文件后
        用新 Token 登录，不会连回旧 Bot、也不留下旧连接。"""
        self.session["bot"], self.logout_ok = "999", False
        bot = await self.started()
        self.assertEqual(bot.health()["status"], "connected")
        self.assertEqual(self.session["bot"], "123")
        self.assertEqual(len(self.clients), 2)
        self.assertIs(bot._client, self.clients[1])
        self.assertEqual((self.clients[0].disconnects, self.clients[0].connected), (1, False))

    async def test_bot_kept_in_an_undeletable_session_is_reported(self):
        self.session["bot"], self.logout_ok, self.session_locked = "999", False, True
        bot = ControlBot(self.service)
        await bot.start()
        self.assertEqual(bot.health()["status"], "error")  # 没有把旧 Bot 当成登录成功
        self.assertIn("没能换成新 Token 的 Bot", bot.health()["error"])
        self.assertIsNone(bot._client)
        self.assertEqual(len(self.clients), 2)
        self.assertTrue(all(client.disconnects and not client.connected for client in self.clients))

    async def test_client_is_handed_over_only_after_login_and_login_steps_time_out(self):
        self.hang = "get_me"  # 登录后读自己的账号没有回应
        with patch("reelay.providers.telegram.client.CONNECT_TIMEOUT", 0.05):
            bot = ControlBot(self.service)
            start = asyncio.create_task(bot.start())
            await self.until(lambda: self.clients and self.clients[0].connected)
            self.assertIsNone(bot._client)  # 还没确认登录的是哪个 Bot：不交给发消息与卡片同步
            with self.assertRaises(ConnectionError):
                await bot.send("告警")
            await asyncio.wait_for(start, 1)  # 有超时：启动不会一直卡在这里
        self.assertEqual(bot.health(), {"status": "disconnected", "error": "连不上 Telegram：连接超时"})
        self.assertEqual((self.clients[0].disconnects, bot._client), (1, None))

    async def test_drop_disconnects_at_once_and_shutdown_waits_for_card_sync(self):
        with patch("reelay.providers.telegram.client.RECONNECT_SEC", 30):  # 断开后要等很久才重连
            bot = await self.started()
            await self.until(lambda: self.clients[-1].gone is not None)
            first = self.clients[-1]
            first.gone.set_exception(RuntimeError("处理更新出错"))  # 客户端其实还连着
            await self.until(lambda: first.disconnects == 1)
            self.assertFalse(first.connected)  # 等待重连期间不留着出错的客户端
            self.assertIsNone(bot._client)
            health = bot.health()
            self.assertEqual(health["status"], "disconnected")
            self.assertIn("RuntimeError：处理更新出错", health["error"])
            with self.assertRaises(ConnectionError):  # 通知排队重发
                await bot.send("告警")
            sync = [task for task in asyncio.all_tasks()
                    if getattr(task.get_coro(), "__qualname__", "") == "ControlBot._sync_loop"]
            self.assertEqual(len(sync), 1)
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
            self.assertTrue(sync[0].done())  # run_forever 返回前卡片同步已停下，不与 close() 交错
            await bot.close()
            await bot.close()
        self.assertEqual(first.disconnects, 1)  # 关闭时不重复断开

    async def test_failed_open_clears_disconnected_future_exception(self):
        """控制 Bot 握手断开时消费 client.disconnected 异常，避免 GC 刷 Future exception was never retrieved。"""
        loop = asyncio.get_running_loop()
        unhandled: list[dict] = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

        class FailingClient:
            def __init__(self, *args, **kwargs):
                self._disconnected = loop.create_future()

            @property
            def disconnected(self):
                return asyncio.shield(self._disconnected)

            def on(self, event):
                return lambda handler: handler

            def is_connected(self):
                return False

            async def start(self, bot_token):
                err = asyncio.IncompleteReadError(b"", 8)
                self._disconnected.set_exception(err)
                raise err

            async def disconnect(self):
                return None

        module = types.ModuleType("telethon")
        module.TelegramClient, module.Button = FailingClient, None
        module.events = types.SimpleNamespace(NewMessage=lambda **kwargs: None, CallbackQuery=lambda **kwargs: None)
        try:
            bot = ControlBot(self.service)
            with patch.dict("sys.modules", {"telethon": module}):
                await bot.start()
            self.assertEqual(bot.health()["status"], "disconnected")
            bot._client = None
            gc.collect()
            self.assertEqual(unhandled, [])
        finally:
            loop.set_exception_handler(previous)

    async def test_duplicated_session_at_start_is_reset_and_reconnected(self):
        from telethon.errors import AuthKeyDuplicatedError
        self.session["bot"] = "123"
        self.failures.append(AuthKeyDuplicatedError(request=None))
        bot = ControlBot(self.service)
        await bot.start()
        self.assertEqual(bot.health()["status"], "connected")
        self.assertEqual(len(self.clients), 2)
        self.assertEqual((self.clients[0].disconnects, self.clients[0].connected), (1, False))
        self.assertIs(bot._client, self.clients[1])

    async def test_duplicated_session_at_runtime_resets_and_reconnects(self):
        from telethon.errors import AuthKeyDuplicatedError
        bot = await self.started()
        await self.until(lambda: self.clients[-1].gone is not None)
        first = self.clients[-1]
        first.drop(AuthKeyDuplicatedError(request=None))
        await self.until(lambda: len(self.clients) == 2 and bot.health()["status"] == "connected")
        self.assertEqual(first.disconnects, 1)
        self.assertEqual(self.session["bot"], "123")

    async def test_undeletable_duplicated_session_reports_clear_error(self):
        from telethon.errors import AuthKeyDuplicatedError
        self.session["bot"], self.session_locked = "123", True
        self.failures.append(AuthKeyDuplicatedError(request=None))
        bot = ControlBot(self.service)
        await bot.start()
        health = bot.health()
        self.assertEqual(health["status"], "error")
        self.assertIn("控制 Bot 的会话已失效", health["error"])
        self.assertIn("controlbot.session", health["error"])
        self.assertIsNone(bot._client)
        self.assertEqual(len(self.clients), 1)
        self.assertEqual(self.clients[0].disconnects, 1)

class TestFindShow(ServiceCase):
    """「/subs 片名」：在 TMDB 找剧，点选一季订阅；待审批里已有这部剧时可以一并转存。"""

    SHOW: ClassVar[dict[str, Any]] = {"tmdbid": 300146, "title": "嫁金钗", "original_title": "Where the Mask Ends", "year": 2026,
            "poster_path": None, "overview": "古装剧", "seasons": [{"season": 1, "episodes": 24}, {"season": 2, "episodes": 30}]}
    DETAILS: ClassVar[dict[str, Any]] = {"id": 300146, "name": "嫁金钗", "genre_ids": [18], "seasons": [{"season": 1, "episodes": 24},
                                                                          {"season": 2, "episodes": 30}]}

    def setUp(self):
        super().setUp()
        for patcher in (patch("reelay.core.tmdb.api_key", return_value="key"),
                        patch("reelay.core.tmdb.tv_details", return_value=self.DETAILS)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.bot = bot_for(self.service)

    def resolved(self, *candidates, season=None):
        async def resolve(text):
            return {"query": {"title": "嫁金钗", "season": season, "year": None}, "candidates": list(candidates),
                    "tmdb": True}
        self.service.resolve_subscription = resolve

    async def test_search_lists_seasons_and_marks_the_subscribed_ones(self):
        self.subscribe({"title": "嫁金钗", "season": 1, "tmdbid": 300146})
        self.resolved(self.SHOW)
        text, buttons = await self.bot.find_show("嫁金钗")
        self.assertIn("📺 <b>嫁金钗</b> (2026)\nWhere the Mask Ends", text)
        self.assertEqual(buttons, [[("✅ 嫁金钗 S01 已订阅", "sl"), ("🔔 嫁金钗 S02 · 30 集", "sa:300146:2")]])
        self.resolved(self.SHOW, season=2)  # 「/subs 嫁金钗 第二季」：只列这一季
        self.assertEqual((await self.bot.find_show("嫁金钗 第二季"))[1], [[("🔔 嫁金钗 S02 · 30 集", "sa:300146:2")]])
        self.resolved()
        self.assertIn("TMDB 上没找到「嫁金钗」", (await self.bot.find_show("嫁金钗"))[0])

    async def test_subscribing_a_season_offers_to_save_its_pending_episodes(self):
        waiting = tv_ctx(title="嫁金钗", tmdbid=300146, episodes=(19,))
        waiting.state = TaskState.PENDING_APPROVAL
        self.store.save_task(waiting)
        text, buttons, toast = await self.bot.callback("sa:300146:1")
        self.assertEqual(text, "🔔 已订阅《嫁金钗》第 1 季（共 24 集），之后的新集自动转存。\n待审批里还有 1 条这部剧。")
        self.assertEqual(toast, "已订阅")
        (label, data), = buttons[0]
        self.assertEqual((label, data.split(":")[0]), ("✅ 一并转存 1 条", "pay"))
        self.assertEqual([(s["title"], s["season"], s["total"]) for s in self.store.subscriptions()], [("嫁金钗", 1, 24)])
        self.assertIn("已批准", (await self.bot.callback(data))[0])
        self.assertEqual(self.store.get_task(waiting.task_id).state, TaskState.QUEUED)
        self.assertEqual((await self.bot.callback("sa:300146:1"))[2], "已经订阅过《嫁金钗》第 1 季")  # 重复点
        self.assertEqual((await self.bot.callback("sa:300146:9"))[2], "TMDB 上《嫁金钗》没有第 9 季")

    async def test_subs_with_a_title_searches_and_without_lists(self):
        handlers, replies = {}, []

        class Client:
            def on(self, event):
                return lambda handler: handlers.setdefault(event.get("pattern"), handler)

        events = types.SimpleNamespace(NewMessage=lambda **kw: kw, CallbackQuery=lambda **kw: kw)
        self.bot._owner, self.bot._Button = "42", None
        self.bot._register_handlers(Client(), events)
        pattern = next(p for p in handlers if p and "subs" in p)
        self.resolved(self.SHOW)

        async def send(text):
            async def reply(body, **kwargs):
                replies.append(body)
            await handlers[pattern](types.SimpleNamespace(sender_id=42, raw_text=text, reply=reply,
                                                          pattern_match=re.match(pattern, text)))
        await send("/subs 嫁金钗")
        await send("/subs")
        self.assertTrue(replies[0].startswith("🔔 <b>找剧订阅</b> · 嫁金钗"))
        self.assertTrue(replies[1].startswith("🔔 <b>追剧订阅</b>"))
        self.assertIn("/subs 片名", replies[1])  # 还没有订阅时提示可以直接找剧

class TestOwnerOnly(ServiceCase):
    """Bot 唯一的授权边界：只有配置的 owner 能用命令、对话和卡片按钮，其他人（含没有发送者的事件）一律忽略。"""

    def register(self, owner):
        handlers = []

        class Client:
            def on(self, event):
                def add(handler):
                    handlers.append((event, handler))
                    return handler
                return add

        events = types.SimpleNamespace(NewMessage=lambda **kw: kw, CallbackQuery=lambda **kw: kw)
        bot = bot_for(self.service)
        bot._owner, bot._Button = owner, None
        bot._register_handlers(Client(), events)
        for name in ("chat", "open", "confirm", "send", "find_show", "correct"):
            setattr(bot, name, AsyncMock(return_value=("文字", None)))
        self.service.retry = AsyncMock()
        return bot, [handler for _, handler in handlers]

    def event(self, sender_id, text="/retry abc123"):
        return types.SimpleNamespace(
            sender_id=sender_id, raw_text=text, data=b"do:abc", chat_id=7, is_reply=False,
            pattern_match=re.match(r"/retry (\w+)", text) or re.match(r"^/(pending|failed|subs|ignored|status|help|start)\b", text),
            reply=AsyncMock(), edit=AsyncMock(), answer=AsyncMock())

    async def test_everyone_but_the_owner_is_ignored_by_every_handler(self):
        for owner, sender in (("42", 7), ("42", None), (None, None), ("", None), (None, 42)):
            with self.subTest(owner=owner, sender=sender):
                bot, handlers = self.register(owner)
                self.assertEqual(len(handlers), 4)  # 命令、/retry、对话、按钮：四个入口都要有授权
                event = self.event(sender)
                for handler in handlers:
                    await handler(event)
                self.service.retry.assert_not_called()
                for name in ("chat", "open", "confirm", "send", "find_show", "correct"):
                    getattr(bot, name).assert_not_called()
                for method in (event.reply, event.edit, event.answer):
                    method.assert_not_called()

    async def test_the_owner_is_served_by_the_same_handlers(self):
        """对照：同样的入口，owner 发来的请求会被处理，上面的忽略不是因为用例本身没走到处理逻辑。"""
        bot, (list_view, retry, chat, callback) = self.register("42")
        await retry(self.event(42))
        self.service.retry.assert_awaited_once_with("abc123")
        await chat(self.event(42, text="你好"))
        bot.chat.assert_awaited_once()
        await callback(self.event(42))
        bot.confirm.assert_awaited_once_with("do:abc")


class TestHealth(ServiceCase):
    def test_unconfigured_bot_is_not_reported_as_disconnected(self):
        with secret_store.override():
            health = ControlBot(self.service).health()
        self.assertEqual(health["status"], "not_configured")  # 总览显示「未配置」，不是红色的连接中断
        self.assertIn("设置 → Telegram", health["error"])
        self.configure({**self.CFG, "telegram": {"owner_id": "42"}})
        with secret_store.override(control_bot_token="123:abc"):
            self.assertEqual(ControlBot(self.service).health(), {"status": "disconnected"})  # 配好了但还没连上


class TestPosterDeliveryFallback(unittest.IsolatedAsyncioTestCase):
    """海报发送失败的分类：限流/传输错误上抛交 Outbox，媒体类错误才回退纯文字（B3-3）。"""

    def _bot(self, file_exc):
        bot = ControlBot.__new__(ControlBot)
        sent = {"files": 0, "messages": 0}

        class Client:
            async def send_file(self, *a, **k):
                sent["files"] += 1
                if file_exc is not None:
                    raise file_exc
                return types.SimpleNamespace(id=1)

            async def send_message(self, *a, **k):
                sent["messages"] += 1
                return types.SimpleNamespace(id=2)

        bot._client = Client()
        bot._buttons = lambda buttons: None
        return bot, sent

    async def test_floodwait_is_raised_not_fallback_text(self):
        flood = type("FloodWaitError", (Exception,), {"seconds": 30})()
        bot, sent = self._bot(flood)
        with self.assertRaises(Exception) as caught:
            await bot._deliver(1, "短文本", None, None, "https://img/p.jpg")
        self.assertIs(caught.exception, flood)
        self.assertEqual(sent["messages"], 0)  # 没有立刻补发文字

    async def test_transport_timeout_is_raised(self):
        bot, sent = self._bot(asyncio.TimeoutError())
        with self.assertRaises(asyncio.TimeoutError):
            await bot._deliver(1, "短文本", None, None, "p.jpg")
        self.assertEqual(sent["messages"], 0)

    async def test_media_error_falls_back_to_text(self):
        bot, sent = self._bot(ValueError("photo format unsupported"))
        result = await bot._deliver(1, "短文本", None, None, "p.jpg")
        self.assertEqual(result.id, 2)
        self.assertEqual((sent["files"], sent["messages"]), (1, 1))


class TestManualSubmitBot(ServiceCase):
    async def test_submit_command_and_menu(self):
        self.assertIn("submit", [name for name, _ in manage.COMMAND_MENU])
        help_text, _ = manage.help_view(self.service)
        self.assertIn("/submit", help_text)

        bot = bot_for(self.service)
        # 无参数给出友好用法提示
        usage = await bot.submit("")
        self.assertIn("用法：/submit", usage)

        # 无效链接返回明确错误
        invalid = await bot.submit("没有有效链接的文本")
        self.assertIn("投递失败", invalid)
        self.assertIn("未检测到有效", invalid)

        # 有效链接成功入队
        ok = await bot.submit("流浪地球2 https://115cdn.com/s/swbot001?password=abcd")
        self.assertIn("✅ 已投递资源（任务 ", ok)
        rows = self.store.list_by_state(TaskState.RECEIVED, 10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "manual")

    async def test_private_chat_direct_link_relay_without_ai_and_preserves_correction(self):
        self.parser._client = None  # 未配置 AI 密钥时依然支持私聊直投
        bot = ControlBot(self.service)
        # 1) 纯文本带 115 链接直投
        reply, buttons = await bot.handle_private_message("https://115cdn.com/s/swdirect01?password=xy12")
        self.assertIn("✅ 已投递资源（任务 ", reply)
        self.assertIsNone(buttons)

        # 2) text_link / 按钮隐藏 URL 直投
        reply2, _ = await bot.handle_private_message(
            "点击转存 4K 资源",
            urls=["https://115cdn.com/s/swbtn002?password=mn34"],
        )
        self.assertIn("✅ 已投递资源（任务 ", reply2)
        self.assertEqual(len(self.store.list_by_state(TaskState.RECEIVED, 10)), 2)

        # 3) 普通聊天仍走 AI 助手降级提示
        chat_reply, _ = await bot.handle_private_message("待审批里有什么？")
        self.assertIn("未配置 AI", chat_reply)

        # 4) 处于修正识别状态时，回复修正仍优先而不被直投劫持
        task = await self.pending("9")
        await bot.open(f"fx:{task.task_id}", chat="77")
        handlers = []

        class Client:
            def on(self, event):
                def add(handler):
                    handlers.append(handler)
                    return handler
                return add

        events = types.SimpleNamespace(NewMessage=lambda **kw: kw, CallbackQuery=lambda **kw: kw)
        bot._owner, bot._Button = "42", None
        bot._register_handlers(Client(), events)
        list_handler, _, chat_handler, _ = handlers

        # 验证 /submit 走命令处理器
        submit_ev = types.SimpleNamespace(
            sender_id=42,
            raw_text="/submit https://115cdn.com/s/swcmd003?password=q1w2",
            chat_id=77,
            is_reply=False,
            entities=[],
            reply_markup=None,
            pattern_match=re.match(r"^/(pending|failed|subs|ignored|status|help|start|submit)(?:@\w+)?\b",
                                   "/submit https://115cdn.com/s/swcmd003?password=q1w2"),
            reply=AsyncMock(),
        )
        await list_handler(submit_ev)
        self.assertIn("已投递资源", submit_ev.reply.await_args.args[0])

        # 验证修正模式优先于直投
        bot.send = AsyncMock()
        fix_ev = types.SimpleNamespace(
            sender_id=42,
            raw_text="片名 繁花 https://115cdn.com/s/swnotdirect?password=aaaa",
            chat_id=77,
            is_reply=False,
            entities=[],
            reply_markup=None,
            reply=AsyncMock(),
        )
        await chat_handler(fix_ev)
        bot.send.assert_awaited_once()
        fix_ev.reply.assert_not_awaited()
        self.assertIn("已修正", bot.send.await_args.args[0])

        # 验证 text_link 实体 + 内联按钮 URL 抽取
        btn_ev = types.SimpleNamespace(
            sender_id=42,
            raw_text="转发资源",
            chat_id=77,
            is_reply=False,
            entities=[types.SimpleNamespace(url="https://115cdn.com/s/swent004?password=bb11")],
            reply_markup=types.SimpleNamespace(rows=[types.SimpleNamespace(buttons=[
                types.SimpleNamespace(type=types.SimpleNamespace(url="https://example.com/info"))
            ])]),
            reply=AsyncMock(),
        )
        await chat_handler(btn_ev)
        self.assertIn("已投递资源", btn_ev.reply.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
