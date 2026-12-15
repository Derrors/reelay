"""存储 Provider：按职责拆分为 selection（选集与核验）/ drive（列举与整理）/ cloud（云下载）/ p115（Provider 本体）。

``registry.discover`` 只导入本包，所以这里导入 p115 触发 ``@register``；其余名字从定义它的子模块导入。
"""
from __future__ import annotations

from .p115 import P115Storage

__all__ = ["P115Storage"]
