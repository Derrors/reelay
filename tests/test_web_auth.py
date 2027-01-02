"""管理接口的访问守卫：登录、会话、本机限制与跨站写请求。"""
from __future__ import annotations

import unittest
import time
from unittest.mock import patch
from typing import ClassVar

from reelay.core.contracts import ParsedResource, TaskState

from tests.fakes import LOCAL, SHARE, TestClient, WebCase, message


class TestWebAuthGuard(WebCase):
    SECRETS: ClassVar[dict[str, str]] = {"web_password": "pw"}

    def api_routes(self):
        def walk(routes):  # include_router 后的子路由挂在 original_router 下
            for route in routes:
                child = getattr(route, "original_router", None)
                yield from walk(child.routes) if child is not None else (route,)

        for route in walk(self.app.routes):
            path = getattr(route, "path", "")
            if path.startswith("/api/"):
                for method in sorted(getattr(route, "methods", set()) - {"HEAD", "OPTIONS"}):
                    yield method, path.replace("{task_id}", "x").replace("{delivery_id}", "1") \
                        .replace("{pickcode}", "abc")

    def test_every_non_public_api_route_requires_login(self):
        from reelay.web.auth import PUBLIC_PATHS
        checked = 0
        for method, path in self.api_routes():
            if path in PUBLIC_PATHS:
                continue
            response = self.client.request(method, path)
            self.assertEqual(response.status_code, 401, f"{method} {path}")
            checked += 1
        self.assertGreater(checked, 30)

    def test_login_grants_access_and_forged_or_expired_sessions_fail(self):
        self.client.cookies.set("reelay_session", "forged")
        self.assertEqual(self.client.get("/api/events").status_code, 401)
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/auth/status").json(), {"auth_required": True, "authenticated": False,
                                                                       "setup_required": False, "setup_blocked": None})
        self.assertEqual(self.client.post("/api/auth/login", json={"password": "pw"}).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/status").json()["authenticated"], True)
        self.assertEqual(self.client.get("/api/config").status_code, 200)
        # 会话存在数据库里：Web 重启（同一数据目录新建应用）后仍然有效
        from reelay.web import create_app
        cookie = self.client.cookies.get("reelay_session")
        stored = [r["token_hash"] for r in self.app.state.store._conn.execute("SELECT * FROM web_sessions")]
        self.assertEqual(len(stored), 1)
        self.assertNotIn(cookie, stored)  # 数据库里只有哈希
        with TestClient(create_app(data_dir=self.root), base_url=LOCAL) as restarted:
            restarted.cookies.set("reelay_session", cookie)
            self.assertEqual(restarted.get("/api/config").status_code, 200)
        with self.app.state.store._conn as conn:
            conn.execute("UPDATE web_sessions SET expires_at=?", (time.time() - 1,))
        self.assertEqual(self.client.get("/api/config").status_code, 401)
        self.assertEqual(list(self.app.state.store._conn.execute("SELECT * FROM web_sessions")), [])

    def test_login_is_throttled_after_repeated_failures(self):
        codes = [self.client.post("/api/auth/login", json={"password": "bad"}).status_code for _ in range(6)]
        self.assertEqual(codes, [401] * 5 + [429])
        self.assertEqual(self.client.post("/api/auth/login", json={"password": "pw"}).status_code, 429)

    def test_concurrent_attempts_cannot_bypass_the_throttle(self):
        """尝试在校验之前就记下：同时发出的请求共用一份计数，超过上限的直接 429，不会都去校验密码。"""
        import asyncio
        import threading

        from reelay.core import secret_store
        from reelay.web import auth
        checks, gate = [], threading.Event()

        def slow_check(password):
            checks.append(password)
            gate.wait(5)  # 让所有请求都在校验中重叠
            return False

        async def burst():
            import httpx2
            transport = httpx2.ASGITransport(app=self.app, client=("192.168.1.9", 50000))
            async with httpx2.AsyncClient(transport=transport, base_url=LOCAL) as client:
                pending = [asyncio.create_task(client.post("/api/auth/login", json={"password": f"x{i}"}))
                           for i in range(20)]
                await asyncio.sleep(0.05)
                gate.set()
                return [r.status_code for r in await asyncio.gather(*pending)]

        with patch.object(secret_store.current(), "check_password", side_effect=slow_check):
            codes = asyncio.run(burst())
        self.assertEqual(sorted(codes), [401] * auth.LOGIN_MAX_FAILURES + [429] * (20 - auth.LOGIN_MAX_FAILURES))
        self.assertEqual(len(checks), auth.LOGIN_MAX_FAILURES)

    def test_password_checks_are_bounded(self):
        """密码摘要很费 CPU：同时最多校验 LOGIN_CONCURRENCY 个。"""
        import asyncio
        import threading

        from reelay.core import secret_store
        from reelay.web import auth
        running, peak, lock = [0], [0], threading.Lock()

        def slow_check(password):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.03)
            with lock:
                running[0] -= 1
            return False

        async def burst():
            import httpx2
            results = []
            for i in range(auth.LOGIN_MAX_FAILURES):  # 每个客户端一次，不触发限流
                transport = httpx2.ASGITransport(app=self.app, client=(f"192.168.1.{i + 10}", 50000))
                client = httpx2.AsyncClient(transport=transport, base_url=LOCAL)
                results.append(client.post("/api/auth/login", json={"password": "bad"}))
            return [r.status_code for r in await asyncio.gather(*results)]

        with patch.object(secret_store.current(), "check_password", side_effect=slow_check):
            codes = asyncio.run(burst())
        self.assertEqual(codes, [401] * auth.LOGIN_MAX_FAILURES)
        self.assertLessEqual(peak[0], auth.LOGIN_CONCURRENCY)

    def test_requests_queued_too_long_for_a_password_check_are_turned_away(self):
        """校验名额被占满时，排队超过 LOGIN_QUEUE_TIMEOUT 的请求直接 503，不一直占着连接。"""
        import asyncio
        import threading

        from reelay.core import secret_store
        from reelay.web import auth
        gate = threading.Event()

        def slow_check(password):
            gate.wait(5)
            return False

        async def burst():
            import httpx2
            pending = []
            for i in range(auth.LOGIN_CONCURRENCY + 1):  # 不同客户端，不触发失败限流
                transport = httpx2.ASGITransport(app=self.app, client=(f"192.168.1.{i + 30}", 50000))
                client = httpx2.AsyncClient(transport=transport, base_url=LOCAL)
                pending.append(asyncio.create_task(client.post("/api/auth/login", json={"password": "bad"})))
            done, _ = await asyncio.wait(pending, timeout=2, return_when=asyncio.FIRST_COMPLETED)
            first = [t.result().status_code for t in done]
            gate.set()
            await asyncio.gather(*pending)
            return first, sorted(t.result().status_code for t in pending)

        with (patch.object(secret_store.current(), "check_password", side_effect=slow_check),
              patch.object(auth, "LOGIN_QUEUE_TIMEOUT", 0.05)):
            first, codes = asyncio.run(burst())
        self.assertEqual(first, [503])  # 排在名额之外的那个先被拒绝
        self.assertEqual(codes, [401] * auth.LOGIN_CONCURRENCY + [503])

    def test_requests_turned_away_in_the_queue_do_not_count_as_attempts(self):
        """别人占满校验名额时，你的请求排队超时被拒（没校验过密码），不能因此被锁住。"""
        import asyncio
        import threading

        from reelay.core import secret_store
        from reelay.web import auth
        gate, real = threading.Event(), secret_store.current().check_password
        entered, full = [0], threading.Event()
        lock = threading.Lock()

        def check(password):
            if password == "hog":
                with lock:
                    entered[0] += 1
                    if entered[0] >= auth.LOGIN_CONCURRENCY:
                        full.set()
                gate.wait(5)
                return False
            return real(password)

        async def scenario():
            import httpx2

            def client(ip):
                return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app, client=(ip, 50000)),
                                          base_url=LOCAL)
            hogs = [asyncio.create_task(client(f"10.0.0.{i}").post("/api/auth/login", json={"password": "hog"}))
                    for i in range(auth.LOGIN_CONCURRENCY)]
            while not full.is_set():
                await asyncio.sleep(0.005)
            me = client("192.168.1.50")
            turned_away = [(await me.post("/api/auth/login", json={"password": "pw"})).status_code
                           for _ in range(auth.LOGIN_MAX_FAILURES + 1)]
            gate.set()
            await asyncio.gather(*hogs)
            return turned_away, (await me.post("/api/auth/login", json={"password": "pw"})).status_code

        with (patch.object(secret_store.current(), "check_password", side_effect=check),
              patch.object(auth, "LOGIN_QUEUE_TIMEOUT", 0.02)):
            turned_away, after = asyncio.run(scenario())
        self.assertEqual(turned_away, [503] * (auth.LOGIN_MAX_FAILURES + 1))
        self.assertEqual(after, 200)

    def test_a_blocked_client_is_not_evicted_to_make_room(self):
        """失败记录满了时先丢没被封禁的；封禁期内的不能被大量新地址挤掉，全是封禁期内的就拒绝新客户端。"""
        from reelay.web import auth

        def login(ip, password="bad"):
            return TestClient(self.app, base_url=LOCAL, client=(ip, 50000)).post(
                "/api/auth/login", json={"password": password}).status_code

        with patch.object(auth, "LOGIN_MAX_CLIENTS", 2):
            self.assertEqual([login("203.0.113.1") for _ in range(auth.LOGIN_MAX_FAILURES)],
                             [401] * auth.LOGIN_MAX_FAILURES)
            self.assertEqual(login("203.0.113.2"), 401)
            self.assertEqual(login("203.0.113.3"), 401)  # 挤掉的是 .2，不是被封禁的 .1
            self.assertEqual(login("203.0.113.1", "pw"), 429)
            for _ in range(auth.LOGIN_MAX_FAILURES - 1):
                login("203.0.113.3")
            self.assertEqual(login("203.0.113.4"), 503)  # 两个都在封禁期：腾不出位置
            self.assertEqual(login("203.0.113.1", "pw"), 429)

    def test_attempts_outside_the_window_do_not_keep_a_client_blocked(self):
        """记录满了时，早已解封的客户端（窗口内只剩一次尝试）可以腾出位置，不能因为留着过期记录被当成仍在封禁期。"""
        from reelay.web import auth
        clock = [1000.0]

        def login(ip, password="bad"):
            with patch.object(auth.time, "time", lambda: clock[0]):
                return TestClient(self.app, base_url=LOCAL, client=(ip, 50000)).post(
                    "/api/auth/login", json={"password": password}).status_code

        with patch.object(auth, "LOGIN_MAX_CLIENTS", 1):
            for _ in range(auth.LOGIN_MAX_FAILURES - 1):
                login("203.0.113.1")
            clock[0] = 1000 + auth.LOGIN_WINDOW - 100
            login("203.0.113.1")  # 第 5 次：封禁
            clock[0] = 1000 + auth.LOGIN_WINDOW + 5  # 前 4 次已过期，只剩 1 次：已解封
            self.assertEqual(login("203.0.113.2", "pw"), 200)

    def test_requests_cancelled_in_the_queue_do_not_count_as_attempts(self):
        """排队等校验时连接断开（请求被取消）：没有校验过密码，不算一次尝试。"""
        import asyncio
        import threading

        from reelay.core import secret_store
        from reelay.web import auth
        gate, real = threading.Event(), secret_store.current().check_password
        entered, full = [0], threading.Event()
        lock = threading.Lock()

        def check(password):
            if password == "hog":
                with lock:
                    entered[0] += 1
                    if entered[0] >= auth.LOGIN_CONCURRENCY:
                        full.set()
                gate.wait(5)
                return False
            return real(password)

        async def scenario():
            import httpx2

            def client(ip):
                return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app, client=(ip, 50000)),
                                          base_url=LOCAL)
            hogs = [asyncio.create_task(client(f"10.0.0.{i}").post("/api/auth/login", json={"password": "hog"}))
                    for i in range(auth.LOGIN_CONCURRENCY)]
            while not full.is_set():
                await asyncio.sleep(0.005)
            me = client("192.168.1.60")
            for _ in range(auth.LOGIN_MAX_FAILURES + 1):
                pending = asyncio.create_task(me.post("/api/auth/login", json={"password": "pw"}))
                await asyncio.sleep(0.01)
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            gate.set()
            await asyncio.gather(*hogs)
            return (await me.post("/api/auth/login", json={"password": "pw"})).status_code

        with patch.object(secret_store.current(), "check_password", side_effect=check):
            self.assertEqual(asyncio.run(scenario()), 200)

    def test_ipv6_clients_are_throttled_per_64_network(self):
        from reelay.web import auth
        self.assertEqual(auth._rate_key("2001:db8:1:2::a"), auth._rate_key("2001:db8:1:2:ffff::1"))
        self.assertNotEqual(auth._rate_key("2001:db8:1:2::a"), auth._rate_key("2001:db8:1:3::a"))
        self.assertEqual(auth._rate_key("::ffff:203.0.113.5"), "203.0.113.5")
        self.assertEqual(auth._rate_key(""), "unknown")

        import asyncio

        async def attempts():
            import httpx2
            codes = []
            for i in range(auth.LOGIN_MAX_FAILURES + 1):  # 每次换一个地址，但都在同一个 /64 里
                transport = httpx2.ASGITransport(app=self.app, client=(f"2001:db8:1:2::{i + 1:x}", 50000))
                async with httpx2.AsyncClient(transport=transport, base_url=LOCAL) as client:
                    codes.append((await client.post("/api/auth/login", json={"password": "bad"})).status_code)
            return codes

        self.assertEqual(asyncio.run(attempts()), [401] * auth.LOGIN_MAX_FAILURES + [429])

    def test_parse_preview_matches_pipeline_decision(self):
        self.client.post("/api/auth/login", json={"password": "pw"})
        response = self.client.post("/api/sources/test-parse",
                                    json={"text": f"📺 剧 (2026) 第3集\n{SHARE}", "urls": [SHARE]})
        body = response.json()
        self.assertEqual(response.status_code, 200, body)
        self.assertEqual(body["parsed"]["title"], "剧")
        self.assertEqual(body["decision"], "ask")  # 未配 LLM：降级结果只能人工确认，而不是被当作“非影视”跳过
        self.assertLess(body["confidence"]["score"], 0.5)

    def test_stats_counts_and_size_use_app_store(self):
        self.client.post("/api/auth/login", json={"password": "pw"})
        store = self.app.state.store
        for size in ("1.5 GB", "512 MB"):
            ctx = message(msg_id=size)
            ctx.parsed = ParsedResource(is_media=True, title="片", size=size)
            ctx.state = TaskState.DONE
            store.save_task(ctx)
        body = self.client.get("/api/stats").json()
        self.assertEqual(body["counts"], {"done": 2})
        self.assertEqual(body["estimated_done_gb"], 2.0)
        self.assertEqual(self.client.get("/api/library").status_code, 200)
        self.assertEqual(self.client.get("/api/stats").status_code, 200)  # 共享连接未被关闭

    def test_health_hides_runtime_details_without_login(self):
        self.assertEqual(self.client.get("/api/health").json(), {"ok": True, "service": "reelay"})



