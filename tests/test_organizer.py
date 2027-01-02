"""媒体库整理插件：选目录、二级分类、整理计划、命名模板。"""
from __future__ import annotations

import asyncio
import unittest

from reelay.core.config import normalize_config
from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage
from reelay.plugins.organizer import build_plan


class TestLibraryRouter(unittest.TestCase):
    def setUp(self):
        from reelay.core import runtime
        runtime.set_process_config({})
        from reelay.plugins.organizer import LibraryRouter
        self.router = LibraryRouter()

    def _ctx(self, **kw):
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="1", text="x"))
        ctx.parsed = ParsedResource(is_media=True, title="T", **kw)
        return ctx

    def test_unchanged_route_is_logged_once(self):
        # 等待同一集的其他任务时每轮都会重新路由
        from reelay.core import runtime
        runtime.set_process_config({"save_dirs": {"剧集": "1", "电影": "2"}})
        c = self._ctx(media_type="tv", origin_country=["CN"])
        for _ in range(3):
            asyncio.run(self.router.run(c))
        self.assertEqual(c.trail[0].split(" ", 2)[2], "二级分类命中「剧集/国产剧集」")
        self.assertEqual(len(c.trail), 1)
        c.parsed.media_type = "movie"
        asyncio.run(self.router.run(c))
        self.assertEqual((len(c.trail), c.save_dir_alias), (2, "电影"))

    def _layout(self, layout, **organizer):
        from reelay.core import runtime
        cfg = normalize_config({"save_dirs": {"剧集": "1", "电影": "2", "默认": "3"},
                                "plugins": {"organizer": {"layout": layout, **organizer}}})
        runtime.set_process_config(cfg)

    def _routed(self, current="默认", **kw):
        c = self._ctx(**kw)
        c.save_dir_alias = current
        asyncio.run(self.router.run(c))
        return c.save_dir_alias, c.meta["library"].get("relative_category")

    def test_media_type_layout(self):
        self._layout("media_type")
        # 文件夹名与保存目录别名相同：直接存进那个保存目录；不同：在原保存目录下建文件夹
        self.assertEqual(self._routed(media_type="tv", origin_country=["CN"]), ("剧集", ""))
        self.assertEqual(self._routed(media_type="movie"), ("电影", ""))
        self.assertEqual(self._routed(media_type="movie", genre_ids=[16]), ("默认", "动漫"))
        self.assertEqual(self._routed(media_type="anime"), ("默认", "动漫"))
        c = self._ctx(media_type="tv")
        asyncio.run(self.router.run(c))
        self.assertEqual(c.trail[-1].split(" ", 2)[2], "按媒体类型归入「剧集」")

    def test_media_type_layout_without_anime_folder(self):
        self._layout("media_type", type_dirs={"movie": "电影", "tv": "剧集", "anime": ""})
        self.assertEqual(self._routed(media_type="anime"), ("剧集", ""))
        self.assertEqual(self._routed(media_type="movie", genre_ids=[16]), ("电影", ""))

    def test_no_layout_keeps_the_save_directory(self):
        self._layout("none")
        c = self._ctx(media_type="tv", origin_country=["CN"])
        c.save_dir_alias = "默认"
        c.ns("library")["relative_category"] = "国产剧集"  # 改为不分类前算出的结果
        asyncio.run(self.router.run(c))
        self.assertEqual(c.save_dir_alias, "默认")
        self.assertNotIn("relative_category", c.meta["library"])
        self.assertEqual(self.router.preview(c), "默认")


class TestCategoryStrategy(unittest.TestCase):
    def test_shipped_category_file(self):
        from reelay.plugins.organizer.category import classify
        from reelay.plugins.organizer import categories
        rules = categories()
        for args, expected in (
            (("tv", [16], ["JP"]), "动漫/日本番剧"),
            (("anime", [16], ["CN"]), "动漫/国产动漫"),  # 动漫按剧集匹配
            (("tv", [99], ["CN"]), "其他/纪录影片"),  # 题材优先于地区：按文件顺序
            (("tv", [18], ["KR"]), "剧集/日韩剧集"),
            (("movie", [16], ["US"]), "动漫/动画电影"),
            (("movie", [18], ["US"]), "电影/欧美电影"),
            (("movie", [], []), "电影/欧美电影"),  # 没有条件的分类接住其余电影
            (("tv", [18], ["BR"]), "剧集/其他剧集"),  # 剧集的兜底
            (("tv", [], []), "剧集/其他剧集"),  # 缺少地区与题材信息时，带条件的分类都不命中
            (("", [18], ["CN"]), None),  # 识别不出媒体类型：不归入任何分类
        ):
            with self.subTest(args=args):
                self.assertEqual(classify(rules, *args), expected)

    def test_matching_follows_moviepilot(self):
        from reelay.plugins.organizer.category import classify
        # 按顺序取第一个命中的；没有条件的分类遇到即命中，后面的不再看
        rules = {"tv": {"剧集/全部": {}, "剧集/国产剧集": {"origin_country": "CN"}}}
        self.assertEqual(classify(rules, "tv", [], ["CN"]), "剧集/全部")
        # 同一分类内的条件都要满足；年份可写范围
        rules = {"movie": {"电影/老电影": {"release_year": "1900-1999", "origin_country": "cn"}, "电影/其他": {}}}
        self.assertEqual(classify(rules, "movie", [], ["CN"], 1994), "电影/老电影")
        self.assertEqual(classify(rules, "movie", [], ["US"], 1994), "电影/其他")
        self.assertEqual(classify(rules, "movie", [], ["CN"], None), "电影/其他")

    def test_category_without_match_uses_the_save_directory(self):
        from reelay.core import runtime
        from reelay.plugins.organizer import LibraryRouter
        runtime.set_process_config(normalize_config({"save_dirs": {"剧集": "1", "默认": "3"}}))
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="1", text="x"))
        ctx.parsed = ParsedResource(is_media=True, title="T", media_type="", origin_country=["CN"])
        ctx.save_dir_alias = "默认"
        asyncio.run(LibraryRouter().run(ctx))
        self.assertEqual((ctx.save_dir_alias, ctx.meta["library"].get("relative_category")), ("默认", None))
        self.assertEqual(ctx.trail[-1].split(" ", 2)[2], "无二级分类元数据，用根目录「默认」")

    def test_invalid_category_file_is_rejected(self):
        from reelay.plugins.organizer.category import validate_strategy
        for strategy in ({"music": {"音乐/全部": {}}}, {"tv": {"只有一级": {}}},
                         {"tv": {"剧集/英语": {"original_language": "en"}}}, {"tv": {"剧集/空": {"genre_ids": ","}}}):
            with self.subTest(strategy=strategy), self.assertRaises(ValueError):
                validate_strategy(strategy)


