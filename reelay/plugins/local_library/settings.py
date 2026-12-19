"""本地影视库索引的设置（``plugins.local_library``）：默认值与校验。

规范化配置时由 ``core/config.py`` 按内置插件目录自动调用 ``DEFAULTS`` 与 ``normalize``。
"""
from __future__ import annotations

from typing import Any

ROOT_TYPES = {"auto", "movie", "tv"}
MOVIE_POLICIES = {"off", "ask", "skip_same_or_lower", "skip_all"}
DEFAULT_EXCLUDE_DIRS = [
    "@eaDir",
    "#recycle",
    ".Trash",
    "extrafanart",
    "trailers",
    "Behind The Scenes",
]

DEFAULTS: dict[str, Any] = {
    "scan_interval_minutes": 15,
    "include_strm": True,
    "include_video": True,
    "roots": [],
    "dedup_episodes": True,
    "movie_policy": "skip_same_or_lower",
    "upgrade_better_quality": False,
    "merge_into_library": True,
    "exclude_dirs": list(DEFAULT_EXCLUDE_DIRS),
}


def normalize(section: dict[str, Any]) -> None:
    interval = section.get("scan_interval_minutes")
    if type(interval) is not int or not 0 <= interval <= 1440:
        raise ValueError("plugins.local_library.scan_interval_minutes 必须是 0 到 1440 的整数（0 表示仅手动扫描）")

    for key in ("include_strm", "include_video", "dedup_episodes", "upgrade_better_quality", "merge_into_library"):
        if type(section.get(key)) is not bool:
            raise ValueError(f"plugins.local_library.{key} 必须是布尔值")

    if not section["include_strm"] and not section["include_video"]:
        raise ValueError("plugins.local_library.include_strm 与 include_video 至少开启一项")

    if section.get("movie_policy") not in MOVIE_POLICIES:
        raise ValueError("plugins.local_library.movie_policy 必须为 off、ask、skip_same_or_lower 或 skip_all")

    roots = section.get("roots")
    if not isinstance(roots, list) or len(roots) > 50:
        raise ValueError("plugins.local_library.roots 必须是不超过 50 项的目录列表")
    normalized_roots: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for idx, item in enumerate(roots):
        if isinstance(item, str):
            item = {"path": item, "type": "auto"}
        if not isinstance(item, dict):
            raise ValueError(f"plugins.local_library.roots[{idx}] 必须是对象")
        unknown = set(item) - {"path", "type"}
        if unknown:
            raise ValueError(f"plugins.local_library.roots[{idx}] 包含未知字段：{'、'.join(sorted(unknown))}")
        raw_path = item.get("path")
        if type(raw_path) is not str or not raw_path.strip():
            raise ValueError(f"plugins.local_library.roots[{idx}].path 不能为空")
        clean_path = raw_path.strip()
        if any(ord(ch) < 32 for ch in clean_path):
            raise ValueError(f"plugins.local_library.roots[{idx}].path 不能包含控制字符")
        rtype = item.get("type", "auto")
        if rtype not in ROOT_TYPES:
            raise ValueError(f"plugins.local_library.roots[{idx}].type 必须为 auto、movie 或 tv")
        if clean_path not in seen_paths:
            seen_paths.add(clean_path)
            normalized_roots.append({"path": clean_path, "type": rtype})
    section["roots"] = normalized_roots

    exclude = section.get("exclude_dirs")
    if not isinstance(exclude, list) or len(exclude) > 100 or any(type(x) is not str or not x.strip() for x in exclude):
        raise ValueError("plugins.local_library.exclude_dirs 必须是非空字符串列表（最多 100 项）")
    section["exclude_dirs"] = [x.strip() for x in exclude]
