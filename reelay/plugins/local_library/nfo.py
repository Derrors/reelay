"""Emby / Jellyfin / Kodi / MoviePilot 规范 NFO 文件的安全解析器。

注意真实 NFO 的三个关键细节：
1. 作品自身的 <tmdbid> 常在几十个 <actor><tmdbid> 之后（文件底部），必须只取根元素的直接子节点，
   绝不能用正则或 ``.//tmdbid``，否则会错拿演员的 TMDB ID；
2. 演员表较长的电影 NFO 可达 60 KB 以上，单文件读取上限设为 512 KB；
3. 文件常带 UTF-8 BOM（``\\ufeff``），需使用 ``utf-8-sig`` 解码；同时拒绝 DOCTYPE/ENTITY 防 XXE。
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

log = logging.getLogger("reelay.plugin.local_library")

MAX_NFO_BYTES = 512 * 1024  # 512 KB，覆盖演员表很长的大片 NFO 同时防止异常大文件
MAX_SEASON = 200
MAX_EPISODE = 5000  # 拦截把日期（如 20260819）误填进 <episode> 的异常 NFO，防止下游缺集展开耗尽内存
_UNSAFE_XML_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_YEAR_RE = re.compile(r"(19\d{2}|20\d{2})")


def _direct_int(root: ET.Element, tag: str) -> int | None:
    text = (root.findtext(tag) or "").strip()
    if text.isdigit():
        val = int(text)
        return val if val > 0 else None
    return None


def _direct_tmdbid(root: ET.Element) -> int | None:
    """只从根元素的直接子节点提取 TMDB ID（绝不穿透 <actor>）。"""
    tid = _direct_int(root, "tmdbid")
    if tid is not None:
        return tid
    for uid in root.findall("uniqueid"):
        if (uid.attrib.get("type") or "").strip().lower() == "tmdb":
            text = (uid.text or "").strip()
            if text.isdigit() and int(text) > 0:
                return int(text)
    return None


def _direct_year(root: ET.Element) -> int | None:
    for tag in ("year", "premiered", "releasedate", "aired"):
        text = (root.findtext(tag) or "").strip()
        match = _YEAR_RE.search(text)
        if match:
            return int(match.group(1))
    return None


def _direct_float(root: ET.Element, tag: str) -> float | None:
    text = (root.findtext(tag) or "").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return round(value, 1) if 0 < value <= 10 else None


def _direct_bounded_int(root: ET.Element, tag: str, *, low: int, high: int) -> int | None:
    text = (root.findtext(tag) or "").strip()
    if not text.isdigit():
        return None
    val = int(text)
    return val if low <= val <= high else None


def _stream_info(root: ET.Element) -> tuple[int, str | None, str | None, list[str]]:
    """从 <fileinfo><streamdetails><video> 提取视频分辨率等级、规范清晰度、编码与 HDR。"""
    video = root.find("fileinfo/streamdetails/video")
    if video is None:
        return 0, None, None, []
    width = _direct_int(video, "width") or 0
    height = _direct_int(video, "height") or 0
    rank, res = 0, None
    if height >= 1800 or width >= 3500:
        rank, res = 4, "2160p"
    elif height >= 900 or width >= 1700:
        rank, res = 3, "1080p"
    elif height >= 600 or width >= 1100:
        rank, res = 2, "720p"
    elif height > 0 or width > 0:
        rank, res = 1, "480p"

    codec_raw = (video.findtext("codec") or "").strip().lower()
    codec = None
    if any(tok in codec_raw for tok in ("hevc", "h265", "h.265", "x265")):
        codec = "h265"
    elif any(tok in codec_raw for tok in ("avc", "h264", "h.264", "x264")):
        codec = "h264"
    elif "av1" in codec_raw:
        codec = "av1"

    hdr: list[str] = []
    hdr_text = " ".join(
        (video.findtext(tag) or "").strip().lower()
        for tag in ("hdrtype", "colortransfer", "videoformat")
    )
    if "dolby" in hdr_text or "dovi" in hdr_text:
        hdr.append("dolby_vision")
    if "hdr10+" in hdr_text or "hdr10plus" in hdr_text:
        hdr.append("hdr10plus")
    elif "hdr" in hdr_text or "smpte2084" in hdr_text or "pq" in hdr_text:
        hdr.append("hdr10")
    if "hlg" in hdr_text or "arib-std-b67" in hdr_text:
        hdr.append("hlg")
    return rank, res, codec, hdr


def parse_nfo_checked(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """解析单个 NFO 文件，返回 ``(data, io_error)``。

    - 发生 ``OSError``（如临时无读取权限、挂载抖动、ESTALE）时返回 ``(None, True)``，
      让扫描器将其视为未完成读取错误而非静默跳过，避免缓存不完整作品；
    - 文件过大、为空或 XML 损坏等确定性内容问题返回 ``(None, False)``。
    """
    try:
        size = path.stat().st_size
        if size <= 0 or size > MAX_NFO_BYTES:
            return None, False
        raw = path.read_bytes().decode("utf-8-sig", errors="replace").strip()
    except OSError:
        return None, True
    if not raw or "<" not in raw or _UNSAFE_XML_RE.search(raw):
        return None, False
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None, False

    tag = (root.tag or "").strip().lower()
    title = (root.findtext("title") or "").strip() or None
    original_title = (root.findtext("originaltitle") or "").strip() or None
    overview = (root.findtext("plot") or root.findtext("outline") or "").strip() or None
    if overview and len(overview) > 600:
        overview = overview[:600]
    genres = [(el.text or "").strip() for el in root.findall("genre") if (el.text or "").strip()]
    countries = [(el.text or "").strip() for el in root.findall("country") if (el.text or "").strip()]
    rank, res, codec, hdr = _stream_info(root)

    return {
        "tag": tag,
        "title": title,
        "original_title": original_title,
        "year": _direct_year(root),
        "tmdbid": _direct_tmdbid(root),
        "rating": _direct_float(root, "rating"),
        "overview": overview,
        "genres": genres,
        "countries": countries,
        "season": _direct_bounded_int(root, "season", low=0, high=MAX_SEASON),
        "episode": _direct_bounded_int(root, "episode", low=1, high=MAX_EPISODE),
        "stream_rank": rank,
        "stream_resolution": res,
        "stream_codec": codec,
        "stream_hdr": hdr,
    }, False


def parse_nfo(path: Path) -> dict[str, Any] | None:
    """解析单个 NFO 文件；文件过大、无法读取或 XML 损坏时返回 None。"""
    data, _ = parse_nfo_checked(path)
    return data
