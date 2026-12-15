"""115 鉴权状态、错误码常量与错误分类。

115 的回应以 ``state`` 表示成败：webapi 是 true / false，开放平台是 1 / 0；错误码可能在 errno、errNo、errcode、
code 等字段，说明在 error、message、msg、error_msg 等字段。这里的判断与 ``p115client.check_response`` 一致。
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.error import HTTPError

from ....core import runtime
from ....core.contracts import StorageBusy
from ..settings import P115_DEFAULTS

DEFAULT_APP_ID = 100195125  # p115client 文档示例开放应用，已实测可用
# cookie（webapi）鉴权失效的错误码（p115client.check_response 判为登录失效的码）：99「请重新登录」，401 未授权，
# 990001「登陆超时，请重新登陆」（多半是被下线），40101017「用户验证失败」，40101032「请重新登录」。
AUTH_ERRNOS = {99, 401, 990001, 40101017, 40101032}
# 开放平台 OAuth 令牌失效的错误码（p115client.check_response 对照表）：refresh_token 格式错误、签名校验失败、
# 无效（已解除授权）、已过期、检验失败，access_token 刷新失败、格式错误、签名校验失败、无效、校验失败。
# 必须包含 AUTH_ERRNOS：OAuth 写请求遇到这些错误一律改走 cookie，不会以鉴权失效的面目落到任务上（见 is_auth_failure）。
OPEN_AUTH_CODES = AUTH_ERRNOS | {40140114, 40140115, 40140116, 40140119, 40140120,
                                 40140121, 40140123, 40140124, 40140125, 40140126}
# 「access_token 刷新太频繁」：只限制开放平台换令牌的接口，令牌本身没有失效（探活不判为失效）。SDK 在 access_token
# 过期后先换令牌再重发写请求，换不出来时写请求没有执行，这次改走 cookie；不是风控，不让 cookie 接口跟着冷却。
OPEN_REFRESH_THROTTLED = 40140117
# OAuth 写请求遇到这些错误时确定没有执行、改走 cookie
OPEN_FALLBACK_CODES = OPEN_AUTH_CODES | {OPEN_REFRESH_THROTTLED}
# 没有错误码时按说明认出登录失效
AUTH_MARKERS = ("请重新登录", "请重新登陆", "登录超时", "登陆超时")
HTTP_UNAUTHORIZED = 401
# 开放平台扫码会话有效期（115 二维码约 5 分钟），本地稍短一点做兜底。
QR_TTL = 240
# 风控：HTTP 状态码 429（请求过多）、405（被 115 的防火墙拦下）
RISK_STATUSES = {429, 405}
# 回应里的风控错误码：同样含义的 429 / 405，以及 911「请验证账号」（访问异常，115 要求人工验证）
RISK_ERRNOS = RISK_STATUSES | {911}
# 990009 是 115 的「请稍后再试」，既用于操作过于频繁，也用于上一个操作还没执行完，只按说明判断
RISK_MARKERS = ("访问上限", "操作频繁", "操作太频繁", "过于频繁", "风控")
# 115 还在执行上一个操作（如同一时间只处理一个删除）：这次请求被推迟、没有执行，稍后再发即可，不是风控
BUSY_MARKERS = ("尚未执行完成",)
BUSY_RETRY_SEC = 30
# 要操作的文件或目录（含父目录、目标目录）已不存在（p115client.check_response 判为 ENOENT 的码与说明）
MISSING_ERRNOS = {10014, 20009, 20013, 20018, 31003, 50015, 70005, 70008, 90008, 231011, 430004, 800001}
MISSING_MARKERS = ("文件不存在", "目录不存在", "不存在或已删除", "不存在或已经删除")
# Cookie 扫码绑定的设备：独立 TV 会话，降低与网页端/手机端既有会话互踢概率。
COOKIE_QR_APP = "tv"
# OAuth access_token 按 2 小时估算有效期，提前 15 分钟主动刷新。
OAUTH_LIFETIME_SEC = 7200
OAUTH_REFRESH_ADVANCE_SEC = 900
# 没有 cookie 时各处报错都带上这句：is_auth_failure 据此判为鉴权问题（probe_auth 同样因没有 cookie 暂停）
NO_COOKIE = "需要配置 cookie"
# 115 回应 cookie 登录已失效时（AuthExpired）报错带上这句：is_auth_failure 据此判为鉴权问题
AUTH_EXPIRED = "115 登录已失效"

# 115 回应里错误码与说明可能在的字段（与 p115client.check_response 的顺序一致）
CODE_KEYS = ("errno", "errNo", "errcode", "errCode", "code", "msg_code")
MESSAGE_KEYS = ("error", "message", "msg", "error_msg")
# 连接没有建立就失败的异常（各 HTTP 库的类名，按继承链比对）：这时请求确定没有发出
_NOT_SENT = {"ConnectError", "ConnectTimeout", "ConnectTimeoutError", "ConnectionRefusedError", "NewConnectionError",
             "NameResolutionError", "ProxyError", "gaierror"}
# 异常文字里的错误码可能带引号（115 有时把 errno 写成字符串，如 {'errno': '99'}）
_QUOTE = "['\"]?"
# 说明里引用的文件名、目录名（「…」“…”[…] 等）：认风控说明时去掉，文件名里的「风控」不算
_QUOTED = re.compile(r"「[^」]*」|“[^”]*”|‘[^’]*’|《[^》]*》|【[^】]*】|\[[^\]]*\]|\"[^\"]*\"|'[^']*'")


class AuthState:
    UNKNOWN = "unknown"      # 未配置/未探活（含风控冷却期间没有探活）
    ACTIVE = "active"        # 探活成功
    EXPIRED = "expired"      # 明确鉴权失效，需人工更新
    ERROR = "error"          # 网络等临时错误（可重试）


class RiskRefused(StorageBusy):
    """115 以风控拒绝了这次请求（HTTP 429 / 405、errno 911 等）：请求已经发出、被 115 挡下，请求治理已进入全局冷却。

    由请求治理（``rate._TrafficMixin._governed``）统一抛出，所有接口在触发冷却的这一次就按 StorageBusy 处理，
    与冷却期间直接挡下的请求一致。它和冷却期间没有发出的 StorageBusy 不同：请求到过 115，转存这类不能重发的写请求
    只能据此知道 115 拒绝了，还要读回才能确定什么都没发生。``response`` 是 115 的回应或请求异常。
    """

    def __init__(self, reason: str, until: float, response: Any) -> None:
        minutes = max(1, round((until - time.time()) / 60))
        super().__init__(f"115 触发风控，请求被拒绝，约 {minutes} 分钟后自动重试（{reason[:60]}）", until)
        self.reason = reason
        self.response = response


class AuthExpired(RuntimeError):
    """115 回应 cookie 登录已失效（过期、被下线）：问题在凭证，不在这次请求的对象（分享、云下载任务）上。

    消息带 AUTH_EXPIRED，is_auth_failure 据此判为鉴权问题，Worker 暂停转存并探活。
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"{AUTH_EXPIRED}（{reason}），需要重新登录")


