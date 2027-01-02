"""多网盘解耦端到端测试：验证非数字字符串目录 ID、自定义链接提取、去重、整理、Worker 与浏览目录。"""
from __future__ import annotations

import json
import re
import time
import unittest

from reelay.core.config import normalize_config
from reelay.core.contracts import ParsedResource, TaskState
from reelay.core.pipeline import Pipeline
from reelay.core.registry import discover
from reelay.core.store.base import _dump_ctx
from reelay.core.worker import Worker
from reelay.providers.storage.selection import ShareStorage

from tests.fakes import PipelineCase, WebCase, message, ingest


class StringIdDrive:
    """使用非数字字符串 ID（如 Google Drive / 夸克网盘）的内存网盘。"""

    def __init__(self, root_id: str) -> None:
        self._seq = 0
        self.items: dict[str, dict] = {
            root_id: {"id": root_id, "name": "root", "is_dir": True, "parent_id": "", "size": None, "sha1": None},
        }

    def _new_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:04x}"

    def add_file(self, parent_id: str, name: str, size: int = 1024) -> dict:
        fid = self._new_id("file")
        item = {"id": fid, "name": name, "is_dir": False, "parent_id": parent_id, "size": size, "sha1": None}
        self.items[fid] = item
        return item

    def iterdir(self, cid: str) -> list[dict]:
        if cid not in self.items or not self.items[cid]["is_dir"]:
            raise FileNotFoundError(f"missing dir: {cid}")
        return [dict(item) for item in self.items.values() if item["parent_id"] == cid]

    def get_attr(self, fid: str) -> dict:
        return dict(self.items[fid])

    def mkdir(self, parent: str, name: str) -> str:
        did = self._new_id("dir")
        self.items[did] = {"id": did, "name": name, "is_dir": True, "parent_id": parent, "size": None, "sha1": None}
        return did

    def rename(self, fid: str, name: str) -> None:
        self.items[fid]["name"] = name

    def move(self, fid: str, cid: str) -> None:
        self.items[fid]["parent_id"] = cid

    def delete(self, ids: list[str]) -> None:
        for fid in ids:
            self.items.pop(fid, None)


