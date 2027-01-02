"""本地影视库增量扫描器：遍历视频 / STRM + NFO，带目录与 NFO 指纹增量缓存、掉盘保护与 FUSE 风险检测。"""
from __future__ import annotations

import hashlib
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

from ...core import media, release, tmdb, works
from . import nfo, parser, vocab

log = logging.getLogger("reelay.plugin.local_library")

CACHE_SCHEMA = 3
MAX_DEPTH = 6
MIN_VIDEO_BYTES = 10 * 1024 * 1024  # 实体视频低于 10MB 视为样片/预告忽略；.strm 不限大小
ALLOWED_ARTWORK_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
_POSTER_NAMES = ("poster.jpg", "poster.png", "poster.webp", "folder.jpg", "folder.png")
_BACKDROP_NAMES = ("fanart.jpg", "fanart.png", "fanart.webp", "backdrop.jpg", "backdrop.png")
_FUSE_HINTS = ("rclone", "clouddrive", "alist", "openlist", "davfs", "webdav", "sshfs", "cd2")


def _artwork_token(path: Path, st: os.stat_result | None = None) -> str:
    """结合绝对路径与文件 mtime/size 生成稳定缓存破坏 token：海报原位替换后 URL 立即更新。"""
    if st is None:
        try:
            st = path.stat()
        except OSError:
            st = None
    stamp = f"{st.st_mtime_ns}:{st.st_size}" if st is not None else "0:0"
    return hashlib.sha256(f"{path}:{stamp}".encode("utf-8")).hexdigest()[:20]


def detect_fuse_mount(path: Path) -> str | None:
    """Linux 下检测路径是否落在疑似网盘 FUSE 挂载点上（只读 /proc/mounts，其他系统优雅返回 None）。"""
    mounts = Path("/proc/mounts")
    if not mounts.is_file():
        return None
    try:
        target = str(path.resolve())
        lines = mounts.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    best_len = -1
    best_fstype: str | None = None
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mountpoint = parts[1].replace("\\040", " ")
        fstype = parts[2].lower()
        if target == mountpoint or target.startswith(mountpoint.rstrip("/") + "/"):
            if len(mountpoint) > best_len:
                best_len = len(mountpoint)
                best_fstype = fstype
    if best_fstype and any(hint in best_fstype for hint in _FUSE_HINTS):
        return best_fstype
    return None


def inspect_root(path_str: str) -> dict[str, Any]:
    """检查单个配置根目录的存在性、可读性、是否为空目录及 FUSE 风险（供管理台校验与扫描器共用）。"""
    p = Path(path_str)
    info: dict[str, Any] = {
        "path": path_str,
        "ok": False,
        "empty": True,
        "status": "unknown",
        "message": "",
        "warning": None,
    }
    try:
        if not p.exists():
            info.update(status="not_found", message="目录不存在（若为 Docker 部署，请确认已在 compose.yaml 中只读挂载）")
            return info
        if not p.is_dir():
            info.update(status="not_dir", message="路径不是目录")
            return info
        sample = 0
        with os.scandir(p) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                sample += 1
                if sample >= 1:
                    break
        info["empty"] = sample == 0
    except PermissionError:
        info.update(
            status="permission_denied",
            message="无权读取该目录（请检查目录权限，或 Docker 容器运行用户 UID/GID 与宿主机目录属主是否匹配）",
        )
        return info
    except OSError as exc:
        info.update(status="error", message=f"无法访问目录：{exc}")
        return info

    fuse_type = detect_fuse_mount(p)
    if fuse_type:
        info["warning"] = f"检测到疑似网盘挂载点（{fuse_type}），建议改指本地实体盘或本地 STRM 目录以免触发风控"
    if info["empty"]:
        info.update(ok=True, status="ok", message="目录可读（当前为空目录）")
    else:
        info.update(ok=True, status="ok", message="目录可读")
    return info


def _stat_entry(entry: os.DirEntry[str], stat_cache: dict[str, os.stat_result] | None = None) -> os.stat_result:
    """复用同轮扫描内已获取的 ``DirEntry.stat(follow_symlinks=False)``；失败时不缓存以便如实传播错误。"""
    if stat_cache is not None:
        cached = stat_cache.get(entry.path)
        if cached is not None:
            return cached
    st = entry.stat(follow_symlinks=False)
    if stat_cache is not None:
        stat_cache[entry.path] = st
    return st


def _stat_dir(path: Path, dir_entry: os.DirEntry[str] | None = None,
              stat_cache: dict[str, os.stat_result] | None = None) -> os.stat_result:
    if dir_entry is not None:
        return _stat_entry(dir_entry, stat_cache)
    key = str(path)
    if stat_cache is not None:
        cached = stat_cache.get(key)
        if cached is not None:
            return cached
    st = path.stat(follow_symlinks=False)
    if stat_cache is not None:
        stat_cache[key] = st
    return st


def _classify_media_file(
    entry: os.DirEntry[str],
    *,
    include_strm: bool,
    include_video: bool,
    stat_cache: dict[str, os.stat_result] | None = None,
    classify_cache: dict[str, tuple[str | None, bool]] | None = None,
) -> tuple[str | None, bool]:
    """判定是否为待收录的媒体文件，返回 ``(kind, stat_error)``（kind 为 ``'strm'`` / ``'video'`` / ``None``）。

    实体视频 ``stat`` 失败（如 ESTALE / EACCES）时不静默丢弃，而是返回 ``(None, True)`` 让调用方走错误传播路径。
    """
    if classify_cache is not None:
        hit = classify_cache.get(entry.path)
        if hit is not None:
            return hit
    name = entry.name
    result: tuple[str | None, bool] = (None, False)
    if not (name.startswith(".") or media.is_extra(name)):
        lower = name.lower()
        if lower.endswith(".strm"):
            if include_strm:
                try:
                    result = ("strm", False) if _stat_entry(entry, stat_cache).st_size > 0 else (None, False)
                except OSError:
                    result = (None, True)
        elif include_video and media.is_video(name):
            try:
                result = ("video", False) if _stat_entry(entry, stat_cache).st_size >= MIN_VIDEO_BYTES else (None, False)
            except OSError:
                result = (None, True)
    if classify_cache is not None:
        classify_cache[entry.path] = result
    return result


def _pick_artwork(
    dir_path: Path,
    filenames_lower: dict[str, str],
    stem: str | None = None,
    *,
    file_entries_lower: dict[str, os.DirEntry[str]] | None = None,
    stat_cache: dict[str, os.stat_result] | None = None,
) -> tuple[str | None, str | None, dict[str, str]]:
    """查找作品目录的本地海报与背景图（仅限白名单光栅图、拒绝软链），返回 (poster_url, backdrop_url, {token: abs_path})。"""
    art_map: dict[str, str] = {}
    poster_url = None
    backdrop_url = None

    def _register_image(candidates: list[str]) -> str | None:
        for cand in candidates:
            actual = filenames_lower.get(cand)
            if not actual:
                continue
            art = dir_path / actual
            if art.suffix.lower() not in ALLOWED_ARTWORK_MIME:
                continue
            entry = file_entries_lower.get(cand) if file_entries_lower is not None else None
            try:
                if entry is not None:
                    # 来自 _scan_dir_entries 的条目已排除软链，直接复用同轮 stat 缓存
                    st = _stat_entry(entry, stat_cache)
                else:
                    if art.is_symlink():
                        continue
                    st = art.stat(follow_symlinks=False)
            except OSError:
                continue
            tok = _artwork_token(art, st)
            art_map[tok] = str(art)
            return f"/api/library/artwork/{tok}"
        return None

    poster_cands = list(_POSTER_NAMES)
    if stem:
        poster_cands = [f"{stem.lower()}-poster.jpg", f"{stem.lower()}-poster.png", *poster_cands]
    poster_url = _register_image(poster_cands)

    backdrop_cands = list(_BACKDROP_NAMES)
    if stem:
        backdrop_cands = [f"{stem.lower()}-fanart.jpg", f"{stem.lower()}-backdrop.jpg", *backdrop_cands]
    backdrop_url = _register_image(backdrop_cands)

    return poster_url, backdrop_url, art_map


def _source_kind(has_strm: bool, has_video: bool) -> str:
    if has_strm and has_video:
        return "mixed"
    return "strm" if has_strm else "video"


def _scan_dir_entries(path: Path) -> tuple[list[os.DirEntry[str]], list[os.DirEntry[str]], bool, list[Path]]:
    """只读列目录，返回 (子目录列表, 文件列表, 目录本身是否不可读, 单个目录项读取失败的路径列表)；不跟随软链接。"""
    dirs: list[os.DirEntry[str]] = []
    files: list[os.DirEntry[str]] = []
    failed_paths: list[Path] = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append(entry)
                    elif entry.is_file(follow_symlinks=False):
                        files.append(entry)
                except OSError:
                    failed_paths.append(Path(entry.path))
    except OSError:
        return [], [], True, []
    return dirs, files, False, failed_paths


_BDMV_STREAM_EXT = {".m2ts", ".ssif", ".mts", ".ts"}


