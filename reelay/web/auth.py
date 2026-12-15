"""管理台的访问控制：登录会话、所有 /api/* 请求的守卫，以及登录、退出与密钥接口。

守卫（``Guard``，ASGI 中间件）对每个 /api/* 请求（含接口文档与实时推送）依次检查：

1. 还没设置登录密码时，除首次设置与登录相关接口外只接受本机地址（Host 为 localhost / 127.0.0.1 / ::1，
   且客户端是回环地址或容器的默认网关：Docker 端口映射下宿主机本机的请求从网关进来），挡住经局域网访问、
   局域网设备伪造 Host、DNS 重绑定与公网请求；
2. 写请求（非 GET/HEAD/OPTIONS）必须来自管理台自己的页面（``Sec-Fetch-Site`` 为 same-origin，或 Origin 与
   Host 一致），挡住同一台 NAS 上其他端口、同一域名下其他子站点发起的跨站请求；
3. 设置了密码时，除登录、登录状态、首次设置与健康检查外都要求登录。

首次打开管理台时先设置登录密码（``POST /api/auth/setup``）。NAS 上通常没有浏览器，所以局域网里的设备也能做这一步，
但只在还没有密码、请求来自局域网或本机、地址栏是 IP 或 localhost 时可用：公网来的请求、经域名（DNS 重绑定的网页
只能用它自己的域名）发来的请求都不行，设好之后再用域名访问。

登录尝试按客户端地址计数：每次尝试在校验密码之前就记下（并发请求看到的是同一份计数，不能一次发几百个绕过），
5 分钟内 5 次错误后暂时拒绝；密码摘要很费 CPU，同时只校验 ``LOGIN_CONCURRENCY`` 个，其余排队，不会把 NAS 打满。
在反向代理后面时，用 ``REELAY_FORWARDED_ALLOW_IPS`` 信任代理转发的真实地址（见 app.main），否则所有人共用代理的地址。

判断「本机」「局域网」时也看代理转发的地址：``X-Forwarded-For``、``X-Real-IP``、``Forwarded`` 的每一条、每一项。
代理没被信任时 uvicorn 不会改写客户端地址，请求看起来来自代理所在的私有网段；客户端能在请求里预先放入伪造的地址，
却删不掉代理追加的真实地址，所以只要有一项解析不了、或不在本机或局域网，就按外部请求处理。带转发头的请求一律不算本机；
只带 ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` 这类不含地址的转发头时，真实来源不明，按外部请求处理。
"""
from __future__ import annotations

import asyncio
import hashlib
import heapq
import ipaddress
import re
import secrets
import socket
import struct
import time
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..core import secret_store, versions

