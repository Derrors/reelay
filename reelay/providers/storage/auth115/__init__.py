"""115 混合鉴权凭证中心：按职责拆分为 errors / rate / qr / writes / store；这里只放进程级单例与常用入口，
其余名字从定义它的子模块导入。"""
from __future__ import annotations

import threading
from pathlib import Path

from ....core import paths
from .errors import AuthState, is_auth_failure
from .store import CredentialStore

CREDENTIALS_NAME = "115_credentials.json"

# 进程级单例
_store: CredentialStore | None = None
_store_lock = threading.Lock()


def _credentials_file() -> Path | None:
    directory = paths.configured_data_dir()
    return directory / CREDENTIALS_NAME if directory else None


def get_store() -> CredentialStore:
    """进程当前使用的凭证中心。入口程序用 ``paths.use_data_dir`` 指定数据目录后，凭证存在 data/115_credentials.json；
    没有指定时只在内存中保存、一律视为未登录，测试与模拟运行不会读到本机的真实凭证。"""
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = CredentialStore(_credentials_file())
    return _store


def reset_store(store: CredentialStore | None = None) -> None:
    """替换进程级单例（主要给测试做隔离）；传 None 则丢掉当前实例，下次 get_store() 时按当时的数据目录重建。"""
    global _store
    with _store_lock:
        _store = store


paths.on_data_dir(reset_store)  # 数据目录变了就丢掉旧实例，下次使用时按新目录重建

__all__ = ["CREDENTIALS_NAME", "AuthState", "CredentialStore", "get_store", "is_auth_failure", "reset_store"]