def _probe_bdmv(subdirs: list[os.DirEntry[str]]) -> tuple[os.DirEntry[str] | None, os.DirEntry[str] | None, bool]:
    """单次扫描 BDMV 目录，同时确认 ``index.bdmv`` 与 ``STREAM`` 子目录，返回 ``(bdmv_entry, stream_entry, had_error)``。

    若 BDMV 目录本身或其中目录项不可读（OSError），同样返回该 BDMV 项并置 ``had_error=True``，
    以交由 ``_bdmv_fingerprint_and_scan`` 如实上报错误。
    """
    for entry in subdirs:
        if entry.name.upper() == "BDMV":
            bdmv_path = Path(entry.path)
            has_index = False
            stream_entry: os.DirEntry[str] | None = None
            had_error = False
            try:
                with os.scandir(bdmv_path) as it:
                    for sub in it:
                        try:
                            if sub.is_symlink():
                                continue
                            name_lower = sub.name.lower()
                            if name_lower in ("index.bdmv", "index.bdm") and sub.is_file(follow_symlinks=False):
                                has_index = True
                            elif name_lower == "stream" and sub.is_dir(follow_symlinks=False):
                                stream_entry = sub
                        except OSError:
                            had_error = True
            except OSError:
                return entry, None, True
            if has_index or had_error:
                return entry, stream_entry, had_error
    return None, None, False


def _has_bdmv(subdirs: list[os.DirEntry[str]]) -> os.DirEntry[str] | None:
    """检测 BDMV 目录；若 BDMV 目录本身不可读（OSError），同样返回该项以交由 _bdmv_fingerprint 如实上报错误。"""
    return _probe_bdmv(subdirs)[0]


def _inspect_bdmv(
    bdmv_dir: Path,
    *,
    pre_scanned_stream: list[os.DirEntry[str]] | None = None,
    stream_missing: bool = False,
    stat_cache: dict[str, os.stat_result] | None = None,
) -> tuple[bool, int, bool]:
    """核验 BDMV 目录是否包含真实可读的 STREAM 视频流，返回 ``(has_playable_stream, total_bytes, had_error)``。

    仅有 ``index.bdmv`` 而无 ``STREAM`` 视频流文件（或字节数为 0）时不视为可播放电影，避免在 ``skip_all`` 下压制正片；
    读取 ``BDMV`` / ``STREAM`` 或流文件属性遇 ``OSError`` 时如实返回 ``had_error=True``。
    """
    had_error = False
    if stream_missing:
        return False, 0, False
    if pre_scanned_stream is not None:
        total = 0
        stream_files = 0
        for entry in pre_scanned_stream:
            try:
                if Path(entry.name).suffix.lower() in _BDMV_STREAM_EXT:
                    st = _stat_entry(entry, stat_cache)
                    if st.st_size > 0:
                        stream_files += 1
                        total += st.st_size
            except OSError:
                had_error = True
        return (stream_files > 0 and total > 0), total, had_error
    stream_dir: Path | None = None
    try:
        with os.scandir(bdmv_dir) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.name.upper() == "STREAM" and entry.is_dir(follow_symlinks=False):
                        stream_dir = Path(entry.path)
                        break
                except OSError:
                    had_error = True
    except OSError:
        return False, 0, True
    if stream_dir is None:
        return False, 0, had_error
    total = 0
    stream_files = 0
    try:
        with os.scandir(stream_dir) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_file(follow_symlinks=False):
                        if Path(entry.name).suffix.lower() in _BDMV_STREAM_EXT:
                            st = _stat_entry(entry, stat_cache)
                            if st.st_size > 0:
                                stream_files += 1
                                total += st.st_size
                except OSError:
                    had_error = True
    except OSError:
        return False, 0, True
    return (stream_files > 0 and total > 0), total, had_error


def _bdmv_fingerprint_and_scan(
    work_dir: Path,
    files: list[os.DirEntry[str]],
    bdmv_dir: Path,
    *,
    dir_entry: os.DirEntry[str] | None = None,
    bdmv_entry: os.DirEntry[str] | None = None,
    stream_entry: os.DirEntry[str] | None = None,
    probed: bool = False,
    probe_err: bool = False,
    stat_cache: dict[str, os.stat_result] | None = None,
) -> tuple[str, bool, list[os.DirEntry[str]] | None, bool]:
    """蓝光原盘目录增量指纹并顺带返回已扫到的 ``STREAM`` 文件列表，避免解析阶段二次 ``scandir``。"""
    base_fp, had_error = _movie_fingerprint(work_dir, files, dir_entry=dir_entry, stat_cache=stat_cache)
    if probe_err:
        had_error = True
    h = hashlib.sha256()
    h.update(f"base:{base_fp}\n".encode("utf-8"))
    try:
        st_b = _stat_dir(bdmv_dir, bdmv_entry, stat_cache)
        h.update(f"bdmv:{st_b.st_mtime_ns}\n".encode("utf-8"))
    except OSError:
        return "", True, None, False
    stream_dir: Path | None = Path(stream_entry.path) if stream_entry is not None else None
    if not probed:
        try:
            with os.scandir(bdmv_dir) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.name.upper() == "STREAM" and entry.is_dir(follow_symlinks=False):
                            stream_entry = entry
                            stream_dir = Path(entry.path)
                            break
                    except OSError:
                        had_error = True
        except OSError:
            return "", True, None, False
    stream_files: list[os.DirEntry[str]] | None = None
    stream_missing = stream_dir is None
    if stream_dir is not None:
        try:
            st_s = _stat_dir(stream_dir, stream_entry, stat_cache)
            h.update(f"stream:{st_s.st_mtime_ns}\n".encode("utf-8"))
        except OSError:
            return "", True, None, False
        _, s_files, s_err, s_failed = _scan_dir_entries(stream_dir)
        if s_err or s_failed:
            had_error = True
        if not s_err:
            stream_files = s_files
            if _hash_file_stamps(h, "STREAM", s_files, include_all_media=True, stat_cache=stat_cache):
                had_error = True
    return h.hexdigest()[:32], had_error, stream_files, stream_missing


def _bdmv_fingerprint(work_dir: Path, files: list[os.DirEntry[str]], bdmv_dir: Path) -> tuple[str, bool]:
    """蓝光原盘目录增量指纹：除作品根与 NFO/海报外，还覆盖 BDMV 与 BDMV/STREAM 内流文件属性与错误传播。"""
    fp, had_error, _, _ = _bdmv_fingerprint_and_scan(work_dir, files, bdmv_dir)
    return fp, had_error


def _is_relevant_meta_file(name: str) -> bool:
    lower = name.lower()
    return lower.endswith(".nfo") or lower in _POSTER_NAMES or lower in _BACKDROP_NAMES or lower.endswith(("-poster.jpg", "-poster.png", "-fanart.jpg", "-backdrop.jpg"))


def _is_relevant_scan_file(name: str) -> bool:
    """增量指纹需要追踪原地变更的文件：视频、STRM、NFO 与白名单海报/背景图。

    无关杂文件（如 .srt/.ass/.txt）增删会改变父目录 mtime 仍会被检出，原地修改不影响索引，无需额外 stat。
    """
    lower = name.lower()
    return lower.endswith(".strm") or _is_relevant_meta_file(name) or media.is_video(name)


def _hash_file_stamps(
    h: "hashlib._Hash",
    prefix: str,
    entries: list[os.DirEntry[str]],
    *,
    include_all_media: bool = False,
    relevant_only: bool = False,
    stat_cache: dict[str, os.stat_result] | None = None,
) -> bool:
    had_error = False
    for f in sorted(entries, key=lambda x: x.name):
        if relevant_only:
            if not _is_relevant_scan_file(f.name):
                continue
        elif not include_all_media and not _is_relevant_meta_file(f.name):
            continue
        try:
            st = _stat_entry(f, stat_cache)
            h.update(f"{prefix}/{f.name}:{st.st_mtime_ns}:{st.st_size}\n".encode("utf-8", errors="replace"))
        except OSError:
            had_error = True
    return had_error


_PreScannedSubdir = tuple[
    os.DirEntry[str],
    list[os.DirEntry[str]],
    list[os.DirEntry[str]],
    list[tuple[os.DirEntry[str], list[os.DirEntry[str]]]],
]


