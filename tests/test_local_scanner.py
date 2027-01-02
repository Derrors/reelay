"""本地影视库扫描器与解析器测试：NFO/文件名解析、目录/BDMV/STRM 扫描、增量缓存与容错边界。"""
from __future__ import annotations

import copy
import errno
import os
import shutil
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from reelay.core import library
from reelay.core.contracts import Decision, NeedsManual, ParsedResource
from reelay.core.service.follow import aired_gaps
from reelay.plugins.episode_tracker import missing_episodes
from reelay.plugins.local_library import nfo, parser, scanner, settings
from reelay.providers.storage.selection import _select_video_items, describe_share

from tests._local_library_support import (
    LocalLibraryForceCase,
    LocalLibraryRootsCase,
    _episode_nfo,
    _movie_nfo,
    _tvshow_nfo,
    _write,
)
from tests.fakes import message


class TestNfoAndParser(unittest.TestCase):
    def test_nfo_reads_direct_tmdbid_not_actor_tmdbid_and_handles_bom_and_large_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write(Path(tmp) / "movie.nfo", _movie_nfo("大片", 434221, 2017, actors=800, height=2160), bom=True)
            self.assertGreater(p.stat().st_size, 60_000)  # 验证超过 60KB 仍能完整解析
            data, io_error = nfo.parse_nfo_checked(p)
            self.assertFalse(io_error)
            self.assertIsNotNone(data)
            self.assertEqual(data["tmdbid"], 434221)  # 不能错拿到 8800000 演员 ID
            self.assertEqual(data["year"], 2017)
            self.assertEqual(data["stream_rank"], 4)
            self.assertEqual(data["stream_codec"], "h265")

    def test_nfo_rejects_doctype_entity_and_oversized_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            xxe = _write(Path(tmp) / "xxe.nfo", '<!DOCTYPE foo [<!ENTITY xxe "boom">]><movie><tmdbid>1</tmdbid></movie>')
            self.assertEqual(nfo.parse_nfo_checked(xxe), (None, False))
            huge = _write(Path(tmp) / "huge.nfo", "<movie>" + ("a" * (nfo.MAX_NFO_BYTES + 10)) + "</movie>")
            self.assertEqual(nfo.parse_nfo_checked(huge), (None, False))

    def test_parser_multi_episode_specials_and_tmdb_tags(self):
        self.assertEqual(parser.episodes_from_filename("剧 - S01E01-E03.strm"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(parser.episodes_from_filename("剧 - S01E04E05.mkv"), [(1, 4), (1, 5)])
        self.assertEqual(parser.episodes_from_filename("剧 - S00E01.strm"), [(0, 1)])
        # #8: 画质/编码/声道后缀不能误展成连续集
        self.assertEqual(parser.episodes_from_filename("剧 - S01E01-4K.strm"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("剧 - S01E01-10bit.mkv"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("剧 - S01E01-5.1.mkv"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("剧 - S01E01-03.mkv"), [(1, 1), (1, 2), (1, 3)])
        # #17: 仅独立季目录名返回季号，带季号的片名目录不误判
        self.assertEqual(parser.season_from_dirname("Specials"), 0)
        self.assertEqual(parser.season_from_dirname("Season 0"), 0)
        self.assertEqual(parser.season_from_dirname("Season 2"), 2)
        self.assertEqual(parser.season_from_dirname("S01"), 1)
        self.assertIsNone(parser.season_from_dirname("A S01"))
        self.assertIsNone(parser.season_from_dirname("某剧 Season 1"))
        self.assertEqual(parser.extract_tmdbid("庆余年 (2019) {tmdbid=96162}"), 96162)
        self.assertEqual(parser.extract_tmdbid("庆余年 [tmdb-96162]"), 96162)

    def test_nfo_and_gap_helpers_bound_extreme_episode_numbers(self):
        # #9: NFO 误把日期写进集号或超大季号会被丢弃，下游缺集计算也有上界保护
        with tempfile.TemporaryDirectory() as tmp:
            bad = _write(
                Path(tmp) / "ep.nfo",
                "<episodedetails><season>9999</season><episode>20250101</episode></episodedetails>",
            )
            data, io_error = nfo.parse_nfo_checked(bad)
            self.assertFalse(io_error)
            self.assertIsNotNone(data)
            self.assertIsNone(data["season"])
            self.assertIsNone(data["episode"])
        self.assertEqual(aired_gaps([1, 20250101], None), [])
        self.assertEqual(missing_episodes({1, 20250101}, total=None, aired=None, from_first=False), [])
        self.assertEqual(library.gaps({1, 20250101}), [])


class TestScanner(unittest.TestCase):
    def test_mp_mixed_library_stray_tvshow_variety_specials_bdmv_and_incremental_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Media"
            # 1) 标准剧集 + Season 0 特别篇 + 本地海报
            show = root / "剧集/国产剧集/雀骨 (2026)"
            _write(show / "tvshow.nfo", _tvshow_nfo("雀骨", 295558, 2026, genres=("Drama", "History")), bom=True)
            _write(show / "poster.jpg", "fakejpg")
            _write(show / "Season 1/雀骨 - S01E01 - 第 1 集 - 2160p H265.strm", "https://example/1")
            _write(show / "Season 1/雀骨 - S01E02-E03 - 2160p H265.strm", "https://example/2")
            _write(show / "Specials/雀骨 - S00E01 - 番外.strm", "https://example/sp1")

            # 2) 综艺：文件名无 SxxExx，靠同名 NFO 提取季集
            var = root / "其他/综艺节目/哈哈哈哈哈 (2020)"
            _write(var / "tvshow.nfo", _tvshow_nfo("哈哈哈哈哈", 112732, 2020, genres=("Reality",)), bom=True)
            _write(var / "Season 2/21 - 第11期上：测试.strm", "https://example/v21")
            _write(var / "Season 2/21 - 第11期上：测试.nfo", _episode_nfo(2, 21), bom=True)

            # 3) 动漫混合目录：动画电影（含误残留 tvshow.nfo！）+ 日本番剧（文件名无分辨率，靠首集 NFO 补）
            amov = root / "动漫/动画电影/罗小黑战记 2 (2025)"
            _write(amov / "tvshow.nfo", _tvshow_nfo("错误残留", 1144107, 2025), bom=True)
            _write(amov / "罗小黑战记 2 (2025) - 2160p.strm", "https://example/m1")
            _write(amov / "罗小黑战记 2 (2025) - 2160p.nfo", _movie_nfo("罗小黑战记 2", 1144107, 2025, genres=("动画",)), bom=True)

            anime = root / "动漫/日本番剧/胆大党 (2024)"
            _write(anime / "tvshow.nfo", _tvshow_nfo("胆大党", 240411, 2024, genres=("Animation",)), bom=True)
            _write(anime / "Season 1/胆大党 - S01E05 - 第 5 集.strm", "https://example/a5")
            _write(anime / "Season 1/胆大党 - S01E05 - 第 5 集.nfo", _episode_nfo(1, 5, height=1080), bom=True)

            # 4) 多版本同目录电影
            mmov = root / "电影/欧美电影/鲸口脱险 (2026)"
            _write(mmov / "鲸口脱险 (2026) - 1080p H264.strm", "https://example/w1")
            _write(mmov / "鲸口脱险 (2026) - 1080p H264.nfo", _movie_nfo("鲸口脱险", 1255833, 2026, countries=("United States",)), bom=True)
            _write(mmov / "鲸口脱险 (2026) - 2160p H265.strm", "https://example/w2")
            _write(mmov / "鲸口脱险 (2026) - 2160p H265.nfo", _movie_nfo("鲸口脱险", 1255833, 2026, countries=("United States",)), bom=True)

            # 5) 蓝光原盘 BDMV
            bd = root / "电影/欧美电影/盗梦空间 (2010) {tmdbid=27205}"
            _write(bd / "BDMV/index.bdmv", "bdmv")
            _write(bd / "BDMV/STREAM/00001.m2ts", "stream")

            cfg = {**settings.DEFAULTS, "roots": [{"path": str(root), "type": "auto"}]}
            index, cache = scanner.scan_library(cfg)

            self.assertEqual(index["stats"]["tv_shows"], 3)
            self.assertEqual(index["stats"]["movies"], 3)
            by_title = {g["title"]: g for g in index["groups"]}
            # 雀骨：S01=[1,2,3], S00=[1] 严格隔离
            self.assertEqual(by_title["雀骨"]["seasons"], {"0": [1], "1": [1, 2, 3]})
            self.assertEqual(by_title["雀骨"]["origin_country"], ["CN"])
            self.assertTrue((by_title["雀骨"]["poster_path"] or "").startswith("/api/library/artwork/"))
            # 哈哈哈哈哈：从同名 NFO 拿到 S02E21
            self.assertEqual(by_title["哈哈哈哈哈"]["seasons"], {"2": [21]})
            # 罗小黑战记 2：残留 tvshow.nfo 仍准确识别为电影且带动画题材 16
            self.assertEqual(by_title["罗小黑战记 2"]["media_type"], "movie")
            self.assertIn(16, by_title["罗小黑战记 2"]["genre_ids"])
            # 胆大党：按目录归类为 anime + JP，并从单集 NFO streamdetails 补齐 1080p
            self.assertEqual(by_title["胆大党"]["media_type"], "anime")
            self.assertEqual(by_title["胆大党"]["origin_country"], ["JP"])
            self.assertEqual(by_title["胆大党"]["resolution"], "1080p")
            # 多版本电影合并取最高 2160p
            self.assertEqual(by_title["鲸口脱险"]["resolution"], "2160p")
            self.assertEqual(by_title["鲸口脱险"]["file_count"], 2)
            # BDMV 原盘不误扫 STREAM 里的散文件
            self.assertEqual(by_title["盗梦空间"]["tmdbid"], 27205)
            self.assertEqual(by_title["盗梦空间"]["storage_kind"], "video")

            # 二次扫描命中增量缓存
            index2, cache2 = scanner.scan_library(cfg, previous_cache=cache)
            self.assertGreaterEqual(index2["stats"]["dirs_cached"], 5)

            # 掉盘保护：根目录被清空或不存在时（非 force）保留旧索引并告警
            empty_root = Path(tmp) / "EmptyMedia"
            empty_root.mkdir()
            # 模拟 root 路径突然消失
            missing_cfg = {**settings.DEFAULTS, "roots": [{"path": str(root) + "_gone", "type": "auto"}]}
            # 将 cache2 的 roots 键改为相同路径模拟目录临时卸载
            prev_sim = {**cache2, "roots": {str(root) + "_gone": cache2["roots"][str(root)]}}
            index_preserved, _ = scanner.scan_library(missing_cfg, previous_cache=prev_sim, force=False)
            self.assertEqual(index_preserved["stats"]["works"], 6)
            self.assertTrue(any("已保留上次" in w for w in index_preserved["stats"]["warnings"]))

    def test_scanner_edge_cases_nested_nfo_errors_options_roots_and_tokens(self):
        # 覆盖审查发现 #11 #12 #13 #16 #17 #18 #19 #40 #42
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # #11: 嵌套清晰度子目录 + 原地修改 NFO 增量生效
            show = base / "lib/Show (2024)"
            _write(show / "tvshow.nfo", _tvshow_nfo("嵌套剧", 1001, 2024))
            _write(show / "Season 1/1080p/Show.S01E01.strm", "https://e/1")
            ep1_nfo = _write(show / "Season 1/1080p/Show.S01E01.nfo", _episode_nfo(1, 1, height=1080))
            poster = _write(show / "poster.jpg", "v1-poster")
            cfg = {**settings.DEFAULTS, "roots": [{"path": str(base / "lib"), "type": "auto"}]}
            idx1, cache1 = scanner.scan_library(cfg)
            self.assertEqual(idx1["series"][0]["episodes"], [1])
            self.assertEqual(idx1["series"][0]["best_rank"], 3)
            self.assertEqual(idx1["groups"][0]["rating_source"], "nfo")
            tok1 = idx1["groups"][0]["poster_path"].rsplit("/", 1)[-1]

            # 在嵌套子目录新增 E02，且原地修改 E01 NFO 清晰度为 2160p、原地替换海报（改变 size/mtime）
            _write(show / "Season 1/1080p/Show.S01E02.strm", "https://e/2")
            ep1_nfo.write_text(_episode_nfo(1, 1, height=2160), encoding="utf-8")
            os.utime(ep1_nfo, (time.time() + 5, time.time() + 5))
            poster.write_bytes(b"v2-poster-longer-content")
            os.utime(poster, (time.time() + 5, time.time() + 5))
            idx2, cache2 = scanner.scan_library(cfg, previous_cache=cache1)
            self.assertEqual(idx2["series"][0]["episodes"], [1, 2])
            self.assertEqual(idx2["series"][0]["best_rank"], 4)
            tok2 = idx2["groups"][0]["poster_path"].rsplit("/", 1)[-1]
            self.assertNotEqual(tok1, tok2)  # #40: 原地替换海报会改变 token

            # #12: 季目录暂不可读时保留旧的完整剧集库存，不发布半部剧
            _write(show / "Season 2/Show.S02E01.strm", "https://e/s2e1")
            idx_full, cache_full = scanner.scan_library(cfg, previous_cache=cache2)
            self.assertEqual(sorted(s["season"] for s in idx_full["series"]), [1, 2])
            real_scandir = os.scandir

            def flaky_scandir(path):
                if Path(path).name == "Season 2":
                    raise PermissionError("blocked")
                return real_scandir(path)

            with patch("reelay.plugins.local_library.scanner.os.scandir", side_effect=flaky_scandir):
                idx_err, _ = scanner.scan_library(cfg, previous_cache=cache_full)
            self.assertEqual(sorted(s["season"] for s in idx_err["series"]), [1, 2])
            self.assertGreaterEqual(idx_err["stats"]["permission_errors"], 1)
            self.assertTrue(any("已保留该剧上次完整索引" in w for w in idx_err["stats"]["warnings"]))

            # #13: 关闭 include_strm 后配置变化，不应由掉盘保护复活旧 STRM 作品
            cfg_no_strm = {**cfg, "include_strm": False, "include_video": True}
            idx_off, _ = scanner.scan_library(cfg_no_strm, previous_cache=cache_full)
            self.assertEqual(idx_off["stats"]["works"], 0)

            # #16: 残留 tvshow.nfo + 普通子目录 subs/ 的电影仍能回落为电影
            mov_root = base / "mov_stray"
            _write(mov_root / "片 (2024)/tvshow.nfo", _tvshow_nfo("错", 555, 2024))
            _write(mov_root / "片 (2024)/片 (2024) - 2160p.strm", "https://m/1")
            _write(mov_root / "片 (2024)/片 (2024) - 2160p.nfo", _movie_nfo("正片", 555, 2024))
            _write(mov_root / "片 (2024)/subs/zh.srt", "1\n00:00:01,000 --> 00:00:02,000\nhi\n")
            idx_m, _ = scanner.scan_library({**settings.DEFAULTS, "roots": [{"path": str(mov_root), "type": "auto"}]})
            self.assertEqual(idx_m["stats"]["movies"], 1)
            self.assertEqual(idx_m["movies"][0]["name"], "正片")

            # #17: 类别目录下带 S01 的两部不同剧不被并成类别名
            cat = base / "cat/日剧"
            _write(cat / "A S01/A.S01E01.strm", "https://a/1")
            _write(cat / "B S01/B.S01E01.strm", "https://b/1")
            idx_cat, _ = scanner.scan_library({**settings.DEFAULTS, "roots": [{"path": str(base / "cat"), "type": "auto"}]})
            self.assertEqual(idx_cat["stats"]["tv_shows"], 2)

            # #18: 根目录本身就是带 tvshow.nfo 的单部剧
            idx_root_show, _ = scanner.scan_library({**settings.DEFAULTS, "roots": [{"path": str(show), "type": "auto"}]})
            self.assertEqual(idx_root_show["stats"]["tv_shows"], 1)
            self.assertEqual(idx_root_show["groups"][0]["title"], "嵌套剧")
            self.assertEqual(idx_root_show["groups"][0]["tmdbid"], 1001)

            # #19: 平铺电影根目录只有一部无 NFO 电影时以文件名为准，不用根分类目录名
            flat = base / "Movies"
            _write(flat / "Solo (2025) - 1080p.strm", "https://flat/1")
            idx_flat, _ = scanner.scan_library({**settings.DEFAULTS, "roots": [{"path": str(flat), "type": "movie"}]})
            self.assertEqual(idx_flat["stats"]["movies"], 1)
            self.assertEqual(idx_flat["movies"][0]["name"], "Solo")
            self.assertEqual(idx_flat["movies"][0]["year"], 2025)

            # #10: poster.svg 绝不被索引为海报
            svg_dir = base / "svg_lib/测试 (2025)"
            _write(svg_dir / "测试 (2025).strm", "https://s/1")
            _write(svg_dir / "poster.svg", "<svg xmlns='http://www.w3.org/2000/svg'/>")
            idx_svg, _ = scanner.scan_library({**settings.DEFAULTS, "roots": [{"path": str(base / "svg_lib"), "type": "movie"}]})
            self.assertIsNone(idx_svg["groups"][0]["poster_path"])
            self.assertEqual(idx_svg["artwork"], {})


class TestScannerParsingAndResilience(LocalLibraryRootsCase):
    """文件名/多集范围解析、单集 NFO 画质与目录权限/缓存失效容错回归。"""

    def test_r6_range_regex_with_resolution_and_audio_suffixes(self):
        """R6: 正常多集范围紧跟 .1080p/.2160p/.4K/.5.1 不被截断，-4K/-10bit/-5.1 仍被排除。"""
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-E03.1080p.strm"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-03.2160p.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-03.4K.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-03.5.1.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-4K.strm"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-10bit.mkv"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-5.1.mkv"), [(1, 1)])

    def test_r9_r10_r12_r19_scanner_resilience_and_episode_nfo_ranks(self):
        """R9/R10/R12/R19: force+季子目录不可读兜底、视频原位增大失效缓存、单集 NFO 清晰度进 episode_ranks、整部作品不可读保护。"""
        # R9 + R12: 剧集 S01E01 文件名无清晰度但同名 NFO 标 1080p；S02E01 正常
        show = self.media_dir / "大剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("大剧", 50901, 2024))
        _write(show / "Season 1/大剧 - S01E01.strm", "https://example/1")
        _write(show / "Season 1/大剧 - S01E01.nfo", _episode_nfo(1, 1, height=1080))
        _write(show / "Season 2/大剧 - S02E01 - 1080p.strm", "https://example/2")

        # R10: 视频文件初始低于 10MB 门槛（被忽略），同时有另一集达标
        grow_show = self.media_dir / "生长剧 (2024)"
        _write(grow_show / "tvshow.nfo", _tvshow_nfo("生长剧", 50902, 2024))
        small_mkv = grow_show / "Season 1/生长剧 - S01E01 - 1080p.mkv"
        big_mkv = grow_show / "Season 1/生长剧 - S01E02 - 1080p.mkv"
        small_mkv.parent.mkdir(parents=True, exist_ok=True)
        small_mkv.write_bytes(b"0" * 1024)
        big_mkv.write_bytes(b"0" * (scanner.MIN_VIDEO_BYTES + 1024))

        # R19: 电影 A 与电影 B
        m_a = self.media_dir / "电影A (2021)"
        m_b = self.media_dir / "电影B (2022)"
        m_c = self.media_dir / "电影C (2023)"
        for d, name, tid, y in ((m_a, "电影A", 50911, 2021), (m_b, "电影B", 50912, 2022), (m_c, "电影C", 50913, 2023)):
            _write(d / f"{name} ({y}) - 1080p.strm", "https://example/m")
            _write(d / f"{name} ({y}) - 1080p.nfo", _movie_nfo(name, tid, y))

        cfg = {**settings.DEFAULTS, "roots": [{"path": str(self.media_dir), "type": "auto"}]}
        idx1, cache1 = scanner.scan_library(cfg, force=False)

        # R12: S01E01 从单集 NFO 记录到 episode_ranks["1"] = 3 (1080p)
        s1 = next(s for s in idx1["series"] if s["name"] == "大剧" and s["season"] == 1)
        self.assertEqual(s1["episode_ranks"], {"1": 3})
        self.assertTrue(idx1["stats"]["complete"])

        # R10: 仅原位写大 small_mkv（固定目录 mtime 不变），增量扫描仍感知变化并收录 [1, 2]
        g1 = next(s for s in idx1["series"] if s["name"] == "生长剧")
        self.assertEqual(g1["episodes"], [2])
        dir_st = small_mkv.parent.stat()
        small_mkv.write_bytes(b"1" * (scanner.MIN_VIDEO_BYTES + 2048))
        os.utime(small_mkv.parent, ns=(dir_st.st_atime_ns, dir_st.st_mtime_ns))
        idx_grow, cache2 = scanner.scan_library(cfg, previous_cache=cache1, force=False)
        g2 = next(s for s in idx_grow["series"] if s["name"] == "生长剧")
        self.assertEqual(g2["episodes"], [1, 2])

        # R9: force=True 时 Season 2 子目录读失败，仍保留「大剧」两季完整索引且 complete=False
        orig_scan_dir = scanner._scan_dir_entries

        def deny_season2(path: Path):
            if path.name == "Season 2" and path.parent == show:
                return [], [], True, []
            return orig_scan_dir(path)

        with patch("reelay.plugins.local_library.scanner._scan_dir_entries", side_effect=deny_season2):
            idx_r9, _ = scanner.scan_library(cfg, previous_cache=cache2, force=True)
        seasons_r9 = sorted(s["season"] for s in idx_r9["series"] if s["name"] == "大剧")
        self.assertEqual(seasons_r9, [1, 2])
        self.assertFalse(idx_r9["stats"]["complete"])

        # R19: 仅「电影A」目录暂不可读、「电影C」已真删除，普通增量保留 电影A、照常移除 电影C
        import shutil
        shutil.rmtree(m_c)

        def deny_movie_a(path: Path):
            if path == m_a:
                return [], [], True, []
            return orig_scan_dir(path)

        with patch("reelay.plugins.local_library.scanner._scan_dir_entries", side_effect=deny_movie_a):
            idx_r19, _ = scanner.scan_library(cfg, previous_cache=cache2, force=False)
        movie_names = {m["name"] for m in idx_r19["movies"]}
        self.assertEqual(movie_names, {"电影A", "电影B"})
        self.assertFalse(idx_r19["stats"]["complete"])

    def test_t5_multichannel_audio_suffixes_never_expand_fake_episodes(self):
        """T5: S01E01-7.1.4 / S01E01-5.1.2160p / S01E01-7.1ch 不展开假集数；合法范围后接 .5.1 / .7.1.4 仍正常展开。"""
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-7.1.4.mkv"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-5.1.2160p.mkv"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-7.1ch.mkv"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-2.0.1080p.mkv"), [(1, 1)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-03.1080p.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-03.5.1.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-03.7.1.4.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(parser.episodes_from_filename("Show.S01E01-E03.7.1.4.mkv"), [(1, 1), (1, 2), (1, 3)])


class TestScannerEdgeRegressions(LocalLibraryForceCase):
    """不可达根目录、空 BDMV、零字节 STRM、单文件多集与 NFO/stat I/O 错误回归。"""

    async def test_f5_first_unreachable_root_is_unavailable_while_empty_root_is_trusted(self):
        """F5: 首次扫描不存在的根目录产生 unavailable=True（新电影转 ASK）；可达的真实空目录则 complete=True 且可放行。"""
        missing_root = self.root / "never_mounted"
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["local_library"] = {
            **settings.DEFAULTS,
            "enabled": True,
            "roots": [{"path": str(missing_root), "type": "auto"}],
            "movie_policy": "skip_same_or_lower",
        }
        self.configure(cfg)
        plugin = self._local_lib_plugin()

        # Worker 首次对不存在的根执行扫描
        with self.pl.scope():
            meta = await plugin._run_or_join_scan(self.pl.services, cfg["plugins"]["local_library"], force=False)
            self.assertFalse(meta["stats"]["complete"])
            self.assertEqual(meta["stats"]["unverified_roots"], [str(missing_root)])
            snap = plugin.snapshot()
            self.assertTrue(snap["unavailable"])
            self.assertFalse(snap["complete"])

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx_mv = self._movie_ctx("未确认电影", 75001, resolution="1080p", mode="auto", share_code="f5_1")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_mv), Decision.ASK)

        # 对比：目录确实存在且为空 → 可信空库（complete=True, unavailable=False），允许正常放行
        empty_root = self.root / "real_empty"
        empty_root.mkdir()
        await self._setup_roots([{"path": str(empty_root), "type": "auto"}], movie_policy="skip_same_or_lower")
        with self.pl.scope():
            snap_ok = plugin.snapshot()
            self.assertFalse(snap_ok["unavailable"])
            self.assertTrue(snap_ok["complete"])
            ctx_mv2 = self._movie_ctx("空库新片", 75002, resolution="1080p", mode="auto", share_code="f5_2")
            self.assertEqual(await decider.decide(ctx_mv2), Decision.SAVE)

    async def test_p5_and_p6_f13_unified_multi_episode_and_non_blocking_irrelevant_or_owned_merged(self):
        """条目 5 & 6 (F13): 本地与分享共用单文件多集规则（S01E01-03.5.1 / .7.1.4 / S01EP01-03）；无关季或已入库合并文件不挡缺集 E03。"""
        from reelay.core import media

        root = self.root / "P5"
        show = root / "同源剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("同源剧", 95001, 2024))
        _write(show / "Season 1/同源剧 - S01E01 - 1080p.strm", "https://example/1")
        await self._setup_roots([{"path": str(root), "type": "tv"}])
        decider = self.pl.reg.get_provider("decision", "subscription")

        # 条目 5: 三种写法在本地 parser 与内核 media 完全一致，describe_share 一律返回 issue 且不 SKIP
        for fname in ("Show.S01E01-03.5.1.mkv", "Show.S01E01-03.7.1.4.mkv", "Show.S01EP01-03.mkv"):
            self.assertEqual(parser.episodes_from_filename(fname), [(1, 1), (1, 2), (1, 3)])
            self.assertEqual(media.episodes_in_filename(fname), [(1, 1), (1, 2), (1, 3)])
            parsed = ParsedResource(
                is_media=True, confidence=0.95, media_type="tv",
                title="同源剧", year=2024, season=1, episodes=[1], share_code="p5_sc",
                raw_fields={"tmdbid": 95001},
            )
            fake_share = types.SimpleNamespace(
                iterdir=lambda cid, f=fname: [{"id": 1, "name": f, "size": 4096, "is_dir": False}] if cid == 0 else []
            )
            desc = describe_share(fake_share, parsed, tmdb_ns={"kind": "tv"})
            self.assertEqual(desc["status"], "issue", fname)
            ctx = self._tv_ctx("同源剧", 95001, [1], mode="manual", share_code=f"p5_{fname}")
            ctx.meta["share"] = desc
            with self.pl.scope():
                self.assertEqual(await decider.decide(ctx), Decision.ASK)

        # 条目 6: scope=message 只选 S01E03 时，同分享中的 S02E01-E02 不阻挡 E03
        parsed_m = ParsedResource(is_media=True, media_type="tv", title="同源剧", season=1, episodes=[3])
        sel_m = _select_video_items(
            [
                {"id": "1", "name": "Show.S01E03.1080p.mkv", "size": 2048},
                {"id": "2", "name": "Show.S02E01-E02.1080p.mkv", "size": 4096},
            ],
            parsed_m, scope="message",
        )
        self.assertEqual(sel_m["pairs"], [[1, 3]])

        # 条目 6: scope=share 且 S01E01-E02 已全部入库时，不阻挡唯一缺集 S01E03
        parsed_s = ParsedResource(is_media=True, media_type="tv", title="同源剧", season=1, episodes=[])
        sel_s = _select_video_items(
            [
                {"id": "1", "name": "Show.S01E01-E02.1080p.mkv", "size": 4096},
                {"id": "2", "name": "Show.S01E03.1080p.mkv", "size": 2048},
            ],
            parsed_s, stored=[(1, 1), (1, 2)], scope="share",
        )
        self.assertEqual(sel_s["pairs"], [[1, 3]])

    def test_cross_b_chained_multi_episode_and_unparsed_markers_never_drop_episodes(self):
        """交叉复核 B: Show.S01E01-E02-E03.mkv 完整解析为 E01-E03（绝不截断成 [1,2] 误判 AlreadyStored），无法解释的残余标记一律转人工。"""
        from reelay.core import media
        from reelay.providers.storage.selection import _select_video_items

        self.assertEqual(media.episodes_in_filename("Show.S01E01-E02-E03.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(media.episodes_in_filename("Show.S01E01-02-03.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(media.episodes_in_filename("Show.S01E01-E02.S01E03.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(media.episodes_in_filename("Show.S01E01-E03.E04.mkv"), [(1, 1), (1, 2), (1, 3), (1, 4)])
        self.assertEqual(media.episodes_in_filename("Show.S01E01E02E03.mkv"), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(media.episodes_in_filename("剧集 - S01E01 - 第 1 集 - 1080p.mkv"), [(1, 1)])
        self.assertEqual(media.parse_episodes_in_filename("剧集 - S01E01 - 第 1 集 - 1080p.mkv"), ([(1, 1)], False))

        parsed = ParsedResource(is_media=True, media_type="tv", title="连写剧", season=1, episodes=[])
        # 本地仅有 E01、E02 时，Show.S01E01-E02-E03.mkv 必须抛 NeedsManual（不能抛 AlreadyStored 漏掉 E03）
        with self.assertRaises(NeedsManual):
            _select_video_items(
                [{"id": "1", "name": "Show.S01E01-E02-E03.mkv", "size": 4096}],
                parsed, stored=[(1, 1), (1, 2)], scope="share",
            )
        # 无法展开的超长区间或独立后置额外集号标记 → 必须抛 NeedsManual，绝不判 AlreadyStored
        for tricky in ("Show.S01E01-E99.mkv", "Show.S01E05-E01.mkv", "Show.S01E01-E02.1080p.E03.mkv"):
            with self.subTest(tricky=tricky), self.assertRaises(NeedsManual):
                _select_video_items(
                    [{"id": "1", "name": tricky, "size": 4096}],
                    parsed, stored=[(1, 1), (1, 2), (1, 5)], scope="share",
                )

    async def test_cross_c_zero_work_unrecovered_nfo_io_error_video_stat_error_and_empty_bdmv(self):
        """交叉复核 C: (1) 零作品保护合并本轮新增不可读目录；(2) 单集 NFO 读失败上报不完整且恢复权限后热扫即修复；(3) 唯一视频 stat 失败不静默跳过；(4) 无 STREAM 的空 BDMV 不计入电影。"""
        # --- C1: 首扫仅有完整电影 A；下轮移走 A 并新增不可读电影 B → 零作品保护保留 A，但必须合并 B 的未核实错误且 unavailable=True ---
        root_c1 = self.root / "C1"
        dir_a = root_c1 / "电影A (2024)"
        _write(dir_a / "电影A (2024) - 1080p.strm", "https://example/a")
        plugin, _ = await self._setup_roots([{"path": str(root_c1), "type": "movie"}])
        with self.pl.scope():
            s1 = plugin.snapshot()
        self.assertTrue(s1["complete"])
        self.assertFalse(s1["unavailable"])

        shutil.rmtree(dir_a)
        dir_b = root_c1 / "电影B (2025)"
        _write(dir_b / "电影B (2025) - 2160p.strm", "https://example/b")
        os.chmod(dir_b, 0)
        try:
            with self.pl.scope():
                await plugin.scan({"force": False})
                s2 = plugin.snapshot()
                st2 = plugin.status({})["stats"]
            self.assertFalse(s2["complete"])
            self.assertGreaterEqual(st2["unrecovered_errors"], 1)
            self.assertTrue(s2["unavailable"])
        finally:
            os.chmod(dir_b, 0o755)

        # --- C2: E02 依赖同名 NFO；NFO 可 stat 但读权限临时拒绝 → 初扫 complete=False；仅 chmod 恢复读权限（不改 mtime）后热扫即出 [1, 2] ---
        root_c2 = self.root / "C2"
        show_c2 = root_c2 / "依赖NFO剧 (2024)"
        _write(show_c2 / "tvshow.nfo", _tvshow_nfo("依赖NFO剧", 96202, 2024))
        _write(show_c2 / "Season 1/S01E01.strm", "https://example/1")
        _write(show_c2 / "Season 1/特别番外.strm", "https://example/2")
        ep2_nfo = show_c2 / "Season 1/特别番外.nfo"
        _write(ep2_nfo, "<episodedetails><season>1</season><episode>2</episode></episodedetails>")
        orig_st = ep2_nfo.stat()
        os.chmod(ep2_nfo, 0)
        try:
            idx_c2_err, cache_c2 = scanner.scan_library(
                {"roots": [{"path": str(root_c2), "type": "tv"}], "include_strm": True, "include_video": True},
                force=True,
            )
            self.assertFalse(idx_c2_err["stats"]["complete"])
            self.assertGreaterEqual(idx_c2_err["stats"]["unrecovered_errors"], 1)
        finally:
            os.chmod(ep2_nfo, 0o644)
            os.utime(ep2_nfo, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

        # 仅恢复读权限、mtime/size 均未变化，热扫（force=False）必须立即扫出 [1, 2] 且 complete=True
        idx_c2_warm, _ = scanner.scan_library(
            {"roots": [{"path": str(root_c2), "type": "tv"}], "include_strm": True, "include_video": True},
            previous_cache=cache_c2,
            force=False,
        )
        self.assertTrue(idx_c2_warm["stats"]["complete"])
        self.assertEqual(idx_c2_warm["series"][0]["episodes"], [1, 2])

        # --- C3: 唯一实体视频 stat 抛 OSError（ESTALE）时不能被 has_media 静默过滤 ---
        root_c3 = self.root / "C3"
        m_c3 = root_c3 / "失联视频 (2024)"
        vid_c3 = m_c3 / "失联视频 (2024).mkv"
        _write(vid_c3, "x")
        real_scandir = os.scandir

        class _StatFailEntry:
            def __init__(self, inner):
                self._inner = inner
                self.name = inner.name
                self.path = inner.path
            def is_symlink(self): return False
            def is_dir(self, *, follow_symlinks=True): return False
            def is_file(self, *, follow_symlinks=True): return True
            def stat(self, *, follow_symlinks=True):
                raise OSError(errno.ESTALE, "Stale file handle")

        class _ScandirCtx:
            def __init__(self, p):
                self._p = Path(p)
                self._cm = real_scandir(p)
            def __enter__(self):
                entries = list(self._cm.__enter__())
                if self._p == m_c3:
                    return iter([_StatFailEntry(e) if e.name == vid_c3.name else e for e in entries])
                return iter(entries)
            def __exit__(self, *args):
                return self._cm.__exit__(*args)

        with patch("os.scandir", side_effect=lambda p: _ScandirCtx(p)):
            idx_c3, _ = scanner.scan_library(
                {"roots": [{"path": str(root_c3), "type": "movie"}], "include_strm": False, "include_video": True},
                force=True,
            )
        self.assertFalse(idx_c3["stats"]["complete"])
        self.assertGreaterEqual(idx_c3["stats"]["unrecovered_errors"], 1)

        # --- C4: 只有 index.bdmv、无 STREAM 正片 → 不得计为电影，也不得在 skip_all 下压制可播放版本 ---
        root_c4 = self.root / "C4"
        bd_empty = root_c4 / "空原盘 (2024)"
        _write(bd_empty / "BDMV/index.bdmv", "bdmv")
        _write(bd_empty / "movie.nfo", _movie_nfo("空原盘", 96204, 2024))
        plugin_c4, _ = await self._setup_roots([{"path": str(root_c4), "type": "movie"}], movie_policy="skip_all")
        with self.pl.scope():
            st_c4 = plugin_c4.status({})["stats"]
        self.assertEqual(st_c4["works"], 0)
        self.assertEqual(st_c4["files_matched"], 0)
        decider = self.pl.reg.get_provider("decision", "default")
        ctx_play = self._movie_ctx("空原盘", 96204, resolution="2160p", mode="auto", share_code="c4_play")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_play), Decision.SAVE)

        # STREAM 目录存在但不可读 → complete=False 且 unavailable=True
        stream_dir = bd_empty / "BDMV/STREAM"
        _write(stream_dir / "00001.m2ts", "streamdata")
        os.chmod(stream_dir, 0)
        try:
            with self.pl.scope():
                await plugin_c4.scan({"force": True})
                s_c4_err = plugin_c4.snapshot()
            self.assertFalse(s_c4_err["complete"])
            self.assertTrue(s_c4_err["unavailable"])
        finally:
            os.chmod(stream_dir, 0o755)

    async def test_b7_zero_byte_strm_and_chinese_multi_ep_and_explicit_e720_range(self):
        """阻断 #7: (a) 零字节 STRM 不得计入可播放库存并触发订阅完结；(b) Show.第01集+第02集.mkv 与 S01E719-E720.mkv 绝不漏掉第 2 集。"""
        from reelay.core import media
        from reelay.plugins.episode_tracker import EpisodeTracker
        from reelay.providers.storage.selection import _select_video_items

        # --- (a) 零字节 E02 STRM 绝不计入库存、不压制真 E02、不触发 2 集订阅完结 ---
        root = self.root / "B7"
        show = root / "零字节剧 (2024)"
        _write(show / "tvshow.nfo", _tvshow_nfo("零字节剧", 97007, 2024))
        _write(show / "Season 1/零字节剧 - S01E01 - 1080p.strm", "https://example/e1")
        _write(show / "Season 1/零字节剧 - S01E02 - 1080p.strm", "")  # 0 字节无效 STRM
        await self._setup_roots([{"path": str(root), "type": "tv"}])

        with self.pl.scope():
            series = self.pl.external_series()
        self.assertEqual(len(series), 1)
        self.assertEqual(sorted(series[0]["episodes"]), [1])

        decider = self.pl.reg.get_provider("decision", "subscription")
        ctx_e2 = self._tv_ctx("零字节剧", 97007, [2], resolution="1080p", mode="auto", share_code="b7_e2")
        with self.pl.scope():
            self.assertEqual(await decider.decide(ctx_e2), Decision.SAVE)

        await self.service.add_subscription({"title": "零字节剧", "season": 1, "tmdbid": 97007, "total": 2})
        with self.pl.scope():
            await EpisodeTracker().handle(message(text="daily", msg_id="b7_daily"))
        sub = next(s for s in self.store.subscriptions() if s["tmdbid"] == 97007)
        self.assertFalse(sub["finished"])

        # --- (b) 中文多集并列 + 显式 E720 范围 ---
        self.assertEqual(media.episodes_in_filename("Show.第01集+第02集.mkv"), [(None, 1), (None, 2)])
        self.assertEqual(media.episodes_in_filename("Show.S01E719-E720.mkv"), [(1, 719), (1, 720)])
        self.assertEqual(media.episodes_in_filename("Show.S01E720.mkv"), [(1, 720)])

        parsed_cn = ParsedResource(is_media=True, media_type="tv", title="中文双集", season=1, episodes=[])
        fake_cn = types.SimpleNamespace(
            iterdir=lambda cid: [{"id": 1, "name": "Show.第01集+第02集.mkv", "size": 4096, "is_dir": False}] if cid == 0 else []
        )
        self.assertEqual(describe_share(fake_cn, parsed_cn, tmdb_ns={"kind": "tv"})["status"], "issue")
        with self.assertRaises(NeedsManual):
            _select_video_items(
                [{"id": "1", "name": "Show.第01集+第02集.mkv", "size": 4096}],
                parsed_cn, stored=[(1, 1)], scope="share",
            )
        with self.assertRaises(NeedsManual):
            _select_video_items(
                [{"id": "1", "name": "Show.S01E719-E720.mkv", "size": 4096}],
                parsed_cn, stored=[(1, 719)], scope="share",
            )

    def test_incremental_scan_deduplicates_scandir_and_stat_without_missing_changes(self):
        """同轮扫描消除剧集/BDMV 二次 scandir 与同文件重复 stat，且原地修改 NFO/新增/删除绝不漏检。"""
        root = self.root / "perf_scan"
        show = root / "大剧 (2025)"
        _write(show / "tvshow.nfo", _tvshow_nfo("大剧", 88101, 2025))
        _write(show / "poster.jpg", "jpeg-bytes")
        for ep in range(1, 6):
            _write(show / f"Season 1/大剧 - S01E{ep:02d}.strm", f"https://example/{ep}")
            _write(show / f"Season 1/大剧 - S01E{ep:02d}.nfo", _episode_nfo(1, ep, height=1080))
            _write(show / f"Season 1/大剧 - S01E{ep:02d}.zh.srt", "1\n00:00:01,000 --> 00:00:02,000\nhi\n")
        bd = root / "原盘电影 (2025)"
        _write(bd / "movie.nfo", _movie_nfo("原盘电影", 88102, 2025))
        _write(bd / "BDMV/index.bdmv", "idx")
        _write(bd / "BDMV/STREAM/00001.m2ts", "stream-payload")

        cfg = {**settings.DEFAULTS, "roots": [{"path": str(root), "type": "auto"}]}
        real_scandir = os.scandir
        scandir_counts: dict[str, int] = {}
        stat_counts: dict[str, int] = {}

        class _CountingEntry:
            def __init__(self, inner):
                self._inner = inner
                self.name = inner.name
                self.path = inner.path

            def is_symlink(self):
                return self._inner.is_symlink()

            def is_dir(self, *, follow_symlinks=True):
                return self._inner.is_dir(follow_symlinks=follow_symlinks)

            def is_file(self, *, follow_symlinks=True):
                return self._inner.is_file(follow_symlinks=follow_symlinks)

            def stat(self, *, follow_symlinks=True):
                stat_counts[self.path] = stat_counts.get(self.path, 0) + 1
                return self._inner.stat(follow_symlinks=follow_symlinks)

        class _CountingScandir:
            def __init__(self, path):
                key = str(Path(path))
                scandir_counts[key] = scandir_counts.get(key, 0) + 1
                self._cm = real_scandir(path)

            def __enter__(self):
                return iter([_CountingEntry(e) for e in self._cm.__enter__()])

            def __exit__(self, *args):
                return self._cm.__exit__(*args)

        # 1) 首次全量扫描：Season 1 / BDMV / STREAM 均仅 scandir 1 次，单文件最多 stat 1 次，无关 .srt 不做 stat
        with patch("reelay.plugins.local_library.scanner.os.scandir", side_effect=_CountingScandir):
            idx1, cache1 = scanner.scan_library(cfg, force=False)
        self.assertEqual(idx1["stats"]["works"], 2)
        self.assertEqual(scandir_counts[str(show / "Season 1")], 1)
        self.assertEqual(scandir_counts[str(bd / "BDMV")], 1)
        self.assertEqual(scandir_counts[str(bd / "BDMV/STREAM")], 1)
        for p, cnt in stat_counts.items():
            self.assertEqual(cnt, 1, f"{p} 被重复 stat 了 {cnt} 次")
        self.assertFalse(any(p.endswith(".srt") for p in stat_counts))

        # 2) 无变更二次增量扫描：全部命中指纹缓存，零重解析
        scandir_counts.clear()
        stat_counts.clear()
        with patch("reelay.plugins.local_library.scanner.os.scandir", side_effect=_CountingScandir):
            idx2, cache2 = scanner.scan_library(cfg, previous_cache=cache1, force=False)
        self.assertEqual(idx2["stats"]["dirs_scanned"], 0)
        self.assertEqual(idx2["stats"]["dirs_cached"], 2)
        self.assertFalse(any(p.endswith(".srt") for p in stat_counts))

        # 3) 原地修改单集 NFO（固定目录 mtime 不变）→ 必须立即检出画质升级
        ep1_nfo = show / "Season 1/大剧 - S01E01.nfo"
        s1_dir_st = (show / "Season 1").stat()
        ep1_nfo.write_text(_episode_nfo(1, 1, height=2160), encoding="utf-8")
        os.utime(ep1_nfo, ns=(s1_dir_st.st_atime_ns, s1_dir_st.st_mtime_ns + 1_000_000_000))
        os.utime(show / "Season 1", ns=(s1_dir_st.st_atime_ns, s1_dir_st.st_mtime_ns))
        idx3, cache3 = scanner.scan_library(cfg, previous_cache=cache2, force=False)
        self.assertEqual(idx3["series"][0]["best_rank"], 4)

        # 4) 新增与删除单集 → 必须准确更新集数列表
        ep6 = show / "Season 1/大剧 - S01E06.strm"
        _write(ep6, "https://example/6")
        idx4, cache4 = scanner.scan_library(cfg, previous_cache=cache3, force=False)
        self.assertEqual(idx4["series"][0]["episodes"], [1, 2, 3, 4, 5, 6])
        ep6.unlink()
        idx5, _ = scanner.scan_library(cfg, previous_cache=cache4, force=False)
        self.assertEqual(idx5["series"][0]["episodes"], [1, 2, 3, 4, 5])


if __name__ == "__main__":
    unittest.main()
