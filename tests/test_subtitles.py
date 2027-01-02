"""外挂字幕伴随转存与 Jellyfin/Emby 规范重命名测试（覆盖五大防回归不变量）。"""
from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace

from reelay.core import library, runtime
from reelay.core.config import load_config, normalize_config
from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage, TaskState
from reelay.core.media import (
    SUBTITLE_EXT,
    file_resolution_rank,
    incoming_movie_rank,
    incoming_pair_rank,
    is_subtitle,
    is_subtitle_entry,
)
from reelay.core.parse_rules import parse_ed2k
from reelay.core.pipeline import Pipeline
from reelay.core.pipeline.inventory import FileSignature, InventoryGate, describe_manifest_files
from reelay.core.registry import discover
from reelay.core.store import Store
from reelay.core.store.dedup import _task_rank_index
from reelay.plugins.organizer import Organizer, build_plan, guess_from_names
from reelay.providers.dryrun import DryRunStorage, MemoryDrive
from reelay.providers.storage.selection import (
    ShareStorage,
    _select_video_items,
    collect_share_media,
    describe_ed2k,
    describe_share,
    ed2k_listing,
    ed2k_subtitle_listing,
    pair_subtitles,
    verified_files,
)
from tests.fakes import MANUAL_REGEX, fast_store_pragmas


class CountingTreeShare:
    """支持多级子目录与 iterdir 计数统计的内存分享树，接口同 P115Share。"""

    def __init__(self, tree: dict[int, list[dict]]) -> None:
        self._tree = tree
        self.iterdir_calls: list[int] = []

    def iterdir(self, cid: int = 0) -> list[dict]:
        self.iterdir_calls.append(cid)
        return [dict(item) for item in self._tree.get(cid, ())]


class TrackingDrive(MemoryDrive):
    """记录 move_many / move / iterdir / delete 调用的内存网盘，用于验证批量移动与核验。"""

    def __init__(self) -> None:
        super().__init__()
        self.move_many_calls: list[tuple[list[int], int]] = []
        self.move_calls: list[tuple[int, int]] = []
        self.deleted_ids: list[int] = []
        self.iterdir_calls: list[int] = []

    def iterdir(self, cid: int) -> list[dict]:
        self.iterdir_calls.append(int(cid))
        return super().iterdir(cid)

    def move(self, fid: int, cid: int) -> None:
        self.move_calls.append((int(fid), int(cid)))
        super().move(fid, cid)

    def move_many(self, fids: list[int], cid: int) -> None:
        self.move_many_calls.append(([int(x) for x in fids], int(cid)))
        super().move_many(fids, cid)

    def delete(self, ids: list[int]) -> None:
        self.deleted_ids.extend(int(x) for x in ids)
        super().delete(ids)


class _DummyServices:
    def __init__(self, drive: MemoryDrive) -> None:
        self._drive = drive

    def storage_for(self, ctx):
        return SimpleNamespace(library=lambda: self._drive)

    def save_task(self, ctx) -> None:
        pass


def _make_ctx(parsed: ParsedResource, *, source_rule: dict | None = None,
              save_dir_cid: str = "1", task_id: str = "sub-task-1") -> PipelineContext:
    ctx = PipelineContext(raw=RawMessage(source="@bot", msg_id=task_id, text="msg"), task_id=task_id)
    ctx.parsed = parsed
    ctx.source_rule = dict(source_rule or {})
    ctx.save_dir_cid = save_dir_cid
    return ctx


class TestSubtitleMediaAndConfig(unittest.TestCase):
    def test_subtitle_extension_and_entry_detection(self):
        self.assertEqual(SUBTITLE_EXT, {".ass", ".ssa", ".srt", ".sup", ".vtt", ".sub", ".idx"})
        for name in ("a.ass", "A.SSA", "b.srt", "c.SUP", "d.vtt", "e.sub", "f.IDX"):
            self.assertTrue(is_subtitle(name), name)
            self.assertTrue(is_subtitle_entry({"name": name}))
        for name in ("a.mkv", "b.mp4", "c.nfo", "d.txt", ""):
            self.assertFalse(is_subtitle(name), name)
            self.assertFalse(is_subtitle_entry({"name": name}))
        self.assertTrue(is_subtitle_entry({"kind": "subtitle", "name": "noext"}))
        self.assertTrue(is_subtitle_entry({"src_name": "a.chs.ass", "target_name": "b.chs.ass"}))
        self.assertFalse(is_subtitle_entry(None))

    def test_config_include_subtitles_default_validation_and_source_override(self):
        cfg = normalize_config({})
        self.assertIs(cfg["defaults"]["include_subtitles"], True)

        cfg_off = normalize_config({"defaults": {"include_subtitles": False}})
        self.assertIs(cfg_off["defaults"]["include_subtitles"], False)

        cfg_override = normalize_config({
            "defaults": {"include_subtitles": True},
            "sources": [
                {"bot": "@sub_off", "include_subtitles": False},
                {"bot": "@sub_inherit"},
            ],
        })
        self.assertIs(cfg_override["sources"][0]["include_subtitles"], False)

        for bad in ("yes", 1, 0, None, []):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "include_subtitles"):
                normalize_config({"defaults": {"include_subtitles": bad}})
            with self.subTest(source_bad=bad), self.assertRaisesRegex(ValueError, "include_subtitles"):
                normalize_config({"sources": [{"bot": "@bad", "include_subtitles": bad}]})

        example = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
        self.assertIs(example["defaults"]["include_subtitles"], True)


class TestProbeAndSelectionIsolation(unittest.TestCase):
    """不变量 ①：探测与选集 100% 隔离。"""

    def test_movie_subtitles_never_trigger_multi_feature_or_pollute_probe(self):
        share = CountingTreeShare({
            0: [
                {"id": 1, "parent_id": 0, "name": "Film.2024.1080p.mkv", "size": 4 << 30, "is_dir": False},
                {"id": 2, "parent_id": 0, "name": "Film.2024.1080p.chs.ass", "size": 2 << 30, "is_dir": False},
                {"id": 3, "parent_id": 0, "name": "Film.2024.1080p.eng.srt", "size": 2 << 30, "is_dir": False},
                {"id": 10, "parent_id": 0, "name": "Subs", "is_dir": True},
            ],
            10: [
                {"id": 11, "parent_id": 10, "name": "Film.2024.2160p.4K.cht.sup", "size": 3 << 30, "is_dir": False},
            ],
        })
        parsed = ParsedResource(is_media=True, title="Film", year=2024, media_type="movie")
        desc = describe_share(share, parsed)
        self.assertEqual(desc["status"], "ok")
        self.assertEqual(desc["videos"], 1)
        self.assertEqual(desc["size"], 4 << 30)

        # 即便混入字幕传入 _select_video_items，也不触发多正片与比例过滤误判
        mixed = [
            {"id": "1", "name": "Film.2024.1080p.mkv", "size": 4 << 30},
            {"id": "2", "name": "Film.2024.2160p.4K.ass", "size": 5 << 30},
            {"id": "3", "name": "Film.2024.chs.srt", "size": 50_000},
        ]
        sel = _select_video_items(mixed, parsed)
        self.assertEqual([x["id"] for x in sel["files"]], ["1"])

    def test_tv_same_episode_subtitles_never_trigger_needs_manual(self):
        share = CountingTreeShare({
            0: [
                {"id": 1, "parent_id": 0, "name": "Show.S01E01.1080p.mkv", "size": 2 << 30, "is_dir": False},
                {"id": 2, "parent_id": 0, "name": "Show.S01E01.1080p.chs.ass", "size": 100_000, "is_dir": False},
                {"id": 3, "parent_id": 0, "name": "Show.S01E01.1080p.cht.srt", "size": 80_000, "is_dir": False},
            ],
        })
        parsed = ParsedResource(is_media=True, title="Show", media_type="tv", season=1, episodes=[1])
        desc = describe_share(share, parsed)
        self.assertEqual(desc["status"], "ok")
        self.assertEqual(desc["videos"], 1)
        self.assertEqual(desc["episodes"], [1])
        self.assertEqual(desc["pairs"], [[1, 1]])

        mixed = [
            {"id": "1", "name": "Show.S01E01.1080p.mkv", "size": 2 << 30},
            {"id": "2", "name": "Show.S01E01.1080p.chs.ass", "size": 100_000},
            {"id": "3", "name": "Show.S01E01.1080p.cht.srt", "size": 80_000},
        ]
        sel = _select_video_items(mixed, parsed)
        self.assertEqual([x["id"] for x in sel["files"]], ["1"])
        self.assertEqual(sel["episodes"], [1])
        self.assertEqual(sel["pairs"], [[1, 1]])

    def test_50_episodes_select_only_e49_e50_pairs_only_e49_e50_subtitles_with_zero_extra_calls(self):
        root_entries = [
            {"id": i, "parent_id": 0, "name": f"Show.S01E{i:02d}.1080p.mkv", "size": 1 << 30, "is_dir": False}
            for i in range(1, 51)
        ]
        root_entries.append({"id": 900, "parent_id": 0, "name": "Subs", "is_dir": True})
        sub_entries = [
            {"id": 1000 + i, "parent_id": 900, "name": f"Show.S01E{i:02d}.1080p.zh-Hans.ass",
             "size": 50_000, "is_dir": False}
            for i in range(1, 51)
        ]
        share = CountingTreeShare({0: root_entries, 900: sub_entries})
        videos, subtitles = collect_share_media(share)
        # 仅访问根目录与 Subs 目录各 1 次，零额外 API 请求
        self.assertEqual(share.iterdir_calls, [0, 900])
        self.assertEqual(len(videos), 50)
        self.assertEqual(len(subtitles), 50)

        parsed = ParsedResource(is_media=True, title="Show", media_type="tv", season=1)
        ctx = _make_ctx(parsed)
        ctx.ns("storage")["stored_episodes"] = [[1, ep] for ep in range(1, 49)]
        storage = ShareStorage()
        selection = asyncio.run(storage.select(ctx, videos, subtitles=subtitles))

        self.assertEqual(selection["episodes"], [49, 50])
        self.assertEqual(selection["pairs"], [[1, 49], [1, 50]])
        selected_names = [f["name"] for f in selection["files"]]
        self.assertEqual(selected_names, [
            "Show.S01E49.1080p.mkv",
            "Show.S01E50.1080p.mkv",
            "Show.S01E49.1080p.zh-Hans.ass",
            "Show.S01E50.1080p.zh-Hans.ass",
        ])
        sub_items = [f for f in selection["files"] if f.get("kind") == "subtitle"]
        self.assertEqual(
            [(s["name"], s["paired_video"], s["paired_video_id"]) for s in sub_items],
            [
                ("Show.S01E49.1080p.zh-Hans.ass", "Show.S01E49.1080p.mkv", "49"),
                ("Show.S01E50.1080p.zh-Hans.ass", "Show.S01E50.1080p.mkv", "50"),
            ],
        )