class TestOrganizerPlan(unittest.TestCase):
    def setUp(self):
        from reelay.core import runtime
        runtime.set_process_config({"plugins": {"organizer": {"naming": {
            "movie": "{{ title }} ({{ year }})/{{ title }} ({{ year }}) - {{ videoFormat }}{{ fileExt }}",
            "tv": "{{ title }} ({{ year }})/Season {{ season|pad2 }}/{{ title }} - {{ season_episode }}{{ fileExt }}",
        }}}})
        from reelay.plugins.organizer import Organizer
        self.org = Organizer()

    def test_tv_plan_naming(self):
        p = ParsedResource(is_media=True, media_type="tv", title="法医秦明", year=2026,
                           season=1, episodes=[1, 2])
        landed = [{"id": "a", "name": "01.mp4"}, {"id": "b", "name": "02.mkv"}]
        plan = build_plan(p, landed)
        self.assertEqual(plan[0]["target_dir"], "法医秦明 (2026)/Season 01")
        self.assertEqual(plan[0]["target_name"], "法医秦明 - S01E01.mp4")
        self.assertEqual(plan[1]["target_name"], "法医秦明 - S01E02.mkv")

    def test_tv_plan_uses_filename_episode_not_api_order(self):
        p = ParsedResource(is_media=True, media_type="tv", title="法医秦明", year=2026,
                           season=1, episodes=[1, 2])
        landed = [{"id": "b", "name": "S01E02.mkv"}, {"id": "a", "name": "S01E01.mp4"}]
        plan = build_plan(p, landed)
        mapping = {item["src_name"]: item["target_name"] for item in plan}
        self.assertEqual(mapping["S01E02.mkv"], "法医秦明 - S01E02.mkv")
        self.assertEqual(mapping["S01E01.mp4"], "法医秦明 - S01E01.mp4")

    def test_tv_plan_rejects_ambiguous_episode(self):
        p = ParsedResource(is_media=True, media_type="tv", title="法医秦明", year=2026,
                           season=1, episodes=[1])
        with self.assertRaises(ValueError):
            build_plan(p, [{"id": "a", "name": "unknown.mp4"}])

    def test_tv_run_marks_manual_when_filename_ambiguous(self):
        p = ParsedResource(is_media=True, media_type="tv", title="法医秦明", year=2026,
                           season=1, episodes=[1])
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="ambiguous", text="x"))
        ctx.parsed = p
        ctx.result = {"verified": True}
        ctx.ns("storage")["landed"] = [{"id": "a", "name": "unknown.mp4"}]
        self.assertTrue(asyncio.run(self.org.run(ctx)))
        self.assertFalse(ctx.result["verified"])
        self.assertIn("error", ctx.ns("organize"))

    def test_movie_plan_naming(self):
        p = ParsedResource(is_media=True, media_type="movie", title="流浪地球2",
                           year=2023, resolution="4K")
        plan = build_plan(p, [{"id": "a", "name": "movie.mp4"}])
        self.assertEqual(plan[0]["target_dir"], "流浪地球2 (2023)")
        self.assertIn("流浪地球2 (2023) - 2160p.mp4", plan[0]["target_name"])

    def test_validate_missing_fields(self):
        self.assertIsNotNone(self.org._validate(ParsedResource(is_media=True)))  # 缺标题
        self.assertIsNotNone(self.org._validate(
            ParsedResource(is_media=True, media_type="tv", title="X")))  # 剧集缺集数
        self.assertIsNone(self.org._validate(
            ParsedResource(is_media=True, media_type="movie", title="X")))  # 电影 OK