class FakeCloudDriveStorage(ShareStorage):
    """第三方网盘 Provider 替身：非数字目录 ID、自定义链接提取、自定义探活与冷却键。"""

    name = "cloudx"
    display_name = "CloudX"
    root_dir_id = "root_folder"

    def __init__(self, root_id: str = "folder_media_root") -> None:
        self.drive = StringIdDrive(root_id)
        self.root_id = root_id
        self._cooldown: tuple[float, str] | None = None
        self._ready = True
        self.auth_probes = 0

    def ready(self) -> bool:
        return self._ready

    @staticmethod
    def validate_dir_id(cid: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", cid):
            raise ValueError("CloudX 目录 ID 必须是 3-64 位字母数字或下划线")
        return cid

    @staticmethod
    def extract_links(text: str, urls: list[str]) -> dict | None:
        for item in [*urls, text]:
            match = re.search(r"https?://cloudx\.example/s/([A-Za-z0-9_-]+)", item or "")
            if match:
                return {"url": match.group(0), "code": match.group(1)}
        return None

    def connection_info(self, health: dict) -> dict:
        return {"configured": self._ready, "label": "CloudX 网盘", "health_key": "cloudx_auth"}

    def cooldown(self) -> tuple[float, str] | None:
        if self._cooldown and self._cooldown[0] > time.time():
            return self._cooldown
        return None

    def sync_cooldown(self, saved: dict | None) -> None:
        """采用库里记下的、比自己结束得晚的冷却（另一个进程触发的，或重启前没结束的）。"""
        until = float((saved or {}).get("until") or 0)
        if until > max(time.time(), self._cooldown[0] if self._cooldown else 0):
            self._cooldown = (until, str(saved.get("reason") or ""))

    async def probe_auth(self) -> dict:
        self.auth_probes += 1
        return {
            "pause_reason": None if self._ready else "CloudX 令牌失效",
            "resume": self._ready,
            "heartbeats": [("cloudx_auth", {"status": "active" if self._ready else "expired", "with_interval": True})],
        }

    def library(self) -> StringIdDrive:
        return self.drive

    def browse(self, cid: str, offset: int = 0, limit: int = 100) -> dict:
        dirs = [x for x in self.drive.iterdir(cid) if x["is_dir"]]
        return {"items": [{"id": x["id"], "name": x["name"], "pid": cid} for x in dirs],
                "cid": cid, "path": [{"id": cid, "name": self.drive.items[cid]["name"]}],
                "next_offset": None, "total_entries": len(dirs), "via": "api"}

    async def prepare(self, ctx) -> dict:
        stage = self.drive.mkdir(ctx.save_dir_cid, f".reelay-{ctx.task_id}")
        selection = await self.select(ctx, [
            {"id": "remote_1", "name": "Show.2026.S01E01.1080p.mkv", "size": 2048, "sha1": None, "is_dir": False},
        ])
        return {"to_cid": ctx.save_dir_cid, "staging_cid": stage, **selection}

    async def save(self, ctx) -> dict:
        manifest = ctx.ns("storage")["manifest"]
        landed = []
        for f in manifest["files"]:
            created = self.drive.add_file(manifest["staging_cid"], f["name"], f["size"])
            landed.append({**created, "id": created["id"]})
        return self._receipt(manifest, landed)

    async def reconcile(self, ctx) -> dict:
        manifest = ctx.ns("storage")["manifest"]
        actual = self.drive.iterdir(manifest["staging_cid"])
        return self._receipt(manifest, actual)

    async def abandon(self, ctx) -> None:
        manifest = ctx.ns("storage")["manifest"]
        self.drive.delete([manifest["staging_cid"]])


class TestMultiStorageDecoupling(PipelineCase):
    def test_dir_ids_are_checked_by_the_storage_that_uses_them(self):
        reg = discover()
        reg.add_provider("storage", FakeCloudDriveStorage())

        def check(config):
            reg.validate_config(normalize_config(config))

        # 非 p115 默认存储允许字符串目录 ID（格式由它自己的 validate_dir_id 决定）
        cfg = normalize_config({
            "save_dirs": {"剧集": "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs", "默认": "root_folder"},
            "defaults": {"storage": "cloudx", "save_to": "默认"},
        })
        self.assertEqual(cfg["save_dirs"]["剧集"], "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs")
        reg.validate_config(cfg)
        # 混用时：p115 来源指向的别名必须数字 CID，非 p115 来源指向的别名可用字符串 ID
        mixed = {
            "save_dirs": {"默认": "0", "云盘剧集": "folder_tv_abc"},
            "defaults": {"storage": "p115", "save_to": "默认"},
            "sources": [{"bot": "@cloudx_bot", "storage": "cloudx", "save_to": "云盘剧集"}],
        }
        check(mixed)
        # p115 使用非数字 CID 仍严格报错；来源指向别的存储的别名则按那个存储的规则
        with self.assertRaisesRegex(ValueError, "CID"):
            check({"save_dirs": {"默认": "folder_not_numeric"}, "defaults": {"storage": "p115", "save_to": "默认"}})
        with self.assertRaisesRegex(ValueError, "云盘剧集.*CloudX"):
            check({**mixed, "save_dirs": {"默认": "0", "云盘剧集": "bad id!"}})
        with self.assertRaisesRegex(ValueError, "默认.*CID"):  # 又有 p115 来源指向它：也要数字
            check({**mixed, "save_dirs": {"默认": "folder_x", "云盘剧集": "folder_tv_abc"}})
        # 含冒号的目录 ID 一律拒绝（防止污染去重前缀分隔符）；这是通用规则，读配置时就拒绝
        with self.assertRaisesRegex(ValueError, "冒号"):
            normalize_config({"save_dirs": {"默认": "bad:id"}, "defaults": {"storage": "cloudx", "save_to": "默认"}})

    def test_snapshot_omits_empty_links_and_dedup_handles_string_dir_ids(self):
        # 空 links 不写入 115 快照，保持向旧版回滚兼容
        ctx115 = message()
        ctx115.parsed = ParsedResource(is_media=True, title="旧片", share_code="abc")
        self.assertNotIn("links", _dump_ctx(ctx115)["parsed"])
        # 字符串目录 ID 的去重键写入与读取完整闭环
        ctx = message()
        ctx.parsed = ParsedResource(is_media=True, title="云盘剧", year=2026, media_type="tv", season=1, episodes=[1],
                                    links={"cloudx": {"code": "share_xyz", "url": "https://cloudx.example/s/share_xyz"}})
        self.assertTrue(ctx.parsed.has_link())
        self.assertEqual(ctx.parsed.link_code(), "cloudx:share_xyz")
        ctx.save_dir_cid = "folder_media_root"
        ctx.result = {"storage_verified": True}
        ctx.ns("storage")["provider"] = "cloudx"
        ctx.ns("storage")["identity"] = {
            "provider": "cloudx", "cid": "folder_media_root", "share_code": ctx.parsed.link_code(),
            "title": "云盘剧", "season": 1, "episodes": [1],
            "work": {"title": "云盘剧", "year": 2026, "tmdb": None},
        }
        self.store.save_task(ctx)
        self.store.finish_transfer(ctx)
        self.assertTrue(self.store.saved_share("cloudx:share_xyz", "folder_media_root", "cloudx"))
        self.assertEqual(
            sorted(self.store.stored_episode_owners({"title": "云盘剧", "year": 2026, "tmdb": None}, "folder_media_root", "cloudx")),
            [(1, 1)],
        )
        series = self.store.stored_series()
        self.assertEqual(len(series), 1)
        self.assertEqual((series[0]["name"], series[0]["season"], series[0]["episodes"]), ("云盘剧", 1, {1}))

    async def test_codes_a_custom_storage_extracts_stay_under_its_own_name(self):
        """第三方存储返回 share_code 等字段也不会填进 115 专用字段：去重键带存储名前缀，不会与 115 分享码撞上。"""
        class SharesWithCodes(FakeCloudDriveStorage):
            @staticmethod
            def extract_links(text, urls):
                return {"share_url": urls[0], "share_code": "abc", "receive_code": "pw"}

        reg = discover()
        reg.add_provider("storage", SharesWithCodes("folder_media_root"))
        cfg = normalize_config({
            "save_dirs": {"默认": "folder_media_root"},
            "defaults": {"storage": "cloudx", "save_to": "默认", "parser": "regex", "approval_mode": "manual"},
            "plugins": {"tmdb_enrich": {"enabled": False}, "share_probe": {"enabled": False}},
        })
        ctx = message("《星际旅人》(2026) S01E01 1080p https://cloudx.example/s/abc", urls=["https://cloudx.example/s/abc"])
        await ingest(Pipeline(reg, self.store, cfg), ctx)
        parsed = ctx.parsed
        self.assertEqual((parsed.share_code, parsed.receive_code, parsed.ed2k), (None, None, []))
        self.assertEqual(parsed.links["cloudx"]["share_code"], "abc")
        self.assertEqual(parsed.link_code(), "cloudx:abc")
        self.assertEqual(parsed.raw_fields["share_url"], "https://cloudx.example/s/abc")  # 通知里展示的原链接

    async def test_end_to_end_pipeline_organize_and_worker_with_string_id_storage(self):
        reg = discover()
        storage = FakeCloudDriveStorage("folder_media_root")
        reg.add_provider("storage", storage)
        cfg = normalize_config({
            "save_dirs": {"默认": "folder_media_root"},
            "defaults": {"storage": "cloudx", "save_to": "默认", "parser": "regex", "approval_mode": "auto"},
            "plugins": {"tmdb_enrich": {"enabled": False}, "share_probe": {"enabled": False},
                        "organizer": {"layout": "none"}},
        })
        pipeline = Pipeline(reg, self.store, cfg)
        ctx = message("《星际旅人》(2026) S01E01 1080p https://cloudx.example/s/cx_ep01",
                      urls=["https://cloudx.example/s/cx_ep01"])
        await ingest(pipeline, ctx)
        self.assertEqual(ctx.state, TaskState.QUEUED)
        self.assertEqual(ctx.parsed.link_code(), "cloudx:cx_ep01")

        await pipeline.execute_save(ctx)
        self.assertEqual(ctx.state, TaskState.DONE)
        # 整理已在字符串 ID 网盘上建目录、移动重命名并清除了空暂存目录
        names = [item["name"] for item in storage.drive.items.values() if not item["is_dir"]]
        self.assertEqual(names, ["星际旅人 - S01E01 - 第 1 集 - 1080p.mkv"])
        self.assertFalse(any(item["name"].startswith(".reelay-") for item in storage.drive.items.values()))

        # Worker 探活与风控冷却使用 CloudX 自己的键与文案
        worker = Worker(pipeline, self.store)
        await worker.check_auth()
        self.assertEqual(storage.auth_probes, 1)
        self.assertIn("cloudx_auth", self.store.health_status())
        storage._cooldown = (time.time() + 600, "rate limited")  # 这个进程触发了风控
        worker.check_cooldown()
        self.assertIn("CloudX 触发风控", self.store.active_alerts()[0]["text"])
        self.assertEqual(self.store.active_alerts()[0]["key"], "cloudx_cooldown")
        self.assertIsNotNone(self.store.state_get("kernel", "cloudx_cooldown"))
        # 冷却到点：Provider 与库里的记录都已结束（库里的记录不删，只是过了时间）
        storage._cooldown = None
        self.store.state_set("kernel", "cloudx_cooldown", {"until": time.time() - 1, "reason": "rate limited"})
        worker.check_cooldown()
        recovered = [json.loads(r[0])["text"] for r in self.store._conn.execute(
            "SELECT snapshot FROM outbox WHERE event='recovered'")]
        self.assertEqual(recovered[-1], "✅ CloudX 风控冷却结束，转存与整理继续执行")


class TestMultiStorageWebBrowse(WebCase):
    def test_storage_dirs_supports_string_cid_for_custom_provider(self):
        from reelay.core import runtime
        from reelay.core.config import write_config
        seen = []

        class Recording(FakeCloudDriveStorage):
            def browse(self, cid, offset=0, limit=100):
                # 线程里在这次请求的作用域内：配置是重新加载后的，内核服务（代理、限流、冷却等）也可用
                seen.append((runtime.get_config()["defaults"]["storage"], runtime.services() is services))
                return super().browse(cid, offset, limit)

        storage = Recording("root_folder")
        storage.drive.mkdir("root_folder", "剧集")
        services = self.app.state.pipeline.services
        self.app.state.pipeline.reg.add_provider("storage", storage)
        # 另一个进程（Worker 或另一个页面）保存了新的默认存储：浏览前先按文件重新加载，不用这个进程内存里的旧配置
        write_config(self.config_path, {"save_dirs": {"默认": "root_folder"},
                                        "defaults": {"storage": "cloudx", "save_to": "默认"}})
        resp = self.client.get("/api/storage/dirs")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["cid"], "root_folder")
        self.assertEqual([item["name"] for item in body["items"]], ["剧集"])
        self.assertEqual(seen, [("cloudx", True)])
        # 非法格式由该 storage 的 validate_dir_id 返回 422
        self.assertEqual(self.client.get("/api/storage/dirs?cid=!bad!").status_code, 422)
        # 总览连接状态自动切到当前默认存储
        conns = self.client.get("/api/dashboard").json()["connections"]
        self.assertIn("cloudx", conns)
        self.assertEqual(conns["cloudx"]["label"], "CloudX 网盘")
        self.assertTrue(conns["cloudx"]["configured"])