class TestLoginThrottle(unittest.TestCase):
    """登录限流的记录结构：封禁、解封、撤销与腾位置，以及记录满了时每次请求的开销。"""

    def setUp(self):
        from reelay.web import auth
        self.auth = auth
        self.throttle = auth.LoginThrottle()

    def attempt(self, client, at, times=1):
        for i in range(times):
            self.assertIsNone(self.throttle.wait(client, at + i))
            self.assertTrue(self.throttle.record(client, at + i))

    def test_blocks_after_the_limit_and_unblocks_when_the_oldest_attempt_expires(self):
        limit, window = self.auth.LOGIN_MAX_FAILURES, self.auth.LOGIN_WINDOW
        self.attempt("a", 0, limit)
        self.assertEqual(self.throttle.wait("a", limit), window - limit + 1)
        self.assertIsNotNone(self.throttle.wait("a", window - 1))
        self.assertIsNone(self.throttle.wait("a", window))  # 第一次过期：窗口内只剩 limit-1 次
        self.assertTrue(self.throttle.record("a", window))
        self.assertIsNotNone(self.throttle.wait("a", window + 0.5))  # 又满了（时刻 1 的那次在 window + 1 才过期）

    def test_undoing_an_attempt_lifts_the_block_and_stale_unblock_entries_are_skipped(self):
        limit = self.auth.LOGIN_MAX_FAILURES
        self.attempt("a", 0, limit)
        self.throttle.forget("a", limit - 1)  # 最后一次没校验过密码：撤销
        self.assertIsNone(self.throttle.wait("a", limit))
        self.attempt("a", 100)  # 重新封禁：解封时间不变，旧的堆条目与新的一致也不会重复处理
        self.assertIsNotNone(self.throttle.wait("a", 101))
        self.throttle.clear("a")
        self.assertIsNone(self.throttle.wait("a", 102))
        self.assertEqual(len(self.throttle), 0)

    def test_a_full_table_evicts_the_stalest_open_client_and_never_a_blocked_one(self):
        with patch.object(self.auth, "LOGIN_MAX_CLIENTS", 2):
            self.attempt("blocked", 0, self.auth.LOGIN_MAX_FAILURES)
            self.attempt("old", 10)
            self.attempt("new", 20)
            self.assertEqual(sorted(self.throttle._open), ["new"])
            self.attempt("newer", 30)
            self.assertIsNotNone(self.throttle.wait("blocked", 31))
            self.attempt("other", 40, self.auth.LOGIN_MAX_FAILURES)  # 也被封禁：两个都在封禁期
            self.assertFalse(self.throttle.record("third", 50))  # 腾不出位置：拒绝，这次也不记
            self.assertNotIn("third", self.throttle._open)

    def test_a_client_unblocked_by_time_expires_in_order_and_is_not_kept_over_active_ones(self):
        """解封后回到没被封禁的记录里：按它最后一次尝试的时间过期，不能挡在更新的客户端后面，
        也不能让表满时先丢掉还在尝试的客户端、反而留下已过期的它。"""
        limit, window = self.auth.LOGIN_MAX_FAILURES, self.auth.LOGIN_WINDOW
        with patch.object(self.auth, "LOGIN_MAX_CLIENTS", 2):
            self.attempt("a", 1000, limit - 1)
            self.attempt("a", 1050)  # 封禁到 1000 + window
            self.attempt("b", 1250, limit - 1)
            self.assertIsNone(self.throttle.wait("a", 1000 + window + 5))  # 解封：窗口内只剩 1050 那次
            now = 1050 + window + 10  # a 已全部过期，b 还在窗口内
            self.attempt("c", now)
            self.assertNotIn("a", self.throttle._open)
            self.assertEqual(len(self.throttle._open["b"]), limit - 1)  # b 再错一次就封禁，不能被挤掉
            self.throttle.record("b", now + 1)
            self.assertIsNotNone(self.throttle.wait("b", now + 2))

    def test_undoing_the_latest_attempt_moves_the_client_back_in_expiry_order(self):
        window = self.auth.LOGIN_WINDOW
        with patch.object(self.auth, "LOGIN_MAX_CLIENTS", 2):
            self.attempt("a", 1000)
            self.attempt("b", 1250)
            self.attempt("a", 1260)
            self.throttle.forget("a", 1260)  # a 只剩 1000 那次：比 b 更早过期
            self.attempt("c", 1000 + window + 10)
            self.assertEqual(sorted(self.throttle._open), ["b", "c"])

    def test_repeated_undone_attempts_keep_the_heaps_bounded(self):
        """快被封禁的客户端反复提交、又在校验前断开（每次都撤销）：堆里的过时条目不能越积越多，
        否则内存无界增长，解封那一刻还要一口气弹出全部条目、卡住事件循环。"""
        limit = self.auth.LOGIN_MAX_FAILURES
        self.attempt("a", 1000, limit - 1)
        for i in range(5000):
            now = 1010 + i * 0.01
            self.assertIsNone(self.throttle.wait("a", now))
            self.assertTrue(self.throttle.record("a", now))  # 第 limit 次：封禁
            self.throttle.forget("a", now)  # 没校验就断开：撤销
        bound = self.throttle.COMPACT_MIN + 1
        self.assertLessEqual(len(self.throttle._unblocks), bound)
        self.assertLessEqual(len(self.throttle._expiries), bound)
        self.assertEqual(self.throttle._open["a"], [1000 + i for i in range(limit - 1)])
        self.assertTrue(self.throttle.record("a", 1100))
        self.assertIsNotNone(self.throttle.wait("a", 1101))

    def test_each_request_stays_cheap_with_a_full_table(self):
        """攻击者用大量地址填满记录后持续发请求：每次请求只看堆顶，不随记录数增长（以前要扫整张表，约 6 毫秒）。"""
        clients = self.auth.LOGIN_MAX_CLIENTS
        for i in range(clients):
            self.throttle.record(f"c{i}", 1000 + i * 0.001)
        start = time.perf_counter()
        for i in range(2000):
            now = 1010 + i * 0.001
            self.throttle.wait(f"x{i}", now)
            self.throttle.record(f"x{i}", now)
        self.assertLess(time.perf_counter() - start, 0.5)
        self.assertEqual(len(self.throttle), clients)