class TestDefaultNaming(unittest.TestCase):
    NAME = "[死刑将至].Death.is.Coming.2026.S01E25.2160p.WEB-DL.60Fps.HDRVivid.H265.10bit.AAC-GROUP.mp4"

    def setUp(self):
        from reelay.core import runtime
        runtime.set_process_config({})

    def test_file_info_matches_moviepilot_variables(self):
        from reelay.plugins.organizer.naming import file_info
        self.assertEqual(file_info(self.NAME), {
            "videoFormat": "2160p", "videoCodec": "H265 10bit", "audioCodec": "AAC", "resourceType": "WEB-DL",
            "effect": "HDR Vivid", "edition": "WEB-DL HDR Vivid", "releaseGroup": "GROUP", "part": ""})
        self.assertEqual(file_info("Movie.2023.Part.2.1080p.WEB-DL.mkv")["part"], "PART2")
        self.assertEqual(file_info("Movie.2023.1080p.WEB-DL.mkv")["releaseGroup"], "")  # WEB-DL 不是发布组
        self.assertEqual(file_info("S01E01.mkv", "4K")["videoFormat"], "2160p")
        self.assertEqual(file_info("S01E01.mkv")["videoCodec"], "")

    def test_all_moviepilot_variables_render(self):
        from reelay.core import runtime
        from reelay.plugins.organizer.naming import ALLOWED_VARIABLES
        keys = sorted(ALLOWED_VARIABLES)
        template = ";".join(f"{{{{{key}}}}}" for key in keys) + "/x{{fileExt}}"
        runtime.set_process_config({"plugins": {"organizer": {"naming": {"tv": template}}}})
        p = ParsedResource(is_media=True, media_type="tv", title="死刑将至", year=2026, season=1, episodes=[25],
                           raw_fields={"tmdbid": 42})
        rendered = build_plan(p, [{"id": "a", "name": self.NAME}])[0]["target_dir"].split(";")
        values = dict(zip(keys, rendered, strict=True))
        self.assertEqual({k: values[k] for k in ("name", "en_name", "tmdbid", "season", "episode", "season_episode", "fileExt")},
                         {"name": "死刑将至", "en_name": "Death is Coming", "tmdbid": "42", "season": "1", "episode": "25",
                          "season_episode": "S01E25", "fileExt": ".mp4"})
        self.assertEqual(values["en_title"], "")

    def test_default_template_matches_release_names(self):
        p = ParsedResource(is_media=True, media_type="tv", title="死刑将至", season=1, episodes=[25])
        plan = build_plan(p, [{"id": "a", "name": self.NAME}])
        self.assertEqual(plan[0]["target_dir"], "死刑将至/Season 01")  # 缺年份时不留空括号
        p.year, p.raw_fields = 2026, {"tmdbid": 42}
        self.assertEqual(build_plan(p, [{"id": "a", "name": self.NAME}])[0]["target_dir"],
                         "死刑将至 (2026) [tmdbid=42]/Season 01")
        p.year, p.raw_fields = None, {}
        self.assertEqual(plan[0]["target_name"], "死刑将至 - S01E25 - 第 25 集 - 2160p H265 10bit AAC.mp4")
        p = ParsedResource(is_media=True, media_type="movie", title="流浪地球2", year=2023)
        plan = build_plan(p, [{"id": "a", "name": "The.Wandering.Earth.II.2023.1080p.BluRay.x264.DTS.mkv"}])
        self.assertEqual(plan[0]["target_dir"], "流浪地球2 (2023)")
        self.assertEqual(plan[0]["target_name"], "流浪地球2 (2023) - 1080p H264 DTS.mkv")

    def test_guess_from_file_names(self):
        from reelay.plugins.organizer import guess_from_names
        self.assertEqual(guess_from_names([self.NAME]),
                         {"title": "死刑将至", "year": 2026, "media_type": "tv", "season": 1, "episodes": [25]})
        self.assertEqual(guess_from_names(["[字幕组] 某番 S01E03.mkv"])["title"], "某番")
        self.assertEqual(guess_from_names(["【某字幕组】进击的巨人 第02集.mp4"])["title"], "进击的巨人")
        self.assertEqual(guess_from_names(["The.Wandering.Earth.II.2023.1080p.mkv"])["media_type"], "movie")

    def test_parse_names_uses_tmdb_like_the_real_pipeline(self):
        from unittest.mock import patch
        from reelay.core import tmdb
        from reelay.plugins.organizer import Organizer
        movie = {"id": 842675, "title": "The Wandering Earth II", "release_date": "2023-01-22"}

        def best_match(kind, query, year, *, language, timeout):
            if query == "死刑将至":
                return {"id": 326382, "name": "死刑将至", "first_air_date": "2026-01-01", "_kind": kind}, []
            if query == "The Wandering Earth II" and kind == "movie" and language == "en-US":
                return {**movie, "_kind": kind}, []  # 按中文搜到的是译名，只有英文结果能比上
            return None, []

        def search(kind, query, year, *, language, timeout):
            return [{**movie, "title": "流浪地球2"}] if kind == "movie" else []

        parse = Organizer().parse_names
        with patch.object(tmdb, "api_key", return_value="k"), patch.object(tmdb, "best_match", best_match), \
                patch.object(tmdb, "search", search):
            tv = asyncio.run(parse({"names": [self.NAME]}))
            self.assertEqual((tv["title"], tv["tmdbid"], tv["tmdb"], tv["episodes"]), ("死刑将至", 326382, "matched", [25]))
            film = asyncio.run(parse({"names": ["The.Wandering.Earth.II.2023.1080p.BluRay.x264.mkv"]}))
            self.assertEqual((film["title"], film["year"], film["tmdbid"], film["media_type"]),
                             ("流浪地球2", 2023, 842675, "movie"))
            self.assertEqual(asyncio.run(parse({"names": ["Unknown.Show.S01E01.mkv"]}))["tmdb"], "unmatched")
        with patch.object(tmdb, "api_key", return_value=None):
            self.assertEqual(asyncio.run(parse({"names": [self.NAME]}))["tmdb"], "unconfigured")
        with patch.object(tmdb, "api_key", return_value="k"), \
                patch.object(tmdb, "best_match", side_effect=TimeoutError):
            failed = asyncio.run(parse({"names": [self.NAME]}))
            self.assertEqual((failed["title"], failed["tmdb"]), ("死刑将至", "failed"))  # 查询失败仍给出文件名猜测