def _tv_fingerprint_and_scan(
    show_dir: Path,
    files: list[os.DirEntry[str]],
    subdirs: list[os.DirEntry[str]],
    exclude_lower: set[str],
    *,
    dir_entry: os.DirEntry[str] | None = None,
    stat_cache: dict[str, os.stat_result] | None = None,
) -> tuple[str, bool, list[_PreScannedSubdir]]:
    """计算剧集目录增量指纹并顺带保存已扫描的子目录项，缓存未命中时交给 ``_parse_tv_show`` 复用，消除二次 ``scandir``。"""
    h = hashlib.sha256()
    had_error = False
    scanned_subdirs: list[_PreScannedSubdir] = []
    try:
        st_root = _stat_dir(show_dir, dir_entry, stat_cache)
        h.update(f"root:{st_root.st_mtime_ns}\n".encode("utf-8"))
    except OSError:
        return "", True, scanned_subdirs
    if _hash_file_stamps(h, "", files, relevant_only=True, stat_cache=stat_cache):
        had_error = True

    for d in sorted(subdirs, key=lambda x: x.name):
        if d.name.startswith(".") or d.name.lower() in exclude_lower:
            continue
        try:
            st_d = _stat_entry(d, stat_cache)
            h.update(f"d:{d.name}:{st_d.st_mtime_ns}\n".encode("utf-8", errors="replace"))
        except OSError:
            had_error = True
            continue
        nested_dirs, sub_files, err, failed_sub = _scan_dir_entries(Path(d.path))
        if err or failed_sub:
            had_error = True
            if err:
                continue
        if _hash_file_stamps(h, d.name, sub_files, relevant_only=True, stat_cache=stat_cache):
            had_error = True
        nested_scanned: list[tuple[os.DirEntry[str], list[os.DirEntry[str]]]] = []
        for nd in sorted(nested_dirs, key=lambda x: x.name):
            if nd.name.startswith(".") or nd.name.lower() in exclude_lower:
                continue
            try:
                st_nd = _stat_entry(nd, stat_cache)
                h.update(f"nd:{d.name}/{nd.name}:{st_nd.st_mtime_ns}\n".encode("utf-8", errors="replace"))
            except OSError:
                had_error = True
                continue
            _, nd_files, nd_err, failed_nd = _scan_dir_entries(Path(nd.path))
            if nd_err or failed_nd:
                had_error = True
                if nd_err:
                    continue
            if _hash_file_stamps(h, f"{d.name}/{nd.name}", nd_files, relevant_only=True, stat_cache=stat_cache):
                had_error = True
            nested_scanned.append((nd, nd_files))
        scanned_subdirs.append((d, nested_dirs, sub_files, nested_scanned))

    return h.hexdigest()[:32], had_error, scanned_subdirs


def _tv_fingerprint(
    show_dir: Path,
    files: list[os.DirEntry[str]],
    subdirs: list[os.DirEntry[str]],
    exclude_lower: set[str],
) -> tuple[str, bool]:
    """剧集作品目录增量指纹：覆盖剧根、季子目录、季内嵌套子目录以及所有媒体/NFO/海报文件的 mtime 与体积。

    返回 ``(fingerprint_hex, had_error)``；任一子目录或目录项不可读时 ``had_error=True``，避免缓存半部剧。
    """
    fp, had_error, _ = _tv_fingerprint_and_scan(show_dir, files, subdirs, exclude_lower)
    return fp, had_error


def _movie_fingerprint(
    work_dir: Path,
    files: list[os.DirEntry[str]],
    *,
    dir_entry: os.DirEntry[str] | None = None,
    stat_cache: dict[str, os.stat_result] | None = None,
) -> tuple[str, bool]:
    """电影目录增量指纹：目录 mtime + NFO/海报/媒体文件 mtime 与大小，返回 ``(fingerprint_hex, had_error)``。"""
    h = hashlib.sha256()
    had_error = False
    try:
        h.update(f"dir:{_stat_dir(work_dir, dir_entry, stat_cache).st_mtime_ns}\n".encode("utf-8"))
    except OSError:
        had_error = True
    if _hash_file_stamps(h, "", files, relevant_only=True, stat_cache=stat_cache):
        had_error = True
    return h.hexdigest()[:32], had_error


def _parse_tv_show(
    show_dir: Path,
    root_path: Path,
    files: list[os.DirEntry[str]],
    subdirs: list[os.DirEntry[str]],
    *,
    include_strm: bool,
    include_video: bool,
    exclude_lower: set[str],
    pre_scanned: list[_PreScannedSubdir] | None = None,
    stat_cache: dict[str, os.stat_result] | None = None,
    classify_cache: dict[str, tuple[str | None, bool]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, str], int, bool]:
    """解析一部剧集目录，返回 (series_entries, library_group, artwork_map, matched_files, had_error)。"""
    try:
        rel_parts = show_dir.relative_to(root_path).parts
    except ValueError:
        rel_parts = ()
    ancestor_parts = rel_parts[:-1] if rel_parts else ()
    fn_lower = {f.name.lower(): f.name for f in files}
    entries_lower = {f.name.lower(): f for f in files}

    tv_nfo, tv_nfo_err = nfo.parse_nfo_checked(show_dir / fn_lower["tvshow.nfo"]) if "tvshow.nfo" in fn_lower else (None, False)
    dir_title, dir_year = parser.parse_title_year(show_dir.name)
    title = (tv_nfo or {}).get("title") or dir_title
    year = (tv_nfo or {}).get("year") or dir_year
    tmdbid = (tv_nfo or {}).get("tmdbid") or parser.extract_tmdbid(show_dir.name)

    hints = vocab.infer_path_hints(ancestor_parts, kind="tv")
    genre_ids = sorted(set(vocab.map_genres((tv_nfo or {}).get("genres") or [], kind="tv")) | set(hints["genre_ids"]))
    countries = vocab.map_countries((tv_nfo or {}).get("countries") or [])
    if not countries and hints["fallback_countries"]:
        countries = list(hints["fallback_countries"])
    media_type = "anime" if (hints["media_type"] == "anime" or 16 in genre_ids) else "tv"

    work = works.identity(title, year, tmdbid, kind="tv")
    seasons_eps: dict[int, set[int]] = {}
    seasons_ep_ranks: dict[int, dict[int, int]] = {}
    seasons_rel: dict[int, dict[str, Any]] = {}
    seasons_counts: dict[int, int] = {}
    seasons_bytes: dict[int, int] = {}
    seasons_flags: dict[int, list[bool]] = {}
    seasons_updated: dict[int, float] = {}
    all_files_rel: list[str] = []
    matched_files = 0
    best_rank_overall = 0
    release_overall = release.empty()
    total_bytes = 0
    has_strm_overall = False
    has_video_overall = False
    updated_overall = 0.0
    had_error = tv_nfo_err

    def process_file(entry: os.DirEntry[str], dir_season: int | None, sibling_nfos: dict[str, Path]) -> None:
        nonlocal matched_files, best_rank_overall, release_overall, total_bytes
        nonlocal has_strm_overall, has_video_overall, updated_overall, had_error

        kind_file, stat_err = _classify_media_file(
            entry, include_strm=include_strm, include_video=include_video,
            stat_cache=stat_cache, classify_cache=classify_cache,
        )
        if stat_err:
            had_error = True
            return
        if kind_file is None:
            return

        ep_nfo_data: dict[str, Any] | None = None
        pairs = parser.episodes_from_filename(entry.name, dir_season=dir_season)
        stem_lower = Path(entry.name).stem.lower()
        nfo_path = sibling_nfos.get(stem_lower)

        # 文件名解析不出季集时，读同名 .nfo（如综艺「21 - 第11期上：...」）；读 NFO 遇 OSError 必须上报错误而非缓存不完整剧集
        if not pairs and nfo_path is not None:
            ep_nfo_data, ep_nfo_err = nfo.parse_nfo_checked(nfo_path)
            if ep_nfo_err:
                had_error = True
            if ep_nfo_data and ep_nfo_data.get("episode"):
                s = ep_nfo_data["season"] if ep_nfo_data.get("season") is not None else (dir_season if dir_season is not None else 1)
                if 0 <= int(s) <= parser.MAX_SEASON:
                    pairs = [(int(s), int(ep_nfo_data["episode"]))]
        if not pairs:
            pairs = parser.leading_episode_from_filename(entry.name, dir_season=dir_season)
        if not pairs:
            return

        matched_files += 1
        rank, _res, rel_info = parser.extract_quality(entry.name)
        # 文件名未标清晰度但有同名单集 NFO 时，读取该集自己的 streamdetails 作为该集的准确画质证据
        if rank == 0 and ep_nfo_data is None and nfo_path is not None:
            ep_nfo_data, ep_nfo_err = nfo.parse_nfo_checked(nfo_path)
            if ep_nfo_err:
                had_error = True
        if ep_nfo_data:
            if rank == 0 and ep_nfo_data.get("stream_rank"):
                rank = ep_nfo_data["stream_rank"]
            if ep_nfo_data.get("stream_codec") and not rel_info.get("codec"):
                rel_info["codec"] = ep_nfo_data["stream_codec"]
            for h in ep_nfo_data.get("stream_hdr") or ():
                if h not in rel_info["hdr"]:
                    rel_info["hdr"].append(h)

        try:
            st = _stat_entry(entry, stat_cache)
            fbytes = 0 if kind_file == "strm" else st.st_size
            mtime = st.st_mtime
        except OSError:
            had_error = True
            fbytes, mtime = 0, 0.0

        is_strm = kind_file == "strm"
        has_strm_overall = has_strm_overall or is_strm
        has_video_overall = has_video_overall or (not is_strm)
        total_bytes += fbytes
        updated_overall = max(updated_overall, mtime)
        best_rank_overall = max(best_rank_overall, rank)
        release_overall = parser.merge_release(release_overall, rel_info)

        if len(all_files_rel) < 100:
            try:
                all_files_rel.append(str(Path(entry.path).relative_to(show_dir)))
            except ValueError:
                all_files_rel.append(entry.name)

        touched_seasons: set[int] = set()
        for season, ep in pairs:
            seasons_eps.setdefault(season, set()).add(ep)
            if rank > 0:
                ep_map = seasons_ep_ranks.setdefault(season, {})
                ep_map[ep] = max(ep_map.get(ep, 0), rank)
            touched_seasons.add(season)

        for season in touched_seasons:
            seasons_counts[season] = seasons_counts.get(season, 0) + 1
            seasons_bytes[season] = seasons_bytes.get(season, 0) + fbytes
            flags = seasons_flags.setdefault(season, [False, False])
            if is_strm:
                flags[0] = True
            else:
                flags[1] = True
            seasons_updated[season] = max(seasons_updated.get(season, 0.0), mtime)
            seasons_rel[season] = parser.merge_release(seasons_rel.get(season, release.empty()), rel_info)

    # 1) 根目录下的散放剧集文件
    top_nfos = {Path(f.name).stem.lower(): Path(f.path) for f in files if f.name.lower().endswith(".nfo") and f.name.lower() != "tvshow.nfo"}
    for f in files:
        process_file(f, None, top_nfos)

    # 2) 各季子目录（兼容季目录下再嵌套一层如 1080p/2160p 子目录）；优先复用指纹阶段已扫到的目录项避免二次 scandir
    if pre_scanned is not None:
        for d, _sub_dirs, sub_files, nested_list in pre_scanned:
            dir_season = parser.season_from_dirname(d.name)
            sub_nfos = {Path(f.name).stem.lower(): Path(f.path) for f in sub_files if f.name.lower().endswith(".nfo")}
            for f in sub_files:
                process_file(f, dir_season, sub_nfos)
            for nested, nested_files in nested_list:
                nested_season = parser.season_from_dirname(nested.name)
                if nested_season is None:
                    nested_season = dir_season
                nested_nfos = {Path(f.name).stem.lower(): Path(f.path) for f in nested_files if f.name.lower().endswith(".nfo")}
                for f in nested_files:
                    process_file(f, nested_season, nested_nfos)
    else:
        for d in subdirs:
            if d.name.startswith(".") or d.name.lower() in exclude_lower:
                continue
            dir_season = parser.season_from_dirname(d.name)
            sub_dirs, sub_files, err, failed_sub = _scan_dir_entries(Path(d.path))
            if err or failed_sub:
                had_error = True
                if err:
                    continue
            sub_nfos = {Path(f.name).stem.lower(): Path(f.path) for f in sub_files if f.name.lower().endswith(".nfo")}
            for f in sub_files:
                process_file(f, dir_season, sub_nfos)
            for nested in sub_dirs:
                if nested.name.startswith(".") or nested.name.lower() in exclude_lower:
                    continue
                nested_season = parser.season_from_dirname(nested.name)
                if nested_season is None:
                    nested_season = dir_season
                _, nested_files, nd_err, failed_nd = _scan_dir_entries(Path(nested.path))
                if nd_err or failed_nd:
                    had_error = True
                    if nd_err:
                        continue
                nested_nfos = {Path(f.name).stem.lower(): Path(f.path) for f in nested_files if f.name.lower().endswith(".nfo")}
                for f in nested_files:
                    process_file(f, nested_season, nested_nfos)

    if not seasons_eps:
        return [], None, {}, 0, had_error

    poster_url, backdrop_url, art_map = _pick_artwork(
        show_dir, fn_lower, file_entries_lower=entries_lower, stat_cache=stat_cache
    )

    series_entries: list[dict[str, Any]] = []
    for season in sorted(seasons_eps):
        ep_ranks = seasons_ep_ranks.get(season) or {}
        s_best = max(ep_ranks.values(), default=0)
        flags = seasons_flags.get(season, [has_strm_overall, has_video_overall])
        series_entries.append({
            "work": work,
            "name": title,
            "year": year,
            "season": season,
            "episodes": sorted(seasons_eps[season]),
            "best_rank": s_best,
            "resolution": media.RESOLUTION_LABELS.get(s_best),
            "episode_ranks": {str(ep): r for ep, r in sorted(ep_ranks.items())} if ep_ranks else {},
            "release": seasons_rel.get(season, release_overall),
            "source_kind": _source_kind(flags[0], flags[1]),
            "file_count": seasons_counts.get(season, len(seasons_eps[season])),
            "bytes": seasons_bytes.get(season, 0),
            "updated_at": seasons_updated.get(season, updated_overall),
        })

    seasons_map = {str(s): sorted(eps) for s, eps in sorted(seasons_eps.items())}
    pairs_all = sorted((s, ep) for s, eps in seasons_eps.items() for ep in eps)
    alias = str(show_dir.relative_to(root_path).parent) if len(rel_parts) > 1 else root_path.name
    group = {
        "title": title,
        "year": year,
        "media_type": media_type,
        "tmdbid": tmdbid,
        "genre_ids": genre_ids,
        "origin_country": countries,
        "best_rank": best_rank_overall,
        "resolution": media.RESOLUTION_LABELS.get(best_rank_overall),
        "release": release.describe(release_overall),
        "seasons": seasons_map,
        "episodes": sorted({ep for _, ep in pairs_all}),
        "episode_pairs": media.multi_season(pairs_all),
        "save_dir_alias": alias,
        "poster_path": poster_url,
        "backdrop_path": backdrop_url,
        "rating": (tv_nfo or {}).get("rating"),
        "rating_source": "nfo" if (tv_nfo or {}).get("rating") is not None else None,
        "overview": (tv_nfo or {}).get("overview"),
        "tasks": 0,
        "file_count": matched_files,
        "bytes": total_bytes,
        "files": all_files_rel[:100],
        "updated_at": updated_overall,
        "source": "local",
        "storage_kind": _source_kind(has_strm_overall, has_video_overall),
    }
    return series_entries, group, art_map, matched_files, had_error