def failed(resp: Any) -> bool:
    """115 的回应是不是失败：state 为假（webapi 的 false、开放平台的 0）。没有 state 的回应按成功算，与 SDK 一致。"""
    return isinstance(resp, Mapping) and not resp.get("state", True)


def response_codes(resp: Mapping) -> list[int]:
    """回应里所有非零的错误码（按 CODE_KEYS 的顺序）。"""
    codes = []
    for key in CODE_KEYS:
        value = resp.get(key)
        if type(value) is int or (isinstance(value, str) and value.isdecimal()):
            if int(value):
                codes.append(int(value))
    return codes


def error_codes(value: BaseException | Mapping | None) -> list[int]:
    """115 回应里的错误码，或请求异常带着的回应（P115OSError 的参数、引发它的异常）里的错误码。只看结构化字段，
    不看说明与异常文字：按错误码精确判断的地方（如换令牌太频繁）不能被「请重新登录」这类说明误触发。"""
    if isinstance(value, Mapping):
        return response_codes(value)
    if not isinstance(value, BaseException):
        return []
    codes = [code for arg in value.args if isinstance(arg, Mapping) for code in response_codes(arg)]
    cause = value.__cause__
    return codes + (error_codes(cause) if cause is not None and cause is not value else [])


def response_message(resp: Mapping) -> str:
    """回应里的错误说明；没有时为空串。"""
    return next((str(resp[key]) for key in MESSAGE_KEYS if resp.get(key)), "")