class FakeDrive:
    """整理用的网盘接口替身：与 115 一样，建目录与改名时去掉名称首尾空格与末尾的点。"""

    def __init__(self):
        self.items: dict[int, dict] = {}
        self.deleted: list[int] = []
        self.lose_delete_response = False  # 删除生效了，但响应丢了（抛出异常）
        self._next = 1000

    def add(self, parent: int, name: str, *, size: int = 1, is_dir: bool = False, file_id: int | None = None) -> int:
        file_id = file_id or self._new_id()
        self.items[file_id] = {"id": file_id, "name": name, "parent_id": parent, "size": size, "is_dir": is_dir}
        return file_id

    def _new_id(self) -> int:
        self._next += 1
        return self._next

    @staticmethod
    def _stored(name: str) -> str:
        return name.strip().rstrip(". ")

    def iterdir(self, cid):
        return [dict(item) for item in self.items.values() if item["parent_id"] == cid]

    def mkdir(self, parent, name):
        return self.add(parent, self._stored(name), is_dir=True)

    def get_attr(self, file_id):
        return dict(self.items[file_id])

    def rename(self, file_id, name):
        self.items[file_id]["name"] = self._stored(name)

    def move(self, file_id, cid):
        self.items[file_id]["parent_id"] = cid

    def delete(self, ids):
        for file_id in ids:
            self.items.pop(file_id, None)
            self.deleted.append(file_id)
        if self.lose_delete_response:
            self.lose_delete_response = False
            raise TimeoutError("删除的响应丢了")


