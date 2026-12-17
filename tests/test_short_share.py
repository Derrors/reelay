"""115 短链、文件名式样例与对外请求脱敏的回归测试（不联网）。"""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from reelay.core import secret_store, tmdb
from reelay.core.contracts import TaskState
from reelay.core.parse_rules import parse_115_url, regex_fields
from reelay.core.validation import validate_resource
from reelay.plugins.tmdb_enrich import TmdbEnrich
from reelay.providers.parser import LLMParser, RegexParser

from tests.fakes import FakeAI, ServiceCase, ingest, media, message


SHARE_CODE = "swfiction012"
ACCESS_CODE = "p9a5"
SHORT_URL = f"https://115cdn.com/s/{SHARE_CODE}?password={ACCESS_CODE}&#"
FILENAME = "示例影片.2026.HD2160P.AAC.H264.CHS-ENG.BTSJ6"
POST = f"{SHORT_URL} {FILENAME}"


class TestShortShare(unittest.TestCase):
    def test_link_position_does_not_change_media_fields(self):
        for text in (POST, f"{SHORT_URL}\n{FILENAME}", f"{FILENAME} {SHORT_URL}",
                     f"🔗 链接：{SHORT_URL}\n{FILENAME}", f"{SHORT_URL}。{FILENAME}"):
            with self.subTest(text=text):
                fields = regex_fields(text)
                self.assertEqual((fields["title"], fields["year"], fields["resolution"]), ("示例影片", 2026, "2160p"))
                self.assertEqual(parse_115_url(text, []), (SHORT_URL, SHARE_CODE, ACCESS_CODE))

    def test_links_and_passwords_alone_are_not_titles(self):
        text = "🔗 分享链接：115cdn.cn/s/demo123?from=2160p\n提取码：`q7b2`"
        self.assertEqual(parse_115_url(text, []), ("https://115cdn.cn/s/demo123?from=2160p", "demo123", "q7b2"))
        fields = regex_fields(text)
        self.assertIsNone(fields["title"])
        self.assertIsNone(fields["resolution"])
        self.assertIsNone(fields["year"])

    def test_uses_selected_links_query_and_not_other_links(self):
        other_link = "https://115.com/s/other?password=o3m4"
        text = f"{other_link}\n{SHORT_URL}"
        self.assertEqual(parse_115_url(text, [SHORT_URL]), (SHORT_URL, SHARE_CODE, ACCESS_CODE))
        no_password = f"https://115cdn.com/s/{SHARE_CODE}"
        self.assertEqual(parse_115_url(text, [no_password]), (no_password, SHARE_CODE, ACCESS_CODE))
        self.assertEqual(parse_115_url(other_link, [no_password]), (no_password, SHARE_CODE, None))
        url = "HTTPS://www.115cdn.com/s/demo123?password=%61b12#top"
        self.assertEqual(parse_115_url(f"[分享]({url})", []), (url, "demo123", "ab12"))

    def test_non_115_hosts_are_not_share_links(self):
        for url in ("https://not115cdn.com/s/example", "https://115cdn.com.example.org/s/example",
                    "https://example.org/115cdn.com/s/example", "https://example.org/?next=115cdn.com/s/example",
                    "https://115cdn.com@other.example/s/example", "ftp://115cdn.com/s/example"):
            with self.subTest(url=url):
                self.assertEqual(parse_115_url(url, [url]), (None, None, None))

    def test_custom_rule_can_match_original_layout_but_not_return_a_credential_as_title(self):
        rules = {"title": r"^https://\S+ ([^.]+)"}
        self.assertEqual(regex_fields(POST, rules)["from_rules"], ["title"])
        for pattern in (r"^(https://\S+)", r"^https://[^/]+/s/(\w{7})", r"password=(\w+)"):
            with self.subTest(pattern=pattern):
                fields = regex_fields(POST, {"title": pattern})
                self.assertEqual((fields["title"], fields["from_rules"]), ("示例影片", []))
        fields = regex_fields(f"{SHORT_URL.replace(ACCESS_CODE, '1984')} {FILENAME}",
                              {"year": r"password=(\d+)", "episodes": r"password=(\d+)"})
        self.assertEqual((fields["year"], fields["episodes"], fields["from_rules"]), (2026, [], []))