def _parse_movie_dir(
    work_dir: Path,
    root_path: Path,
    files: list[os.DirEntry[str]],
    *,
    include_strm: bool,
    include_video: bool,
    bdmv_entry: os.DirEntry[str] | None = None,
    pre_scanned_stream: list[os.DirEntry[str]] | None = None,
    stream_missing: bool = False,
    stat_cache: dict[str, os.stat_result] | None = None,
    classify_cache: dict[str, tuple[str | None, bool]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str], int, bool]:
    """解析电影目录（支持单电影多版本同目录、平铺多电影目录与 BDMV 原盘），返回 (movies, groups, artwork, matched_files, had_error)。"""
    is_root = work_dir == root_path
    try:
        rel_parts = work_dir.relative_to(root_path).parts
    except ValueError:
        rel_parts = ()
    ancestor_parts = rel_parts[:-1] if (bdmv_entry or len(rel_parts) >= 2) else rel_parts
    fn_lower = {f.name.lower(): f.name for f in files}
    entries_lower = {f.name.lower(): f for f in files}
    dir_movie_nfo, dir_nfo_err = nfo.parse_nfo_checked(work_dir / fn_lower["movie.nfo"]) if "movie.nfo" in fn_lower else (None, False)
    had_error = dir_nfo_err
    nfo_by_stem = {Path(f.name).stem.lower(): Path(f.path) for f in files if f.name.lower().endswith(".nfo")}
    dir_title, dir_year = parser.parse_title_year(work_dir.name)
    dir_tmdbid = parser.extract_tmdbid(work_dir.name)

    media_entries: list[tuple[str, str, int, float, Path | None]] = []
    if bdmv_entry is not None:
        bdmv_path = Path(bdmv_entry.path)
        has_stream, bdmv_bytes, bdmv_err = _inspect_bdmv(
            bdmv_path,
            pre_scanned_stream=pre_scanned_stream,
            stream_missing=stream_missing,
            stat_cache=stat_cache,
        )
        if bdmv_err:
            had_error = True
        if has_stream:
            try:
                mtime = _stat_entry(bdmv_entry, stat_cache).st_mtime
            except OSError:
                had_error = True
                mtime = 0.0
            nfo_cand = next(iter(nfo_by_stem.values()), None)
            media_entries.append((work_dir.name, "video", bdmv_bytes, mtime, nfo_cand))
    else:
        for f in files:
            k, stat_err = _classify_media_file(
                f, include_strm=include_strm, include_video=include_video,
                stat_cache=stat_cache, classify_cache=classify_cache,
            )
            if stat_err:
                had_error = True
                continue
            if k is None:
                continue
            try:
                st = _stat_entry(f, stat_cache)
                fbytes = 0 if k == "strm" else st.st_size
                mtime = st.st_mtime
            except OSError:
                had_error = True
                fbytes, mtime = 0, 0.0
            media_entries.append((f.name, k, fbytes, mtime, nfo_by_stem.get(Path(f.name).stem.lower())))

    if not media_entries:
        return [], [], {}, 0, had_error

    grouped: dict[str, dict[str, Any]] = {}
    art_map: dict[str, str] = {}
    hints = vocab.infer_path_hints(ancestor_parts, kind="movie")

    for fname, k, fbytes, mtime, nfo_path in media_entries:
        file_nfo, fn_err = nfo.parse_nfo_checked(nfo_path) if nfo_path is not None else (None, False)
        if fn_err:
            had_error = True
        meta = file_nfo or dir_movie_nfo
        stem = media.strip_ext(fname)
        f_title, f_year = parser.parse_title_year(stem)
        # 平铺根目录（work_dir == root_path）即使只有 1 个电影文件，也必须以文件名而非分类根目录名为主
        use_dir_title = (not is_root) and (len(media_entries) == 1 or bdmv_entry is not None)
        title = (meta or {}).get("title") or (dir_title if use_dir_title else f_title) or f_title
        year = (meta or {}).get("year") or f_year or (dir_year if not is_root else None)
        tmdbid = (meta or {}).get("tmdbid") or parser.extract_tmdbid(fname) or (dir_tmdbid if not is_root else None)
        work = works.identity(title, year, tmdbid, kind="movie")
        gkey = work["tmdb"] or f"{work['title']}|{work['year'] or ''}"

        quality_text = fname if is_root else f"{fname} {work_dir.name}"
        rank, _res, rel_info = parser.extract_quality(quality_text)
        if bdmv_entry is not None and not rel_info.get("source"):
            rel_info["source"] = "bluray"
        if meta:
            if rank == 0 and meta.get("stream_rank"):
                rank = meta["stream_rank"]
            if meta.get("stream_codec") and not rel_info.get("codec"):
                rel_info["codec"] = meta["stream_codec"]
            for h in meta.get("stream_hdr") or ():
                if h not in rel_info["hdr"]:
                    rel_info["hdr"].append(h)

        genre_ids = sorted(set(vocab.map_genres((meta or {}).get("genres") or [], kind="movie")) | set(hints["genre_ids"]))
        countries = vocab.map_countries((meta or {}).get("countries") or [])
        if not countries and hints["fallback_countries"]:
            countries = list(hints["fallback_countries"])

        item = grouped.get(gkey)
        if item is None:
            poster_url, backdrop_url, a_map = _pick_artwork(
                work_dir, fn_lower, stem=stem, file_entries_lower=entries_lower, stat_cache=stat_cache
            )
            art_map.update(a_map)
            item = grouped[gkey] = {
                "work": work,
                "name": title,
                "year": year,
                "tmdbid": tmdbid,
                "genre_ids": set(genre_ids),
                "origin_country": set(countries),
                "best_rank": rank,
                "release": rel_info,
                "has_strm": k == "strm",
                "has_video": k != "strm",
                "file_count": 1,
                "bytes": fbytes,
                "files": [fname],
                "updated_at": mtime,
                "poster_path": poster_url,
                "backdrop_path": backdrop_url,
                "rating": (meta or {}).get("rating"),
                "rating_source": "nfo" if (meta or {}).get("rating") is not None else None,
                "overview": (meta or {}).get("overview"),
            }
        else:
            item["genre_ids"].update(genre_ids)
            item["origin_country"].update(countries)
            item["best_rank"] = max(item["best_rank"], rank)
            item["release"] = parser.merge_release(item["release"], rel_info)
            item["has_strm"] = item["has_strm"] or (k == "strm")
            item["has_video"] = item["has_video"] or (k != "strm")
            item["file_count"] += 1
            item["bytes"] += fbytes
            if len(item["files"]) < 100:
                item["files"].append(fname)
            item["updated_at"] = max(item["updated_at"], mtime)
            if item["rating"] is None and meta and meta.get("rating") is not None:
                item["rating"] = meta["rating"]
                item["rating_source"] = "nfo"
            if not item["overview"] and meta and meta.get("overview"):
                item["overview"] = meta["overview"]

    movies_out: list[dict[str, Any]] = []
    groups_out: list[dict[str, Any]] = []
    alias = str(work_dir.relative_to(root_path).parent) if len(rel_parts) > 1 else root_path.name
    for item in grouped.values():
        skind = _source_kind(item["has_strm"], item["has_video"])
        res_label = media.RESOLUTION_LABELS.get(item["best_rank"])
        movies_out.append({
            "work": item["work"],
            "name": item["name"],
            "year": item["year"],
            "best_rank": item["best_rank"],
            "resolution": res_label,
            "release": item["release"],
            "source_kind": skind,
            "file_count": item["file_count"],
            "bytes": item["bytes"],
            "updated_at": item["updated_at"],
        })
        groups_out.append({
            "title": item["name"],
            "year": item["year"],
            "media_type": "movie",
            "tmdbid": item["tmdbid"],
            "genre_ids": sorted(item["genre_ids"]),
            "origin_country": sorted(item["origin_country"]),
            "best_rank": item["best_rank"],
            "resolution": res_label,
            "release": release.describe(item["release"]),
            "seasons": {},
            "episodes": [],
            "episode_pairs": None,
            "save_dir_alias": alias,
            "poster_path": item["poster_path"],
            "backdrop_path": item["backdrop_path"],
            "rating": item["rating"],
            "rating_source": item["rating_source"],
            "overview": item["overview"],
            "tasks": 0,
            "file_count": item["file_count"],
            "bytes": item["bytes"],
            "files": item["files"],
            "updated_at": item["updated_at"],
            "source": "local",
            "storage_kind": skind,
        })
    return movies_out, groups_out, art_map, len(media_entries), had_error


