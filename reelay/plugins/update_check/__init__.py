"""版本更新检查 —— on_daily 事件监听。

开关同时管管理台侧栏的新版本提示与源码部署的一键升级（``core/upgrade.py``）：关掉后不再联网查询。
管理台不直接依赖这里的代码，而是通过声明的能力读取：``update_status(force)`` 联网查询（到期或 force）并返回结果，
``update_cached()`` 只读上次的结果；插件关掉时两者都取不到。每天随日报的时间检查一次，发现新版本时由控制 Bot 提醒一次（``notify`` 可关），
同一个版本不重复提醒。这里只提醒，不升级。
"""
from __future__ import annotations

import asyncio
from typing import Any, ClassVar

from ...core import runtime
from ...core.contracts import PipelineContext
from ...core.messages import esc
from ...core.registry import register
from . import releases

NAME = "update_check"  # 插件名，也是状态的命名空间
NOTE_LINES = 6


def render(result: dict) -> str:
    """提醒正文（Telegram HTML）：版本、更新说明里的前几条、升级方法。"""
    items = [line.strip()[2:].strip() for line in result["notes"].splitlines() if line.strip().startswith(("- ", "* "))]
    blocks = [f"🆕 <b>Reelay {esc(result['latest'])} 已发布</b>\n当前版本 {esc(result['current'])}"]
    if items:
        lines = [f"• {esc(item)}" for item in items[:NOTE_LINES]]
        if len(items) > NOTE_LINES:
            lines.append(f"… 共 {len(items)} 项")
        blocks.append("\n".join(lines))
    if not result["docker"]:
        how = "在管理台点「立即升级」，或拉取最新代码后重新安装并重启"
    elif result["pinned"]:
        how = (f"先把 .env 里的 REELAY_VERSION 改成 {esc(result['latest'])}，"
               "再执行 <code>docker compose pull &amp;&amp; docker compose up -d</code>")
    else:
        how = "执行 <code>docker compose pull &amp;&amp; docker compose up -d</code>"
    blocks.append(f"升级：{how}；升级前建议先备份数据卷。\n<a href=\"{esc(result['url'])}\">查看更新说明</a>")
    return "\n\n".join(blocks)


@register(kind="event", event="on_daily")
class UpdateCheck:
    name = NAME
    ui_label = "版本更新检查"
    ui_description = ("定期查询 GitHub 上的最新正式版：管理台侧栏提示新版本，控制 Bot 每个新版本提醒一次。"
                      "源码部署可以在管理台确认后一键升级，Docker 部署需自己拉取新镜像；不会自动升级。"
                      "连不上 GitHub 时可以在「设置 → 网络代理」让 GitHub 走代理。")
    ui_fields: ClassVar[list[dict[str, Any]]] = [
        {'path': 'notify', 'label': '控制 Bot 推送新版本提醒', 'type': 'boolean', 'default': True},
    ]
    event = "on_daily"
    provides: ClassVar[dict[str, str]] = {"update_status": "status", "update_cached": "cached"}

    def status(self, force: bool = False) -> dict:
        """检查结果（到期或 force 时联网，会阻塞，调用方放到线程里）。"""
        return releases.check(runtime.services().state(self.name), force=force)

    def cached(self) -> dict:
        """不联网，只读上次的结果。"""
        return releases.cached(runtime.services().state(self.name))

    async def handle(self, ctx: PipelineContext) -> None:
        services = runtime.services()
        state = services.state(self.name)
        result = await asyncio.to_thread(releases.check, state)
        if runtime.plugin_config(self.name).get("notify", True) and releases.take_notice(state, result):
            services.notify(render(result), key=self.name, html=True)
