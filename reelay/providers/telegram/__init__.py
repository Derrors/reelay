"""Telegram 平台 Provider 子包：会话重连工具、网页登录认证、Web 路由与 userbot 消息源。"""
from __future__ import annotations

from ...core import proxy
from . import client
from .source import TelegramUserbotSource

proxy.register_probe("telegram", client.probe_telegram)

__all__ = ["TelegramUserbotSource", "client"]
