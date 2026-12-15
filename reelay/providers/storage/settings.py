"""存储 Provider 自己的系统配置段（``system.<段名>``）：默认值与校验。

内核读配置时按 ``reelay.core.registry.provider_sections`` 找到这里，合并默认值并调用 ``normalize``；
内核本身不认识这些键。115 的请求治理（``auth115/rate.py``）在没有配置作用域时（测试、单独调用）也按这里的默认值。
"""
from __future__ import annotations

import math
from typing import Any

MIN_QPS = 0.1  # 每秒请求数的下限：限流器把更小的值（含 0 与负数）按这个算，不当作不限速

# 115 请求治理：各类接口的每秒请求数，触发风控后全部接口冷却的秒数，
# 相邻两个任务开始转存/整理至少间隔的秒数（0 不限制）
P115_DEFAULTS: dict[str, Any] = {"open_qps": 3, "cookie_qps": 2, "share_qps": 1, "risk_cooldown_sec": 3600,
                                 "task_interval_sec": 0}


def _number(section: dict, key: str, low: float, high: float, *, integer: bool = False) -> None:
    value = section.get(key)
    kinds = (int,) if integer else (int, float)
    if type(value) not in kinds or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"p115.{key} 必须是 {low:g} 到 {high:g} 之间的{'整数' if integer else '数'}")


def _normalize_p115(section: dict[str, Any]) -> None:
    for key in ("open_qps", "cookie_qps", "share_qps"):
        _number(section, key, MIN_QPS, 20)
    _number(section, "risk_cooldown_sec", 60, 86400, integer=True)
    _number(section, "task_interval_sec", 0, 3600)


# 段名 → (默认值, 校验并规整的函数)
SECTIONS: dict[str, tuple[dict[str, Any], Any]] = {"p115": (P115_DEFAULTS, _normalize_p115)}