class TestOrganizeOnDrive(unittest.IsolatedAsyncioTestCase):
    """在网盘上整理：同一位置只按命名模板精确认定；名称与网盘实际存下的一致；删除决定记在任务里。"""

    FLAT = "{{title}}{% if year %} ({{year}}){% endif %}{% if videoFormat %} {{videoFormat}}{% endif %}{{fileExt}}"
    STAGE = 50

    def setUp(self):
        import tempfile
        from pathlib import Path
        from reelay.core.store import Store
        from tests.fakes import fast_store_pragmas
        self.enterContext(fast_store_pragmas())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "t.db")
        self.addCleanup(self.store.close)
        self.drive = FakeDrive()
        self.drive.add(0, ".reelay-task", is_dir=True, file_id=self.STAGE)

    async def organize(self, ctx, *, movie=FLAT, conflict="manual"):
        import types
        from reelay.core import runtime
        from reelay.core.registry import Registry
        from reelay.plugins.organizer import Organizer
        registry = Registry()
        registry.add_provider("storage", types.SimpleNamespace(name="fake", library=lambda: self.drive))
        cfg = normalize_config({"save_dirs": {"默认": "0"}, "defaults": {"storage": "fake"}, "plugins": {"organizer": {
            "conflict": conflict, "naming": {"movie": movie, "tv": "{{title}}/{{season_episode}}{{fileExt}}"}}}})
        with runtime.scope(cfg, runtime.Services(self.store, lambda: [], registry)):
            await Organizer().run(ctx)
        return ctx.ns("organize")

    def deleted_files(self) -> list[int]:
        return [file_id for file_id in self.drive.deleted if file_id != self.STAGE]  # 不算清理掉的空暂存目录

    def movie(self, title: str, year: int | None, name: str, size: int = 10) -> PipelineContext:
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id=name, text="x"))
        ctx.parsed = ParsedResource(is_media=True, media_type="movie", title=title, year=year)
        ctx.save_dir_cid, ctx.result = 0, {"verified": True}
        file_id = self.drive.add(self.STAGE, name, size=size)
        ctx.ns("storage").update(landed=[{"id": file_id, "name": name, "size": size}],
                                 manifest={"staging_cid": self.STAGE})
        self.store.save_task(ctx)
        return ctx

    async def test_only_the_same_planned_slot_conflicts_never_a_title_prefix(self):
        aliens = self.drive.add(0, "Aliens (1986) 720p.mkv")
        older = self.drive.add(0, "Alien (1979) 1080p.mkv")  # 同一部电影的另一个版本：只差模板里的清晰度
        extra = self.drive.add(0, "Alien (1979) Director's Cut.mkv")  # 不是这个模板会生成的名字
        ctx = self.movie("Alien", 1979, "Alien.1979.2160p.BluRay.mkv")
        organize = await self.organize(ctx, conflict="upgrade")
        self.assertTrue(organize["applied"], organize.get("error"))
        self.assertEqual(organize["conflicts"], [
            {"target": "/Alien (1979) 2160p.mkv", "action": "upgrade", "existing_id": str(older)}])
        self.assertEqual(self.deleted_files(), [older])  # 洗版只换掉同一位置的旧版本
        self.assertIn(aliens, self.drive.items)  # 「Aliens」不因为以「Alien」开头就被当成同一部删掉
        self.assertIn(extra, self.drive.items)

    async def test_flat_template_without_year_keeps_other_titles(self):
        aliens = self.drive.add(0, "Aliens 720p.mkv")
        ctx = self.movie("Alien", None, "Alien.2160p.mkv")
        organize = await self.organize(ctx, conflict="upgrade")
        self.assertTrue(organize["applied"], organize.get("error"))
        self.assertEqual((organize["conflicts"], self.deleted_files()), ([], []))
        self.assertIn(aliens, self.drive.items)

    async def test_names_are_planned_the_way_the_drive_stores_them(self):
        ctx = self.movie("Alien.", 1979, "Alien.1979.mkv")
        organize = await self.organize(ctx, movie="{{title}}/{{title}} {{year}}{{fileExt}}")
        self.assertEqual((organize["plan"][0]["target_dir"], organize["plan"][0]["target_name"]),
                         ("Alien", "Alien. 1979.mkv"))
        self.assertTrue(organize["applied"], organize.get("error"))  # 读回核验对得上，不会每次都转人工
        folder = next(item for item in self.drive.items.values() if item["is_dir"] and item["name"] == "Alien")
        self.assertEqual(self.drive.items[ctx.ns("storage")["landed"][0]["id"]]["parent_id"], folder["id"])

    def test_rendered_segments_drop_trailing_dots_and_spaces(self):
        from reelay.plugins.organizer.naming import render_path
        self.assertEqual(render_path("{{title}} /Season 1 /{{title}}", {"title": "Alien."}), "Alien/Season 1/Alien")
        self.assertEqual(render_path("{{title}}//x.mkv", {"title": "A"}), "A/x.mkv")  # 空变量留下的空段合并掉
        for title in ("...", ".."):
            with self.subTest(title=title), self.assertRaises(ValueError):
                render_path("{{title}}/x.mkv", {"title": title})

    def count_saves(self) -> list:
        """记下整理过程中落库的次数（删除前的检查点）。"""
        saves, save = [], self.store.save_task
        self.store.save_task = lambda ctx: saves.append(ctx.task_id) or save(ctx)
        self.addCleanup(setattr, self.store, "save_task", save)
        return saves

    async def test_skip_is_recorded_in_the_task_before_deleting_and_replayed_once(self):
        kept = self.drive.add(0, "Alien (1979) 2160p.mkv")
        ctx = self.movie("Alien", 1979, "Alien.1979.2160p.mkv")
        incoming = ctx.ns("storage")["landed"][0]["id"]
        self.drive.lose_delete_response = True  # 删掉了本次的文件，但响应丢了：这次整理算失败
        organize = await self.organize(ctx, conflict="skip")
        self.assertFalse(organize["applied"])
        # 重放用的是库里的任务（Worker 重新读出），不是这次内存里的 ctx
        ctx = self.store.get_task(ctx.task_id)
        saved = ctx.ns("organize")
        self.assertEqual(saved["skipped"], {str(incoming): {"kept": str(kept), "name": "Alien (1979) 2160p.mkv",
                                                             "parent": self.STAGE}})  # 删除之前已落库
        decided = {"target": "/Alien (1979) 2160p.mkv", "action": "skip", "existing_id": str(kept)}
        self.assertEqual(saved["conflicts"], [decided])  # 冲突记录与轨迹随删除决定一起落库
        self.assertIn("删除本次转存的「Alien.1979.2160p.mkv」，保留库里的「Alien (1979) 2160p.mkv」", ctx.trail[-1])
        organize = await self.organize(ctx, conflict="skip")  # 重放：只核对删除，不再整理这份文件
        self.assertTrue(organize["applied"], organize.get("error"))
        self.assertEqual(self.drive.deleted.count(incoming), 1)
        self.assertIn(kept, self.drive.items)
        self.assertEqual(organize["conflicts"], [decided])  # 重放后记录还在
        self.assertEqual(sum("保留库里的" in line for line in ctx.trail), 1)
        self.assertNotIn("skipped", organize)  # 整理完成后不留重放用的记录
        self.assertEqual(self.store.state_items("organizer"), {})  # 不再给每个文件写全局扩展状态

    async def test_upgrade_must_beat_every_old_version_of_the_slot(self):
        low = self.drive.add(0, "Alien (1979) 720p.mkv")
        high = self.drive.add(0, "Alien (1979) 2160p.mkv")
        ctx = self.movie("Alien", 1979, "Alien.1979.1080p.mkv")
        incoming = ctx.ns("storage")["landed"][0]["id"]
        organize = await self.organize(ctx, conflict="upgrade")
        self.assertTrue(organize["applied"], organize.get("error"))
        self.assertEqual(self.deleted_files(), [incoming])  # 比不过 2160p：不换掉 720p，保留库里的
        self.assertIn(low, self.drive.items)
        self.assertIn(high, self.drive.items)
        self.assertEqual([c["action"] for c in organize["conflicts"]], ["skip"])

    async def test_upgrade_replaces_every_worse_version_with_one_save(self):
        low = self.drive.add(0, "Alien (1979) 720p.mkv")
        mid = self.drive.add(0, "Alien (1979) 1080p.mkv")
        ctx = self.movie("Alien", 1979, "Alien.1979.2160p.mkv")
        saves = self.count_saves()
        organize = await self.organize(ctx, conflict="upgrade")
        self.assertTrue(organize["applied"], organize.get("error"))
        self.assertEqual(sorted(self.deleted_files()), sorted([low, mid]))
        self.assertEqual(sorted((c["action"], c["existing_id"]) for c in organize["conflicts"]),
                         sorted([("upgrade", str(low)), ("upgrade", str(mid))]))
        self.assertEqual(len(saves), 1)  # 删除前落库一次，不重复保存
        self.assertTrue(any(line.endswith("删除库里的「Alien (1979) 1080p.mkv」、「Alien (1979) 720p.mkv」")
                            for line in ctx.trail))

    async def test_replace_removes_the_file_shown_in_the_conflict_with_one_save(self):
        shown = self.drive.add(0, "Alien (1979) 2160p.mkv")
        ctx = self.movie("Alien", 1979, "Alien.1979.2160p.mkv")
        ctx.ns("organize")["resolve"] = "replace"
        saves = self.count_saves()
        organize = await self.organize(ctx)
        self.assertTrue(organize["applied"], organize.get("error"))
        self.assertEqual(self.deleted_files(), [shown])
        self.assertEqual(organize["conflicts"], [
            {"target": "/Alien (1979) 2160p.mkv", "action": "replace", "existing_id": str(shown)}])
        self.assertEqual(len(saves), 1)

    async def test_parts_extras_and_free_form_suffixes_are_never_replaced(self):
        """洗版只换同一位置的旧版本：同名电影的 CD2、预告与「-Extended」这类后缀都不是同一位置。"""
        movie = "{{title}} ({{year}}){% if part %}-{{part}}{% endif %}{% if releaseGroup %}-{{releaseGroup}}{% endif %}{{fileExt}}"
        kept = [self.drive.add(0, name) for name in ("Titanic (1997)-CD2.mkv", "Titanic (1997)-Trailer.mkv",
                                                     "Titanic (1997)-Extended.mkv")]
        ctx = self.movie("Titanic", 1997, "Titanic.1997.2160p.mkv")
        organize = await self.organize(ctx, movie=movie, conflict="upgrade")
        self.assertTrue(organize["applied"], organize.get("error"))
        self.assertEqual((self.deleted_files(), organize["conflicts"]), ([], []))
        self.assertTrue(all(file_id in self.drive.items for file_id in kept))

    def test_versions_are_read_only_after_the_title(self):
        from reelay.core import runtime
        from reelay.plugins.organizer import _file_values, _same_slot
        from reelay.plugins.organizer.settings import DEFAULT_NAMING
        runtime.set_process_config({})

        def same(p, ours, existing, template=DEFAULT_NAMING["movie"]):
            return _same_slot(template, _file_values(p, ours, {}), {"name": existing, "is_dir": False})

        opus = ParsedResource(is_media=True, media_type="movie", title="Opus", year=2025)
        # 片名「Opus」不是音轨：版本信息只从片名之后读取
        self.assertTrue(same(opus, "Opus.2025.2160p.WEB-DL.H265.mkv", "Opus (2025) - 1080p.mkv"))
        self.assertTrue(same(opus, "Opus.2025.2160p.mkv", "Opus (2025) - 1080p H264 AAC.mp4"))
        self.assertFalse(same(opus, "Opus.2025.2160p.mkv", "Opus Two (2025) - 1080p.mkv"))
        disc = ParsedResource(is_media=True, media_type="movie", title="X", year=2020, resolution="原盘")
        self.assertTrue(same(disc, "X.2020.mkv", "X (2020) - 原盘.mkv"))  # 不标准的清晰度写法读不出来，按本次的再试
        self.assertFalse(same(disc, "X.2020.mkv", "X (2020) - 蓝光原盘.mkv"))
        titanic = ParsedResource(is_media=True, media_type="movie", title="Titanic", year=1997)
        self.assertFalse(same(titanic, "Titanic.1997.1080p.mkv", "Titanic (1997)-CD2 - 1080p.mkv"))
        self.assertFalse(same(titanic, "Titanic.1997.1080p.mkv", "Titanic (1997) - 1080p Sample.mkv"))
        # 分段影片：同一段的不同清晰度是同一位置，别的段不是
        self.assertTrue(same(titanic, "Titanic.1997.CD1.2160p.mkv", "Titanic (1997)-CD1 - 1080p.mkv"))
        self.assertFalse(same(titanic, "Titanic.1997.CD1.2160p.mkv", "Titanic (1997)-CD2 - 1080p.mkv"))
        self.assertFalse(same(titanic, "Titanic.1997.CD1.2160p.mkv", "Titanic (1997)-CD1-CD2 - 1080p.mkv"))
        show = ParsedResource(is_media=True, media_type="tv", title="剧", season=1, episodes=[2])
        self.assertTrue(same(show, "Show.S01E02.2160p.mkv", "剧 - S01E02 - 第 2 集 - 1080p H264.mkv",
                             DEFAULT_NAMING["tv"]))
        self.assertFalse(same(show, "Show.S01E02.2160p.mkv", "剧 - S01E12 - 第 12 集 - 1080p H264.mkv",
                              DEFAULT_NAMING["tv"]))


