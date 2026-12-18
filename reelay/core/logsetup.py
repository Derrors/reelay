"""进程的日志配置：主进程与 Web 进程共用，都写入 data/reelay.log，管理台「运行日志」页读的就是这个文件。"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler, WatchedFileHandler

from . import paths
from .config import load_config

# 运行日志按大小轮转：单个文件最多 10 MB，保留 5 个旧文件（reelay.log.1 … .5）
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 5
# 第三方库的 INFO 日志（Telegram 每次拉取更新、每个 HTTP 请求）量大且没有排查价值，只记警告以上。
# urllib3/urllib3_future 在 DEBUG 下可能打印请求头片段；p115client 同理，统一静默到 WARNING 做纵深防御。
QUIET_LOGGERS = (
    "telethon", "httpx", "httpx2", "httpcore", "openai",
    "urllib3", "urllib3_future", "p115client",
)


def setup(*, to_file: bool, rotate: bool = True) -> None:
    """日志级别取系统配置 runtime.log_level（重启生效）；to_file 时同时写入 data/reelay.log。

    轮转只能由一个进程做（RotatingFileHandler 不支持多进程）：主进程 rotate=True；Web 进程 rotate=False，
    只追加写，文件被主进程轮转后自动重新打开新文件。
    """
    level = "INFO"
    if to_file:
        try:
            level = load_config()["runtime"]["log_level"]
        except ValueError:
            pass  # 配置无效时启动流程会报出具体原因
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if to_file:
        paths.LOG.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(paths.LOG, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
            if rotate else WatchedFileHandler(paths.LOG, encoding="utf-8"))
    try:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)s %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            handlers=handlers,
            force=True,
        )
    except BaseException:
        for handler in handlers:
            handler.close()
        raise
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
