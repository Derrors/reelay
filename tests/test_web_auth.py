"""管理接口的访问守卫：登录、会话、本机限制与跨站写请求。"""
from __future__ import annotations

import unittest
import time
from unittest.mock import patch

from reelay.core.contracts import ParsedResource, TaskState

from tests.fakes import LOCAL, SHARE, TestClient, WebCase, message


class TestWebAuthGuard(WebCase):
    SECRETS = {"web_password": "pw"}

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



class TestLocalOnlyAndCrossSite(WebCase):
    """没设登录密码时：只接受本机地址的 Host（挡住局域网访问与 DNS 重绑定），跨站写请求一律拒绝。"""

    def test_non_local_hosts_are_refused_until_a_password_is_set(self):
        for host in ("192.168.1.5:28080", "nas.example", "evil.example:28080"):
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
    SECRETS = {"web_password": "pw"}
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
    SECRETS = {"web_password": "pw"}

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

    def test_local_setup_works_too(self):
        self.assertEqual(self.client.post("/api/auth/setup", json={"password": "a-long-password"}).status_code, 200)
        self.assertEqual(self.client.get("/api/auth/status").json()["auth_required"], True)


if __name__ == "__main__":
    unittest.main()