class TestProviderRoutes(unittest.TestCase):
    """存储 Provider 自带管理台接口：声明 web_router 即被挂载，管理服务不认识具体的网盘。"""

    def test_routes_declared_by_a_storage_are_mounted(self):
        from fastapi import APIRouter, FastAPI
        from starlette.testclient import TestClient

        from reelay.core.registry import Registry
        from reelay.web.app import mount_provider_routes

        class WithRoutes(FakeCloudDriveStorage):
            @staticmethod
            def web_router(service):
                api = APIRouter()

                @api.get("/api/cloudx/ping")
                async def ping():
                    return {"service": service}

                return api

        registry = Registry()
        registry.add_provider("storage", WithRoutes())
        registry.add_provider("storage", type("Plain", (), {"name": "plain"})())  # 没有 web_router 的存储
        app = FastAPI()
        mount_provider_routes(app, registry, "svc")
        self.assertEqual(TestClient(app).get("/api/cloudx/ping").json(), {"service": "svc"})

    def test_routes_outside_api_prefix_are_refused(self):
        """守卫中间件只拦截 /api/*，Provider 声明的非 /api/ 路径必须被拒绝，不能绕过登录鉴权。"""
        from fastapi import APIRouter, FastAPI

        from reelay.core.registry import Registry
        from reelay.web.app import mount_provider_routes

        class BadRoutes(FakeCloudDriveStorage):
            @staticmethod
            def web_router(service):
                api = APIRouter()

                @api.post("/cloudx/login")
                async def login():
                    return {"ok": True}

                return api

        registry = Registry()
        registry.add_provider("storage", BadRoutes())
        with self.assertRaisesRegex(ValueError, "/api/"):
            mount_provider_routes(FastAPI(), registry, "svc")

    def test_the_115_routes_come_from_its_provider(self):
        from reelay.providers.storage.auth115 import CredentialStore
        from reelay.providers.storage.p115 import P115Storage
        api = P115Storage(auth=CredentialStore(None)).web_router(type("Service", (), {"services": None})())
        paths = {route.path for route in api.routes}
        self.assertIn("/api/auth115/status", paths)
        self.assertIn("/api/auth115/cookie/qr", paths)

    def test_drive_entry_supports_integer_numeric_and_string_ids(self):
        from reelay.providers.storage.selection import drive_entry

        int_entry = drive_entry({"id": 1001, "name": "a.mkv", "is_dir": False, "size": 2048, "sha1": "abc", "parent_id": 10})
        self.assertEqual(int_entry, {"id": 1001, "name": "a.mkv", "is_dir": False, "size": 2048, "sha1": "abc", "parent_id": 10})
        self.assertIs(type(int_entry["id"]), int)
        self.assertIs(type(int_entry["parent_id"]), int)

        num_str_entry = drive_entry({"id": "2002", "name": "Season 01", "is_directory": True, "parent_id": "20"})
        self.assertEqual(num_str_entry, {"id": 2002, "name": "Season 01", "is_dir": True, "size": None, "sha1": None, "parent_id": 20})
        self.assertIs(type(num_str_entry["id"]), int)
        self.assertIs(type(num_str_entry["parent_id"]), int)

        str_entry = drive_entry({"id": "file_abc-01", "name": "ep1.mkv", "is_dir": False, "size": 512, "parent_id": "folder_root"})
        self.assertEqual(str_entry, {"id": "file_abc-01", "name": "ep1.mkv", "is_dir": False, "size": 512, "sha1": None, "parent_id": "folder_root"})
        self.assertIs(type(str_entry["id"]), str)
        self.assertIs(type(str_entry["parent_id"]), str)

        missing_parent = drive_entry({"id": "gdrive_xyz", "name": "root", "is_dir": True, "parent_id": None})
        self.assertEqual(missing_parent["id"], "gdrive_xyz")
        self.assertEqual(missing_parent["parent_id"], 0)


if __name__ == "__main__":
    unittest.main()
