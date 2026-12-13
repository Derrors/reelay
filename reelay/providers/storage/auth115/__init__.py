"""115 混合鉴权凭证管理：按职责拆分为 errors / rate / qr / writes / store，对外保持统一入口。"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from ....core import paths
from .errors import (
    AUTH_ERRNOS,
    BUSY_MARKERS,
    BUSY_RETRY_SEC,
    COOKIE_QR_APP,
    DEFAULT_APP_ID,
    MIN_QPS,
    OAUTH_LIFETIME_SEC,
    OAUTH_REFRESH_ADVANCE_SEC,
    OPEN_AUTH_CODES,
    QPS_DEFAULTS,
    QR_TTL,
    RISK_CODES,
    RISK_COOLDOWN_SEC,
    RISK_MARKERS,
    AuthState,
    _not_sent,
    _rejected,
    _still_busy,
    is_auth_error,
    is_auth_failure,
)
from .rate import _RateGate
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


def reset_store(store: CredentialStore | None = None) -> CredentialStore:
    """替换进程级单例（主要给测试做隔离）；传 None 则惰性重建默认实例。"""
    global _store
    with _store_lock:
        _store = store
    return get_store()


paths.on_data_dir(reset_store)  # 数据目录变了就丢掉旧实例，下次使用时按新目录重建

__all__ = [
    "AUTH_ERRNOS",
    "BUSY_MARKERS",
    "BUSY_RETRY_SEC",
    "COOKIE_QR_APP",
    "CREDENTIALS_NAME",
    "DEFAULT_APP_ID",
    "MIN_QPS",
    "OAUTH_LIFETIME_SEC",
    "OAUTH_REFRESH_ADVANCE_SEC",
    "OPEN_AUTH_CODES",
    "QPS_DEFAULTS",
    "QR_TTL",
    "RISK_CODES",
    "RISK_COOLDOWN_SEC",
    "RISK_MARKERS",
    "AuthState",
    "CredentialStore",
    "_RateGate",
    "_not_sent",
    "_rejected",
    "_still_busy",
    "get_store",
    "is_auth_error",
    "is_auth_failure",
    "reset_store",
    "time",
]
