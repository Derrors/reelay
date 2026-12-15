"""telegra.ph 页面里的分享链接 —— before_parse Hook。

有的频道不在消息里放分享链接，而是附一个 telegra.ph 页面（Telegram 的图文发布服务），分享链接写在页面里。
消息本身没有可转存的链接时，读取消息直接带的 telegra.ph 页面（不跟进页面里链到的其他页面，
合集页一般只链到各片的页面），把页面里的分享链接补进 ``ctx.raw.urls``。之后的识别、过滤
（``must_have`` 同样检查这些链接）与去重都与链接直接写在消息里时一样。

认哪些链接与识别时同一套规则：任务所用的存储 Provider 实现了 ``extract_links`` 时由它认（夸克、阿里云盘等），
否则用内置规则（115 分享与电驴链接）。

经 Telegra.ph 的公开接口（``api.telegra.ph/getPage``）读取，走「Telegram」的网络代理设置。
读取失败只写进任务轨迹，不影响其他处理：这条消息会因为没有链接被跳过，可以稍后「重新识别」。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
import urllib.request
from typing import Any, Callable

from ...core import proxy
from ...core.contracts import PipelineContext
from ...core.parse_rules import parse_115_url, parse_ed2k
from ...core.registry import register
from ...providers.parser import storage_for

log = logging.getLogger("reelay.plugin.telegraph_links")

API = "https://api.telegra.ph/getPage/{path}?return_content=true"
MAX_PAGES = 3  # 一条消息最多读几个页面
TIMEOUT = 10
RETRY_DELAY = 2.0
MAX_BYTES = 2_000_000
# telegra.ph 与它的别名 graph.org；/file/... 是页面里的图片，不是页面
_PAGE_RE = re.compile(r"https?://(?:www\.)?(?:telegra\.ph|graph\.org)/([^\s/?#\"'<>]+)", re.I)
_URL_RE = re.compile(r"(?:https?|ed2k)://[^\s\"'<>]+", re.I)
Extract = Callable[[str, list[str]], Any]  # 存储 Provider 的 extract_links(text, urls)


def page_paths(text: str, urls: list[str]) -> list[str]:
    """消息里的 telegra.ph 页面路径（已解码），按出现顺序去重。"""
    paths: dict[str, None] = {}
    for content in [*urls, text]:
        for match in _PAGE_RE.finditer(content or ""):
            path = urllib.parse.unquote(match.group(1))
            if path.lower() != "file":
                paths.setdefault(path)
    return list(paths)


def _get_json(url: str) -> dict:
    """读取接口并解析 JSON。直连与经代理都边读边计数，超过 MAX_BYTES 就停止并抛出；响应用完即关闭。"""
    headers = {"Accept": "application/json"}
    via = proxy.url_for("telegram")
    if via:
        with proxy.http_client(via).stream("GET", url, headers=headers, timeout=TIMEOUT) as response:
            response.raise_for_status()
            body = _read_capped(response.iter_bytes())
    else:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as resp:
            body = _read_capped(iter(lambda: resp.read(65536), b""))
    return json.loads(body.decode("utf-8"))


def _read_capped(chunks) -> bytes:
    body = bytearray()
    for chunk in chunks:
        body += chunk
        if len(body) > MAX_BYTES:
            raise ValueError(f"接口返回的内容超过 {MAX_BYTES} 字节，不再读取")
    return bytes(body)


def _walk(nodes: Any, texts: list[str], hrefs: list[str]) -> None:
    """页面内容是 Node 数组：字符串是文字，对象是 {tag, attrs, children}。"""
    for node in nodes if isinstance(nodes, list) else [nodes]:
        if isinstance(node, str):
            texts.append(node)
        elif isinstance(node, dict):
            attrs = node.get("attrs") or {}
            if isinstance(attrs.get("href"), str):
                hrefs.append(attrs["href"])
            _walk(node.get("children") or [], texts, hrefs)
            if node.get("tag") in ("p", "br", "li", "h3", "h4", "pre", "blockquote", "figure"):
                texts.append("\n")


def _found(extracted: Any) -> bool:
    """extract_links 的结果里有链接（与识别时一样：值全为空的不算）。"""
    if isinstance(extracted, dict):
        return any(_found(value) if isinstance(value, dict) else bool(value) for value in extracted.values())
    return bool(extracted)


def has_link(text: str, urls: list[str], extract: Extract | None = None) -> bool:
    """消息里已经有可转存的链接：extract 是任务所用存储的 extract_links，没有时按内置规则（115 分享、电驴链接）。"""
    if extract is not None:
        return _found(extract(text, urls))
    return bool(parse_115_url(text, urls)[1] or parse_ed2k(text, urls))


def _with_password(url: str, password: str) -> str:
    """把页面文字里的访问码加到 115 分享链接的查询参数上（保留原来的域名，如 115cdn.com）。"""
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if any(key == "password" for key, _ in query):
        return url
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode([*query, ("password", password)])))


def page_links(content: Any, extract: Extract | None = None) -> list[str]:
    """页面里的分享链接，按 extract（任务所用存储的 extract_links）认；没有时按内置规则：第一个 115 分享
    （访问码写在页面文字里时带到链接上），以及电驴链接。

    存储自己认的链接逐条交给它判断（只把它认出链接的那几条补进消息），访问码写在页面文字里时无法通用地并进链接，
    由存储自己的链接写法决定。"""
    texts: list[str] = []
    hrefs: list[str] = []
    _walk(content, texts, hrefs)
    text = "".join(texts)
    if extract is not None:
        candidates = dict.fromkeys([*hrefs, *_URL_RE.findall(text)])
        # 正文与超链接都给这一条：有的存储只从正文里认链接
        return [url for url in candidates if _found(extract(url, [url]))]
    links = []
    share_url, code, password = parse_115_url(text, hrefs)
    if code:
        links.append(_with_password(share_url, password) if password else share_url)
    links += [item["url"] for item in parse_ed2k(text, hrefs)]
    return links


def fetch_links(path: str, extract: Extract | None = None) -> list[str]:
    """读取一个页面，返回其中的分享链接（认法见 page_links）；页面不存在或接口出错时抛出异常。"""
    data = _get_json(API.format(path=urllib.parse.quote(path, safe="")))
    if not data.get("ok"):
        raise RuntimeError(str(data.get("error") or "接口没有返回页面"))
    return page_links((data.get("result") or {}).get("content") or [], extract)


@register(kind="hook", stage="before_parse", order=50)
class TelegraphLinks:
    name = "telegraph_links"
    ui_label = "telegra.ph 页面链接"
    ui_description = ("有的频道把分享链接放在消息附带的 telegra.ph 页面里：消息本身没有可转存的链接时，"
                      "读取这些页面取出链接（按任务所用存储认链接）。经「网络代理」中 Telegram 的设置访问。")
    stage = "before_parse"
    order = 50

    async def run(self, ctx: PipelineContext) -> bool:
        raw = ctx.raw
        storage = storage_for(ctx)
        extract = storage.extract_links if hasattr(storage, "extract_links") else None
        if has_link(raw.text, raw.urls, extract):
            return True  # 消息里已经有链接，不读页面（重新识别时也是这样）
        paths = page_paths(raw.text, raw.urls)[:MAX_PAGES]
        if not paths:
            return True
        found: list[str] = []
        errors: list[str] = []
        for path in paths:
            for attempt in range(2):
                try:
                    found += await asyncio.to_thread(fetch_links, path, extract)
                    break
                except Exception as exc:  # noqa: BLE001 - 读不到页面只影响这条消息
                    if attempt:
                        errors.append(f"{path}（{type(exc).__name__}：{str(exc)[:80]}）")
                    else:
                        await asyncio.sleep(RETRY_DELAY)
        new = [url for url in dict.fromkeys(found) if url not in raw.urls]
        raw.urls.extend(new)
        ctx.ns(self.name).update(pages=paths, links=len(new), errors=errors)
        if new:
            ctx.log(f"从 telegra.ph 页面取到 {len(new)} 条链接")
        elif errors:
            log.warning("读取 telegra.ph 页面失败：%s", "；".join(errors))
            ctx.log(f"读取 telegra.ph 页面失败，可稍后重新识别：{'；'.join(errors)}")
        else:
            ctx.log("telegra.ph 页面里没有可转存的分享链接")
        return True
