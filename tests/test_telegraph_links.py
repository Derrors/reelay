"""telegra.ph 页面链接：消息本身没有链接时，读取附带的页面取出分享链接。"""
from __future__ import annotations

import io
import unittest
from unittest import mock
from unittest.mock import patch

from reelay.plugins import telegraph_links
from reelay.plugins.telegraph_links import TelegraphLinks, page_links, page_paths

from tests.fakes import MANUAL_REGEX, SHARE, PipelineCase, ServiceCase, message, ingest

PAGE = "https://telegra.ph/%E5%89%A7-2026-11-13"
POST = "🎥 剧 (2026)\n1080P WEB-DL\n🔍 搜索：@example_bot"


def page(*nodes) -> dict:
    return {"ok": True, "result": {"title": "剧 (2026)", "content": list(nodes)}}


def link(href: str, text: str = "查看链接") -> dict:
    return {"tag": "a", "attrs": {"href": href}, "children": [text]}


class TestPageParsing(unittest.TestCase):
    def test_page_paths_are_decoded_deduplicated_and_skip_images(self):
        urls = [PAGE, "https://telegra.ph/剧-2026-11-13", "https://graph.org/合集-11-13?x=1",
                "https://telegra.ph/file/abc.jpg", "https://example.com/web/#/login"]
        self.assertEqual(page_paths("另见 https://telegra.ph/其他-11-13", urls),
                         ["剧-2026-11-13", "合集-11-13", "其他-11-13"])
        self.assertEqual(page_paths("没有页面", ["https://t.me/example_channel"]), [])

    def test_first_share_and_ed2k_links_are_taken_from_the_page(self):
        content = [{"tag": "p", "children": [link("https://t.me/example_channel", "频道")]},
                   {"tag": "p", "children": [link("https://115cdn.com/s/swabc123?password=wxyz#")]},
                   {"tag": "p", "children": [link("https://115.com/s/other999")]},
                   {"tag": "pre", "children": ["ed2k://|file|剧.S01E01.mkv|1024|" + "a" * 32 + "|/"]}]
        self.assertEqual(page_links(content), ["https://115cdn.com/s/swabc123?password=wxyz#",
                                               "ed2k://|file|剧.S01E01.mkv|1024|" + "a" * 32 + "|/"])

    def test_access_code_written_in_the_page_text_goes_with_the_link(self):
        content = [{"tag": "p", "children": [link("https://115.com/s/swabc123")]},
                   {"tag": "p", "children": ["访问码：k9x2"]}]
        self.assertEqual(page_links(content), ["https://115.com/s/swabc123?password=k9x2"])
        content[0] = {"tag": "p", "children": [link("https://115cdn.com/s/swabc123?from=tg#top")]}
        self.assertEqual(page_links(content), ["https://115cdn.com/s/swabc123?from=tg&password=k9x2#top"])  # 不改域名

    def test_storage_with_its_own_links_decides_which_page_links_count(self):
        """任务所用存储自己认链接（extract_links）时按它认：页面里它的链接补进消息，115 分享与无关链接不补。"""
        def extract(text, urls):
            for item in [*urls, text]:
                if "cloudx.example/s/" in (item or ""):
                    return {"url": item, "code": item.rsplit("/", 1)[-1]}
            return None

        content = [{"tag": "p", "children": [link("https://115.com/s/swabc123"), link("https://t.me/example")]},
                   {"tag": "p", "children": ["备用：https://cloudx.example/s/q1"]},
                   {"tag": "p", "children": [link("https://cloudx.example/s/a9")]}]
        self.assertEqual(page_links(content, extract), ["https://cloudx.example/s/a9", "https://cloudx.example/s/q1"])
        self.assertTrue(telegraph_links.has_link("https://cloudx.example/s/a9", [], extract))
        self.assertFalse(telegraph_links.has_link("https://115.com/s/swabc123", [], extract))  # 这个存储转存不了

        def from_text_only(text, urls):  # 只从正文里认链接的存储
            return extract(text, [])

        self.assertEqual(page_links(content, from_text_only), ["https://cloudx.example/s/a9", "https://cloudx.example/s/q1"])
        self.assertFalse(telegraph_links.has_link("", [], lambda text, urls: {"url": "", "links": {"x": {}}}))

    def test_pages_without_links(self):
        self.assertEqual(page_links([{"tag": "p", "children": ["📀 包含影片：剧 / 剧 2"]},
                                     link("/%E5%89%A7-2026-11-13")]), [])


