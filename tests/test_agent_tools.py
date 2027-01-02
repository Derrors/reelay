"""Agent 工具层专项测试：重点覆盖 submit_task 校验、脱敏返回与对话助手 describe/_run 接入。"""
from __future__ import annotations

import json
import unittest

from reelay.agent_tools import TOOL_MAP, AgentTools
from reelay.control.assistant import Assistant
from reelay.core.contracts import TaskState

from tests.fakes import ServiceCase

SHARE_URL = "https://115cdn.com/s/swsecret99?password=p9x8"
ED2K_URL = (
    "ed2k://|file|奥本海默.2023.2160p.mkv|2147483648|"
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa|/"
)


class TestAgentSubmitTool(ServiceCase):
    def setUp(self):
        super().setUp()
        self.tools = AgentTools(self.service)
        self.assistant = Assistant(self.service)

    def test_submit_task_tool_metadata(self):
        tool = TOOL_MAP["submit_task"]
        self.assertTrue(tool.write)
        self.assertTrue(tool.open_world)
        self.assertEqual([p.name for p in tool.params], ["text", "save_dir_alias"])

    async def test_submit_task_validates_and_scrubs_output(self):
        # 无效链接与非法目录均返回 ok=False
        bad = await self.tools.call("submit_task", {"text": "只有文字没有链接"})
        self.assertFalse(bad["ok"])
        self.assertIn("未检测到有效", bad["error"])

        bad_dir = await self.tools.call("submit_task", {"text": SHARE_URL, "save_dir_alias": "不存在"})
        self.assertFalse(bad_dir["ok"])
        self.assertIn("目录别名不存在", bad_dir["error"])

        # 成功投递：返回值严禁泄露原始 URL、分享码或访问码
        ok = await self.tools.call("submit_task", {"text": f"奥本海默 {SHARE_URL}", "save_dir_alias": "动漫"})
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["state"], TaskState.RECEIVED.value)
        self.assertEqual(ok["save_dir_alias"], "动漫")
        dumped = json.dumps(ok, ensure_ascii=False)
        for secret in (SHARE_URL, "swsecret99", "p9x8", "115cdn.com"):
            self.assertNotIn(secret, dumped)

        ctx = self.store.get_task(ok["task_id"])
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.raw.source, "manual")
        self.assertEqual(ctx.save_dir_alias, "动漫")
        self.assertEqual(ctx.meta["library"]["pinned"], "动漫")

    async def test_assistant_describe_and_run_for_submit_task(self):
        action_no_dir = {"tool": "submit_task", "text": f"秘密资源 {SHARE_URL}"}
        desc = self.assistant.describe(action_no_dir)
        self.assertEqual(desc, "手动投递资源")
        for secret in (SHARE_URL, "swsecret99", "p9x8"):
            self.assertNotIn(secret, desc)

        action_with_dir = {"tool": "submit_task", "text": ED2K_URL, "save_dir_alias": "动漫"}
        desc_dir = self.assistant.describe(action_with_dir)
        self.assertEqual(desc_dir, "手动投递资源（存到「动漫」）")
        self.assertNotIn("ed2k://", desc_dir)

        msg = await self.assistant._run(action_with_dir, desc_dir)
        self.assertIn("✅ 已投递资源（任务 ", msg)
        self.assertIn("），正在后台识别", msg)
        self.assertNotIn("ed2k://", msg)


if __name__ == "__main__":
    unittest.main()