COOKIE = "reelay_session"
SESSION_TTL = 7 * 24 * 3600
LOGIN_WINDOW = 300
LOGIN_MAX_FAILURES = 5
LOGIN_CONCURRENCY = 2  # 同时校验的登录请求数（每次 20 万轮 PBKDF2）
LOGIN_QUEUE_TIMEOUT = 10  # 排队等校验超过这么多秒就拒绝，免得大量请求把连接一直占着
# 失败记录最多保留这么多个客户端地址，超过时丢掉最早的，不会无限增长
LOGIN_MAX_CLIENTS = 10000
# 不用登录就能访问的接口：登录相关、首次设置密码与容器健康检查。
PUBLIC_PATHS = {"/api/auth/login", "/api/auth/logout", "/api/auth/status", "/api/auth/setup", "/api/health"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def session_key(token: str) -> str:
    """会话存在数据库里（Web 重启后已打开的页面不用重新登录），只存 token 的 SHA-256。"""
    return hashlib.sha256(token.encode()).hexdigest()


def auth_enabled() -> bool:
    """设置了 Web 登录密码（管理台「设置 → 运行与安全」）才要求登录。"""
    return bool(secret_store.get("web_password"))


def _session_valid(store, token: str | None) -> bool:
    if not token:
        return False
    expires = store.web_session_expires(session_key(token))
    if expires is None:
        return False
    if expires < time.time():
        store.web_session_drop(session_key(token))
        return False
    return True


def is_authenticated(request: Request, store) -> bool:
    if not auth_enabled():
        return local_access(request)
    auth = request.headers.get("authorization", "")
    bearer = auth[7:] if auth.startswith("Bearer ") else None
    return _session_valid(store, request.cookies.get(COOKIE)) or _session_valid(store, bearer)


def _host(value: str) -> str:
    """Host 请求头去掉端口：「127.0.0.1:28080」→「127.0.0.1」，「[::1]:28080」→「::1」。写法不对（如「[::1」）时为空串，
    按不是本机处理。"""
    value = value.strip()
    # 主机头只能是「主机[:端口]」：带用户信息（evil.com@127.0.0.1）、路径、查询或空白的，解析器会取出后面的部分，
    # 不能当成地址栏里的主机
    if not value or re.search(r"[@/?#\\\s]", value):
        return ""
    try:
        parsed = urlsplit(f"//{value}")
        parsed.port  # noqa: B018 - 端口只在读取时校验：「127.0.0.1:evil.com」「127.0.0.1:99999」不是合法的主机头
        return parsed.hostname or ""
    except ValueError:
        return ""


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    # 双栈 IPv6 套接字（如 REELAY_WEB_HOST=::）收到的 IPv4 客户端是 ::ffff:127.0.0.1 形式，先解包成 IPv4
    return getattr(addr, "ipv4_mapped", None) or addr


def _rate_key(host: str) -> str:
    """登录限流按客户端计数：IPv6 按 /64 网段归并（一台设备通常能自由使用整个 /64，逐个地址计数等于不限），
    IPv4 与无法解析的地址按原样。"""
    addr = _ip(host)
    if isinstance(addr, ipaddress.IPv6Address):
        return str(ipaddress.IPv6Network((addr, 64), strict=False))
    return str(addr) if addr else host or "unknown"


FORWARD_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")
# 只说明经过了代理、不带客户端地址的转发头：精简的反向代理配置可能只传这些（如只设 X-Forwarded-Proto）
PROXY_HEADERS = (*FORWARD_HEADERS, "x-forwarded-proto", "x-forwarded-host", "x-forwarded-port",
                 "x-forwarded-prefix", "x-forwarded-server", "via")


def _proxied(request: Request) -> bool:
    return any(name in request.headers for name in PROXY_HEADERS)


def _forwarded_node(value: str) -> str:
    """Forwarded 里 for= 的值 → 地址：去掉引号、IPv6 的方括号与端口；unknown 与混淆标识（_xxx）原样返回（解析不了）。"""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    if value.startswith("["):  # IPv6："[2001:db8::1]:4711"
        address, closed, port = value[1:].partition("]")
        if not closed or (port and not re.fullmatch(r":\d{1,5}", port)):
            return ""  # 括号不成对或端口写法不对：解析不了
        return address
    if value.count(":") == 1:  # IPv4 带端口
        address, _, port = value.partition(":")
        return address if re.fullmatch(r"\d{1,5}", port) else ""
    return value


def _forwarded_for(request: Request) -> list[str]:
    """转发头里记下的全部客户端地址：每个转发头的每一条、每一项都算，不只取某一项。

    客户端可以在请求里预先放入伪造的头或地址，但删不掉代理追加的真实地址；所以只有全部地址都可信时才可信
    （见 _clients）。Forwarded 里没有 for= 的段记为空串，按解析不了处理。
    """
    found = []
    for name in ("x-forwarded-for", "x-real-ip"):
        for header in request.headers.getlist(name):
            found += [item.strip() for item in header.split(",")]
    for header in request.headers.getlist("forwarded"):
        for element in header.split(","):
            nodes = [_forwarded_node(value) for key, _, value in (part.strip().partition("=") for part in element.split(";"))
                     if key.lower() == "for"]
            found.append(nodes[0] if len(nodes) == 1 else "")  # 一段里没有或有多个 for=：解析不了
    return found


def _clients(request: Request) -> list:
    """判断来源时要看的全部地址：直连的客户端，加上转发头里的地址；有任何一个解析不了时返回空列表（按外部处理）。"""
    if _proxied(request) and not any(name in request.headers for name in FORWARD_HEADERS):
        return []  # 经过了代理却没传客户端地址：直连的是代理本身，真实来源不明
    values = [request.client.host if request.client else "", *_forwarded_for(request)]
    addrs = [_ip(value) for value in values]
    return [] if any(addr is None for addr in addrs) else addrs


def _nearby_client(request: Request) -> bool:
    """客户端在本机或局域网。Host 头可以伪造，不能单独作为依据。

    不能要求必须是回环地址：Docker 端口映射后，宿主机本机的请求来自容器网关（私有地址）。
    经反向代理转发时，代理记下的真实客户端也必须在本机或局域网（见模块说明）。
    """
    addrs = _clients(request)
    return bool(addrs) and all(a.is_private or a.is_loopback or a.is_link_local for a in addrs)


@cache
def _default_gateways() -> frozenset[str]:
    """容器里默认路由的网关地址（仅 Linux Docker）：宿主机本机经端口映射发来的请求来自这个地址。
    非容器部署（宿主机默认网关是局域网路由器）或读不到路由表时为空，只认回环地址。"""
    if not versions.in_docker():
        return frozenset()
    try:
        lines = Path("/proc/net/route").read_text().splitlines()[1:]
    except OSError:
        return frozenset()
    gateways = set()
    for line in lines:
        fields = line.split()
        try:
            if fields[1] == "00000000" and int(fields[3], 16) & 2:  # 目的地 0.0.0.0 且带 RTF_GATEWAY 标志
                gateways.add(socket.inet_ntoa(struct.pack("<L", int(fields[2], 16))))
        except (IndexError, ValueError):
            continue
    return frozenset(gateways)


def _local_client(request: Request) -> bool:
    """客户端就是这台机器：回环地址，或容器的默认网关（宿主机经端口映射访问）。局域网里的其他设备不算。"""
    if _proxied(request):
        return False  # 经代理转发的请求不是本机直接发来的（转发头写成什么样都一样）
    client = _ip(request.client.host if request.client else "")
    return client is not None and (client.is_loopback or str(client) in _default_gateways())


def local_access(request: Request) -> bool:
    """还没有设置密码时可以使用管理台的请求：地址栏是本机地址，客户端也确实是本机。
    Host 头谁都能伪造，所以局域网设备带着 Host: localhost 也不行；它们只能做首次设置（见 setup_problem）。"""
    return _host(request.headers.get("host", "")) in LOCAL_HOSTS and _local_client(request)


def _requested_hosts(request: Request) -> list[str]:
    """浏览器地址栏里的主机名：Host 头，加上反向代理转发的原始主机（X-Forwarded-Host、Forwarded 的 host=）。
    代理没透传 Host、而是改写成自己连上游用的地址时，原始域名只在转发头里，也要一并检查。"""
    values = [request.headers.get("host", "")]
    for header in request.headers.getlist("x-forwarded-host"):
        values += header.split(",")
    for header in request.headers.getlist("forwarded"):
        for element in header.split(","):
            for part in element.split(";"):
                key, _, value = part.strip().partition("=")
                if key.lower() == "host":
                    value = value.strip()
                    values.append(value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value)
    return [_host(value) for value in values]


def setup_problem(request: Request) -> str | None:
    """这个请求为什么不能做首次设置；可以时为 None（还没有密码这一条由调用方判断）。"""
    if not _nearby_client(request):
        return "首次设置登录密码只能在局域网内进行：请在家里的网络中打开管理台"
    if not all(host in LOCAL_HOSTS or _ip(host) is not None for host in _requested_hosts(request)):
        return "首次设置登录密码请用 IP 地址打开管理台（如 http://192.168.1.10:28080），设好之后就可以用域名访问"
    return None


def _cross_site(request: Request) -> bool:
    site = request.headers.get("sec-fetch-site")
    if site:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if not origin:
        return False
    try:
        return urlsplit(origin).netloc != request.headers.get("host")
    except ValueError:
        return True  # 写法不对的 Origin：按其他网站处理


class Guard:
    """所有 /api/* 请求的守卫（见模块说明）；路径按挂载前缀（root_path）之后的部分判断。"""

    def __init__(self, app, *, store) -> None:
        self.app, self.store = app, store

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            path = scope["path"]
            root = scope.get("root_path") or ""
            if root and path.startswith(root):
                path = path[len(root):]
            if path.startswith("/api/"):
                problem = self.check(Request(scope), path)
                if problem:
                    status, detail = problem
                    return await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)
        await self.app(scope, receive, send)

    def check(self, request: Request, path: str) -> tuple[int, str] | None:
        if path == "/api/health":
            return None  # 容器健康检查；不带运行细节（见 system.health）
        if not auth_enabled() and path not in PUBLIC_PATHS and not local_access(request):
            return 403, "还没有设置登录密码：先打开管理台完成首次设置，再从其他设备访问"
        if request.method not in SAFE_METHODS and _cross_site(request):
            return 403, "拒绝来自其他网站的请求"
        if path not in PUBLIC_PATHS and not is_authenticated(request, self.store):
            return 401, "未登录"
        return None