class TestSubtitlePairingAndCollision(unittest.TestCase):
    """不变量 ②：零额外请求精准配对、开关控制、ed2k 配对与暂存重名防护。"""

    def test_pairing_priorities_stem_subdir_episode_and_movie(self):
        # 1) 同目录 stem 精确匹配 + 直接字幕子目录（大小写不敏感与「字幕」目录）+ 边界防护
        share = CountingTreeShare({
            0: [
                {"id": 1, "parent_id": 0, "name": "Show.S01E01.1080p.mkv", "size": 2 << 30, "is_dir": False},
                {"id": 2, "parent_id": 0, "name": "Show.S01E01.1080p.ass", "size": 1000, "is_dir": False},
                {"id": 3, "parent_id": 0, "name": "show.s01e01.1080p_chs.srt", "size": 1001, "is_dir": False},
                {"id": 4, "parent_id": 0, "name": "Show.S01E01.1080p[简英].ass", "size": 1002, "is_dir": False},
                {"id": 5, "parent_id": 0, "name": "Show.S01E01.1080p.Trailer.ass", "size": 1003, "is_dir": False},
                {"id": 6, "parent_id": 0, "name": "Show.S01E01-E02.chs.ass", "size": 1004, "is_dir": False},
                {"id": 7, "parent_id": 0, "name": "S02E01.chs.ass", "size": 1005, "is_dir": False},
                {"id": 8, "parent_id": 0, "name": "Show.S01E010.chs.ass", "size": 1006, "is_dir": False},
                {"id": 10, "parent_id": 0, "name": "字幕", "is_dir": True},
                {"id": 20, "parent_id": 0, "name": "OtherDir", "is_dir": True},
            ],
            10: [
                {"id": 11, "parent_id": 10, "name": "E01.简日.srt", "size": 1010, "is_dir": False},
                {"id": 12, "parent_id": 10, "name": "Nested", "is_dir": True},
            ],
            12: [
                {"id": 13, "parent_id": 12, "name": "Show.S01E01.1080p.deep.ass", "size": 1011, "is_dir": False},
            ],
            20: [
                {"id": 21, "parent_id": 20, "name": "Show.S01E01.1080p.otherdir.ass", "size": 1012, "is_dir": False},
            ],
        })
        videos, subs = collect_share_media(share)
        parsed = ParsedResource(is_media=True, title="Show", media_type="tv", season=1)
        sel = asyncio.run(ShareStorage().select(_make_ctx(parsed), videos, subtitles=subs))
        sub_names = [f["name"] for f in sel["files"] if f.get("kind") == "subtitle"]
        self.assertEqual(sub_names, [
            "Show.S01E01.1080p.ass",
            "show.s01e01.1080p_chs.srt",
            "Show.S01E01.1080p[简英].ass",
            "E01.简日.srt",
        ])

    def test_single_file_movie_fallback_and_multipart_isolation(self):
        # 单文件非分段电影：可配对无 stem 前缀的非花絮字幕，排除花絮和带集号字幕
        movie = ParsedResource(is_media=True, title="Film", year=2024, media_type="movie")
        share = CountingTreeShare({
            0: [
                {"id": 1, "parent_id": 0, "name": "Film.2024.2160p.mkv", "size": 8 << 30, "is_dir": False},
                {"id": 10, "parent_id": 0, "name": "Subtitles", "is_dir": True},
            ],
            10: [
                {"id": 11, "parent_id": 10, "name": "2_Chinese.srt", "size": 50_000, "is_dir": False},
                {"id": 12, "parent_id": 10, "name": "Trailer.chs.srt", "size": 5_000, "is_dir": False},
                {"id": 13, "parent_id": 10, "name": "S01E01.chs.srt", "size": 5_000, "is_dir": False},
            ],
        })
        videos, subs = collect_share_media(share)
        sel = asyncio.run(ShareStorage().select(_make_ctx(movie), videos, subtitles=subs))
        self.assertEqual(
            [f["name"] for f in sel["files"]],
            ["Film.2024.2160p.mkv", "2_Chinese.srt"],
        )

        # 分段电影：仅按各自 stem 或明确分段标记配对，无标记字幕绝不乱绑
        mp_videos = [
            {"id": "1", "name": "Epic.2024.CD1.1080p.mkv", "size": 4 << 30, "parent_id": 0},
            {"id": "2", "name": "Epic.2024.CD2.1080p.mkv", "size": 4 << 30, "parent_id": 0},
        ]
        mp_subs = [
            {"id": "11", "name": "Epic.2024.CD1.1080p.chs.ass", "size": 100, "parent_id": 0},
            {"id": "12", "name": "CD2.cht.srt", "size": 100, "parent_id": 0},
            {"id": "13", "name": "Chinese.srt", "size": 100, "parent_id": 0},
        ]
        paired = pair_subtitles(mp_videos, mp_subs, parsed=movie)
        self.assertEqual(
            [(s["name"], s["paired_video"]) for s in paired],
            [
                ("Epic.2024.CD1.1080p.chs.ass", "Epic.2024.CD1.1080p.mkv"),
                ("CD2.cht.srt", "Epic.2024.CD2.1080p.mkv"),
            ],
        )

    def test_include_subtitles_switch_defaults_and_source_override(self):
        parsed = ParsedResource(is_media=True, title="Film", year=2024, media_type="movie")
        videos = [{"id": "1", "name": "Film.2024.1080p.mkv", "size": 4 << 30, "parent_id": 0}]
        subs = [{"id": "2", "name": "Film.2024.1080p.chs.ass", "size": 1000, "parent_id": 0}]

        # 默认开启
        runtime.set_process_config(normalize_config({}))
        sel_on = asyncio.run(ShareStorage().select(_make_ctx(parsed), videos, subtitles=subs))
        self.assertEqual([f["name"] for f in sel_on["files"]], ["Film.2024.1080p.mkv", "Film.2024.1080p.chs.ass"])

        # 来源级关闭
        sel_src_off = asyncio.run(
            ShareStorage().select(_make_ctx(parsed, source_rule={"include_subtitles": False}), videos, subtitles=subs)
        )
        self.assertEqual([f["name"] for f in sel_src_off["files"]], ["Film.2024.1080p.mkv"])

        # 全局关闭但来源级开启
        runtime.set_process_config(normalize_config({"defaults": {"include_subtitles": False}}))
        sel_def_off = asyncio.run(ShareStorage().select(_make_ctx(parsed), videos, subtitles=subs))
        self.assertEqual([f["name"] for f in sel_def_off["files"]], ["Film.2024.1080p.mkv"])
        sel_src_on = asyncio.run(
            ShareStorage().select(_make_ctx(parsed, source_rule={"include_subtitles": True}), videos, subtitles=subs)
        )
        self.assertEqual([f["name"] for f in sel_src_on["files"]], ["Film.2024.1080p.mkv", "Film.2024.1080p.chs.ass"])
        runtime.set_process_config(normalize_config({}))

    def test_staging_collision_skips_duplicate_and_protects_idx_sub_pairs(self):
        # 1) 跨目录同名字幕（大小写不敏感）：跳过重名并记日志，不抛 NeedsManual 阻断正片
        share = CountingTreeShare({
            0: [
                {"id": 10, "parent_id": 0, "name": "Season 01", "is_dir": True},
                {"id": 20, "parent_id": 0, "name": "Season 02", "is_dir": True},
            ],
            10: [
                {"id": 101, "parent_id": 10, "name": "Show.S01E01.mkv", "size": 1 << 30, "is_dir": False},
                {"id": 110, "parent_id": 10, "name": "Subs", "is_dir": True},
            ],
            110: [
                {"id": 111, "parent_id": 110, "name": "E01.chs.srt", "size": 2000, "is_dir": False},
            ],
            20: [
                {"id": 201, "parent_id": 20, "name": "Show.S02E01.mkv", "size": 1 << 30, "is_dir": False},
                {"id": 210, "parent_id": 20, "name": "Subs", "is_dir": True},
            ],
            210: [
                {"id": 211, "parent_id": 210, "name": "e01.CHS.srt", "size": 2100, "is_dir": False},
                {"id": 212, "parent_id": 210, "name": "Show.S02E01.eng.srt", "size": 2200, "is_dir": False},
            ],
        })
        videos, subs = collect_share_media(share)
        parsed = ParsedResource(is_media=True, title="Show", media_type="tv")
        ctx = _make_ctx(parsed)
        sel = asyncio.run(ShareStorage().select(ctx, videos, subtitles=subs))
        names = [f["name"] for f in sel["files"]]
        self.assertEqual(names, ["Show.S01E01.mkv", "Show.S02E01.mkv", "E01.chs.srt", "Show.S02E01.eng.srt"])
        self.assertTrue(any("自动跳过伴随字幕" in line and "e01.CHS.srt" in line for line in ctx.trail))

        # 2) .idx + .sub 图形字幕成对保护：任一半重名时，同 stem 另一半一并跳过
        # 情况 A：.sub 已被占，导致同 stem 的 .idx + .sub 整对跳过
        v_list = [
            {"id": "1", "name": "Show.S01E01.mkv", "season": 1, "episode": 1, "parent_id": 10},
            {"id": "2", "name": "Show.S02E01.mkv", "season": 2, "episode": 1, "parent_id": 20},
        ]
        s_list_sub_conflict = [
            {"id": "101", "name": "E01.sub", "size": 500, "parent_id": 10},
            {"id": "201", "name": "E01.idx", "size": 200, "parent_id": 20},
            {"id": "202", "name": "E01.sub", "size": 600, "parent_id": 20},
            {"id": "203", "name": "Show.S02E01.chs.idx", "size": 200, "parent_id": 20},
            {"id": "204", "name": "Show.S02E01.chs.sub", "size": 600, "parent_id": 20},
        ]
        logs: list[str] = []
        paired_a = pair_subtitles(v_list, s_list_sub_conflict, parsed=parsed, log_fn=logs.append)
        self.assertEqual(
            [s["name"] for s in paired_a],
            ["E01.sub", "Show.S02E01.chs.idx", "Show.S02E01.chs.sub"],
        )
        self.assertTrue(any("成对跳过残缺图形字幕" in m for m in logs))

        # 情况 B：.idx 已被占，导致同 stem 的 .idx + .sub 整对跳过
        s_list_idx_conflict = [
            {"id": "101", "name": "E01.idx", "size": 200, "parent_id": 10},
            {"id": "201", "name": "E01.idx", "size": 200, "parent_id": 20},
            {"id": "202", "name": "E01.sub", "size": 600, "parent_id": 20},
        ]
        paired_b = pair_subtitles(v_list, s_list_idx_conflict, parsed=parsed)
        self.assertEqual([s["name"] for s in paired_b], ["E01.idx"])

    def test_ed2k_subtitle_pairing_and_verified_files_preserves_metadata(self):
        v_link = "ed2k://|file|Movie.2024.1080p.mkv|2147483648|" + "a" * 32 + "|/"
        s_link = "ed2k://|file|Movie.2024.1080p.zh-Hans.ass|65536|" + "b" * 32 + "|/"
        nfo_link = "ed2k://|file|Movie.2024.nfo|1024|" + "c" * 32 + "|/"
        parsed = ParsedResource(
            is_media=True, title="Movie", year=2024, media_type="movie",
            ed2k=parse_ed2k("", [v_link, s_link, nfo_link]),
        )
        # describe_ed2k 只统计视频，不计入字幕
        desc = describe_ed2k(parsed)
        self.assertEqual(desc["videos"], 1)
        self.assertEqual(desc["size"], 2147483648)

        # ed2k 选集与伴随字幕配对 + DryRunStorage 完整落盘核验
        self.assertEqual(len(ed2k_listing(parsed)), 1)
        self.assertEqual(len(ed2k_subtitle_listing(parsed)), 1)
        storage = DryRunStorage()
        ctx = _make_ctx(parsed, save_dir_cid="1")
        manifest = asyncio.run(storage.prepare(ctx))
        ctx.ns("storage")["manifest"] = manifest
        self.assertEqual([f["name"] for f in manifest["files"]],
                         ["Movie.2024.1080p.mkv", "Movie.2024.1080p.zh-Hans.ass"])
        self.assertEqual(manifest["files"][1]["kind"], "subtitle")
        self.assertEqual(manifest["files"][1]["paired_video"], "Movie.2024.1080p.mkv")
        self.assertEqual(manifest["files"][1]["url"], s_link)

        receipt = asyncio.run(storage.save(ctx))
        landed = receipt["landed"]
        self.assertEqual(len(landed), 2)
        self.assertEqual(landed[1]["kind"], "subtitle")
        self.assertEqual(landed[1]["paired_video"], "Movie.2024.1080p.mkv")
        self.assertEqual(landed[1]["paired_video_id"], str(landed[0]["id"]))