class TestResponseSize(unittest.TestCase):
    """读取接口时直连与经代理一样限制响应大小，超过就停止读取并关闭连接。"""

    class Response:
        def __init__(self, chunks):
            self.chunks, self.read_chunks, self.closed = list(chunks), 0, False

        def raise_for_status(self):
            return None

        def iter_bytes(self):
            for chunk in self.chunks:
                self.read_chunks += 1
                yield chunk

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.closed = True

    def via_proxy(self, chunks):
        response = self.Response(chunks)
        client = mock.Mock()
        client.stream.return_value = response
        return response, patch.multiple(telegraph_links.proxy, url_for=mock.Mock(return_value="http://proxy:1"),
                                        http_client=mock.Mock(return_value=client))

    def direct(self, data: bytes):
        response = self.Response([])
        stream = io.BytesIO(data)
        response.read = stream.read
        return response, patch.multiple(telegraph_links.proxy, url_for=mock.Mock(return_value=None)), \
            patch.object(telegraph_links.urllib.request, "urlopen", return_value=response)

    def test_proxied_response_is_capped_while_streaming(self):
        chunk = b"x" * 100_000
        response, patched = self.via_proxy([chunk] * 100)
        with patched, self.assertRaises(ValueError):
            telegraph_links._get_json("https://api.telegra.ph/getPage/x")
        self.assertLess(response.read_chunks, 100)  # 超过上限就停止，不把剩下的读完
        self.assertTrue(response.closed)
        response, patched = self.via_proxy([b'{"ok": ', b"true}"])
        with patched:
            self.assertEqual(telegraph_links._get_json("https://api.telegra.ph/getPage/x"), {"ok": True})
        self.assertTrue(response.closed)

    def test_direct_response_is_capped_instead_of_truncated(self):
        response, *patches = self.direct(b"x" * (telegraph_links.MAX_BYTES + 1))
        with patches[0], patches[1], self.assertRaises(ValueError):
            telegraph_links._get_json("https://api.telegra.ph/getPage/x")
        self.assertTrue(response.closed)
        response, *patches = self.direct(b'{"ok": true}')
        with patches[0], patches[1]:
            self.assertEqual(telegraph_links._get_json("https://api.telegra.ph/getPage/x"), {"ok": True})