def rejected(resp: Any) -> str | None:
    """115 的业务拒绝（回应 state 为假）返回原因：说明加错误码（如「请重新登录（errno: 99）」）；成功时为 None。
    p115client 对这种回应不抛异常。错误码写成「errno: 数字」，任务错误信息据此仍能认出鉴权失效（见 is_auth_failure）。"""
    if not failed(resp):
        return None
    message, codes = response_message(resp)[:160], response_codes(resp)
    if not codes:
        return message or "115 没有说明原因"
    return f"{message}（errno: {codes[0]}）" if message else f"errno: {codes[0]}"


def rejection(exc: BaseException) -> Mapping | None:
    """p115client 把业务拒绝以 P115OSError(errno, 回应) 抛出时，取出那份回应；不是业务拒绝时为 None。"""
    return next((arg for arg in exc.args if failed(arg)), None)


def http_status(exc: BaseException) -> int | None:
    """异常带着的 HTTP 状态码（urllib 的 HTTPError，或 httpx / requests 异常上的响应）；没有时为 None。"""
    if isinstance(exc, HTTPError):
        return exc.code
    for holder in (exc, getattr(exc, "response", None)):
        for attr in ("status_code", "status"):
            value = getattr(holder, attr, None)
            if type(value) is int:
                return value
    return None


def _auth_response(resp: Mapping, codes: set[int]) -> bool:
    return any(code in codes for code in response_codes(resp)) or any(
        mark in response_message(resp) for mark in AUTH_MARKERS)


def _auth_text(text: str, codes: set[int]) -> bool:
    if HTTP_UNAUTHORIZED in codes and re.search(rf"HTTP(?: Error)? {HTTP_UNAUTHORIZED}(?!\d)", text):
        return True
    if any(re.search(rf"""\[{n}\]|errno{_QUOTE}:\s*{_QUOTE}{n}(?!\d)|['"]code['"]:\s*{_QUOTE}{n}(?!\d)""", text)
           for n in codes):
        return True
    return any(mark in text for mark in AUTH_MARKERS)


def is_auth_error(value: BaseException | Mapping | str | None, codes: set[int]) -> bool:
    """115 的回应、请求异常或错误信息是不是鉴权失效：HTTP 401，回应里 codes 中的错误码（按完整数字，990009 不是 99），
    或「请重新登录」等说明。异常先看结构化的信号（状态码、异常参数里的回应、引发它的异常），再看文字。"""
    if isinstance(value, BaseException):
        if http_status(value) in codes:
            return True
        if any(_auth_response(arg, codes) for arg in value.args if isinstance(arg, Mapping)):
            return True
        cause = value.__cause__
        if cause is not None and cause is not value and is_auth_error(cause, codes):
            return True
        return _auth_text(str(value), codes)
    if isinstance(value, Mapping):
        return _auth_response(value, codes)
    return _auth_text(value or "", codes)


def is_auth_failure(message: str | None) -> bool:
    """任务的错误信息是不是 cookie 鉴权失效（cookie 过期或没有配置），而不是任务本身的问题。

    只认 cookie：OAuth 令牌失效时写请求一律改走 cookie（``writes._open_write`` 按 OPEN_AUTH_CODES 判断，
    它覆盖这里的错误码），所以落到任务上的鉴权失效一定来自 cookie。Provider 的 probe_auth 也只按 cookie
    暂停与恢复，两者覆盖同一组凭证，不会反复暂停又恢复。
    """
    text = message or ""
    return is_auth_error(text, AUTH_ERRNOS) or NO_COOKIE in text or AUTH_EXPIRED in text


