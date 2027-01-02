"""本地影视库测试共用的夹具、NFO 生成器、内存网盘替身与基类（不以 test_ 开头，避免被 unittest discover 误扫描）。"""
from __future__ import annotations

import copy
from pathlib import Path

from reelay.core.contracts import ParsedResource, PipelineContext, RawMessage
from reelay.plugins.local_library import settings

from tests.fakes import ServiceCase, message

FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _write(path: Path, text: str = "", *, bom: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = ("\ufeff" + text if bom else text).encode("utf-8")
    path.write_bytes(data)
    return path


def _tvshow_nfo(title: str, tmdbid: int, year: int = 2024, *, genres: tuple[str, ...] = ("Drama",),
                countries: tuple[str, ...] = (), actors: int = 2, rating: float = 8.2) -> str:
    actor_xml = "".join(
        f"<actor><name>Actor {i}</name><type>Actor</type><tmdbid>{9900000 + i}</tmdbid></actor>\n"
        for i in range(actors)
    )
    genre_xml = "".join(f"<genre>{g}</genre>\n" for g in genres)
    country_xml = "".join(f"<country>{c}</country>\n" for c in countries)
    return (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        f"<tvshow>\n<title>{title}</title>\n{actor_xml}<rating>{rating}</rating>\n"
        f"<year>{year}</year>\n<tmdbid>{tmdbid}</tmdbid>\n{genre_xml}{country_xml}</tvshow>\n"
    )


def _movie_nfo(title: str, tmdbid: int, year: int = 2023, *, genres: tuple[str, ...] = ("科幻",),
               countries: tuple[str, ...] = ("China",), actors: int = 2, height: int = 0) -> str:
    actor_xml = "".join(
        f"<actor><name>Actor {i}</name><type>Actor</type><tmdbid>{8800000 + i}</tmdbid></actor>\n"
        for i in range(actors)
    )
    genre_xml = "".join(f"<genre>{g}</genre>\n" for g in genres)
    country_xml = "".join(f"<country>{c}</country>\n" for c in countries)
    stream = (
        f"<fileinfo><streamdetails><video><height>{height}</height><codec>hevc</codec></video></streamdetails></fileinfo>\n"
        if height else "<fileinfo><streamdetails /></fileinfo>\n"
    )
    return (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        f"<movie>\n<title>{title}</title>\n{actor_xml}<rating>7.8</rating>\n"
        f"<year>{year}</year>\n<tmdbid>{tmdbid}</tmdbid>\n{genre_xml}{country_xml}{stream}</movie>\n"
    )


def _episode_nfo(season: int, episode: int, *, height: int = 0) -> str:
    stream = (
        f"<fileinfo><streamdetails><video><height>{height}</height><codec>hevc</codec>"
        "<hdrtype>Dolby Vision</hdrtype></video></streamdetails></fileinfo>"
        if height else "<fileinfo><streamdetails /></fileinfo>"
    )
    return (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        f"<episodedetails><title>Ep {episode}</title><season>{season}</season>"
        f"<episode>{episode}</episode>{stream}</episodedetails>\n"
    )


def make_memory_drive():
    """内存模拟网盘：支持剧集/电影两根目录与基本列举、建目录、改名、移动、删除。"""
    class MemoryDrive:
        def __init__(self):
            self._next = 100
            self.nodes: dict[int, dict] = {
                2: {"id": 2, "name": "剧集", "is_dir": True, "parent_id": 0, "size": None},
                5: {"id": 5, "name": "电影", "is_dir": True, "parent_id": 0, "size": None},
            }

        def add_dir(self, parent_id: int, name: str) -> int:
            self._next += 1
            nid = self._next
            self.nodes[nid] = {"id": nid, "name": name, "is_dir": True, "parent_id": parent_id, "size": None}
            return nid

        def add_file(self, parent_id: int, name: str, size: int) -> int:
            self._next += 1
            nid = self._next
            self.nodes[nid] = {"id": nid, "name": name, "is_dir": False, "parent_id": parent_id, "size": size}
            return nid

        def iterdir(self, cid: int):
            if cid not in self.nodes:
                raise FileNotFoundError(cid)
            return [dict(v) for v in self.nodes.values() if v["parent_id"] == cid]

        def mkdir(self, pid: int, name: str) -> int:
            for v in self.nodes.values():
                if v["parent_id"] == pid and v["is_dir"] and v["name"] == name:
                    return v["id"]
            return self.add_dir(pid, name)

        def get_attr(self, fid: int):
            return dict(self.nodes[fid])

        def rename(self, fid: int, new_name: str):
            self.nodes[fid]["name"] = new_name

        def move(self, fid: int, target_cid: int):
            self.nodes[fid]["parent_id"] = target_cid

        def delete(self, fids: list[int]):
            for fid in fids:
                self.nodes.pop(int(fid), None)

    return MemoryDrive()


class LocalLibraryRootsCase(ServiceCase):
    """带空 Media 根目录与默认增量扫描（force=False）辅助的本地库测试基类。"""

    def setUp(self):
        super().setUp()
        self.media_dir = self.root / "Media"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def _local_lib_plugin(self):
        return self.pl.reg.action("local_library", "scan").__self__

    async def _setup_roots(self, roots: list[dict], **extra):
        cfg = {
            **self.CFG,
            "plugins": {
                "local_library": {
                    "enabled": True,
                    "roots": roots,
                    "scan_interval_minutes": 15,
                    "movie_policy": "skip_same_or_lower",
                    "dedup_episodes": True,
                    "upgrade_better_quality": False,
                    "merge_into_library": True,
                    **extra,
                },
            },
        }
        self.configure(cfg)
        plugin = self._local_lib_plugin()
        with self.pl.scope():
            res = await plugin.scan({"force": False})
        return plugin, res

    def _tv_ctx(self, title: str, tmdbid: int, episodes: list[int], *, resolution: str | None = "1080p",
                mode: str = "auto", share_code: str = "sc1") -> PipelineContext:
        ctx = PipelineContext(raw=RawMessage(source="@bot", msg_id=f"m_{share_code}_{episodes}", text=f"{title} 115.com/s/{share_code}"))
        ctx.parsed = ParsedResource(
            is_media=True, is_ad=False, confidence=0.95,
            media_type="tv", title=title, year=2024, season=1, episodes=episodes,
            resolution=resolution, share_code=share_code,
        )
        ctx.parsed.raw_fields["tmdbid"] = tmdbid
        ctx.meta["tmdb"] = {"matched": True, "tmdbid": tmdbid, "kind": "tv"}
        ctx.source_rule = {"approval_mode": mode, "save_to": "默认", "episodes_from": "share"}
        return ctx

    def _movie_ctx(self, title: str, tmdbid: int, *, resolution: str | None = "1080p",
                   mode: str = "auto", share_code: str = "sm1", media_type: str = "movie") -> PipelineContext:
        ctx = PipelineContext(raw=RawMessage(source="@bot", msg_id=f"mv_{share_code}", text=f"{title} 115.com/s/{share_code}"))
        ctx.parsed = ParsedResource(
            is_media=True, is_ad=False, confidence=0.95,
            media_type=media_type, title=title, year=2023, episodes=[],
            resolution=resolution, share_code=share_code,
        )
        ctx.parsed.raw_fields["tmdbid"] = tmdbid
        ctx.meta["tmdb"] = {"matched": True, "tmdbid": tmdbid, "kind": "movie"}
        ctx.source_rule = {"approval_mode": mode, "save_to": "默认"}
        return ctx


class LocalLibraryForceCase(ServiceCase):
    """基于当前完整配置快照与强制扫描（force=True）辅助的本地库测试基类。"""

    def _local_lib_plugin(self):
        return self.pl.reg.action("local_library", "scan").__self__

    async def _setup_roots(self, roots: list[dict], **extra):
        cfg = copy.deepcopy(self.pl.cfg)
        cfg["plugins"]["local_library"] = {
            **settings.DEFAULTS,
            "enabled": True,
            "roots": roots,
            "scan_interval_minutes": 15,
            **extra,
        }
        self.configure(cfg)
        plugin = self._local_lib_plugin()
        with self.pl.scope():
            res = await plugin.scan({"force": True})
        return plugin, res

    def _movie_ctx(self, title: str, tmdbid: int, *, resolution: str | None = "1080p",
                   mode: str = "auto", share_code: str = "f4m1"):
        ctx = message(text=f"{title} {resolution or ''}", msg_id=share_code)
        ctx.parsed = ParsedResource(
            is_media=True, confidence=0.95, media_type="movie",
            title=title, year=2024, resolution=resolution,
            share_code=share_code, raw_fields={"tmdbid": tmdbid},
        )
        ctx.meta["tmdb"] = {"matched": True, "tmdbid": tmdbid, "kind": "movie"}
        ctx.source_rule = {"approval_mode": mode, "save_to": "电影", "episodes_from": "share"}
        return ctx

    def _tv_ctx(self, title: str, tmdbid: int, episodes: list[int], *, season: int = 1,
                resolution: str | None = "1080p", mode: str = "auto", share_code: str = "f4t1"):
        ctx = message(text=f"{title} S{season:02d} {resolution or ''}", msg_id=share_code)
        ctx.parsed = ParsedResource(
            is_media=True, confidence=0.95, media_type="tv",
            title=title, year=2024, season=season, episodes=list(episodes), resolution=resolution,
            share_code=share_code, raw_fields={"tmdbid": tmdbid},
        )
        ctx.meta["tmdb"] = {"matched": True, "tmdbid": tmdbid, "kind": "tv"}
        ctx.source_rule = {"approval_mode": mode, "save_to": "剧集", "episodes_from": "share"}
        return ctx

    @staticmethod
    def _make_memory_drive():
        return make_memory_drive()
