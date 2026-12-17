"""资源消息中的链接与凭证：在本地提取，给影视识别的文本不包含链接。"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from urllib.parse import parse_qs, urlsplit

_SHARE_DOMAINS = {"115.com", "115.cn", "115cdn.com", "115cdn.cn"}
_SHARE_PATH = re.compile(r"/s/([0-9A-Za-z]+)/?")
_URL_TAIL = r"[A-Za-z0-9._~:/?#@!$&*+,;=%-]+"
_BARE_115 = r"(?<![A-Za-z0-9_.@:/%?=&-])(?:[a-z0-9-]+\.)*115(?:cdn)?\.(?:com|cn)/s/"
_WEB_URL = rf"(?:https?://|{_BARE_115}){_URL_TAIL}"
_WEB_URL_RE = re.compile(_WEB_URL, re.I)
# 旧版会把 URL 中的点替换成空格，历史样例可能已经保存了这种「片名」。
_LEGACY_115 = rf"(?:https?://)?(?:www[. ])?115(?:cdn)?[ ](?:com|cn)/s/{_URL_TAIL}"
_LINK_RE = re.compile(
    rf"{_LEGACY_115}|{_WEB_URL}|ed2k://\|file\|[^|\r\n]+\|[0-9]+\|[0-9a-f]{{32}}\|\S*|(?:ed2k://|magnet:|tg://)\S+", re.I)
_ACCESS_LABEL = r"(?:访问码|提取码|密码|(?<![A-Za-z0-9_])(?:password|pwd|receive_code))"
_ACCESS_CODE = re.compile(
    rf"({_ACCESS_LABEL}(?:\*{{1,2}}|__)?[ \t]*(?:[:：=][ \t]*(?:\r?\n[ \t]*)?)?[`*]*)([0-9A-Za-z]{{4}})(?![0-9A-Za-z])",
    re.I)
_SHARE_CODE = re.compile(r"((?:分享码|(?<![A-Za-z0-9_])share_code)[ \t]*[:：=][ \t]*)([0-9A-Za-z]+)", re.I)
_CODE_VALUE = re.compile(r"[0-9A-Za-z]{4}")
_LINK_LINE_LABEL = re.compile(
    r"(?im)^[^\w\r\n]*(?:115[ \t]*)?(?:分享链接|网盘链接|资源链接|分享地址|下载地址|链接|分享)[ \t]*[:：][ \t]*")


def shares(text: str | None) -> Iterator[tuple[str, str, str | None]]:
    """逐条返回（原分享 URL，分享码，URL 参数里的访问码）；不把其他网站的路径当成 115 分享。"""
    for match in _WEB_URL_RE.finditer(text or ""):
        url = match.group().rstrip(".,;!")
        if "://" not in url:
            url = "https://" + url
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").rstrip(".")
        except ValueError:
            continue
        if not any(host == domain or host.endswith("." + domain) for domain in _SHARE_DOMAINS):
            continue
        if parts.username is not None or parts.password is not None:
            continue
        path = _SHARE_PATH.fullmatch(parts.path)
        if path:
            query = parse_qs(parts.query)
            code = next((value for key, values in query.items() if key.lower() in ("password", "pwd")
                         for value in values if _CODE_VALUE.fullmatch(value)), None)
            yield url, path[1], code


def access_code(text: str | None) -> str | None:
    """在 URL 之外找另写在正文里的访问码。"""
    match = _ACCESS_CODE.search(_LINK_RE.sub(" ", text or ""))
    return match[2] if match else None


def credentials(text: str | None, urls: Iterable[str] = ()) -> set[str]:
    """从原消息及按钮提取已知凭证，避免它们以裸字段的形式绕过 URL 脱敏。"""
    found: set[str] = set()
    for content in (text, *urls):
        for _, share, password in shares(content):
            found.add(share)
            if password:
                found.add(password)
        plain = _LINK_RE.sub(" ", content or "")
        found.update(match[2] for pattern in (_ACCESS_CODE, _SHARE_CODE) for match in pattern.finditer(plain))
    return found


def task_credentials(ctx) -> set[str]:
    """从任务原文及已识别或人工补充的 115 凭证收集脱敏值。"""
    codes = credentials(ctx.raw.text, ctx.raw.urls)
    if ctx.parsed:
        codes.update(code for code in (ctx.parsed.share_code, ctx.parsed.receive_code) if code)
    return codes


def redact(text: str | None, replace: str | Callable[[re.Match[str]], str], *, mask: str = "****") -> str:
    """替换链接与正文里的凭证值；保留其余文本和换行。"""
    plain = _LINK_RE.sub(replace, text or "")
    for pattern in (_ACCESS_CODE, _SHARE_CODE):
        plain = pattern.sub(r"\1" + mask if mask else " ", plain)
    return plain


def metadata_text(text: str | None) -> str:
    """给通用影视字段识别用：链接、访问码以及行首的链接标签不是影视信息。"""
    return _LINK_LINE_LABEL.sub("", redact(text, " ", mask=""))


def sensitive_spans(text: str) -> list[tuple[int, int]]:
    """规则仍匹配原文；只禁止把链接或凭证所在的字符作为字段返回。"""
    return ([match.span() for match in _LINK_RE.finditer(text)]
            + [match.span(2) for pattern in (_ACCESS_CODE, _SHARE_CODE) for match in pattern.finditer(text)])


def mask_credentials(text: str, codes: Iterable[str], *, mask: str = "****") -> str:
    """仅匹配完整代码，不替换正常单词内部恰好同样的子串。"""
    values = sorted({value for value in codes if value}, key=lambda value: (-len(value), value))
    if not values:
        return text
    pattern = "|".join(re.escape(value) for value in values)
    return re.sub(rf"(?<![A-Za-z0-9])(?:{pattern})(?![A-Za-z0-9])", lambda _: mask, text)