def is_missing(resp: Mapping) -> bool:
    """115 拒绝请求是因为要操作的文件或目录（含父目录、目标目录）已不存在。"""
    return any(code in MISSING_ERRNOS for code in response_codes(resp)) or any(
        mark in response_message(resp) for mark in MISSING_MARKERS)


def risk_reason(value: Any) -> str:
    """115 的回应或请求异常是不是风控，是时返回原因，不是时返回空串。

    只看结构化的信号：HTTP 状态码、回应里的错误码与说明字段。不在整段异常文字里找数字，说明里引用的文件名也去掉，
    否则文件名（如 S01E405、「风控纪录片.mkv」）、大小、偏移量里碰巧出现的字样会误触发全局冷却。
    """
    if isinstance(value, BaseException):
        status = http_status(value)
        if status in RISK_STATUSES:
            return f"HTTP {status}：{value}"[:200]
        # p115client 的业务错误把 115 的回应放在异常参数里（P115OSError(errno, 回应)）
        return next(filter(None, (risk_reason(arg) for arg in value.args if isinstance(arg, Mapping))), "")
    if not isinstance(value, Mapping):
        return ""
    message, codes = response_message(value), response_codes(value)
    status = value.get("status")
    if type(status) is int and status in RISK_STATUSES:
        codes.append(status)
    unquoted = _QUOTED.sub("", message)
    if any(code in RISK_ERRNOS for code in codes) or any(mark in unquoted for mark in RISK_MARKERS):
        return f"code={codes[0] if codes else None}; {message}"[:200]
    return ""


def risk_cooldown_sec() -> int:
    """触发风控后所有接口冷却的秒数（系统配置 p115.risk_cooldown_sec，无需重启即生效）。"""
    return max(1, int(runtime.get("p115.risk_cooldown_sec", P115_DEFAULTS["risk_cooldown_sec"])))


def cooldown_text(until: float, reason: str) -> str:
    """风控冷却中拒绝请求时给用户看的说明（请求治理与管理台选目录共用）。"""
    minutes = max(1, round((until - time.time()) / 60))
    return f"115 触发风控，冷却中，约 {minutes} 分钟后恢复（{reason[:60]}）"


def raise_if_expired(resp: Any) -> None:
    """回应是 cookie 登录失效时抛 AuthExpired——这类失败与请求的对象（分享、云下载任务）无关，调用方不能据此判断对象的状态。
    其余回应（含成功）不处理。风控回应到不了这里：请求治理在触发冷却的那一次就抛 RiskRefused。"""
    if failed(resp) and is_auth_error(resp, AUTH_ERRNOS):
        raise AuthExpired(rejected(resp) or "")


def exception_chain(exc: BaseException) -> list[BaseException]:
    """异常本身、引发它的异常与它包着的原因（urllib3 的 MaxRetryError.reason）。"""
    return [e for e in (exc, exc.__cause__, getattr(exc, "reason", None)) if isinstance(e, BaseException)]


def not_sent(exc: BaseException) -> bool:
    """请求确定没有发出（风控冷却挡下，或连接没建立）：可以安全地换一条路重发。"""
    if isinstance(exc, StorageBusy):
        return True
    return any(kind.__name__ in _NOT_SENT for e in exception_chain(exc) for kind in type(e).__mro__)


def still_busy(what: str, text: str) -> StorageBusy | None:
    """115 因为上一个操作还没执行完而推迟了这次写请求时，返回到点再试的 StorageBusy。"""
    if any(mark in text for mark in BUSY_MARKERS):
        return StorageBusy(f"115 还在执行上一个操作，{what}稍后自动重试（{text[:80]}）", time.time() + BUSY_RETRY_SEC)
    return None
