"""高速 JSON 序列化层：优先使用 orjson，未安装时平滑回退到标准库 json。

约定：
- ``dumps`` 始终输出 UTF-8 原文（不转义中文为 ``\\uXXXX``），与 SQLite 中文子串查询兼容；
- 默认紧凑格式（无多余空格），``indent=True`` 时使用 2 空格缩进；
- 兼容非字符串 dict key（如 ``int`` 键），遇到 orjson 不支持的特殊类型（如超 64 位整数）安全回退标准库。
"""
from __future__ import annotations

import json as _stdlib_json
from typing import Any

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover - 可选加速依赖，缺省平滑回退标准库
    _orjson = None  # type: ignore[assignment]

HAS_ORJSON: bool = _orjson is not None


def _stringify_keys(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str):
                sk = k
            elif k is None:
                sk = "null"
            elif k is True:
                sk = "true"
            elif k is False:
                sk = "false"
            else:
                sk = str(k)
            out[sk] = _stringify_keys(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_stringify_keys(item) for item in obj]
    return obj


def _stdlib_dumps(obj: Any, *, sort_keys: bool = False, indent: bool = False) -> str:
    kwargs: dict[str, Any] = {"ensure_ascii": False, "sort_keys": sort_keys}
    if indent:
        kwargs["indent"] = 2
    else:
        kwargs["separators"] = (",", ":")
    try:
        return _stdlib_json.dumps(obj, **kwargs)
    except TypeError:
        if sort_keys:
            return _stdlib_json.dumps(_stringify_keys(obj), **kwargs)
        raise


def loads(data: str | bytes | bytearray | memoryview) -> Any:
    """反序列化 JSON 字符串或字节串。"""
    if _orjson is not None:
        return _orjson.loads(data)
    if isinstance(data, memoryview):
        data = data.tobytes()
    return _stdlib_json.loads(data)


def dumps_bytes(obj: Any, *, sort_keys: bool = False, indent: bool = False) -> bytes:
    """序列化为 UTF-8 JSON 字节串（供直接落盘，省去多余编解码）。"""
    if _orjson is not None:
        option = _orjson.OPT_NON_STR_KEYS
        if sort_keys:
            option |= _orjson.OPT_SORT_KEYS
        if indent:
            option |= _orjson.OPT_INDENT_2
        try:
            return _orjson.dumps(obj, option=option)
        except (TypeError, ValueError):
            pass
    return _stdlib_dumps(obj, sort_keys=sort_keys, indent=indent).encode("utf-8")


def dumps(obj: Any, *, sort_keys: bool = False, indent: bool = False) -> str:
    """序列化为 UTF-8 JSON 字符串（中文不转义）。"""
    if _orjson is not None:
        option = _orjson.OPT_NON_STR_KEYS
        if sort_keys:
            option |= _orjson.OPT_SORT_KEYS
        if indent:
            option |= _orjson.OPT_INDENT_2
        try:
            return _orjson.dumps(obj, option=option).decode("utf-8")
        except (TypeError, ValueError):
            pass
    return _stdlib_dumps(obj, sort_keys=sort_keys, indent=indent)