def _is_tv_work_dir(
    root_type: str,
    files: list[os.DirEntry[str]],
    subdirs: list[os.DirEntry[str]],
    *,
    is_root: bool,
    include_strm: bool,
    include_video: bool,
    stat_cache: dict[str, os.stat_result] | None = None,
    classify_cache: dict[str, tuple[str | None, bool]] | None = None,
) -> bool:
    """判定当前目录是否为一部剧集的根目录。

    - 配置根本身只有在存在 ``tvshow.nfo`` 或（``type=tv`` 且含独立季子目录）时才视为剧集根；
    - 子目录名仅认独立季目录名（``Season 1`` / ``S01`` / ``Specials``），避免把含季号的片名目录并成一个剧。
    """
    if any(f.name.lower() == "tvshow.nfo" for f in files):
        return True
    if root_type == "movie":
        return False
    has_season_dir = any(parser.season_from_dirname(d.name) is not None for d in subdirs)
    if is_root:
        return root_type == "tv" and has_season_dir
    if has_season_dir:
        return True
    if root_type == "tv":
        return any(
            k is not None or err
            for k, err in (
                _classify_media_file(
                    f, include_strm=include_strm, include_video=include_video,
                    stat_cache=stat_cache, classify_cache=classify_cache,
                )
                for f in files
            )
        )
    media_files = [
        f for f in files
        if any(
            _classify_media_file(
                f, include_strm=include_strm, include_video=include_video,
                stat_cache=stat_cache, classify_cache=classify_cache,
            )
        )
    ]
    return bool(media_files) and any(parser.episodes_from_filename(f.name) for f in media_files)


def _merge_collected(root_results: dict[str, dict[str, Any]]) -> tuple[list[dict], list[dict], list[dict], dict[str, str]]:
    """汇总多个根目录的扫描结果（按与 works.same 一致的身份规则合并同作品，保留年份区分无 ID 翻拍）。"""
    series_map: dict[tuple[str, int], dict[str, Any]] = {}
    movies_map: dict[str, dict[str, Any]] = {}
    groups_map: dict[tuple, dict[str, Any]] = {}
    artwork_map: dict[str, str] = {}

    for payload in root_results.values():
        artwork_map.update(payload.get("artwork") or {})

        for entry in payload.get("series") or ():
            wkey = entry["work"].get("tmdb") or f"{entry['work']['title']}|{entry['work'].get('year') or ''}"
            key = (wkey, int(entry["season"]))
            existing = series_map.get(key)
            if existing is None:
                series_map[key] = {
                    **entry,
                    "episodes": set(entry["episodes"]),
                    "episode_ranks": dict(entry.get("episode_ranks") or {}),
                }
            else:
                existing["episodes"].update(entry["episodes"])
                for ep, rank in (entry.get("episode_ranks") or {}).items():
                    existing["episode_ranks"][ep] = max(existing["episode_ranks"].get(ep, 0), rank)
                existing["best_rank"] = max(existing.get("best_rank", 0), entry.get("best_rank", 0))
                existing["resolution"] = media.RESOLUTION_LABELS.get(existing["best_rank"])
                existing["release"] = parser.merge_release(existing.get("release") or {}, entry.get("release") or {})
                existing["file_count"] += entry.get("file_count", 0)
                existing["bytes"] += entry.get("bytes", 0)
                existing["updated_at"] = max(existing.get("updated_at", 0.0), entry.get("updated_at", 0.0))
                if existing["source_kind"] != entry.get("source_kind"):
                    existing["source_kind"] = "mixed"

        for entry in payload.get("movies") or ():
            mkey = entry["work"].get("tmdb") or f"{entry['work']['title']}|{entry['work'].get('year') or ''}"
            existing = movies_map.get(mkey)
            if existing is None:
                movies_map[mkey] = dict(entry)
            else:
                existing["best_rank"] = max(existing.get("best_rank", 0), entry.get("best_rank", 0))
                existing["resolution"] = media.RESOLUTION_LABELS.get(existing["best_rank"])
                existing["release"] = parser.merge_release(existing.get("release") or {}, entry.get("release") or {})
                existing["file_count"] += entry.get("file_count", 0)
                existing["bytes"] += entry.get("bytes", 0)
                existing["updated_at"] = max(existing.get("updated_at", 0.0), entry.get("updated_at", 0.0))
                if existing["source_kind"] != entry.get("source_kind"):
                    existing["source_kind"] = "mixed"

        for grp in payload.get("groups") or ():
            episodic = grp.get("media_type") != "movie"
            kind = "tv" if episodic else "movie"
            gkey = (
                ("tmdb", kind, int(grp["tmdbid"]))
                if grp.get("tmdbid")
                else ("title", kind, tmdb.normalize(grp["title"]), grp.get("year") or None)
            )
            existing = groups_map.get(gkey)
            if existing is None:
                aliases = [grp["title"]]
                for extra in grp.get("aliases") or ():
                    if extra and extra not in aliases:
                        aliases.append(extra)
                groups_map[gkey] = {
                    **grp,
                    "aliases": aliases,
                    "genre_ids": set(grp.get("genre_ids") or ()),
                    "origin_country": set(grp.get("origin_country") or ()),
                    "release": set(grp.get("release") or ()),
                    "seasons": {int(s): set(eps) for s, eps in (grp.get("seasons") or {}).items()},
                    "files": list(grp.get("files") or ()),
                }
            else:
                for cand in (grp["title"], *(grp.get("aliases") or ())):
                    if cand and cand not in existing["aliases"]:
                        existing["aliases"].append(cand)
                existing["genre_ids"].update(grp.get("genre_ids") or ())
                existing["origin_country"].update(grp.get("origin_country") or ())
                existing["release"].update(grp.get("release") or ())
                existing["best_rank"] = max(existing.get("best_rank", 0), grp.get("best_rank", 0))
                existing["resolution"] = media.RESOLUTION_LABELS.get(existing["best_rank"])
                for s, eps in (grp.get("seasons") or {}).items():
                    existing["seasons"].setdefault(int(s), set()).update(eps)
                existing["file_count"] += grp.get("file_count", 0)
                existing["bytes"] += grp.get("bytes", 0)
                existing["files"] = (existing["files"] + list(grp.get("files") or ()))[:100]
                existing["updated_at"] = max(existing.get("updated_at", 0.0), grp.get("updated_at", 0.0))
                for f in ("poster_path", "backdrop_path", "rating", "rating_source", "overview"):
                    existing[f] = existing.get(f) or grp.get(f)
                if existing["storage_kind"] != grp.get("storage_kind"):
                    existing["storage_kind"] = "mixed"

    series_out = [{**v, "episodes": sorted(v["episodes"])} for v in series_map.values()]
    movies_out = list(movies_map.values())
    groups_out = []
    for grp in groups_map.values():
        pairs = sorted((s, ep) for s, eps in grp["seasons"].items() for ep in eps)
        groups_out.append({
            **grp,
            "genre_ids": sorted(grp["genre_ids"]),
            "origin_country": sorted(grp["origin_country"]),
            "release": sorted(grp["release"]),
            "seasons": {str(s): sorted(eps) for s, eps in sorted(grp["seasons"].items())},
            "episodes": sorted({ep for _, ep in pairs}),
            "episode_pairs": media.multi_season(pairs),
        })
    groups_out.sort(key=lambda g: -g["updated_at"])
    return series_out, movies_out, groups_out, artwork_map