class CountingBatchDrive(FakeDrive):
    """带批量 move_many 与方法调用计数的网盘替身，用于统计 50 集合集整理请求数与故障恢复测试。"""

    def __init__(self, *, support_move_many: bool = True):
        super().__init__()
        self.counts: dict[str, int] = {
            "iterdir": 0, "get_attr": 0, "mkdir": 0, "rename": 0, "move": 0, "move_many": 0, "delete": 0,
        }
        self.move_many_calls: list[tuple[list[int], int]] = []
        self.on_move_many = None
        if not support_move_many:
            # 模拟未实现 move_many 的第三方存储 Drive
            self.__dict__["__no_move_many__"] = True

    def __getattribute__(self, name):
        if name == "move_many" and super().__getattribute__("__dict__").get("__no_move_many__"):
            raise AttributeError("move_many")
        return super().__getattribute__(name)

    def iterdir(self, cid):
        self.counts["iterdir"] += 1
        if cid not in self.items and cid != 0:
            raise FileNotFoundError(f"目录不存在：{cid}")
        return super().iterdir(cid)

    def mkdir(self, parent, name):
        self.counts["mkdir"] += 1
        return super().mkdir(parent, name)

    def get_attr(self, file_id):
        self.counts["get_attr"] += 1
        if file_id not in self.items:
            raise FileNotFoundError(f"文件不存在：{file_id}")
        return super().get_attr(file_id)

    def rename(self, file_id, name):
        self.counts["rename"] += 1
        return super().rename(file_id, name)

    def move(self, file_id, cid):
        self.counts["move"] += 1
        if cid not in self.items and cid != 0:
            raise FileNotFoundError(f"目标目录不存在：{cid}")
        return super().move(file_id, cid)

    def move_many(self, fids, cid):
        self.counts["move_many"] += 1
        batch = list(fids)
        self.move_many_calls.append((batch, cid))
        if self.on_move_many:
            self.on_move_many(batch, cid)
        if cid not in self.items and cid != 0:
            raise FileNotFoundError(f"目标目录不存在：{cid}")
        for fid in batch:
            self.items[fid]["parent_id"] = cid

    def delete(self, ids):
        self.counts["delete"] += 1
        return super().delete(ids)

    @property
    def total_calls(self) -> int:
        return sum(self.counts.values())


