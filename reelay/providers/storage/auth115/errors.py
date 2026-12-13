"""115 鉴权状态、错误码常量与错误分类。"""
from __future__ import annotations

import re
import time
from typing import Any

from ....core.contracts import StorageBusy

DEFAULT_APP_ID = 100195125  # p115client 文档示例开放应用，已实测可用
# 115 鉴权失效错误码（cookie 模式）。
AUTH_ERRNOS = {99, 401}
# 开放平台 OAuth 鉴权/令牌失效类错误码，出现时应回退 cookie 并提示续期。
OPEN_AUTH_CODES = {401, 99, 40140125, 20004, 20005}
# 开放平台扫码会话有效期（115 二维码约 5 分钟），本地稍短一点做兜底。
QR_TTL = 240
RISK_CODES = {429, 405}
# 990009 是 115 的「请稍后再试」，既用于操作过于频繁，也用于上一个操作还没执行完，只按说明判断
RISK_MARKERS = ("访问上限", "操作频繁", "操作太频繁", "过于频繁", "风控", "429 Too Many Requests")
# 115 还在执行上一个操作（如同一时间只处理一个删除）：这次请求被推迟、没有执行，稍后再发即可，不是风控
BUSY_MARKERS = ("尚未执行完成",)
BUSY_RETRY_SEC = 30
# Cookie 扫码绑定的设备：独立 TV 会话，降低与网页端/手机端既有会话互踢概率。
COOKIE_QR_APP = "tv"
# OAuth access_token 按 2 小时估算有效期，提前 15 分钟主动刷新。
OAUTH_LIFETIME_SEC = 7200
OAUTH_REFRESH_ADVANCE_SEC = 900
# 限流与风控冷却的默认值；实际值取系统配置 p115（改了立即生效）
QPS_DEFAULTS = {"open": 3.0, "cookie": 2.0, "share": 1.0}
MIN_QPS = 0.1  # 与配置校验的下限一致
RISK_COOLDOWN_SEC = 3600

# 连接没有建立就失败的异常（各 HTTP 库的类名）：这时请求确定没有发出
_NOT_SENT = {"ConnectError", "ConnectTimeout", "ConnectionRefusedError", "NewConnectionError", "NameResolutionError",
             "ProxyError", "gaierror"}


class AuthState:
    UNKNOWN = "unknown"      # 未配置/未探活
    ACTIVE = "active"        # 探活成功
    EXPIRED = "expired"      # 明确鉴权失效，需人工更新
    ERROR = "error"          # 网络等临时错误（可重试）


def is_auth_error(msg: str, codes: set[int]) -> bool:
    """115 的回应或错误信息是不是鉴权失效。错误码按完整数字匹配（990009 不是 99）。"""
    text = msg or ""
    if any(re.search(rf"""\[{n}\]|errno['"]?:\s*{n}(?!\d)|['"]code['"]:\s*{n}(?!\d)""", text) for n in codes):
        return True
    return "请重新登录" in text


def is_auth_failure(message: str | None) -> bool:
    """任务的错误信息是不是 115 鉴权失效（cookie 过期或没有配置 cookie），而不是任务本身的问题。"""
    text = message or ""
    return is_auth_error(text, AUTH_ERRNOS) or "需要配置 cookie" in text


def _not_sent(exc: BaseException) -> bool:
    return isinstance(exc, StorageBusy) or any(type(e).__name__ in _NOT_SENT for e in (exc, exc.__cause__) if e)


def _still_busy(what: str, text: str) -> StorageBusy | None:
    """115 因为上一个操作还没执行完而推迟了这次写请求时，返回到点再试的 StorageBusy。"""
    if any(mark in text for mark in BUSY_MARKERS):
        return StorageBusy(f"115 还在执行上一个操作，{what}稍后自动重试（{text[:80]}）", time.time() + BUSY_RETRY_SEC)
    return None


def _rejected(resp: Any) -> str | None:
    """115 的业务拒绝（响应 state 为 false）返回原因；p115client 对这种响应不抛异常。"""
    if isinstance(resp, dict) and resp.get("state") is False:
        return str(resp.get("error") or resp.get("message") or resp.get("msg") or f"errno {resp.get('errno')}")[:200]
    return None