class TestInventoryAndLibraryIsolation(unittest.TestCase):
    """不变量 ③：InventoryGate、media 画质核验、library 与 dedup 彻底过滤字幕。"""

    def test_inventory_signature_describe_and_rank_ignore_subtitles(self):
        ctx = _make_ctx(ParsedResource(is_media=True, title="Movie", year=2024, media_type="movie"))
        ctx.ns("storage")["manifest"] = {
            "files": [
                {"id": "10", "name": "Movie.2024.1080p.mkv", "size": 4 << 30, "sha1": "AA" * 20},
                {"id": "11", "name": "Movie.2024.2160p.4K.zh-Hans.ass", "size": 50_000,
                 "sha1": "BB" * 20, "kind": "subtitle", "paired_video": "Movie.2024.1080p.mkv"},
            ]
        }
        sigs = FileSignature.from_manifest_files(ctx.ns("storage")["manifest"]["files"])
        self.assertEqual([s.name for s in sigs], ["Movie.2024.1080p.mkv"])
        self.assertEqual(describe_manifest_files(ctx), "Movie.2024.1080p.mkv")
        # 4K 字幕绝不虚抬电影实测画质，也不破坏单正片长度判定
        self.assertEqual(incoming_movie_rank(ctx, strict_file=True), 3)
        self.assertEqual(file_resolution_rank(ctx.ns("storage")["manifest"]["files"][1]), 0)

        # 视频无清晰度标识时，4K 字幕绝不将其虚抬成 2160p
        ctx.ns("storage")["manifest"]["files"][0]["name"] = "Movie.2024.mkv"
        self.assertEqual(incoming_movie_rank(ctx, strict_file=True), 0)

        # 剧集按集画质核验忽略同集 4K 字幕
        tv_ctx = _make_ctx(ParsedResource(is_media=True, title="Show", media_type="tv", season=1, episodes=[1]))
        tv_ctx.ns("storage")["manifest"] = {
            "files": [
                {"id": "1", "name": "Show.S01E01.720p.mkv", "season": 1, "episode": 1},
                {"id": "2", "name": "Show.S01E01.2160p.4K.ass", "kind": "subtitle",
                 "paired_video": "Show.S01E01.720p.mkv", "season": 1, "episode": 1},
            ]
        }
        self.assertEqual(incoming_pair_rank(tv_ctx, 1, 1, strict_file=True), 2)

        # dedup 快照画质索引忽略字幕且正确回退单正片视频
        import json
        snap = json.dumps({
            "parsed": {"resolution": None},
            "meta": {"storage": {
                "manifest": {"files": []},
                "landed": [
                    {"id": "10", "name": "Show.S01E01.1080p.mkv"},
                    {"id": "11", "name": "Show.S01E01.2160p.4K.ass", "kind": "subtitle"},
                ],
            }},
        })
        _, fallback = _task_rank_index(snap)
        self.assertEqual(fallback, 3)

    def test_recheck_manifest_prunes_paired_subtitles_when_episodes_already_stored(self):
        with fast_store_pragmas():
            store = Store(":memory:")
            reg = discover()
            cfg = normalize_config(MANUAL_REGEX)
            pl = Pipeline(reg, store, cfg)
            gate = InventoryGate(pl)

            # 预先登记 E01 已入库
            from tests.fakes import done_task
            done = done_task(store, "prev-1", title="测试剧", episodes=(1,), season=1, tmdbid=999)
            done_cid = done.save_dir_cid

            ctx = _make_ctx(
                ParsedResource(is_media=True, title="测试剧", media_type="tv", season=1, episodes=[1, 2],
                               share_code="sh1", raw_fields={"tmdbid": 999}),
                save_dir_cid=done_cid,
                task_id="recheck-sub-1",
            )
            ctx.meta["tmdb"] = {"matched": True, "tmdbid": 999, "kind": "tv"}
            ctx.ns("storage").update(
                provider="p115",
                phase="ready",
                identity={"provider": "p115", "cid": done_cid, "share_code": "sh1",
                          "title": "测试剧", "season": 1, "episodes": [1, 2]},
                manifest={
                    "to_cid": int(done_cid),
                    "staging_cid": 99,
                    "season": 1,
                    "episodes": [1, 2],
                    "pairs": [[1, 1], [1, 2]],
                    "files": [
                        {"id": "1", "name": "Show.S01E01.1080p.mkv", "season": 1, "episode": 1},
                        {"id": "2", "name": "Show.S01E02.1080p.mkv", "season": 1, "episode": 2},
                        {"id": "11", "name": "Show.S01E01.1080p.chs.ass", "kind": "subtitle",
                         "paired_video": "Show.S01E01.1080p.mkv", "paired_video_id": "1"},
                        {"id": "12", "name": "Show.S01E02.1080p.chs.ass", "kind": "subtitle",
                         "paired_video": "Show.S01E02.1080p.mkv", "paired_video_id": "2"},
                    ],
                },
            )
            store.save_task(ctx)
            storage = SimpleNamespace(name="p115")
            ok = asyncio.run(gate.recheck_manifest(
                ctx, storage, "p115",
                adopt_manifest=pl._adopt_manifest,
                content_keys=pl._content_keys,
            ))
            self.assertTrue(ok)
            remaining = ctx.ns("storage")["manifest"]["files"]
            self.assertEqual([f["name"] for f in remaining],
                             ["Show.S01E02.1080p.mkv", "Show.S01E02.1080p.chs.ass"])
            self.assertEqual(ctx.ns("storage")["manifest"]["pairs"], [[1, 2]])

            # 若 E02 也已入库，整单应跳过，绝不孤立转存残留字幕
            done_task(store, "prev-2", title="测试剧", episodes=(2,), season=1, tmdbid=999)
            ok2 = asyncio.run(gate.recheck_manifest(
                ctx, storage, "p115",
                adopt_manifest=pl._adopt_manifest,
                content_keys=pl._content_keys,
            ))
            self.assertFalse(ok2)
            self.assertEqual(ctx.state, TaskState.SKIPPED)

    def test_group_library_filters_subtitles_for_survival_rank_and_counts(self):
        movie_snap = {
            "task_id": "t-movie",
            "updated_at": 1000,
            "save_dir_alias": "电影",
            "parsed": {
                "title": "沙丘", "year": 2024, "media_type": "movie",
                "resolution": "1080p", "raw_fields": {"tmdbid": 693134},
            },
            "meta": {
                "tmdb": {"matched": True, "kind": "movie"},
                "storage": {
                    "provider": "p115",
                    "manifest": {"files": [
                        {"id": "101", "name": "Dune.2024.1080p.mkv", "size": 5 << 30},
                        {"id": "102", "name": "Dune.2024.2160p.4K.zh-Hans.ass", "size": 80_000,
                         "kind": "subtitle", "paired_video": "Dune.2024.1080p.mkv"},
                    ]},
                    "landed": [
                        {"id": "101", "name": "Dune.2024.1080p.mkv", "size": 5 << 30},
                        {"id": "102", "name": "Dune.2024.2160p.4K.zh-Hans.ass", "size": 80_000,
                         "kind": "subtitle", "paired_video": "Dune.2024.1080p.mkv"},
                    ],
                },
                "organize": {
                    "plan": [
                        {"src_id": "101", "src_name": "Dune.2024.1080p.mkv",
                         "target_dir": "沙丘 (2024)", "target_name": "沙丘 (2024) - 1080p.mkv"},
                        {"src_id": "102", "src_name": "Dune.2024.2160p.4K.zh-Hans.ass",
                         "target_dir": "沙丘 (2024)", "target_name": "沙丘 (2024) - 2160p.zh-Hans.ass",
                         "kind": "subtitle", "paired_src_id": "101"},
                    ],
                },
            },
        }
        groups = library.group_library([movie_snap])
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g["best_rank"], 3)
        self.assertEqual(g["resolution"], "1080p")
        self.assertEqual(g["file_count"], 1)
        self.assertEqual(g["bytes"], 5 << 30)
        self.assertEqual(g["files"], ["沙丘 (2024)/沙丘 (2024) - 1080p.mkv"])

        # 正片视频被洗版替换删除后，即使盘里还留着 .ass 字幕（id=102 未在 replaced 中），旧任务不再计为在库作品
        self.assertEqual(library.group_library([movie_snap], replaced={"101"}), [])

        # 剧集部分集被替换时，残留该集字幕不影响 partial_loss、file_count 与在库集数
        tv_snap = {
            "task_id": "t-tv",
            "updated_at": 2000,
            "save_dir_alias": "剧集",
            "parsed": {
                "title": "番剧", "year": 2025, "media_type": "tv", "season": 1, "episodes": [1, 2],
                "raw_fields": {"tmdbid": 8888},
            },
            "meta": {
                "tmdb": {"matched": True, "kind": "tv"},
                "storage": {
                    "provider": "p115",
                    "manifest": {
                        "pairs": [[1, 1], [1, 2]],
                        "files": [
                            {"id": "201", "name": "Anime.S01E01.2160p.mkv", "size": 2 << 30, "season": 1, "episode": 1},
                            {"id": "202", "name": "Anime.S01E01.2160p.ass", "size": 50_000,
                             "kind": "subtitle", "paired_video": "Anime.S01E01.2160p.mkv"},
                            {"id": "203", "name": "Anime.S01E02.1080p.mkv", "size": 1 << 30, "season": 1, "episode": 2},
                            {"id": "204", "name": "Anime.S01E02.2160p.4K.ass", "size": 50_000,
                             "kind": "subtitle", "paired_video": "Anime.S01E02.1080p.mkv"},
                        ],
                    },
                    "landed": [
                        {"id": "201", "name": "Anime.S01E01.2160p.mkv", "size": 2 << 30},
                        {"id": "202", "name": "Anime.S01E01.2160p.ass", "size": 50_000, "kind": "subtitle"},
                        {"id": "203", "name": "Anime.S01E02.1080p.mkv", "size": 1 << 30},
                        {"id": "204", "name": "Anime.S01E02.2160p.4K.ass", "size": 50_000, "kind": "subtitle"},
                    ],
                },
            },
        }
        tv_groups = library.group_library([tv_snap], replaced={"201"})
        self.assertEqual(len(tv_groups), 1)
        self.assertEqual(tv_groups[0]["seasons"], {"1": [2]})
        self.assertEqual(tv_groups[0]["file_count"], 1)
        self.assertEqual(tv_groups[0]["best_rank"], 3)