class TestBatchOrganizeAndVerification(unittest.IsolatedAsyncioTestCase):
    """批量移动、前置暂存目录预取与后置单次列目录核验：请求数与故障幂等恢复验证。"""

    STAGE = 50

    def setUp(self):
        import tempfile
        from pathlib import Path
        from reelay.core.store import Store
        from tests.fakes import fast_store_pragmas
        self.enterContext(fast_store_pragmas())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "t.db")
        self.addCleanup(self.store.close)

    def _tv_ctx(self, drive: CountingBatchDrive, count: int, *, src_template: str = "Show.S01E{ep:02d}.mkv") -> PipelineContext:
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id=f"batch-{count}", text="x"))
        ctx.parsed = ParsedResource(
            is_media=True, media_type="tv", title="长篇剧", year=2026, season=1, episodes=list(range(1, count + 1)),
        )
        ctx.save_dir_cid, ctx.result = 0, {"verified": True}
        landed = []
        manifest_files = []
        for ep in range(1, count + 1):
            name = src_template.format(ep=ep)
            fid = drive.add(self.STAGE, name, size=1000 + ep)
            landed.append({"id": fid, "name": name, "size": 1000 + ep})
            manifest_files.append({"id": str(fid), "name": name, "size": 1000 + ep, "season": 1, "episode": ep})
        ctx.ns("storage").update(
            landed=landed,
            manifest={"staging_cid": self.STAGE, "files": manifest_files, "pairs": [[1, ep] for ep in range(1, count + 1)]},
        )
        self.store.save_task(ctx)
        return ctx

    async def _run_organize(self, drive: CountingBatchDrive, ctx: PipelineContext, *,
                            tv_template: str = "{{title}}/Season {{season|pad2}}/{{title}} - {{season_episode}}{{fileExt}}",
                            conflict: str = "manual") -> dict:
        import types
        from reelay.core import runtime
        from reelay.core.registry import Registry
        from reelay.plugins.organizer import Organizer
        registry = Registry()
        registry.add_provider("storage", types.SimpleNamespace(name="fake", library=lambda: drive))
        cfg = normalize_config({
            "save_dirs": {"默认": "0"},
            "defaults": {"storage": "fake"},
            "plugins": {"organizer": {"conflict": conflict, "naming": {"tv": tv_template}}},
        })
        with runtime.scope(cfg, runtime.Services(self.store, lambda: [], registry)):
            await Organizer().run(ctx)
        return ctx.ns("organize")

    async def test_50_episode_pack_request_count_with_and_without_renames(self):
        # 1) 50 集需改名：1 次 staging iterdir + 目录建/查 + 50 次 rename + 1 次 move_many + 1 次后置核验，get_attr=0
        drive = CountingBatchDrive()
        drive.add(0, ".reelay-50", is_dir=True, file_id=self.STAGE)
        show_dir = drive.add(0, "长篇剧", is_dir=True)
        season_dir = drive.add(show_dir, "Season 01", is_dir=True)
        ctx = self._tv_ctx(drive, 50)
        org = await self._run_organize(drive, ctx)
        self.assertTrue(org["applied"], org.get("error"))
        self.assertEqual(drive.counts["get_attr"], 0)
        self.assertEqual(drive.counts["rename"], 50)
        self.assertEqual(drive.counts["move_many"], 1)
        self.assertEqual(drive.counts["move"], 0)
        self.assertEqual(len(drive.move_many_calls[0][0]), 50)
        self.assertEqual(drive.move_many_calls[0][1], season_dir)
        # 含清理空暂存目录在内总请求 <= 60（旧版需 ~204 次）
        self.assertLessEqual(drive.total_calls, 60)
        self.assertEqual(len(drive.iterdir(season_dir)), 50)

        # 2) 50 集源名已符合目标名（无需改名，目标就在根目录）：仅 staging iterdir + target iterdir + move_many + 后置 iterdir + cleanup
        drive_nr = CountingBatchDrive()
        drive_nr.add(0, ".reelay-50-nr", is_dir=True, file_id=self.STAGE)
        ctx_nr = self._tv_ctx(drive_nr, 50, src_template="长篇剧 - S01E{ep:02d}.mkv")
        org_nr = await self._run_organize(drive_nr, ctx_nr, tv_template="{{title}} - {{season_episode}}{{fileExt}}")
        self.assertTrue(org_nr["applied"], org_nr.get("error"))
        self.assertEqual(drive_nr.counts["get_attr"], 0)
        self.assertEqual(drive_nr.counts["rename"], 0)
        self.assertEqual(drive_nr.counts["move_many"], 1)
        self.assertEqual(drive_nr.counts["move"], 0)
        # _apply_sync 本身仅 4 次（iterdir staging + iterdir target + move_many + 后置 iterdir target），加 cleanup 2 次共 6 次
        self.assertEqual(drive_nr.total_calls, 6)

    async def test_move_many_uncertain_failure_resumes_idempotently_via_readback(self):
        # 场景 A：move_many 实际已生效但响应超时（结果不明）→ 续跑时 0 rename、0 move/move_many，读回核验通过
        drive = CountingBatchDrive()
        drive.add(0, ".reelay-uncertain", is_dir=True, file_id=self.STAGE)
        ctx = self._tv_ctx(drive, 5)
        tripped = [False]

        def timeout_after_effect(batch, cid):
            if not tripped[0]:
                tripped[0] = True
                for fid in batch:
                    drive.items[fid]["parent_id"] = cid
                raise TimeoutError("批量移动结果不明")

        drive.on_move_many = timeout_after_effect
        first = await self._run_organize(drive, ctx)
        self.assertFalse(first["applied"])
        self.assertIn("批量移动结果不明", first["error"])
        self.assertEqual(drive.counts["rename"], 5)
        self.assertEqual(drive.counts["move_many"], 1)

        # 续跑：重置计数，验证不再重发 rename 或 move_many，直接回退 get_attr + 后置单次 iterdir 完成
        for k in drive.counts:
            drive.counts[k] = 0
        drive.on_move_many = None
        second = await self._run_organize(drive, ctx)
        self.assertTrue(second["applied"], second.get("error"))
        self.assertEqual(drive.counts["rename"], 0)
        self.assertEqual(drive.counts["move_many"], 0)
        self.assertEqual(drive.counts["move"], 0)
        self.assertEqual(drive.counts["get_attr"], 5)  # 暂存目录已空，回退 5 次 get_attr 确认位置

    async def test_move_many_target_missing_rebuilds_directory_without_re_renaming(self):
        drive = CountingBatchDrive()
        drive.add(0, ".reelay-missing", is_dir=True, file_id=self.STAGE)
        ctx = self._tv_ctx(drive, 4)
        deleted_once = [False]

        def disappear_before_move(batch, cid):
            if not deleted_once[0]:
                deleted_once[0] = True
                drive.items.pop(cid, None)

        drive.on_move_many = disappear_before_move
        org = await self._run_organize(drive, ctx)
        self.assertTrue(org["applied"], org.get("error"))
        # 4 个文件在首次尝试时已完成 rename，目录重建重试时绝不重复 rename
        self.assertEqual(drive.counts["rename"], 4)
        self.assertEqual(drive.counts["move_many"], 2)  # 首次遇 FileNotFoundError，重建后第二次成功
        self.assertTrue(any("重新建目录" in line for line in ctx.trail))

    async def test_fallback_to_single_move_for_third_party_drive_without_move_many(self):
        drive = CountingBatchDrive(support_move_many=False)
        drive.add(0, ".reelay-fallback", is_dir=True, file_id=self.STAGE)
        ctx = self._tv_ctx(drive, 4)
        org = await self._run_organize(drive, ctx)
        self.assertTrue(org["applied"], org.get("error"))
        self.assertEqual(drive.counts["move"], 4)
        self.assertEqual(drive.counts["move_many"], 0)
        self.assertEqual(drive.counts["get_attr"], 0)  # 前置预取与后置批量核验仍生效

    async def test_skipped_files_are_excluded_from_batch_move_many(self):
        drive = CountingBatchDrive()
        drive.add(0, ".reelay-skip-mix", is_dir=True, file_id=self.STAGE)
        show_dir = drive.add(0, "长篇剧", is_dir=True)
        season_dir = drive.add(show_dir, "Season 01", is_dir=True)
        existing_e2 = drive.add(season_dir, "长篇剧 - S01E02.mkv", size=9999)
        ctx = self._tv_ctx(drive, 4)
        skipped_src_id = ctx.ns("storage")["landed"][1]["id"]
        org = await self._run_organize(drive, ctx, conflict="skip")
        self.assertTrue(org["applied"], org.get("error"))
        self.assertEqual(drive.counts["move_many"], 1)
        moved_ids = drive.move_many_calls[0][0]
        self.assertEqual(len(moved_ids), 3)
        self.assertNotIn(skipped_src_id, moved_ids)
        self.assertIn(existing_e2, drive.items)
        self.assertNotIn(skipped_src_id, drive.items)

    async def test_same_filename_across_seasons_flushes_before_rename_collision(self):
        # 多季共用同一暂存目录，且两季模板产出相同文件名 "01.mkv"：移动前自动刷出前一批，避免同目录 rename 碰撞
        drive = CountingBatchDrive()
        drive.add(0, ".reelay-multi-season", is_dir=True, file_id=self.STAGE)
        ctx = PipelineContext(raw=RawMessage(source="@b", msg_id="ms-1", text="x"))
        ctx.parsed = ParsedResource(is_media=True, media_type="tv", title="跨季剧", year=2026, season=None, episodes=[1])
        ctx.save_dir_cid, ctx.result = 0, {"verified": True}
        f1 = drive.add(self.STAGE, "Show.S01E01.mkv", size=100)
        f2 = drive.add(self.STAGE, "Show.S02E01.mkv", size=200)
        ctx.ns("storage").update(
            landed=[{"id": f1, "name": "Show.S01E01.mkv", "size": 100}, {"id": f2, "name": "Show.S02E01.mkv", "size": 200}],
            manifest={"staging_cid": self.STAGE, "files": [
                {"id": str(f1), "name": "Show.S01E01.mkv", "size": 100, "season": 1, "episode": 1},
                {"id": str(f2), "name": "Show.S02E01.mkv", "size": 200, "season": 2, "episode": 1},
            ], "pairs": [[1, 1], [2, 1]]},
        )
        self.store.save_task(ctx)
        # 严格校验 rename 时同父目录下不得存在同名文件
        orig_rename = drive.rename

        def strict_rename(fid, name):
            parent = drive.items[fid]["parent_id"]
            if any(x["id"] != fid and x["parent_id"] == parent and x["name"] == name for x in drive.items.values()):
                raise RuntimeError(f"同目录重名冲突：{name}")
            return orig_rename(fid, name)

        drive.rename = strict_rename  # type: ignore[method-assign]
        org = await self._run_organize(drive, ctx, tv_template="{{title}}/Season {{season|pad2}}/{{episode|pad2}}{{fileExt}}")
        self.assertTrue(org["applied"], org.get("error"))
        self.assertEqual(drive.items[f1]["name"], "01.mkv")
        self.assertEqual(drive.items[f2]["name"], "01.mkv")
        self.assertNotEqual(drive.items[f1]["parent_id"], drive.items[f2]["parent_id"])


if __name__ == "__main__":
    unittest.main()