class TestHook(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.object(telegraph_links, "RETRY_DELAY", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def run_hook(self, ctx, pages: dict):
        requested = []

        def fetch(path, extract=None):
            requested.append(path)
            result = pages[path]
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(telegraph_links, "fetch_links", side_effect=fetch):
            self.assertTrue(await TelegraphLinks().run(ctx))
        return requested

    async def test_links_from_the_page_are_added_to_the_message(self):
        ctx = message(POST, urls=["https://telegra.ph/合集-11-13", PAGE])
        requested = await self.run_hook(ctx, {"合集-11-13": [], "剧-2026-11-13": [SHARE]})
        self.assertEqual(requested, ["合集-11-13", "剧-2026-11-13"])  # 只读消息直接带的页面
        self.assertEqual(ctx.raw.urls[-1], SHARE)
        self.assertIn("从 telegra.ph 页面取到 1 条链接", ctx.trail[-1])
        self.assertEqual(ctx.meta["telegraph_links"]["links"], 1)

    async def test_messages_that_already_have_a_link_are_left_alone(self):
        for urls in ([SHARE, PAGE], [PAGE, "ed2k://|file|剧.mkv|1024|" + "b" * 32 + "|/"]):
            with self.subTest(urls=urls):
                ctx = message(POST, urls=urls)
                self.assertEqual(await self.run_hook(ctx, {}), [])
                self.assertEqual(ctx.raw.urls, urls)

    async def test_links_are_recognized_by_the_tasks_storage(self):
        import types
        from reelay.core import runtime
        from reelay.core.registry import Registry
        from reelay.core.store import Store
        import tempfile
        from pathlib import Path

        def extract(text, urls):
            hit = next((u for u in [*urls, text] if "cloudx.example/s/" in (u or "")), None)
            return {"url": hit} if hit else None

        registry = Registry()
        registry.add_provider("storage", types.SimpleNamespace(name="cloudx", extract_links=extract))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Store(Path(temp.name) / "t.db")
        self.addCleanup(store.close)
        cloud = "https://cloudx.example/s/a9"
        with runtime.scope({"defaults": {"storage": "cloudx"}}, runtime.Services(store, lambda: [], registry)):
            seen = []
            with patch.object(telegraph_links, "fetch_links",
                              side_effect=lambda path, extract: seen.append(extract) or [cloud]):
                ctx = message(POST, urls=[PAGE, SHARE])  # 只有 115 分享：这个存储转存不了，照样读页面
                self.assertTrue(await TelegraphLinks().run(ctx))
            self.assertEqual((ctx.raw.urls[-1], seen), (cloud, [extract]))  # 页面里的链接按任务所用存储认
            ctx = message(POST, urls=[PAGE, cloud])  # 已有它认的链接：不读页面
            self.assertEqual(await self.run_hook(ctx, {}), [])

    async def test_at_most_three_pages_are_read(self):
        urls = [f"https://telegra.ph/p{i}" for i in range(5)]
        requested = await self.run_hook(message(POST, urls=urls), {f"p{i}": [] for i in range(5)})
        self.assertEqual(requested, ["p0", "p1", "p2"])

    async def test_a_failed_page_is_retried_once_then_noted_in_the_trail(self):
        attempts = iter([OSError("reset"), [SHARE]])
        ctx = message(POST, urls=[PAGE])
        with patch.object(telegraph_links, "fetch_links", side_effect=lambda path, extract: (_ for _ in ()).throw(e)
                          if isinstance(e := next(attempts), Exception) else e):
            await TelegraphLinks().run(ctx)
        self.assertEqual(ctx.raw.urls[-1], SHARE)
        ctx = message(POST, urls=[PAGE])
        with self.assertLogs("reelay.plugin.telegraph_links", "WARNING"):
            requested = await self.run_hook(ctx, {"剧-2026-11-13": TimeoutError("timed out")})
        self.assertEqual(len(requested), 2)
        self.assertEqual(ctx.raw.urls, [PAGE])
        self.assertIn("读取 telegra.ph 页面失败", ctx.trail[-1])


class TestPipeline(PipelineCase):
    async def test_message_with_only_a_page_is_identified_and_kept(self):
        from reelay.core.registry import discover
        pipeline = self.pipeline(MANUAL_REGEX, discover(plugin_dirs=[]))
        ctx = message(POST, urls=[PAGE, "https://example.com/web/#/login?code=x"])
        with patch.object(telegraph_links, "fetch_links", return_value=[SHARE]):
            await ingest(pipeline, ctx)
        stored = self.store.get_task(ctx.task_id)
        self.assertEqual(stored.parsed.share_code, "abc123")
        self.assertEqual(stored.parsed.receive_code, "abcd")
        self.assertEqual(stored.state.value, "pending_approval")
        self.assertIn(SHARE, stored.raw.urls)  # 落库后重新识别、核对都能看到这条链接

    async def test_unreadable_page_is_skipped_as_before(self):
        from reelay.core.registry import discover
        pipeline = self.pipeline(MANUAL_REGEX, discover(plugin_dirs=[]))
        ctx = message(POST, urls=[PAGE])
        with patch.object(telegraph_links, "RETRY_DELAY", 0), self.assertLogs("reelay.plugin.telegraph_links"):
            await ingest(pipeline, ctx)  # 测试里读取页面默认离线
        stored = self.store.get_task(ctx.task_id)
        self.assertIn(stored.state.value, ("skipped", "rejected"))  # 与读取页面之前一样：没有链接就不收
        self.assertTrue(any("读取 telegra.ph 页面失败" in line for line in stored.trail))  # 轨迹里写明原因


class TestPreview(ServiceCase):
    async def test_parse_preview_reads_the_page_too(self):
        with patch.object(telegraph_links, "fetch_links", return_value=[SHARE]):
            result = await self.service.test_parse(f"{POST}\n{PAGE}", [], "@bot")
        self.assertEqual(result["parsed"]["share_code"], "abc123")
        self.assertNotEqual(result["decision"], "skip")


if __name__ == "__main__":
    unittest.main()