def _preserve_root_dirs(raw_path: str, fallback_dirs: dict[str, Any], next_dirs: dict[str, Any]) -> None:
    for k, rec in fallback_dirs.items():
        if isinstance(rec, dict) and rec.get("root") == raw_path:
            next_dirs[k] = rec


def _recover_denied_subtree(
    cur: Path,
    raw_path: str,
    root_type: str,
    fallback_dirs: dict[str, Any],
    next_dirs: dict[str, Any],
    root_series: list[dict[str, Any]],
    root_movies: list[dict[str, Any]],
    root_groups: list[dict[str, Any]],
    root_artwork: dict[str, str],
) -> tuple[int, int]:
    """整个作品目录或中间分类目录暂不可读时，从上次完整缓存找回该子树下的所有作品条目，返回 (找回条目数, 找回文件数)。"""
    cur_str = str(cur)
    cur_prefix = cur_str.rstrip(os.sep) + os.sep
    recovered = 0
    recovered_files = 0
    for k, rec in fallback_dirs.items():
        if not isinstance(rec, dict):
            continue
        if rec.get("root") != raw_path or rec.get("root_type") != root_type:
            continue
        rec_path = rec.get("path")
        if not isinstance(rec_path, str):
            continue
        if rec_path != cur_str and not rec_path.startswith(cur_prefix):
            continue
        next_dirs[k] = rec
        if rec.get("series"):
            root_series.extend(rec["series"])
            if rec.get("group"):
                root_groups.append(rec["group"])
            root_artwork.update(rec.get("artwork") or {})
            recovered_files += int(rec.get("files") or 0)
            recovered += 1
        elif rec.get("movies") or rec.get("groups"):
            root_movies.extend(rec.get("movies") or ())
            root_groups.extend(rec.get("groups") or ())
            root_artwork.update(rec.get("artwork") or {})
            recovered_files += int(rec.get("files") or 0)
            recovered += 1
    return recovered, recovered_files


def _inherit_unrecovered_under(cur: Path, prev_paths: list[str]) -> list[str]:
    cur_str = str(cur)
    cur_prefix = cur_str.rstrip(os.sep) + os.sep
    return [p for p in prev_paths if p == cur_str or p.startswith(cur_prefix)]


def _prev_root_unrecovered(prev_root: dict[str, Any] | None, raw_path: str) -> list[str]:
    if not isinstance(prev_root, dict):
        return []
    paths = [str(p) for p in (prev_root.get("unrecovered_paths") or ()) if p]
    if paths:
        return paths
    if int(prev_root.get("unrecovered_errors") or 0) > 0:
        return [raw_path]
    return []