class TestShortSharePipeline(ServiceCase):
    def assert_request_has_no_secrets(self, call, *extra):
        sent = json.dumps(call["messages"], ensure_ascii=False)
        for secret in (SHARE_CODE, ACCESS_CODE, *extra):
            self.assertNotIn(secret, sent)

    async def test_regex_and_ai_fallback_handle_the_same_short_link(self):
        self.parser._client = None
        ctx = message(POST, urls=[SHORT_URL])
        for parser in (RegexParser(), self.parser):
            parsed = await parser.parse(ctx)
            self.assertEqual((parsed.title, parsed.year, parsed.resolution), ("示例影片", 2026, "2160p"))
            self.assertEqual((parsed.share_code, parsed.receive_code), (SHARE_CODE, ACCESS_CODE))
        self.assertTrue(ctx.meta["parse"]["fallback"])

    async def test_whitelist_still_controls_whether_recognised_links_are_processed(self):
        cfg = {**self.CFG, "sources": [{"bot": "@bot", "filters": {"must_have": ["115.com"]}}]}
        self.configure(cfg)
        self.parser._client = FakeAI(media(title="示例影片", media_type="movie", episodes=[], season=None))
        blocked = message(POST, urls=[SHORT_URL])
        await ingest(self.pl, blocked)
        self.assertEqual(self.parser._client.calls, [])
        stored = self.store.get_task(blocked.task_id)
        self.assertEqual(stored.state, TaskState.SKIPPED)
        self.assertTrue(stored.parsed.has_link())
        self.assertTrue(any("已识别 115 分享" in line and "消息必须包含" in line for line in stored.trail))
        self.configure({**cfg, "sources": [{"bot": "@bot", "filters": {"must_have": ["115cdn.com"]}}]})
        allowed = message(POST, urls=[SHORT_URL], msg_id="2")
        await ingest(self.pl, allowed)
        self.assertEqual(self.store.get_task(allowed.task_id).state, TaskState.PENDING_APPROVAL)
        self.assertEqual(len(self.parser._client.calls), 1)
        call = self.parser._client.calls[0]
        self.assert_request_has_no_secrets(call)
        hint = json.loads(call["messages"][-1]["content"])["rule_hint"]
        self.assertEqual(hint, {"title": "示例影片", "year": 2026, "resolution": "2160p"})

    async def test_parser_scrubs_rule_hint_and_old_correction_examples(self):
        old_share, old_password, old_plain = "swoldhint123", "o3m4", "n8b2"
        old_url = f"https://115cdn.com/s/{old_share}?password={old_password}"
        prior = message(f"{old_url}\n示例影片 {old_plain}\n提取码：{old_plain}", urls=[old_url])
        self.store.save_task(prior)
        expected = validate_resource(media(title=f"示例影片 {old_share}",
                                           reason=f"{old_url.replace('cdn.', 'cdn ')} 访问码={old_plain}"), complete=True)
        self.store.add_feedback(task_id=prior.task_id, source=prior.raw.source, kind="correct",
                                text="示例影片 <链接>", parsed=None, label={"result": expected})
        self.parser._client = FakeAI(media())
        ctx = message(POST, urls=[SHORT_URL], msg_id="2")
        await ingest(self.pl, ctx)
        call = self.parser._client.calls[0]
        self.assertEqual([item["role"] for item in call["messages"]], ["system", "user", "assistant", "user"])
        self.assert_request_has_no_secrets(call, old_share, old_password, old_plain)
        payload = LLMParser.messages(ctx, [], {"title": f"{SHORT_URL} {SHARE_CODE} {ACCESS_CODE}"})
        self.assert_request_has_no_secrets({"messages": payload})

    async def test_both_draft_requests_scrub_sample_before_truncation_and_keep_domain(self):
        self.parser._client = FakeAI({"approval_mode": "manual", "parser": "regex", "save_to": "电影",
                                     "episodes_from": "share", "must_have": ["115cdn.com"], "block_keywords": [],
                                     "summary": "电影来源", "notes": []})
        result = await self.service.draft_source("@other_bot", [POST])
        self.assertEqual(result["results"][0]["decision"], "ask")
        calls = self.parser._client.calls
        self.assert_request_has_no_secrets(calls[0])
        self.assertIn("<链接:115cdn.com>", calls[0]["messages"][1]["content"])
        self.parser._client = FakeAI({"rules": {}, "notes": []})
        long_sample = f"{FILENAME}\n{'简介' * 180} {SHORT_URL}\n密码：`q7b2`"
        result = await self.service.draft_parse_rules("@other_bot", [long_sample, POST + " 提取码：`q7b2`"])
        self.assertEqual(result["results"][0]["title"], "示例影片")
        self.assert_request_has_no_secrets(self.parser._client.calls[0], "q7b2")

    async def test_tmdb_query_does_not_reuse_credentials_from_stale_titles(self):
        prior = message(POST, urls=[SHORT_URL])
        prior.parsed = await RegexParser().parse(prior)
        prior.parsed.title = f"{SHORT_URL.replace('cdn.', 'cdn ')} 示例影片 {ACCESS_CODE}"
        with secret_store.override(tmdb_api_key="test"), \
                patch.object(tmdb, "best_match", return_value=(None, [])) as query:
            await TmdbEnrich().run(prior)
        self.assertTrue(query.called)
        self.assertTrue(all(call.args[1] == "示例影片" for call in query.call_args_list))