class LoginPayload(BaseModel):
    password: str


class SecretsPayload(BaseModel):
    # 名称 → 新值；空字符串或 null 表示清除
    changes: dict[str, str | None]
    current_password: str | None = None


class LoginThrottle:
    """登录失败限流：每个客户端 LOGIN_WINDOW 秒内最多尝试 LOGIN_MAX_FAILURES 次，最多记 LOGIN_MAX_CLIENTS 个客户端。

    每次请求的开销与记录总数无关（攻击者用大量地址填满记录后，持续发请求也拖不慢事件循环）：
    没被封禁的按最后一次尝试的过期时间、被封禁的按解封时间，各排成一个最小堆；清理时只看堆顶，
    腾位置时丢最久没尝试、且没被封禁的那个。被封禁的不能丢，否则用大量地址就能把它挤出去解封。

    记录变了（又尝试、撤销、解封、清掉）不去堆里找旧条目，而是压入新条目，旧的留到堆顶时按「与当前记录对不上」跳过；
    过时条目多于有效记录时整堆重建，所以堆的大小有上限，反复撤销也撑不大，重建的开销均摊到每次请求是常数。
    """

    COMPACT_MIN = 64  # 堆不到这么大时不重建：记录很少时不值得

    def __init__(self) -> None:
        self._open: dict[str, list[float]] = {}  # 没被封禁：客户端 → 尝试时间（升序）
        self._blocked: dict[str, list[float]] = {}  # 被封禁：客户端 → 窗口内的尝试时间（恰好 LOGIN_MAX_FAILURES 次）
        self._expiries: list[tuple[float, str]] = []  # (最后一次尝试过期的时间, 没被封禁的客户端)
        self._unblocks: list[tuple[float, str]] = []  # (解封时间, 被封禁的客户端)

    def __len__(self) -> int:
        return len(self._open) + len(self._blocked)

    @staticmethod
    def _until(times: list[float]) -> float:
        return times[0] + LOGIN_WINDOW  # 最早的一次过期后，窗口内就不到上限了

    @staticmethod
    def _expiry(times: list[float]) -> float:
        return times[-1] + LOGIN_WINDOW  # 最后一次过期后，这个客户端就没有记录了

    def _current(self, heap: list, at: float, key: str) -> bool:
        """堆里的条目是否与当前记录对得上（对不上的是过时条目）。"""
        if heap is self._unblocks:
            times = self._blocked.get(key)
            return times is not None and self._until(times) == at
        times = self._open.get(key)
        return times is not None and self._expiry(times) == at

    def _push(self, heap: list, key: str, at: float) -> None:
        heapq.heappush(heap, (at, key))
        records, deadline = (self._blocked, self._until) if heap is self._unblocks else (self._open, self._expiry)
        if len(heap) > max(2 * len(records), self.COMPACT_MIN):
            heap[:] = [(deadline(times), k) for k, times in records.items()]
            heapq.heapify(heap)

    def _set_open(self, key: str, times: list[float]) -> None:
        self._open[key] = times
        self._push(self._expiries, key, self._expiry(times))

    def _set_blocked(self, key: str, times: list[float]) -> None:
        self._blocked[key] = times
        self._push(self._unblocks, key, self._until(times))

    def _prune(self, now: float) -> None:
        while self._unblocks and self._unblocks[0][0] <= now:
            at, key = heapq.heappop(self._unblocks)
            if not self._current(self._unblocks, at, key):
                continue
            times = self._blocked.pop(key)
            fresh = [t for t in times if now - t < LOGIN_WINDOW]
            if fresh:
                self._set_open(key, fresh)
        while self._expiries and self._expiries[0][0] <= now:
            at, key = heapq.heappop(self._expiries)
            if self._current(self._expiries, at, key):
                del self._open[key]

    def _evict_oldest(self, keep: str) -> bool:
        """丢掉最久没尝试、没被封禁的一个客户端（keep 除外）；一个也没有时返回 False。"""
        kept = []
        evicted = False
        while self._expiries:
            at, key = heapq.heappop(self._expiries)
            if not self._current(self._expiries, at, key):
                continue
            if key == keep:
                kept.append((at, key))
                continue
            del self._open[key]
            evicted = True
            break
        for entry in kept:
            heapq.heappush(self._expiries, entry)
        return evicted

    def wait(self, client: str, now: float) -> int | None:
        """还要等几秒才能再试；没被封禁时为 None。"""
        self._prune(now)
        times = self._blocked.get(client)
        return None if times is None else int(self._until(times) - now) + 1

    def record(self, client: str, now: float) -> bool:
        """记下一次尝试（先调用 wait 确认没被封禁）。记录已满、又腾不出位置时撤销这次并返回 False。"""
        times = [t for t in self._open.pop(client, []) if now - t < LOGIN_WINDOW] + [now]
        if len(times) >= LOGIN_MAX_FAILURES:
            self._set_blocked(client, times)
        else:
            self._set_open(client, times)
        while len(self) > LOGIN_MAX_CLIENTS:
            if not self._evict_oldest(keep=client):
                self.forget(client, now)
                return False
        return True

    def forget(self, client: str, at: float) -> None:
        """撤销一次记下、但没有校验密码的尝试。"""
        times = self._blocked.pop(client, None)
        if times is None:
            times = self._open.pop(client, None)
            if times is None:
                return
        if at in times:
            times.remove(at)
        if len(times) >= LOGIN_MAX_FAILURES:
            self._set_blocked(client, times)
        elif times:
            self._set_open(client, times)

    def clear(self, client: str) -> None:
        """登录成功：清掉这个客户端的记录。"""
        self._open.pop(client, None)
        self._blocked.pop(client, None)