class TestOrganizerSubtitles(unittest.TestCase):
    """不变量 ④：Organizer Jellyfin/Emby 改名、冲突协同与批量移动核验。"""

    def setUp(self):
        runtime.set_process_config(normalize_config({
            "plugins": {"organizer": {
                "naming": {
                    "movie": "{{ title }} ({{ year }})/{{ title }} ({{ year }}) - {{ videoFormat }}{{ fileExt }}",
                    "tv": "{{ title }} ({{ year }})/Season {{ season|pad2 }}/{{ title }} - {{ season_episode }} - 第 {{ episode }} 集 - {{ videoFormat }}{{ fileExt }}",
                },
                "conflict": "manual",
            }},
        }))
        self.org = Organizer()

    def test_guess_from_names_contract_unchanged(self):
        guessed = guess_from_names(["葬送的芙莉莲.S01E01.1080p.mkv", "葬送的芙莉莲.S01E02.1080p.mkv"])
        self.assertEqual(guessed, {
            "title": "葬送的芙莉莲", "year": None, "media_type": "tv", "season": 1, "episodes": [1, 2],
        })

    def test_build_plan_jellyfin_emby_naming_tags_dedup_and_idx_sub_pairs(self):
        # 1) 剧集：stem 后缀规范化 + 语言/双语/特效标签提取 + 主视频始终排在伴随字幕前
        tv = ParsedResource(is_media=True, media_type="tv", title="葬送的芙莉莲", year=2023,
                            season=1, episodes=[1], resolution="2160p")
        landed_tv = [
            {"id": "10", "name": "Frieren.S01E01.2160p.mkv", "size": 2 << 30},
            {"id": "11", "name": "Frieren.S01E01.2160p.zh-Hans.ass", "size": 1000,
             "kind": "subtitle", "paired_video": "Frieren.S01E01.2160p.mkv", "paired_video_id": "10"},
            {"id": "12", "name": "Frieren.S01E01.2160p_chs.srt", "size": 1001,
             "kind": "subtitle", "paired_video": "Frieren.S01E01.2160p.mkv", "paired_video_id": "10"},
            {"id": "13", "name": "Frieren.S01E01.2160p[简英].ass", "size": 1002,
             "kind": "subtitle", "paired_video": "Frieren.S01E01.2160p.mkv", "paired_video_id": "10"},
            {"id": "14", "name": "S01E01.zh-Hant.forced.ass", "size": 1003,
             "kind": "subtitle", "paired_video": "Frieren.S01E01.2160p.mkv", "paired_video_id": "10"},
            {"id": "15", "name": "[某组] 01 [简日][特效].ass", "size": 1004,
             "kind": "subtitle", "paired_video": "Frieren.S01E01.2160p.mkv", "paired_video_id": "10"},
            {"id": "16", "name": "E01.chs&eng.srt", "size": 1005,
             "kind": "subtitle", "paired_video": "Frieren.S01E01.2160p.mkv", "paired_video_id": "10"},
            {"id": "17", "name": "S01E01.srt", "size": 1006,
             "kind": "subtitle", "paired_video": "Frieren.S01E01.2160p.mkv", "paired_video_id": "10"},
        ]
        plan = build_plan(tv, landed_tv)
        self.assertEqual(plan[0]["src_id"], "10")
        self.assertNotIn("kind", plan[0])
        base = "葬送的芙莉莲 - S01E01 - 第 1 集 - 2160p"
        self.assertEqual(plan[0]["target_name"], f"{base}.mkv")
        sub_targets = {item["src_id"]: (item["target_dir"], item["target_name"], item["kind"], item["paired_src_id"])
                       for item in plan[1:]}
        expected_dir = "葬送的芙莉莲 (2023)/Season 01"
        self.assertEqual(sub_targets["11"], (expected_dir, f"{base}.zh-Hans.ass", "subtitle", "10"))
        self.assertEqual(sub_targets["12"], (expected_dir, f"{base}.chs.srt", "subtitle", "10"))
        self.assertEqual(sub_targets["13"], (expected_dir, f"{base}.简英.ass", "subtitle", "10"))
        self.assertEqual(sub_targets["14"], (expected_dir, f"{base}.zh-Hant.forced.ass", "subtitle", "10"))
        self.assertEqual(sub_targets["15"], (expected_dir, f"{base}.简日.特效.ass", "subtitle", "10"))
        self.assertEqual(sub_targets["16"], (expected_dir, f"{base}.chs&eng.srt", "subtitle", "10"))
        self.assertEqual(sub_targets["17"], (expected_dir, f"{base}.srt", "subtitle", "10"))

        # 2) 电影：多同名字幕序号消重 + .idx/.sub 同前缀成对保持 + 无显式 paired_video 时回退配对
        movie = ParsedResource(is_media=True, media_type="movie", title="星际穿越", year=2014, resolution="2160p")
        landed_movie = [
            {"id": "20", "name": "Interstellar.2014.2160p.mkv", "size": 10 << 30},
            {"id": "21", "name": "a.chs.ass", "size": 100},
            {"id": "22", "name": "b.chs.ass", "size": 100},
            {"id": "23", "name": "x.ass", "size": 100},
            {"id": "24", "name": "y.ass", "size": 100},
            {"id": "25", "name": "pair1.chs.idx", "size": 200},
            {"id": "26", "name": "pair1.chs.sub", "size": 800},
            {"id": "27", "name": "pair2.chs.idx", "size": 200},
            {"id": "28", "name": "pair2.chs.sub", "size": 800},
        ]
        m_plan = build_plan(movie, landed_movie)
        self.assertEqual(m_plan[0]["src_id"], "20")
        m_base = "星际穿越 (2014) - 2160p"
        by_id = {item["src_id"]: item["target_name"] for item in m_plan[1:]}
        self.assertEqual(by_id["21"], f"{m_base}.chs.ass")
        self.assertEqual(by_id["22"], f"{m_base}.chs.2.ass")
        self.assertEqual(by_id["23"], f"{m_base}.ass")
        self.assertEqual(by_id["24"], f"{m_base}.2.ass")
        self.assertEqual(by_id["25"], f"{m_base}.chs.idx")
        self.assertEqual(by_id["26"], f"{m_base}.chs.sub")
        self.assertEqual(by_id["27"], f"{m_base}.chs.2.idx")
        self.assertEqual(by_id["28"], f"{m_base}.chs.2.sub")

    def _run_organizer(self, drive: TrackingDrive, p: ParsedResource,
                       staged_files: list[tuple[str, int, dict | None]], *, conflict: str = "manual",
                       resolve: str | None = None) -> PipelineContext:
        cfg = normalize_config({
            "plugins": {"organizer": {
                "naming": {
                    "movie": "{{ title }} ({{ year }})/{{ title }} ({{ year }}) - {{ videoFormat }}{{ fileExt }}",
                    "tv": "{{ title }} ({{ year }})/Season {{ season|pad2 }}/{{ title }} - {{ season_episode }} - {{ videoFormat }}{{ fileExt }}",
                },
                "conflict": conflict,
            }},
        })
        stage_cid = drive.mkdir(1, ".reelay-org-test")
        landed: list[dict] = []
        manifest_files: list[dict] = []
        for name, size, extra in staged_files:
            fid = drive.add(stage_cid, name, size=size)
            rec = {"id": str(fid), "name": name, "size": size, "sha1": None, "is_dir": False, **(extra or {})}
            landed.append(rec)
            manifest_files.append(dict(rec))
        ctx = _make_ctx(p, save_dir_cid="1", task_id="org-test")
        ctx.ns("storage").update(
            manifest={"to_cid": 1, "staging_cid": stage_cid, "files": manifest_files},
            landed=landed,
        )
        if resolve:
            ctx.ns("organize")["resolve"] = resolve
        ctx.result = {"verified": True}
        with runtime.scope(cfg, services=_DummyServices(drive)):
            asyncio.run(self.org.run(ctx))
        return ctx

    def test_apply_sync_batch_moves_video_and_subtitles_via_move_many(self):
        drive = TrackingDrive()
        movie = ParsedResource(is_media=True, media_type="movie", title="星际穿越", year=2014, resolution="2160p")
        ctx = self._run_organizer(drive, movie, [
            ("Interstellar.2014.2160p.mkv", 10_000, None),
            ("Interstellar.2014.2160p.zh-Hans.ass", 500, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
            ("Interstellar.2014.2160p.eng.srt", 400, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
        ])
        self.assertTrue(ctx.ns("organize")["applied"])
        # 主视频与 2 个伴随字幕合为单次 move_many 批量移动
        self.assertEqual(len(drive.move_many_calls), 1)
        self.assertEqual(len(drive.move_many_calls[0][0]), 3)
        self.assertEqual(drive.move_calls, [])
        target_cid = drive.move_many_calls[0][1]
        final_names = sorted(x["name"] for x in drive.iterdir(target_cid))
        self.assertEqual(final_names, [
            "星际穿越 (2014) - 2160p.eng.srt",
            "星际穿越 (2014) - 2160p.mkv",
            "星际穿越 (2014) - 2160p.zh-Hans.ass",
        ])

    def test_apply_sync_subtitle_follows_main_video_skip(self):
        drive = TrackingDrive()
        movie_dir = drive.mkdir(1, "星际穿越 (2014)")
        old_vid = drive.add(movie_dir, "星际穿越 (2014) - 2160p.mkv", size=10_000)
        old_sub = drive.add(movie_dir, "星际穿越 (2014) - 2160p.zh-Hans.ass", size=300)

        movie = ParsedResource(is_media=True, media_type="movie", title="星际穿越", year=2014, resolution="2160p")
        ctx = self._run_organizer(drive, movie, [
            ("Interstellar.2014.2160p.mkv", 10_000, None),
            ("Interstellar.2014.2160p.zh-Hans.ass", 500, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
            ("Interstellar.2014.2160p.eng.srt", 400, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
        ], conflict="skip")

        self.assertTrue(ctx.ns("organize")["applied"])
        # 目标目录只保留旧视频与旧字幕，新字幕绝不移入污染
        remaining_ids = {x["id"] for x in drive.iterdir(movie_dir)}
        self.assertEqual(remaining_ids, {old_vid, old_sub})
        # 新视频与两个伴随字幕全部从暂存目录删除，暂存目录清空后被移除
        self.assertEqual(len(ctx.ns("organize")["skipped_ids"]), 3)
        self.assertFalse(any(x["name"] == ".reelay-org-test" for x in drive.iterdir(1)))

    def test_apply_sync_subtitle_follows_main_video_suffix(self):
        drive = TrackingDrive()
        movie_dir = drive.mkdir(1, "星际穿越 (2014)")
        drive.add(movie_dir, "星际穿越 (2014) - 2160p.mkv", size=10_000)
        drive.add(movie_dir, "星际穿越 (2014) - 2160p.chs.ass", size=300)

        movie = ParsedResource(is_media=True, media_type="movie", title="星际穿越", year=2014, resolution="2160p")
        ctx = self._run_organizer(drive, movie, [
            ("Interstellar.2014.2160p.mkv", 10_000, None),
            ("Interstellar.2014.2160p.chs.ass", 500, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
            ("Interstellar.2014.2160p.cht.idx", 200, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
            ("Interstellar.2014.2160p.cht.sub", 700, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
        ], conflict="suffix")

        self.assertTrue(ctx.ns("organize")["applied"])
        final_names = sorted(x["name"] for x in drive.iterdir(movie_dir))
        self.assertEqual(final_names, [
            "星际穿越 (2014) - 2160p (2).chs.ass",
            "星际穿越 (2014) - 2160p (2).cht.idx",
            "星际穿越 (2014) - 2160p (2).cht.sub",
            "星际穿越 (2014) - 2160p (2).mkv",
            "星际穿越 (2014) - 2160p.chs.ass",
            "星际穿越 (2014) - 2160p.mkv",
        ])

    def test_apply_sync_same_name_subtitle_overwrites_safely_without_manual_conflict(self):
        drive = TrackingDrive()
        movie_dir = drive.mkdir(1, "星际穿越 (2014)")
        old_sub = drive.add(movie_dir, "星际穿越 (2014) - 2160p.chs.ass", size=300)

        movie = ParsedResource(is_media=True, media_type="movie", title="星际穿越", year=2014, resolution="2160p")
        # 即便 conflict="manual"，目标目录已有同名字幕也应安全删除覆盖，绝不卡 manual 或污染 conflicts
        ctx = self._run_organizer(drive, movie, [
            ("Interstellar.2014.2160p.mkv", 10_000, None),
            ("Interstellar.2014.2160p.chs.ass", 500, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
        ], conflict="manual")

        self.assertTrue(ctx.ns("organize")["applied"])
        self.assertEqual(ctx.ns("organize").get("conflicts"), [])
        self.assertIn(old_sub, drive.deleted_ids)
        entries = {x["name"]: x for x in drive.iterdir(movie_dir)}
        self.assertEqual(entries["星际穿越 (2014) - 2160p.chs.ass"]["size"], 500)
        self.assertEqual(entries["星际穿越 (2014) - 2160p.mkv"]["size"], 10_000)

    def test_apply_sync_refuses_to_overwrite_non_subtitle_with_same_name(self):
        drive = TrackingDrive()
        movie_dir = drive.mkdir(1, "星际穿越 (2014)")
        # 防御性场景：目标目录有一个同名目录（非字幕），不得误删
        non_sub_dir = drive.mkdir(movie_dir, "星际穿越 (2014) - 2160p.chs.ass")

        movie = ParsedResource(is_media=True, media_type="movie", title="星际穿越", year=2014, resolution="2160p")
        ctx = self._run_organizer(drive, movie, [
            ("Interstellar.2014.2160p.mkv", 10_000, None),
            ("Interstellar.2014.2160p.chs.ass", 500, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
        ], conflict="manual")

        self.assertFalse(ctx.ns("organize")["applied"])
        self.assertIn("非字幕同名项", ctx.ns("organize")["error"])
        self.assertNotIn(non_sub_dir, drive.deleted_ids)

    def test_end_to_end_dryrun_share_with_subtitles_and_organizer(self):
        class CustomDryRunStorage(DryRunStorage):
            def __init__(self, tree_share: CountingTreeShare) -> None:
                super().__init__()
                self._tree = tree_share

            def _share_for(self, parsed):
                return self._tree

        share = CountingTreeShare({
            0: [
                {"id": 1, "parent_id": 0, "name": "Show.S01E01.2160p.mkv", "size": 2 << 30, "is_dir": False},
                {"id": 2, "parent_id": 0, "name": "Show.S01E02.2160p.mkv", "size": 2 << 30, "is_dir": False},
                {"id": 10, "parent_id": 0, "name": "Subs", "is_dir": True},
            ],
            10: [
                {"id": 11, "parent_id": 10, "name": "Show.S01E01.2160p.zh-Hans.ass", "size": 40_000, "is_dir": False},
                {"id": 12, "parent_id": 10, "name": "S01E02.简英.srt", "size": 30_000, "is_dir": False},
            ],
        })
        storage = CustomDryRunStorage(share)
        parsed = ParsedResource(
            is_media=True, media_type="tv", title="三体", year=2023,
            season=1, episodes=[1, 2], resolution="2160p", share_code="swsub123",
        )
        ctx = _make_ctx(parsed, save_dir_cid="1", task_id="e2e-sub")
        manifest = asyncio.run(storage.prepare(ctx))
        ctx.ns("storage")["manifest"] = manifest
        receipt = asyncio.run(storage.save(ctx))
        ctx.ns("storage")["landed"] = receipt["landed"]
        ctx.result = receipt

        cfg = runtime.get_config()
        with runtime.scope(cfg, services=SimpleNamespace(storage_for=lambda _c: storage, save_task=lambda _c: None)):
            asyncio.run(self.org.run(ctx))

        self.assertTrue(ctx.ns("organize")["applied"])
        tree_lines = storage.drive.tree(1)
        joined = "\n".join(tree_lines)
        self.assertIn("三体 - S01E01 - 第 1 集 - 2160p.mkv", joined)
        self.assertIn("三体 - S01E01 - 第 1 集 - 2160p.zh-Hans.ass", joined)
        self.assertIn("三体 - S01E02 - 第 2 集 - 2160p.mkv", joined)
        self.assertIn("三体 - S01E02 - 第 2 集 - 2160p.简英.srt", joined)
        # 确认 verified_files 已把字幕配对元信息写入 landed
        sub_landed = [f for f in receipt["landed"] if f.get("kind") == "subtitle"]
        self.assertEqual(len(sub_landed), 2)
        self.assertEqual(
            {s["paired_video"] for s in sub_landed},
            {"Show.S01E01.2160p.mkv", "Show.S01E02.2160p.mkv"},
        )
        # verified_files 单独验证
        v_out = verified_files(manifest["files"], [
            {"id": "901", "name": f["name"], "size": f["size"], "sha1": f["sha1"], "is_dir": False}
            if i == 0 else
            {"id": str(901 + i), "name": f["name"], "size": f["size"], "sha1": f["sha1"], "is_dir": False}
            for i, f in enumerate(manifest["files"])
        ])
        self.assertEqual(v_out[2]["kind"], "subtitle")
        self.assertEqual(v_out[2]["paired_video_id"], "901")

    def test_manual_conflict_resolve_replace_and_skip_coordinate_subtitles(self):
        # 1) manual 冲突后人工选择 replace：主视频覆盖，同名字幕安全覆盖且不再次卡 manual
        drive = TrackingDrive()
        movie_dir = drive.mkdir(1, "星际穿越 (2014)")
        old_vid = drive.add(movie_dir, "星际穿越 (2014) - 2160p.mkv", size=9_000)
        old_sub = drive.add(movie_dir, "星际穿越 (2014) - 2160p.chs.ass", size=300)
        movie = ParsedResource(is_media=True, media_type="movie", title="星际穿越", year=2014, resolution="2160p")
        ctx = self._run_organizer(drive, movie, [
            ("Interstellar.2014.2160p.mkv", 10_000, None),
            ("Interstellar.2014.2160p.chs.ass", 550, {"kind": "subtitle", "paired_video": "Interstellar.2014.2160p.mkv"}),
        ], conflict="manual")
        self.assertFalse(ctx.ns("organize")["applied"])
        self.assertIn("pending_conflict", ctx.ns("organize"))

        ctx.ns("organize")["resolve"] = "replace"
        cfg = normalize_config({
            "plugins": {"organizer": {
                "naming": {
                    "movie": "{{ title }} ({{ year }})/{{ title }} ({{ year }}) - {{ videoFormat }}{{ fileExt }}",
                    "tv": "{{ title }} ({{ year }})/Season {{ season|pad2 }}/{{ title }} - {{ season_episode }} - {{ videoFormat }}{{ fileExt }}",
                },
                "conflict": "manual",
            }},
        })
        with runtime.scope(cfg, services=_DummyServices(drive)):
            asyncio.run(self.org.run(ctx))
        self.assertTrue(ctx.ns("organize")["applied"])
        self.assertIn(old_vid, drive.deleted_ids)
        self.assertIn(old_sub, drive.deleted_ids)
        entries = {x["name"]: x for x in drive.iterdir(movie_dir)}
        self.assertEqual(entries["星际穿越 (2014) - 2160p.mkv"]["size"], 10_000)
        self.assertEqual(entries["星际穿越 (2014) - 2160p.chs.ass"]["size"], 550)
        # conflicts 只记录视频覆盖，不记录字幕覆盖
        self.assertEqual(len(ctx.ns("organize")["conflicts"]), 1)
        self.assertEqual(ctx.ns("organize")["conflicts"][0]["existing_id"], str(old_vid))

        # 2) upgrade 模式下新视频画质更差走 skip，伴随字幕跟随删除，不污染目标目录
        drive2 = TrackingDrive()
        movie_dir2 = drive2.mkdir(1, "星际穿越 (2014)")
        keep_vid = drive2.add(movie_dir2, "星际穿越 (2014) - 2160p.mkv", size=20_000)
        movie_1080 = ParsedResource(is_media=True, media_type="movie", title="星际穿越", year=2014, resolution="1080p")
        ctx2 = self._run_organizer(drive2, movie_1080, [
            ("Interstellar.2014.1080p.mkv", 5_000, None),
            ("Interstellar.2014.1080p.chs.ass", 500, {"kind": "subtitle", "paired_video": "Interstellar.2014.1080p.mkv"}),
        ], conflict="upgrade")
        self.assertTrue(ctx2.ns("organize")["applied"])
        self.assertEqual([x["id"] for x in drive2.iterdir(movie_dir2)], [keep_vid])
        self.assertEqual(len(ctx2.ns("organize")["skipped_ids"]), 2)


class TestP115StorageSubtitles(unittest.TestCase):
    """验证 P115Storage.prepare / save 全链路：零额外请求遍历、一次 receive 转存、读回核验保留字幕元信息。"""

    def test_p115_prepare_and_save_transfers_paired_subtitles_and_preserves_landed_metadata(self):
        from unittest.mock import patch

        from reelay.providers.storage.p115 import P115Storage
        from tests.test_storage import Cloud

        cloud = Cloud()
        # 构造带 Subs 子目录的 115 分享树
        cloud.shares["subshare"] = [
            {"id": "501", "parent_id": 0, "name": "Film.2024.2160p.mkv", "size": 4 << 30,
             "sha1": "1" * 40, "is_dir": False},
            {"id": "502", "parent_id": 0, "name": "Subs", "size": 0, "is_dir": True},
            {"id": "503", "parent_id": 502, "name": "Film.2024.2160p.zh-Hans.ass", "size": 64_000,
             "sha1": "2" * 40, "is_dir": False},
            {"id": "504", "parent_id": 502, "name": "Trailer.chs.srt", "size": 2_000,
             "sha1": "3" * 40, "is_dir": False},
        ]
        # 让 share_snap 按 cid 返回对应目录项（模拟真实 115 多级目录分享）
        snap_cids: list[int] = []

        def fake_share_snap(payload, **kwargs):
            cid = int(payload.get("cid", 0))
            snap_cids.append(cid)
            items = [x for x in cloud.shares[payload["share_code"]] if int(x["parent_id"]) == cid]
            raw = [
                {"cid": str(x["id"]), "pid": str(cid), "n": x["name"]}
                if x["is_dir"]
                else {"fid": str(x["id"]), "cid": str(cid), "n": x["name"], "s": x["size"], "sha": x.get("sha1", "")}
                for x in items
            ]
            return {"state": True, "data": {"shareinfo": {"forbid_reason": ""}, "count": len(raw), "list": raw}}

        cloud.share_snap = fake_share_snap

        class DummyAuth:
            has_cookie = True

            def cookie_client(self):
                return cloud

            def mkdir(self, parent, name):
                created = cloud.add({"name": name, "is_dir": True, "size": 0}, int(parent))
                return {"id": created["id"]}

            def delete(self, ids):
                for fid in ids:
                    cloud.items.pop(int(fid), None)

        storage = P115Storage(auth=DummyAuth())
        parsed = ParsedResource(
            is_media=True, media_type="movie", title="Film", year=2024,
            resolution="2160p", share_code="subshare", receive_code="abcd",
        )
        ctx = _make_ctx(parsed, save_dir_cid="1", task_id="p115-sub-1")
        with patch.dict("sys.modules", {"p115client": cloud.sdk()}):
            runtime.set_process_config(normalize_config({}))
            manifest = asyncio.run(storage.prepare(ctx))
            # share_problem(cid=0) + walk(cid=0) + walk(cid=502)：零额外无界请求
            self.assertEqual(snap_cids, [0, 0, 502])
            self.assertEqual(
                [f["name"] for f in manifest["files"]],
                ["Film.2024.2160p.mkv", "Film.2024.2160p.zh-Hans.ass"],
            )
            self.assertEqual(manifest["files"][1]["kind"], "subtitle")
            self.assertEqual(manifest["files"][1]["paired_video"], "Film.2024.2160p.mkv")

            ctx.ns("storage")["manifest"] = manifest
            receipt = asyncio.run(storage.save(ctx))
            self.assertTrue(receipt["storage_verified"])
            recv_calls = [c for c in cloud.calls if c[0] == "receive"]
            self.assertEqual(len(recv_calls), 1)
            self.assertEqual(recv_calls[0][3], ["501", "503"])
            self.assertEqual(len(receipt["landed"]), 2)
            self.assertEqual(receipt["landed"][1]["kind"], "subtitle")
            self.assertEqual(receipt["landed"][1]["paired_video"], "Film.2024.2160p.mkv")
            self.assertEqual(receipt["landed"][1]["paired_video_id"], str(receipt["landed"][0]["id"]))

            # 关闭 include_subtitles 后仅转存正片视频
            ctx_off = _make_ctx(parsed, source_rule={"include_subtitles": False},
                                save_dir_cid="1", task_id="p115-sub-off")
            manifest_off = asyncio.run(storage.prepare(ctx_off))
            self.assertEqual([f["name"] for f in manifest_off["files"]], ["Film.2024.2160p.mkv"])


class TestPartialLandingWithSubtitles(unittest.TestCase):
    """部分落地（accept_partial）与外挂字幕的边界防护（漏洞 1A & 1B）。"""

    def test_subtitle_only_landing_marks_valid_subset_but_never_exposes_or_accepts_partial(self):
        from unittest.mock import patch

        from reelay.core.contracts import TransferUncertain
        from reelay.providers.storage import p115 as p115_mod
        from reelay.providers.storage.p115 import P115Storage

        expected = [
            {"id": "h-vid", "name": "Movie.2024.2160p.mkv", "size": 20 << 30, "sha1": None, "is_dir": False},
            {"id": "h-sub", "name": "Movie.2024.2160p.chs.srt", "size": 50_000, "sha1": None, "is_dir": False,
             "kind": "subtitle", "paired_video": "Movie.2024.2160p.mkv", "paired_video_id": "h-vid"},
        ]
        actual_sub_only = [
            {"id": "902", "name": "Movie.2024.2160p.chs.srt", "size": 50_000, "sha1": None, "is_dir": False},
        ]

        # 1) verified_files：仅字幕落地时设 valid_subset=True，但不设 partial（禁止开放 accept_partial）
        with self.assertRaises(TransferUncertain) as cm:
            verified_files(expected, actual_sub_only)
        self.assertTrue(getattr(cm.exception, "valid_subset", False))
        self.assertIsNone(getattr(cm.exception, "partial", None))

        # 2) _partial_receipt：硬拒绝 0 视频部分接收
        manifest = {"to_cid": 1, "staging_cid": 99, "files": expected}
        with self.assertRaisesRegex(TransferUncertain, "尚未有正片视频落地"):
            ShareStorage()._partial_receipt(manifest, actual_sub_only)

        # 3) _cloud_verify_sync：电驴字幕先到而正片仍在下载时正常查询并汇报下载进度，且绝不暴露 partial
        storage = P115Storage()
        with patch.object(storage, "_require_client", return_value=object()), \
                patch.object(storage, "_staged", return_value=actual_sub_only), \
                patch.object(
                    p115_mod, "cloud_tasks",
                    return_value={"h-vid": {"status": 1, "percentDone": 25.0, "display_status": "downloading"}},
                ):
            with self.assertRaises(TransferUncertain) as cloud_cm:
                storage._cloud_verify_sync(manifest)
        self.assertIn("115 云下载还没完成", str(cloud_cm.exception))
        self.assertIn("已到 1/2 个文件", str(cloud_cm.exception))
        self.assertIn("进度 25%", str(cloud_cm.exception))
        self.assertTrue(getattr(cloud_cm.exception, "valid_subset", False))
        self.assertIsNone(getattr(cloud_cm.exception, "partial", None))

        # 4) Pipeline._accept_partial 同样硬防第三方存储返回 0 视频回执
        with fast_store_pragmas():
            store = Store(":memory:")
            reg = discover()
            pl = Pipeline(reg, store, normalize_config(MANUAL_REGEX))
            ctx = _make_ctx(ParsedResource(is_media=True, media_type="movie", title="Movie", year=2024))
            ctx.ns("storage")["manifest"] = manifest
            with self.assertRaisesRegex(TransferUncertain, "尚未有正片视频落地"):
                pl._accept_partial(ctx, {
                    "landed": [actual_sub_only[0] | {"kind": "subtitle", "paired_video": "Movie.2024.2160p.mkv"}],
                    "missing": ["Movie.2024.2160p.mkv"],
                })
            store.close()

    def test_verified_files_and_enrich_landed_handle_partial_video_and_clear_unlanded_paired_id(self):
        from reelay.core.contracts import TransferUncertain

        # 剧集 2 集 + 2 字幕 + 1 对 .idx/.sub：pair_subtitles 应写明 vobsub_partner
        v_list = [
            {"id": "10", "name": "Show.S01E01.1080p.mkv", "season": 1, "episode": 1, "parent_id": 0},
            {"id": "20", "name": "Show.S01E02.1080p.mkv", "season": 1, "episode": 2, "parent_id": 0},
        ]
        s_list = [
            {"id": "11", "name": "Show.S01E01.1080p.chs.srt", "size": 500, "parent_id": 0},
            {"id": "12", "name": "Show.S01E01.1080p.chs.idx", "size": 200, "parent_id": 0},
            {"id": "13", "name": "Show.S01E01.1080p.chs.sub", "size": 800, "parent_id": 0},
            {"id": "21", "name": "Show.S01E02.1080p.chs.srt", "size": 520, "parent_id": 0},
        ]
        parsed = ParsedResource(is_media=True, media_type="tv", title="Show", season=1, episodes=[1, 2])
        paired = pair_subtitles(v_list, s_list, parsed=parsed)
        by_name = {s["name"]: s for s in paired}
        self.assertEqual(by_name["Show.S01E01.1080p.chs.idx"]["vobsub_partner"], "Show.S01E01.1080p.chs.sub")
        self.assertEqual(by_name["Show.S01E01.1080p.chs.sub"]["vobsub_partner"], "Show.S01E01.1080p.chs.idx")
        self.assertNotIn("vobsub_partner", by_name["Show.S01E01.1080p.chs.srt"])

        expected = [
            {"id": "10", "name": "Show.S01E01.1080p.mkv", "size": 10_000, "sha1": None, "is_dir": False, "season": 1, "episode": 1},
            {"id": "20", "name": "Show.S01E02.1080p.mkv", "size": 10_000, "sha1": None, "is_dir": False, "season": 1, "episode": 2},
            *paired,
        ]
        # 故意让落地后的 E01.mkv 网盘 ID 碰巧等于分享里 E02.mkv 的旧 ID ("20")，验证 E02.srt 绝不发生 ID 撞车误绑
        actual_partial = [
            {"id": "20", "name": "Show.S01E01.1080p.mkv", "size": 10_000, "sha1": None, "is_dir": False},
            {"id": "101", "name": "Show.S01E01.1080p.chs.srt", "size": 500, "sha1": None, "is_dir": False},
            {"id": "102", "name": "Show.S01E01.1080p.chs.idx", "size": 200, "sha1": None, "is_dir": False},
            {"id": "103", "name": "Show.S01E02.1080p.chs.srt", "size": 520, "sha1": None, "is_dir": False},
        ]
        with self.assertRaises(TransferUncertain) as cm:
            verified_files(expected, actual_partial)
        self.assertTrue(getattr(cm.exception, "valid_subset", False))
        self.assertEqual(
            cm.exception.partial,
            {"landed": 4, "expected": 6, "missing": ["Show.S01E02.1080p.mkv", "Show.S01E01.1080p.chs.sub"]},
        )

        receipt = ShareStorage()._partial_receipt({"to_cid": 1, "staging_cid": 50, "files": expected}, actual_partial)
        landed_by_name = {x["name"]: x for x in receipt["landed"]}
        self.assertEqual(landed_by_name["Show.S01E01.1080p.chs.srt"]["paired_video_id"], "20")
        self.assertEqual(landed_by_name["Show.S01E01.1080p.chs.idx"]["vobsub_partner"], "Show.S01E01.1080p.chs.sub")
        self.assertNotIn("paired_video_id", landed_by_name["Show.S01E02.1080p.chs.srt"])
        self.assertEqual(landed_by_name["Show.S01E02.1080p.chs.srt"]["paired_video"], "Show.S01E02.1080p.mkv")

    def test_build_plan_drops_explicit_orphan_and_incomplete_vobsub_without_rebind(self):
        # 1) 单电影场景：显式绑定到未落地电影的字幕绝不回退绑到已落地电影；孤立 .idx 或缺伴侣的 .sub 均不入计划；独立 MicroDVD .sub 照常保留
        movie = ParsedResource(is_media=True, media_type="movie", title="沙丘", year=2024, resolution="2160p")
        landed = [
            {"id": "1", "name": "Dune.2024.2160p.mkv", "size": 10_000},
            {"id": "2", "name": "OtherMovie.2024.chs.srt", "size": 300,
             "kind": "subtitle", "paired_video": "OtherMovie.2024.mkv"},
            {"id": "3", "name": "Dune.2024.2160p.chs.idx", "size": 200,
             "kind": "subtitle", "paired_video": "Dune.2024.2160p.mkv", "paired_video_id": "1",
             "vobsub_partner": "Dune.2024.2160p.chs.sub"},
            {"id": "4", "name": "Dune.2024.2160p.cht.sub", "size": 600,
             "kind": "subtitle", "paired_video": "Dune.2024.2160p.mkv", "paired_video_id": "1",
             "vobsub_partner": "Dune.2024.2160p.cht.idx"},
            {"id": "5", "name": "Dune.2024.2160p.lonely.idx", "size": 150,
             "kind": "subtitle", "paired_video": "Dune.2024.2160p.mkv", "paired_video_id": "1"},
            {"id": "6", "name": "Dune.2024.2160p.eng.sub", "size": 400,
             "kind": "subtitle", "paired_video": "Dune.2024.2160p.mkv", "paired_video_id": "1"},
            {"id": "7", "name": "Dune.2024.2160p.zh-Hans.ass", "size": 450,
             "kind": "subtitle", "paired_video": "Dune.2024.2160p.mkv", "paired_video_id": "1"},
        ]
        plan = build_plan(movie, landed)
        self.assertEqual([item["src_id"] for item in plan], ["1", "6", "7"])

    def test_accept_partial_organizer_cleans_orphan_and_incomplete_vobsub_and_removes_staging_dir(self):
        # 端到端：清单含 E01/E02 视频 + E01/E02 字幕 + E01 的 .idx/.sub 对，
        # 仅落地 E01.mkv + E01.srt + E02.srt(孤立) + E01.idx(残缺)，accept_partial 整理后：
        # - 媒体库目录仅落盘 E01.mkv 与 E01.srt（绝不混入 E02.srt 或残缺 E01.idx）
        # - 孤立 E02.srt 与残缺 E01.idx 从暂存目录安全清理并写入 skipped_ids
        # - 空暂存目录被 _cleanup 正常删除
        drive = TrackingDrive()
        stage_cid = drive.mkdir(1, ".reelay-partial-sub")
        vid1_id = drive.add(stage_cid, "Show.S01E01.2160p.mkv", size=10_000)
        sub1_id = drive.add(stage_cid, "Show.S01E01.2160p.chs.srt", size=500)
        orphan_sub2_id = drive.add(stage_cid, "Show.S01E02.2160p.chs.srt", size=520)
        broken_idx_id = drive.add(stage_cid, "Show.S01E01.2160p.cht.idx", size=200)

        manifest_files = [
            {"id": "10", "name": "Show.S01E01.2160p.mkv", "size": 10_000, "sha1": None, "is_dir": False, "season": 1, "episode": 1},
            {"id": "20", "name": "Show.S01E02.2160p.mkv", "size": 10_000, "sha1": None, "is_dir": False, "season": 1, "episode": 2},
            {"id": "11", "name": "Show.S01E01.2160p.chs.srt", "size": 500, "sha1": None, "is_dir": False,
             "kind": "subtitle", "paired_video": "Show.S01E01.2160p.mkv", "paired_video_id": "10"},
            {"id": "21", "name": "Show.S01E02.2160p.chs.srt", "size": 520, "sha1": None, "is_dir": False,
             "kind": "subtitle", "paired_video": "Show.S01E02.2160p.mkv", "paired_video_id": "20"},
            {"id": "12", "name": "Show.S01E01.2160p.cht.idx", "size": 200, "sha1": None, "is_dir": False,
             "kind": "subtitle", "paired_video": "Show.S01E01.2160p.mkv", "paired_video_id": "10",
             "vobsub_partner": "Show.S01E01.2160p.cht.sub"},
            {"id": "13", "name": "Show.S01E01.2160p.cht.sub", "size": 800, "sha1": None, "is_dir": False,
             "kind": "subtitle", "paired_video": "Show.S01E01.2160p.mkv", "paired_video_id": "10",
             "vobsub_partner": "Show.S01E01.2160p.cht.idx"},
        ]
        manifest = {
            "to_cid": 1, "staging_cid": stage_cid,
            "season": 1, "episodes": [1, 2], "pairs": [[1, 1], [1, 2]],
            "files": manifest_files,
        }
        staged = [
            {"id": str(x["id"]), "name": x["name"], "size": x["size"], "sha1": x.get("sha1"), "is_dir": False}
            for x in drive.iterdir(stage_cid)
        ]
        receipt = ShareStorage()._partial_receipt(manifest, staged)

        with fast_store_pragmas():
            store = Store(":memory:")
            reg = discover()
            cfg = normalize_config({
                **MANUAL_REGEX,
                "plugins": {"organizer": {
                    "layout": "none",
                    "naming": {
                        "movie": "{{ title }} ({{ year }})/{{ title }} ({{ year }}) - {{ videoFormat }}{{ fileExt }}",
                        "tv": "{{ title }} ({{ year }})/Season {{ season|pad2 }}/{{ title }} - {{ season_episode }} - {{ videoFormat }}{{ fileExt }}",
                    },
                    "conflict": "manual",
                }},
            })
            pl = Pipeline(reg, store, cfg)
            parsed = ParsedResource(is_media=True, media_type="tv", title="三体", year=2023,
                                    season=1, episodes=[1, 2], resolution="2160p")
            ctx = _make_ctx(parsed, save_dir_cid="1", task_id="partial-sub")
            ctx.ns("storage")["manifest"] = manifest
            pl._accept_partial(ctx, receipt)
            ctx.ns("storage")["landed"] = receipt["landed"]
            ctx.result = receipt

            with runtime.scope(cfg, services=_DummyServices(drive)):
                asyncio.run(Organizer().run(ctx))

            self.assertTrue(ctx.ns("organize")["applied"])
            # 媒体库目录仅含 E01 正片与合法配对字幕
            tree_text = "\n".join(drive.tree(1))
            self.assertIn("三体 - S01E01 - 2160p.mkv", tree_text)
            self.assertIn("三体 - S01E01 - 2160p.chs.srt", tree_text)
            self.assertNotIn("S01E02", tree_text)
            self.assertNotIn(".idx", tree_text)
            # 孤立 E02.srt 与残缺 E01.idx 已被删除并记录到 skipped_ids，空暂存目录被回收
            self.assertIn(orphan_sub2_id, drive.deleted_ids)
            self.assertIn(broken_idx_id, drive.deleted_ids)
            self.assertIn(stage_cid, drive.deleted_ids)
            self.assertFalse(any(x["id"] == stage_cid for x in drive.iterdir(1)))
            self.assertEqual(set(ctx.ns("organize")["skipped_ids"]), {str(orphan_sub2_id), str(broken_idx_id)})
            self.assertNotIn(vid1_id, drive.deleted_ids)
            self.assertNotIn(sub1_id, drive.deleted_ids)
            store.close()


if __name__ == "__main__":
    unittest.main()
