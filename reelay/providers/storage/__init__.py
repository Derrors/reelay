"""存储 Provider：按职责拆分为 selection / drive / cloud / p115，对外保持统一导出。"""
from __future__ import annotations

import time

from ...core.auth115 import get_store
from ...core.contracts import StorageBrowseError
from .cloud import CLOUD_DONE, CLOUD_EXISTS, CLOUD_PAGES, CLOUD_WAIT, _cloud_drop, _cloud_results, _cloud_tasks
from .drive import DIR_ATTEMPTS, DIR_PAGE_SIZE, DIR_TIMEOUT, DirectoryMissing, P115Drive, browse_dirs, list_dir
from .p115 import LANDING_WAIT, P115Storage, _await_landing, _response_text
from .selection import (
    DESCRIBE_MAX_DIRS,
    MOVIE_EXTRA_RATIO,
    MOVIE_MIN_SIZE,
    SHARE_ROOT_LIMIT,
    VDI_RESOLUTION,
    ShareStorage,
    _file_record,
    _landing_progress,
    _select_video_items,
    _verified_files,
    business_error,
    describe_ed2k,
    describe_share,
    drive_entry,
    ed2k_listing,
    share_check,
    share_problem,
    share_root_facts,
)

_sleep = time.sleep

__all__ = [
    'CLOUD_DONE',
    'CLOUD_EXISTS',
    'CLOUD_PAGES',
    'CLOUD_WAIT',
    'DESCRIBE_MAX_DIRS',
    'DIR_ATTEMPTS',
    'DIR_PAGE_SIZE',
    'DIR_TIMEOUT',
    'LANDING_WAIT',
    'MOVIE_EXTRA_RATIO',
    'MOVIE_MIN_SIZE',
    'SHARE_ROOT_LIMIT',
    'VDI_RESOLUTION',
    'DirectoryMissing',
    'P115Drive',
    'P115Storage',
    'ShareStorage',
    'StorageBrowseError',
    '_await_landing',
    '_cloud_drop',
    '_cloud_results',
    '_cloud_tasks',
    '_file_record',
    '_landing_progress',
    '_response_text',
    '_select_video_items',
    '_sleep',
    '_verified_files',
    'browse_dirs',
    'business_error',
    'describe_ed2k',
    'describe_share',
    'drive_entry',
    'ed2k_listing',
    'get_store',
    'list_dir',
    'share_check',
    'share_problem',
    'share_root_facts',
]