def router(store, service) -> APIRouter:
    api = APIRouter()
    throttle = LoginThrottle()
    verifying = asyncio.Semaphore(LOGIN_CONCURRENCY)
    setup_lock = asyncio.Lock()  # 两个页面同时提交首次设置时只有一个生效

    def new_session(body: dict, request: Request) -> JSONResponse:
        token = secrets.token_urlsafe(32)
        store.web_session_add(session_key(token), time.time() + SESSION_TTL)
        resp = JSONResponse(body)
        # 经 HTTPS 访问（含反向代理转发的 X-Forwarded-Proto）时只在 HTTPS 上发送会话
        resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=SESSION_TTL, path="/",
                        secure=request.url.scheme == "https")
        return resp

    @api.post("/api/auth/login")
    async def login(payload: LoginPayload, request: Request):
        if not auth_enabled():
            return {"ok": True, "auth_required": False}
        client = _rate_key(request.client.host if request.client else "")
        now = time.time()
        wait = throttle.wait(client, now)
        if wait is not None:
            raise HTTPException(status_code=429, detail=f"尝试过于频繁，请 {wait} 秒后再试")
        # 校验之前先记下这次尝试：检查与记录之间没有 await，并发的请求按同一份计数，不能同时发很多个绕过限制
        if not throttle.record(client, now):
            raise HTTPException(status_code=503, detail="登录请求过多，请稍后再试")
        # 密码摘要要算 20 万轮：放到线程里，不拖住其他请求；同时只算几个，其余排队
        try:
            async with asyncio.timeout(LOGIN_QUEUE_TIMEOUT):
                await verifying.acquire()
        except BaseException as exc:
            # 没有校验过密码（排队超时，或连接断开取消了请求），不算一次尝试：别人占满名额时不能把你锁住
            throttle.forget(client, now)
            if isinstance(exc, TimeoutError):
                raise HTTPException(status_code=503, detail="登录请求过多，请稍后再试") from None
            raise
        try:
            ok = await asyncio.to_thread(secret_store.current().check_password, payload.password)
        finally:
            verifying.release()
        if not ok:
            raise HTTPException(status_code=401, detail="密码错误")
        throttle.clear(client)
        return new_session({"ok": True, "auth_required": True}, request)

    @api.post("/api/auth/logout")
    async def logout(request: Request):
        token = request.cookies.get(COOKIE)
        if token:
            store.web_session_drop(session_key(token))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @api.get("/api/auth/status")
    async def auth_status(request: Request):
        """authenticated 让前端刷新后保留已登录状态；setup_required 时前端先显示设置密码页，
        setup_blocked 说明这个地址为什么不能做首次设置。"""
        if not auth_enabled():
            return {"auth_required": False, "authenticated": local_access(request),
                    "setup_required": True, "setup_blocked": setup_problem(request)}
        return {"auth_required": True, "authenticated": is_authenticated(request, store),
                "setup_required": False, "setup_blocked": None}

    @api.post("/api/auth/setup")
    async def setup(payload: LoginPayload, request: Request):
        """首次设置登录密码：只在还没有密码时可用，设好后直接登录。"""
        problem = setup_problem(request)
        if problem:
            raise HTTPException(status_code=403, detail=problem)
        async with setup_lock:
            if auth_enabled():
                raise HTTPException(status_code=409, detail="已经设置过登录密码，请直接登录")
            # 密码摘要要算 20 万轮：放到线程里；太短时服务层抛 ValueError（422）
            status = await asyncio.to_thread(service.update_secrets, {"web_password": payload.password})
            store.web_session_drop()
            return new_session(status, request)

    @api.put("/api/settings/secrets")
    async def update_secrets(payload: SecretsPayload, request: Request):
        # 修改或校验 Web 登录密码需执行 20 万轮 PBKDF2：放进线程里，不阻塞事件循环
        status = await asyncio.to_thread(service.update_secrets, payload.changes,
                                         current_password=payload.current_password)
        if "web_password" not in payload.changes:
            return status
        # 改了或清除了 Web 密码：其他已登录的会话全部失效，当前页面换一个新会话继续使用
        store.web_session_drop()
        return new_session(status, request) if auth_enabled() else status

    return api