def _reconstruct_prev_roots_from_index(
    roots: list[dict[str, Any]],
    opts_sig: list[Any],
    previous_index: dict[str, Any] | None,
    previous_meta_stats: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """当增量缓存缺失或损坏但同配置已发布索引/元数据仍可读时，重建掉盘保护所需的历史根状态与作品数。

    返回 ``(reconstructed_prev_roots, meta_prev_works_by_root)``：
    - 单非空根或全部作品归属明确时，从 ``previous_index`` 完整恢复该根的历史条目（``preserved=True``）；
    - 多根无法拆分或仅 ``meta.stats`` 可读时，通过 ``meta_prev_works_by_root`` 保留历史非空事实，
      防止扫描为空时被误发布为 ``works=0, complete=True``。
    """
    stats_src = (
        previous_index.get("stats")
        if isinstance(previous_index, dict) and isinstance(previous_index.get("stats"), dict)
        else previous_meta_stats
    )
    if not isinstance(stats_src, dict):
        return {}, {}
    root_type_by_path = {r["path"]: r.get("type", "auto") for r in roots if isinstance(r, dict) and r.get("path")}
    meta_works: dict[str, int] = {}
    for entry in stats_src.get("roots") or ():
        if isinstance(entry, dict) and entry.get("path") in root_type_by_path:
            w = int(entry.get("works") or 0)
            if w > 0:
                meta_works[str(entry["path"])] = w
    if not meta_works:
        return {}, {}
    reconstructed: dict[str, dict[str, Any]] = {}
    if isinstance(previous_index, dict) and len(meta_works) == 1:
        only_path, only_works = next(iter(meta_works.items()))
        unrec_err = int(stats_src.get("unrecovered_errors") or 0)
        reconstructed[only_path] = {
            "opts": [*opts_sig, root_type_by_path[only_path]],
            "series": list(previous_index.get("series") or ()),
            "movies": list(previous_index.get("movies") or ()),
            "groups": list(previous_index.get("groups") or ()),
            "artwork": dict(previous_index.get("artwork") or {}),
            "work_count": only_works,
            "files": int(stats_src.get("files_matched") or 0),
            "unrecovered_paths": [only_path] if unrec_err > 0 else [],
            "unrecovered_errors": unrec_err,
        }
    return reconstructed, meta_works


def scan_library(
    config: dict[str, Any],
    *,
    previous_cache: dict[str, Any] | None = None,
    previous_index: dict[str, Any] | None = None,
    previous_meta_stats: dict[str, Any] | None = None,
    force: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """执行一次本地影视库扫描，返回 ``(index_snapshot, next_cache)``。

    - ``force=False``：启用目录+文件指纹增量缓存，且在选项未变的前提下触发掉盘保护；
      若仅增量缓存丢失或损坏，仍以同配置已发布索引/元数据作为历史非空依据，绝不静默覆盖为空库；
    - ``force=True``：跳过指纹缓存全量重扫；若目录可达且确实为空则接受空结果，但遇到目录/子目录 I/O 或权限错误时仍用上次完整缓存兜底。
    """
    t0 = time.perf_counter()
    include_strm = bool(config.get("include_strm", True))
    include_video = bool(config.get("include_video", True))
    exclude_lower = {x.strip().lower() for x in (config.get("exclude_dirs") or ()) if x.strip()}
    roots = list(config.get("roots") or ())

    opts_sig = [CACHE_SCHEMA, include_strm, include_video, sorted(exclude_lower)]
    prev_same_schema = isinstance(previous_cache, dict) and previous_cache.get("opts") == opts_sig
    # fallback_dirs：即使 force=True，只要选项一致，遇到权限/I/O 错误时仍可按目录找回上次完整条目
    fallback_dirs: dict[str, Any] = (previous_cache or {}).get("dirs") or {} if prev_same_schema else {}
    # cache_dirs：仅非 force 时允许命中指纹缓存跳过重扫
    cache_dirs: dict[str, Any] = fallback_dirs if not force else {}
    prev_roots: dict[str, Any] = dict((previous_cache or {}).get("roots") or {}) if isinstance(previous_cache, dict) else {}
    reconstructed_roots, meta_prev_works = _reconstruct_prev_roots_from_index(
        roots, opts_sig, previous_index, previous_meta_stats
    )
    for rpath, rrec in reconstructed_roots.items():
        if rpath not in prev_roots:
            prev_roots[rpath] = rrec

    next_dirs: dict[str, Any] = {}
    next_roots: dict[str, Any] = {}
    warnings: list[str] = []
    root_statuses: list[dict[str, Any]] = []
    dirs_scanned = 0
    dirs_cached = 0
    files_matched = 0
    permission_errors = 0
    unrecovered_errors = 0

    for root_cfg in roots:
        raw_path = root_cfg["path"]
        root_type = root_cfg.get("type", "auto")
        root_path = Path(raw_path)
        root_opts_sig = [*opts_sig, root_type]
        check = inspect_root(raw_path)
        prev_root = prev_roots.get(raw_path)
        prev_same_opts = bool(prev_root and prev_root.get("opts") == root_opts_sig)
        prev_works = (prev_root or {}).get("work_count", 0) if prev_same_opts else 0

        if check["warning"]:
            warnings.append(f"{raw_path}：{check['warning']}")

        if not check["ok"]:
            if prev_same_opts and prev_works > 0:
                next_roots[raw_path] = prev_root
                _preserve_root_dirs(raw_path, fallback_dirs, next_dirs)
                # 跨代继承旧根保留的未核实路径，防止上一轮半缺缓存经整根掉盘被洗白成 unavailable=False
                unrecovered_errors += len(_prev_root_unrecovered(prev_root, raw_path))
                warnings.append(f"{raw_path}：{check['message']}，已保留上次 {prev_works} 部作品索引以防误清空")
                root_statuses.append({**check, "works": prev_works, "preserved": True})
                files_matched += prev_root.get("files", 0)
            else:
                warnings.append(f"{raw_path}：{check['message']}")
                root_statuses.append({**check, "works": 0, "preserved": False})
            continue

        root_series: list[dict[str, Any]] = []
        root_movies: list[dict[str, Any]] = []
        root_groups: list[dict[str, Any]] = []
        root_artwork: dict[str, str] = {}
        root_files = 0
        root_perm_errors = 0
        prev_unrecovered = _prev_root_unrecovered(prev_root, raw_path) if prev_same_opts else []
        root_unrecovered_paths: set[str] = set()

        stat_cache: dict[str, os.stat_result] = {}
        stack: list[tuple[Path, int, os.DirEntry[str] | None]] = [(root_path, 0, None)]
        while stack:
            cur, depth, cur_entry = stack.pop()
            subdirs, files, denied, failed_paths = _scan_dir_entries(cur)
            if denied:
                permission_errors += 1
                root_perm_errors += 1
                recovered, rec_files = _recover_denied_subtree(
                    cur, raw_path, root_type, fallback_dirs, next_dirs,
                    root_series, root_movies, root_groups, root_artwork,
                )
                root_files += rec_files
                root_unrecovered_paths.update(_inherit_unrecovered_under(cur, prev_unrecovered))
                if recovered:
                    warnings.append(f"{cur}：目录暂时不可读，已保留该目录下 {recovered} 条上次完整索引")
                else:
                    root_unrecovered_paths.add(str(cur))
                continue

            for fp_path in failed_paths:
                if fp_path.name.startswith(".") or fp_path.name.lower() in exclude_lower:
                    continue
                permission_errors += 1
                root_perm_errors += 1
                recovered, rec_files = _recover_denied_subtree(
                    fp_path, raw_path, root_type, fallback_dirs, next_dirs,
                    root_series, root_movies, root_groups, root_artwork,
                )
                root_files += rec_files
                root_unrecovered_paths.update(_inherit_unrecovered_under(fp_path, prev_unrecovered))
                if recovered:
                    warnings.append(f"{fp_path}：目录项属性读取失败，已保留该路径下 {recovered} 条上次完整索引")
                else:
                    root_unrecovered_paths.add(str(fp_path))
                    warnings.append(f"{fp_path}：目录项属性读取失败且无可用缓存，库存不完整")

            subdirs = [d for d in subdirs if not d.name.startswith(".") and d.name.lower() not in exclude_lower]
            classify_cache: dict[str, tuple[str | None, bool]] = {}

            # 1) BDMV 蓝光原盘目录（单次 scandir 同时探测 index.bdmv 与 STREAM，指纹与解析共用流文件列表）
            bdmv, bdmv_stream_entry, bdmv_probe_err = _probe_bdmv(subdirs)
            if bdmv is not None and include_video:
                c_key = f"bdmv:{raw_path}:{root_type}:{cur}"
                fp, fp_err, stream_files, stream_missing = _bdmv_fingerprint_and_scan(
                    cur, files, Path(bdmv.path),
                    dir_entry=cur_entry, bdmv_entry=bdmv,
                    stream_entry=bdmv_stream_entry, probed=True, probe_err=bdmv_probe_err,
                    stat_cache=stat_cache,
                )
                cached = cache_dirs.get(c_key)
                fb = fallback_dirs.get(c_key)
                if fp_err:
                    permission_errors += 1
                    root_perm_errors += 1
                    root_unrecovered_paths.update(_inherit_unrecovered_under(cur, prev_unrecovered))
                    if fb and (fb.get("movies") or fb.get("groups")):
                        next_dirs[c_key] = fb
                        root_movies.extend(fb.get("movies") or ())
                        root_groups.extend(fb.get("groups") or ())
                        root_artwork.update(fb.get("artwork") or {})
                        root_files += int(fb.get("files") or 0)
                        warnings.append(f"{cur}：读取原盘目录属性失败，已保留上次完整索引")
                    else:
                        root_unrecovered_paths.add(str(cur))
                    continue
                if cached and cached.get("fp") == fp:
                    dirs_cached += 1
                    m_list, g_list, a_map, cnt, parse_err = cached["movies"], cached["groups"], cached["artwork"], cached["files"], False
                else:
                    dirs_scanned += 1
                    m_list, g_list, a_map, cnt, parse_err = _parse_movie_dir(
                        cur, root_path, files, include_strm=include_strm, include_video=include_video,
                        bdmv_entry=bdmv, pre_scanned_stream=stream_files, stream_missing=stream_missing,
                        stat_cache=stat_cache, classify_cache=classify_cache,
                    )
                if parse_err:
                    permission_errors += 1
                    root_perm_errors += 1
                    root_unrecovered_paths.update(_inherit_unrecovered_under(cur, prev_unrecovered))
                    if fb and (fb.get("movies") or fb.get("groups")):
                        next_dirs[c_key] = fb
                        root_movies.extend(fb.get("movies") or ())
                        root_groups.extend(fb.get("groups") or ())
                        root_artwork.update(fb.get("artwork") or {})
                        root_files += int(fb.get("files") or 0)
                        warnings.append(f"{cur}：解析原盘目录时出现读取错误，已保留上次完整索引")
                    else:
                        root_unrecovered_paths.add(str(cur))
                    continue
                next_dirs[c_key] = {
                    "root": raw_path, "root_type": root_type, "path": str(cur),
                    "fp": fp, "movies": m_list, "groups": g_list, "artwork": a_map, "files": cnt,
                }
                root_movies.extend(m_list)
                root_groups.extend(g_list)
                root_artwork.update(a_map)
                root_files += cnt
                continue

            # 2) 剧集作品根目录（含配置根本身为单个剧目录的情形）
            is_tv = _is_tv_work_dir(
                root_type, files, subdirs, is_root=(cur == root_path),
                include_strm=include_strm, include_video=include_video,
                stat_cache=stat_cache, classify_cache=classify_cache,
            )
            if is_tv:
                c_key = f"tv:{raw_path}:{root_type}:{cur}"
                fp, fp_err, pre_scanned_tv = _tv_fingerprint_and_scan(
                    cur, files, subdirs, exclude_lower, dir_entry=cur_entry, stat_cache=stat_cache,
                )
                cached = cache_dirs.get(c_key)
                fb = fallback_dirs.get(c_key)
                if fp_err:
                    permission_errors += 1
                    root_perm_errors += 1
                    root_unrecovered_paths.update(_inherit_unrecovered_under(cur, prev_unrecovered))
                    # 子目录暂不可读：即使 force=True 也用上次完整缓存兜底，不发布半部剧
                    if fb and fb.get("series"):
                        next_dirs[c_key] = fb
                        root_series.extend(fb["series"])
                        if fb.get("group"):
                            root_groups.append(fb["group"])
                        root_artwork.update(fb.get("artwork") or {})
                        root_files += fb.get("files", 0)
                        warnings.append(f"{cur}：部分子目录暂时不可读，已保留该剧上次完整索引")
                    else:
                        root_unrecovered_paths.add(str(cur))
                        warnings.append(f"{cur}：部分子目录暂时不可读，已跳过以避免发布不完整剧集")
                    continue

                if cached and cached.get("fp") == fp:
                    dirs_cached += 1
                    s_list, grp, a_map, cnt, parse_err = cached["series"], cached["group"], cached["artwork"], cached["files"], False
                else:
                    dirs_scanned += 1
                    s_list, grp, a_map, cnt, parse_err = _parse_tv_show(
                        cur, root_path, files, subdirs,
                        include_strm=include_strm, include_video=include_video, exclude_lower=exclude_lower,
                        pre_scanned=pre_scanned_tv, stat_cache=stat_cache, classify_cache=classify_cache,
                    )
                if parse_err:
                    permission_errors += 1
                    root_perm_errors += 1
                    root_unrecovered_paths.update(_inherit_unrecovered_under(cur, prev_unrecovered))
                    if fb and fb.get("series"):
                        next_dirs[c_key] = fb
                        root_series.extend(fb["series"])
                        if fb.get("group"):
                            root_groups.append(fb["group"])
                        root_artwork.update(fb.get("artwork") or {})
                        root_files += fb.get("files", 0)
                        warnings.append(f"{cur}：解析子目录时出现读取错误，已保留该剧上次完整索引")
                    else:
                        root_unrecovered_paths.add(str(cur))
                    continue
                if s_list:
                    next_dirs[c_key] = {
                        "root": raw_path, "root_type": root_type, "path": str(cur),
                        "fp": fp, "series": s_list, "group": grp, "artwork": a_map, "files": cnt,
                    }
                    root_series.extend(s_list)
                    if grp:
                        root_groups.append(grp)
                    root_artwork.update(a_map)
                    root_files += cnt
                    continue
                # 若无任何剧集文件且非显式 tv 根（如电影目录残留 tvshow.nfo，哪怕同级还有 subs/ 目录），继续按电影和子目录检查
                if root_type == "tv":
                    next_dirs[c_key] = {
                        "root": raw_path, "root_type": root_type, "path": str(cur),
                        "fp": fp, "series": [], "group": None, "artwork": {}, "files": 0,
                    }
                    continue

            # 3) 当前目录内有媒体文件（或视频 stat 失败）：按电影目录解析（同时也继续遍历普通子目录）
            has_media = any(
                k is not None or err
                for k, err in (
                    _classify_media_file(
                        f, include_strm=include_strm, include_video=include_video,
                        stat_cache=stat_cache, classify_cache=classify_cache,
                    )
                    for f in files
                )
            )
            if has_media and root_type != "tv":
                c_key = f"movie:{raw_path}:{root_type}:{cur}"
                fp, fp_err = _movie_fingerprint(cur, files, dir_entry=cur_entry, stat_cache=stat_cache)
                cached = cache_dirs.get(c_key)
                fb = fallback_dirs.get(c_key)
                if fp_err:
                    permission_errors += 1
                    root_perm_errors += 1
                    root_unrecovered_paths.update(_inherit_unrecovered_under(cur, prev_unrecovered))
                    if fb and (fb.get("movies") or fb.get("groups")):
                        next_dirs[c_key] = fb
                        root_movies.extend(fb.get("movies") or ())
                        root_groups.extend(fb.get("groups") or ())
                        root_artwork.update(fb.get("artwork") or {})
                        root_files += int(fb.get("files") or 0)
                        warnings.append(f"{cur}：读取电影目录属性失败，已保留上次完整索引")
                    else:
                        root_unrecovered_paths.add(str(cur))
                else:
                    if cached and cached.get("fp") == fp:
                        dirs_cached += 1
                        m_list, g_list, a_map, cnt, parse_err = cached["movies"], cached["groups"], cached["artwork"], cached["files"], False
                    else:
                        dirs_scanned += 1
                        m_list, g_list, a_map, cnt, parse_err = _parse_movie_dir(
                            cur, root_path, files, include_strm=include_strm, include_video=include_video,
                            stat_cache=stat_cache, classify_cache=classify_cache,
                        )
                    if parse_err:
                        permission_errors += 1
                        root_perm_errors += 1
                        root_unrecovered_paths.update(_inherit_unrecovered_under(cur, prev_unrecovered))
                        if fb and (fb.get("movies") or fb.get("groups")):
                            next_dirs[c_key] = fb
                            root_movies.extend(fb.get("movies") or ())
                            root_groups.extend(fb.get("groups") or ())
                            root_artwork.update(fb.get("artwork") or {})
                            root_files += int(fb.get("files") or 0)
                            warnings.append(f"{cur}：解析电影目录时出现读取错误，已保留上次完整索引")
                        else:
                            root_unrecovered_paths.add(str(cur))
                    else:
                        next_dirs[c_key] = {
                            "root": raw_path, "root_type": root_type, "path": str(cur),
                            "fp": fp, "movies": m_list, "groups": g_list, "artwork": a_map, "files": cnt,
                        }
                        root_movies.extend(m_list)
                        root_groups.extend(g_list)
                        root_artwork.update(a_map)
                        root_files += cnt

            if depth < MAX_DEPTH:
                for d in reversed(sorted(subdirs, key=lambda x: x.name)):
                    stack.append((Path(d.path), depth + 1, d))

        if root_perm_errors:
            warnings.append(f"{raw_path}：有 {root_perm_errors} 个子目录无读取权限或读取失败，已跳过/保留旧索引（请检查 NAS 目录权限或容器运行 UID）")

        work_count = len(root_groups)
        meta_known_works = meta_prev_works.get(raw_path, 0)
        # 掉盘保护：仅在过滤选项未变、非强制重建、且原先有作品但本次骤降为 0 时保留旧快照；
        # 若仅增量缓存丢失导致无法按根拆分旧条目但元数据明确记录该根原先非空，也必须降级为未核实不可用状态，绝不发布 works=0, complete=True。
        if not force and prev_same_opts and prev_works > 0 and work_count == 0:
            merged_unrecovered = sorted(set(_prev_root_unrecovered(prev_root, raw_path)) | root_unrecovered_paths)
            if root_perm_errors > 0 and not merged_unrecovered:
                merged_unrecovered = [raw_path]
            next_roots[raw_path] = {
                **prev_root,
                "unrecovered_paths": merged_unrecovered,
                "unrecovered_errors": len(merged_unrecovered),
            }
            _preserve_root_dirs(raw_path, fallback_dirs, next_dirs)
            unrecovered_errors += len(merged_unrecovered)
            warnings.append(f"{raw_path}：本次扫描为空（上次有 {prev_works} 部作品），疑似挂载未就绪，已保留上次索引")
            root_statuses.append({**check, "works": prev_works, "preserved": True})
            files_matched += prev_root.get("files", 0)
        elif not force and meta_known_works > 0 and work_count == 0:
            merged_unrecovered = sorted(root_unrecovered_paths | {raw_path})
            unrecovered_errors += len(merged_unrecovered)
            next_roots[raw_path] = {
                "opts": root_opts_sig,
                "series": [],
                "movies": [],
                "groups": [],
                "artwork": {},
                "work_count": 0,
                "files": 0,
                "unrecovered_paths": merged_unrecovered,
                "unrecovered_errors": len(merged_unrecovered),
            }
            warnings.append(
                f"{raw_path}：本次扫描为空（上次有 {meta_known_works} 部作品）且增量缓存不可读，无法确认是否真实清空，已标记为不完整"
            )
            root_statuses.append({**check, "ok": False, "works": 0, "preserved": False})
        else:
            unrecovered_list = sorted(root_unrecovered_paths)
            unrecovered_errors += len(unrecovered_list)
            next_roots[raw_path] = {
                "opts": root_opts_sig,
                "series": root_series,
                "movies": root_movies,
                "groups": root_groups,
                "artwork": root_artwork,
                "work_count": work_count,
                "files": root_files,
                "unrecovered_paths": unrecovered_list,
                "unrecovered_errors": len(unrecovered_list),
            }
            root_statuses.append({**check, "works": work_count, "preserved": False})
            files_matched += root_files

    series, movies, groups, artwork = _merge_collected(next_roots)
    now = time.time()
    duration_ms = int((time.perf_counter() - t0) * 1000)
    version = f"{int(now * 1000)}-{uuid.uuid4().hex[:12]}"
    unverified_roots = [r["path"] for r in root_statuses if not r.get("ok") and not r.get("preserved")]
    complete = permission_errors == 0 and all(r.get("ok") and not r.get("preserved") for r in root_statuses)

    stats = {
        "works": len(groups),
        "tv_shows": sum(1 for g in groups if g["media_type"] != "movie"),
        "movies": sum(1 for g in groups if g["media_type"] == "movie"),
        "seasons": len(series),
        "episodes": sum(len(s["episodes"]) for s in series),
        "files_matched": files_matched,
        "dirs_scanned": dirs_scanned,
        "dirs_cached": dirs_cached,
        "duration_ms": duration_ms,
        "permission_errors": permission_errors,
        "unrecovered_errors": unrecovered_errors,
        "unverified_roots": unverified_roots,
        "complete": complete,
        "roots": root_statuses,
        "warnings": warnings,
    }
    index = {
        "schema": CACHE_SCHEMA,
        "version": version,
        "scanned_at": now,
        "series": series,
        "movies": movies,
        "groups": groups,
        "artwork": artwork,
        "stats": stats,
    }
    next_cache = {
        "schema": CACHE_SCHEMA,
        "opts": opts_sig,
        "dirs": next_dirs,
        "roots": next_roots,
    }
    return index, next_cache
