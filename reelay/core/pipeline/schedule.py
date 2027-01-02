"""定时巡检：审批超时清扫与每日系统事件（on_daily）。"""
from __future__ import annotations

import time

from .. import messages
from ..contracts import PipelineContext, RawMessage, TaskState
from .hooks import _DeliveryMixin


class _ScheduleMixin(_DeliveryMixin):
    """审批超时提醒/忽略与每日巡检/清理。"""

    # ------------------------------------------------------------------ #
    # 审批超时清扫：待审批久未处理的兜底
    # ------------------------------------------------------------------ #
    async def sweep_approval_timeouts(self) -> int:
        """把超时未处理的 pending_approval 按策略处理，返回处理条数。

        approval.timeout_hours（默认 24）+ on_timeout：
        - skip：置 SKIPPED；
        - remind：reminder=digest（默认）合并成一条汇总通知，reminder=card 逐条重推确认卡片；
          每条最多提醒 max_reminders 次（0 表示不限），之后停止提醒但保留在待审批列表。
        """
        ap = self.cfg["approval"]
        hours, action, style, limit = ap["timeout_hours"], ap["on_timeout"], ap["reminder"], ap["max_reminders"]
        now = time.time()
        deadline = now - hours * 3600
        handled, reminded, exhausted = 0, [], 0
        for r in self.store.list_by_state(TaskState.PENDING_APPROVAL, 500):
            if r["updated_at"] > deadline:
                continue
            ctx = self.store.get_task(r["task_id"])
            if not ctx or ctx.state != TaskState.PENDING_APPROVAL:
                continue
            if action == "skip":
                if not self.store.set_state(ctx.task_id, TaskState.SKIPPED, expected=TaskState.PENDING_APPROVAL,
                                            version=ctx.version, skip_reason="timeout"):  # 读出后刚被修正或处理过的不跳过
                    continue
                handled += 1
                continue
            count = ctx.ns("task").get("approval_reminders", 0)
            if limit and count >= limit:
                exhausted += 1
                continue
            ctx.log(f"审批超时（>{hours:g}h），第 {count + 1} 次提醒")
            ctx.ns("task")["approval_reminders"] = count + 1
            if style == "card":
                await self.notify_all(ctx, "pending_approval", persist=False)
            try:
                self.store.update_task_context(ctx, expected=TaskState.PENDING_APPROVAL)
            except ValueError:
                continue
            reminded.append((ctx, r["created_at"]))
            handled += 1
        if style == "digest" and reminded:
            self.store.stage_notice("approval_digest", self._approval_digest(reminded, exhausted, now),
                                    self.notify_targets(), event="digest", buttons=messages.PENDING_BUTTONS)
        return handled

    @staticmethod
    def _approval_digest(items: list, exhausted: int, now: float) -> str:
        # 追更会产生大量同名任务：按标题与来源合并，显示条数和最久等待天数。
        groups: dict[tuple[str, str], list[float]] = {}
        for ctx, created_at in items:
            title = (ctx.parsed.title if ctx.parsed else None) or ctx.raw.text[:20]
            groups.setdefault((title, ctx.raw.source), []).append(created_at)
        lines = [f"⏳ {len(items)} 条资源等待审批："]
        ordered = sorted(groups.items(), key=lambda item: min(item[1]))
        for (title, source), created in ordered[:15]:
            days = max(0, int((now - min(created)) // 86400))
            count = f" ×{len(created)}" if len(created) > 1 else ""
            lines.append(f"• {title}{count}（{source}，最久 {days} 天）")
        if len(ordered) > 15:
            lines.append(f"… 另有 {len(ordered) - 15} 部")
        if exhausted:
            lines.append(f"另有 {exhausted} 条已达提醒上限，不再提醒")
        lines.append("点下方按钮逐条查看，或一键全部批准、忽略。")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # 每日系统事件：日报、追更巡检等扩展订阅 on_daily
    # ------------------------------------------------------------------ #
    def hold_daily(self, seconds: float, now: float | None = None) -> None:
        """启动时调用：消息源补拉完、补拉的消息解析完之前不发日报，否则会少算停机期间的
        消息；最多推迟 seconds 秒，消息源迟迟连不上时照常发送。"""
        self.sources_ready = False
        self._daily_hold_until = (time.time() if now is None else now) + seconds

    def _daily_on_hold(self, now: float) -> bool:
        if self._daily_hold_until is None or now >= self._daily_hold_until:
            return False
        if self.sources_ready and not self.store.counts_by_state().get(TaskState.RECEIVED.value, 0):
            self._daily_hold_until = None  # 启动补拉已全部处理，之后不再检查
            return False
        return True

    async def emit_daily(self, now: float | None = None) -> bool:
        """到达 schedule.daily_hour 后每天发一次 on_daily；返回本次是否发出。"""
        now = time.time() if now is None else now
        local = time.localtime(now)
        today = time.strftime("%Y-%m-%d", local)
        hour = self.cfg["schedule"]["daily_hour"]
        if local.tm_hour < hour or self.store.state_get("kernel", "daily_event") == today:
            return False
        if self._daily_on_hold(now):
            return False
        ctx = PipelineContext(raw=RawMessage(source="system", msg_id=f"daily-{today}", text=""),
                              task_id=f"daily-{today}")
        ctx.meta["system"] = {"event": "on_daily", "date": today,
                              "summary": self.store.summary_since(now - 86400)}
        self.stamp_config(ctx)
        await self.emit("on_daily", ctx, persist=False)
        self.store.stage_system_event(ctx)
        self.store.state_set("kernel", "daily_event", today)
        self.store.prune_llm_calls(now - 90 * 86400)  # AI 调用记录保留 90 天
        # 已投递的通知与事件保留 7 天（排查用），投递失败的保留 30 天
        self.store.prune_deliveries(done_before=now - 7 * 86400, failed_before=now - 30 * 86400)
        retention = self.cfg["runtime"]["task_retention_days"]
        if retention:
            self.store.prune_tasks(now - retention * 86400)
        self.store.prune_orphans()
        self.store.prune_config_snapshots(self.revision, now - 86400)
        # 消息级去重只需覆盖补拉窗口；留出余量，且任务还在的记录不删
        window = max(30.0, float(self.cfg["telegram"]["backfill_max_days"]) + 7)
        self.store.prune_message_keys(now - window * 86400)
        return True
