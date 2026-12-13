"""运行文件的固定位置：全部在项目根目录的 data/ 下（Docker 镜像里是 /app/data），不提供配置项。

数据库、配置、密钥、会话、凭证与日志放在同一个目录，备份或迁移时整体复制 data/ 即可；
Docker 部署只需挂载这一个数据卷。测试与工具通过函数参数传入临时目录，不改这里的常量。
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA = PROJECT_ROOT / "data"
ENV_FILE = PROJECT_ROOT / ".env"

CONFIG_NAME = "config.yaml"
DATABASE_NAME = "reelay.db"
SECRETS_NAME = "secrets.json"

CONFIG = DATA / CONFIG_NAME
DATABASE = DATA / DATABASE_NAME
SECRETS = DATA / SECRETS_NAME
USERBOT_SESSION = DATA / "userbot.session"
CONTROL_BOT_SESSION = DATA / "controlbot.session"
LOG = DATA / "reelay.log"
PLUGINS = DATA / "plugins"
EVAL = DATA / "eval"


_data_dir: Path | None = None
_listeners: list[Callable[[], None]] = []


def configured_data_dir() -> Path | None:
    """入口程序用 ``use_data_dir`` 指定的数据目录；没有指定时为 None（测试与模拟运行：只在内存里保存）。"""
    return _data_dir


def on_data_dir(listener: Callable[[], None]) -> None:
    """数据目录改变时调用 listener；需要把自己的文件放进 data/ 的扩展（如存储的凭证文件）在导入时登记。"""
    _listeners.append(listener)


def use_data_dir(data_dir: Path | None) -> None:
    """入口程序按数据目录设定进程级的文件位置：密钥，以及各扩展登记过的文件。须在 discover() 之前调用。

    传 None 恢复为无数据目录（内存态，供测试清理与隔离）。
    """
    global _data_dir
    from . import secret_store
    secret_store.use(data_dir / SECRETS_NAME if data_dir is not None else None)
    _data_dir = data_dir
    for listener in _listeners:
        listener()


def reset_data_dir() -> None:
    """清除进程级数据目录设置，恢复为无目录的内存态（主要给测试清理用）。"""
    use_data_dir(None)