class TestLocalOnlyAndCrossSite(WebCase):
    """没设登录密码时：只接受本机地址的 Host（挡住局域网访问与 DNS 重绑定），跨站写请求一律拒绝。"""

    def test_non_local_hosts_are_refused_until_a_password_is_set(self):
        for host in ("192.168.1.5:28080", "nas.example", "evil.example:28080",
                     "127.0.0.1:evil.example", "[::1]:notaport", "localhost:99999"):  # 端口写法不对：不是本机地址
            with self.subTest(host=host):
                response = self.client.get("/api/config", headers={"Host": host})
                self.assertEqual(response.status_code, 403)
                self.assertIn("首次设置", response.json()["detail"])
        for host in ("127.0.0.1:28080", "localhost", "[::1]:28080"):
            with self.subTest(host=host):
                self.assertEqual(self.client.get("/api/config", headers={"Host": host}).status_code, 200)
        # 容器健康检查不受限制；接口文档与其他 /api/* 一样受保护
        self.assertEqual(self.client.get("/api/health", headers={"Host": "nas.example"}).status_code, 200)
        self.assertEqual(self.client.get("/api/docs", headers={"Host": "nas.example"}).status_code, 403)
        self.assertEqual(self.client.get("/api/docs").status_code, 200)

    def test_cross_site_writes_are_refused(self):
        def validate(**headers):
            return self.client.post("/api/config/validate", json={"config": {}}, headers=headers).status_code

        self.assertEqual(validate(), 200)  # 命令行工具等不带这两个请求头
        self.assertEqual(validate(**{"Sec-Fetch-Site": "same-origin"}), 200)
        self.assertEqual(validate(**{"Sec-Fetch-Site": "cross-site"}), 403)
        self.assertEqual(validate(**{"Sec-Fetch-Site": "same-site"}), 403)  # 同一台 NAS 上其他端口的页面
        self.assertEqual(validate(Origin="http://127.0.0.1"), 200)
        self.assertEqual(validate(Origin="http://evil.example"), 403)
        self.assertEqual(self.client.get("/api/config", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 200)


class TestMountedUnderPrefix(WebCase):
    SECRETS: ClassVar[dict[str, str]] = {"web_password": "pw"}
    ROOT_PATH = "/reelay"

    def test_prefix_does_not_bypass_the_guard(self):
        self.assertEqual(self.client.get("/reelay/api/config").status_code, 401)
        self.assertEqual(self.client.post("/reelay/api/auth/login", json={"password": "pw"}).status_code, 200)
        self.assertEqual(self.client.get("/reelay/api/config").status_code, 200)



class TestNoPasswordAccess(WebCase):
    """没有密码时 Host 头可以伪造：公网客户端带上本机地址也不能使用管理台。"""

    def public(self):
        return TestClient(self.app, base_url="http://127.0.0.1", client=("8.8.8.8", 50000))

    def test_public_client_forging_a_local_host_is_refused(self):
        attacker = self.public()
        self.assertEqual(attacker.get("/api/config").status_code, 403)
        response = attacker.put("/api/settings/secrets", json={"changes": {"web_password": "a-long-password"}})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(attacker.post("/api/auth/setup", json={"password": "a-long-password"}).status_code, 403)
        self.assertEqual(attacker.get("/api/auth/status").json()["authenticated"], False)
        self.assertEqual(self.client.get("/api/auth/status").json()["setup_required"], True)  # 都没有设置成功

    def test_health_details_stay_local(self):
        self.assertNotIn("runtime", self.public().get("/api/health").json())
        self.assertIn("runtime", self.client.get("/api/health").json())

    def test_docker_gateway_counts_as_local(self):
        """宿主机经端口映射访问时，请求来自容器的默认网关。"""
        gateway = TestClient(self.app, base_url="http://127.0.0.1:28080", client=("172.18.0.1", 50000))
        with patch("reelay.web.auth._default_gateways", return_value=frozenset({"172.18.0.1"})):
            self.assertEqual(gateway.get("/api/config").status_code, 200)

    def test_ipv4_mapped_ipv6_clients_are_recognized_on_dual_stack_sockets(self):
        """监听 :: 双栈套接字时，IPv4 客户端以 ::ffff:... 出现，回环与 Docker 网关都应识别为本机。"""
        loopback = TestClient(self.app, base_url="http://127.0.0.1:28080", client=("::ffff:127.0.0.1", 50000))
        self.assertEqual(loopback.get("/api/config").status_code, 200)
        gateway = TestClient(self.app, base_url="http://127.0.0.1:28080", client=("::ffff:172.18.0.1", 50000))
        with patch("reelay.web.auth._default_gateways", return_value=frozenset({"172.18.0.1"})):
            self.assertEqual(gateway.get("/api/config").status_code, 200)
        lan = TestClient(self.app, base_url="http://localhost:28080", client=("::ffff:192.168.1.20", 50000))
        with patch("reelay.web.auth._default_gateways", return_value=frozenset({"172.18.0.1"})):
            self.assertEqual(lan.get("/api/config").status_code, 403)

    def test_lan_device_forging_a_local_host_is_refused(self):
        """局域网设备带着 Host: localhost 也不能在没有密码时使用管理台（只能做首次设置）。"""
        for address in ("192.168.1.20", "10.0.0.8", "172.18.0.7"):
            with self.subTest(address=address):
                lan = TestClient(self.app, base_url="http://localhost:28080", client=(address, 50000))
                with patch("reelay.web.auth._default_gateways", return_value=frozenset({"172.18.0.1"})):
                    self.assertEqual(lan.get("/api/config").status_code, 403)
                    self.assertEqual(lan.get("/api/auth/status").json()["authenticated"], False)
                    response = lan.put("/api/settings/secrets", json={"changes": {"mcp_token": "x" * 32}})
                    self.assertEqual(response.status_code, 403)

    def test_lan_device_can_still_do_the_first_setup_by_ip(self):
        lan = TestClient(self.app, base_url="http://192.168.1.10:28080", client=("192.168.1.20", 50000))
        self.assertEqual(lan.get("/api/auth/status").json()["setup_blocked"], None)

    def test_default_gateways_parse_the_kernel_route_table_only_in_docker(self):
        from reelay.web import auth
        table = ("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
                 "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
                 "eth0\t000012AC\t00000000\t0001\t0\t0\t0\tFFFF0000\t0\t0\t0\n")
        auth._default_gateways.cache_clear()
        try:
            with patch("reelay.web.auth.versions.in_docker", return_value=False), \
                    patch("reelay.web.auth.Path.read_text", return_value=table):
                self.assertEqual(auth._default_gateways(), frozenset())  # 宿主机默认网关是路由器，不能当成本机
            auth._default_gateways.cache_clear()
            with patch("reelay.web.auth.versions.in_docker", return_value=True), \
                    patch("reelay.web.auth.Path.read_text", return_value=table):
                self.assertEqual(auth._default_gateways(), frozenset({"172.18.0.1"}))
        finally:
            auth._default_gateways.cache_clear()


class TestSessionCookie(WebCase):
    SECRETS: ClassVar[dict[str, str]] = {"web_password": "pw"}

    def test_secure_only_over_https(self):
        cookie = self.client.post("/api/auth/login", json={"password": "pw"}).headers["set-cookie"]
        self.assertNotIn("Secure", cookie)
        https = TestClient(self.app, base_url="https://127.0.0.1", client=("127.0.0.1", 50000))
        self.assertIn("Secure", https.post("/api/auth/login", json={"password": "pw"}).headers["set-cookie"])


class TestFirstRunSetup(WebCase):
    """首次打开管理台先设置登录密码：局域网里的设备也能做，公网、经域名来的请求不行，设好一次后不能再用。"""

    def visitor(self, host="192.168.1.10:28080", client="192.168.1.20"):
        # 不进入 with：同一个应用的启动流程只跑一次（见 WebCase），请求照常处理
        return TestClient(self.app, base_url=f"http://{host}", client=(client, 50000))

    def test_lan_device_sets_the_first_password_and_is_logged_in(self):
        lan = self.visitor()
        status = lan.get("/api/auth/status").json()
        self.assertEqual((status["setup_required"], status["setup_blocked"], status["authenticated"]), (True, None, False))
        self.assertEqual(lan.get("/api/config").status_code, 403)  # 设好密码之前其他接口仍然只接受本机
        self.assertEqual(lan.post("/api/auth/setup", json={"password": "short"}).status_code, 422)
        response = lan.post("/api/auth/setup", json={"password": "a-long-password"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(lan.get("/api/config").status_code, 200)  # 设好后直接登录
        self.assertEqual(lan.get("/api/auth/status").json()["authenticated"], True)
        self.assertEqual(self.visitor(client="192.168.1.30").get("/api/config").status_code, 401)  # 其他设备要登录
        again = self.visitor(client="192.168.1.30").post("/api/auth/setup", json={"password": "another-password"})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(self.client.post("/api/auth/login", json={"password": "a-long-password"}).status_code, 200)

    def test_setup_is_refused_from_public_addresses_and_domain_names(self):
        for visitor, reason in ((self.visitor(client="8.8.8.8"), "局域网"),
                                (self.visitor(host="reelay.example.com"), "IP 地址")):
            with self.subTest(reason=reason):
                self.assertIn(reason, visitor.get("/api/auth/status").json()["setup_blocked"])
                response = visitor.post("/api/auth/setup", json={"password": "a-long-password"})
                self.assertEqual(response.status_code, 403)
                self.assertIn(reason, response.json()["detail"])
        cross_site = self.visitor().post("/api/auth/setup", json={"password": "a-long-password"},
                                         headers={"Origin": "http://evil.example"})
        self.assertEqual(cross_site.status_code, 403)
        self.assertEqual(self.client.get("/api/auth/status").json()["setup_required"], True)  # 都没有设置成功

    def test_setup_through_an_untrusted_reverse_proxy_checks_the_forwarded_client(self):
        """代理没被信任时，请求看起来来自代理（私有地址）；代理追加的真实客户端在公网时不能做首次设置。"""
        proxy = self.visitor(client="172.18.0.5")
        for headers in ([("X-Forwarded-For", "192.168.1.20, 8.8.8.8")], [("X-Real-IP", "8.8.8.8")],
                        [("Forwarded", 'for=192.168.1.20, for="8.8.8.8:4711"')],
                        [("Forwarded", 'for="[2606:4700::1111]:443"')], [("X-Forwarded-For", "unknown")],
                        # 代理另起一条头追加真实地址时，客户端伪造的第一条不能顶替它
                        [("X-Forwarded-For", "192.168.1.20"), ("X-Forwarded-For", "8.8.8.8")],
                        # Forwarded 的段里没有 for=、或是 unknown：解析不了，不能当成没经过代理
                        [("Forwarded", "for=192.168.1.20, proto=https")], [("Forwarded", "for=unknown")],
                        # 同一段里写两个 for=（后一个是真实地址）、括号不成对、端口不是数字：解析不了
                        [("Forwarded", "for=192.168.1.20;for=8.8.8.8")], [("Forwarded", 'for="[2606:4700::1111"')],
                        [("Forwarded", 'for="192.168.1.20:x"')],
                        # 两级代理（路由器转发到容器里的反代）：真实客户端在前面，最后一项是内网的上一级代理
                        [("X-Forwarded-For", "8.8.8.8, 192.168.1.2")],
                        # 精简的代理配置只传协议或域名、不传客户端地址：来源不明
                        [("X-Forwarded-Proto", "https")], [("X-Forwarded-Host", "nas.example")], [("Via", "1.1 nginx")]):
            with self.subTest(headers=headers):
                self.assertIn("局域网", proxy.get("/api/auth/status", headers=headers).json()["setup_blocked"])
                response = proxy.post("/api/auth/setup", json={"password": "a-long-password"}, headers=headers)
                self.assertEqual(response.status_code, 403)
        # 代理把 Host 改写成上游地址、原始域名只在转发头里：同样要用 IP 访问（防 DNS 重绑定）
        for headers in ([("X-Forwarded-For", "192.168.1.20"), ("X-Forwarded-Host", "rebind.evil.example")],
                        [("Forwarded", 'for=192.168.1.20;host="rebind.evil.example"')],
                        [("X-Forwarded-For", "192.168.1.20"), ("X-Forwarded-Host", "192.168.1.10, rebind.evil.example")]):
            with self.subTest(headers=headers):
                self.assertIn("IP 地址", proxy.get("/api/auth/status", headers=headers).json()["setup_blocked"])
                self.assertEqual(proxy.post("/api/auth/setup", json={"password": "a-long-password"},
                                            headers=headers).status_code, 403)
        # 带用户信息、路径的主机：解析器会取出后面的 IP，不能放行
        for forwarded in ("rebind.evil.example@192.168.1.10", "192.168.1.10/rebind.evil.example",
                          "rebind.evil.example@192.168.1.10:28080", "192.168.1.10:rebind.evil.example",
                          "192.168.1.10:99999", "192.168.1.10:28080:rebind.evil.example"):
            headers = [("X-Forwarded-For", "192.168.1.20"), ("X-Forwarded-Host", forwarded)]
            with self.subTest(headers=headers):
                self.assertIsNotNone(proxy.get("/api/auth/status", headers=headers).json()["setup_blocked"])
        # 局域网里的设备经代理访问：转发头里全是局域网地址
        for headers in ([("X-Forwarded-For", "192.168.1.20")], [("Forwarded", 'for="192.168.1.20:5000"')],
                        [("X-Forwarded-For", "192.168.1.20, 192.168.1.2"), ("X-Real-IP", "192.168.1.20")],
                        [("X-Forwarded-For", "192.168.1.20"), ("X-Forwarded-Host", "192.168.1.10:28080")]):
            with self.subTest(headers=headers):
                self.assertIsNone(proxy.get("/api/auth/status", headers=headers).json()["setup_blocked"])
        self.assertEqual(self.client.get("/api/auth/status").json()["setup_required"], True)

    def test_malformed_host_or_origin_is_refused_not_an_error(self):
        self.assertEqual(self.client.get("/api/config", headers={"Host": "[::1"}).status_code, 403)
        response = self.client.post("/api/auth/setup", json={"password": "a-long-password"},
                                    headers={"Origin": "http://[::1"})
        self.assertEqual(response.status_code, 403)

    def test_forwarded_requests_are_never_treated_as_local(self):
        """没有密码时只有本机能用管理台：经代理转发来的请求即使 Host 是 localhost 也不算本机。"""
        for headers in ({"X-Forwarded-For": "127.0.0.1"}, {"Forwarded": "proto=https"}, {"Forwarded": "for=unknown"},
                        {"X-Forwarded-Proto": "https"}, {"X-Forwarded-Host": "localhost"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.get("/api/config", headers=headers).status_code, 403)

    def test_local_setup_works_too(self):
        self.assertEqual(self.client.post("/api/auth/setup", json={"password": "a-long-password"}).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/status").json()["auth_required"], True)


if __name__ == "__main__":
    unittest.main()
