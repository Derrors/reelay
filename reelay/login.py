"""在交互终端建立个人 Telegram 会话（API ID / Hash 先在管理台「设置 → Telegram」中填写）。

主进程在会话还没登录时等待并定时重试，这里登录成功后会自动接上，不用重启。
管理台「设置 → 网络代理」给 Telegram 开了代理时，登录也经代理连接。
"""
from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
from typing import Any

from .core import paths, proxy, secret_store
from .core.config import ensure_config, load_config
from .core.store import Store
from .providers.telegram import client as telegram


def _sync_login_state(base_session: Path, account: Any) -> None:
    """登录切换后同步更新同目录数据库中的账号信息并清理残留登出握手标记（数据库不存在时跳过）。"""
    db_path = base_session.parent / paths.DATABASE_NAME
    if not db_path.is_file():
        return
    with contextlib.suppress(Exception):
        store = Store(db_path)
        try:
            store.state_delete("telegram", "logout_request")
            store.state_delete("telegram", "logout_ack")
            info = telegram.account_info(account)
            if info:
                store.state_set("telegram", "account", info)
        finally:
            store.close()


async def login() -> None:
    from telethon import TelegramClient
    ensure_config()
    store = secret_store.use(paths.SECRETS)
    api_id, api_hash = store.get("telegram_api_id"), store.get("telegram_api_hash")
    if not api_id or not api_hash:
        raise SystemExit("请先在管理台「设置 → Telegram」中填写个人账号的 API ID 与 API Hash，再执行登录")
    base_session = Path(paths.USERBOT_SESSION)
    base_session.parent.mkdir(parents=True, exist_ok=True)
    via = proxy.telethon(load_config())
    client = None
    account = None
    target: Path | None = None
    activated = False
    try:
        for attempt in range(2):
            target = telegram.new_generation_session_path(base_session)
            client = TelegramClient(str(target), int(api_id), api_hash, proxy=via)
            try:
                await client.start()
                account = await client.get_me()
            except Exception as exc:
                if attempt == 0 and telegram.session_invalidated(exc):
                    print(f"旧监听会话已失效（{type(exc).__name__}），正在清理旧会话并重新登录…")
                    deleted = await telegram.reset_session(client, target)
                    client, target = None, None
                    if deleted:
                        continue
                    raise SystemExit(
                        f"旧监听会话已失效（{type(exc).__name__}），但无法删除 {base_session}，请手动清理后重试"
                    ) from None
                raise
            break
        if not account or getattr(account, "bot", False):
            await telegram.reset_session(client, target)
            client, target = None, None
            raise SystemExit("这个会话登录的是 Bot，监听需要个人账号：请使用个人账号重新执行登录")
        session_file = getattr(getattr(client, "session", None), "filename", None)
        actual = (
            Path(session_file)
            if isinstance(session_file, str) and session_file and session_file != ":memory:"
            else target
        )
        await telegram.disconnect(client)
        client = None
        if actual is None or not actual.exists():
            raise SystemExit("登录已完成，但会话文件缺失，请重新执行登录")
        for suffix in ("-journal", "-wal", "-shm"):
            Path(f"{actual}{suffix}").unlink(missing_ok=True)
        os.chmod(actual, 0o600)
        telegram.activate_session(base_session, actual)
        activated = True
        _sync_login_state(base_session, account)
        name = f"@{account.username}" if getattr(account, "username", None) else str(account.id)
        print(f"个人 Telegram 会话已就绪（{name}），主进程会自动接上")
    finally:
        await telegram.disconnect(client)
        if not activated and target is not None:
            await telegram.reset_session(None, target)


def main() -> None:
    try:
        asyncio.run(login())
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
