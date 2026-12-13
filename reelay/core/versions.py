"""版本号与部署方式：比较版本、判断是否在 Docker 里、部署时是否固定了镜像版本。

检查更新（``plugins/update_check``）与源码部署的一键升级（``core/upgrade.py``）共用。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .. import __version__


def parse_version(text: Any) -> tuple[int, int, int] | None:
    """「1.5.2」「v1.5.2」→ (1, 5, 2)；预发布版本（带 -）与其他写法为 None。"""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(text or "").strip())
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def newer(latest: str | None, current: str = __version__) -> bool:
    a, b = parse_version(latest), parse_version(current)
    return bool(a and b and a > b)


def pinned_version() -> str | None:
    """部署时固定的镜像版本（.env 的 REELAY_VERSION）；写 latest 或没写时为 None。"""
    value = os.getenv("REELAY_VERSION", "").strip()
    return value if value and value.lower() != "latest" else None


def in_docker() -> bool:
    return Path("/.dockerenv").exists()
