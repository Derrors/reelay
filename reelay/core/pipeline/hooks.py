"""Hook 执行、事件发布、通知暂存与 Outbox 异步投递。"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import time

from .. import messages, runtime
from ..contracts import PipelineContext, StorageBusy, TaskState, trail_message
from ..store import _load_ctx
from .config import _ConfigMixin

log = logging.getLogger("reelay.pipeline")
LATE_ALERT_SEC = 120  # 告警晚于发生这么久才送达时，注明发生的时间
DELIVERY_TIMEOUT_SEC = 30  # 单次通知与常规事件投递超时（秒）
DAILY_DELIVERY_TIMEOUT_SEC = 180  # on_daily 系统事件（追更巡检、AI 日报）超时（秒）


class _DeliveryMixin(_ConfigMixin):
    """Hook 基础设施、事件发送与 Outbox 投递。"""

    async def run_hooks(self, stage: str, ctx: PipelineContext) -> bool:
        """跑某挂载点的所有 Hook。返回 False 表示被拦截。"""
        for hook in self.reg.hooks_for(stage, self.task_config(ctx)):
            try:
                if stage == "after_save" and getattr(hook, "requires_storage", None):
                    storage = self.reg.get_provider("storage", runtime.storage_name(ctx, self.task_config(ctx)))
                    missing = self.reg.missing_storage(hook, storage)
                    if missing:
                        raise ValueError(f"任务的存储 Provider 不提供 {missing}，无法整理")
                if stage == "after_save" and hasattr(hook, "prepare"):
                    with self.scope(ctx):
                        await hook.prepare(ctx)
                    self.store.save_task(ctx)  # 整理计划必须先落库
                with self.scope(ctx):
                    ok = await hook.run(ctx)
                if ok is False:
                    ctx.log(f"hook 拦截 @{stage}: {hook.__class__.__name__}")
                    if stage == "after_save" and ctx.result is not None:
                        ctx.result["verified"] = False
                    return False
            except StorageBusy:
                raise  # 网盘暂时拒绝一切请求：不是扩展出错，交给 Worker 到点再执行
            except Exception as exc:  # 失败隔离
                log.warning("hook 异常 @%s %s: %s（已隔离）", stage, hook.__class__.__name__, exc)
                ctx.log(f"hook 异常 @{stage}: {exc}")
                if stage == "before_save":
                    raise RuntimeError(f"转存前置检查失败：{exc}") from exc
                if stage == "after_save":
                    ctx.ns("organize")["error"] = str(exc)
                    if ctx.result is not None:
                        ctx.result["verified"] = False
                    return False
        return True

    def _stage(self, kind: str, event: str, target: str, ctx: PipelineContext) -> None:
        # 投递键在同一轮内去重：审批提醒按提醒次数区分；on_failed 事件按失败次数区分，自动重试后的
        # 每次失败都送到监听方（如失败解释要在重试用尽时通知）。通知渠道的「失败」消息每轮只发一次。
        task = ctx.meta.get("task", {})
        sequence = (task.get("approval_reminders", 0) if event == "pending_approval"
                    else task.get("failures", 0) if kind == "event" and event == "on_failed" else 0)
        generation = task.get("generation", 0)
        key = f"{generation}:{kind}:{event}:{target}:{sequence}"
        # setdefault：同一个键再次登记时保留已入库的 staged 标记，不会因为重复登记而重新投递
        ctx.ns("deliveries").setdefault(key, {"kind": kind, "event": event, "target": target})

    async def emit(self, event: str, ctx: PipelineContext, *, persist: bool = True) -> None:
        if event == "on_failed":
            ctx.ns("task")["failures"] = ctx.ns("task").get("failures", 0) + 1
        if event in ("on_failed", "on_saved"):
            # 任务结果也写进运行日志：排查时不必去数据库里翻轨迹；原因是轨迹的最后一行（去掉时间）
            title = (ctx.parsed.title if ctx.parsed else None) or "未识别片名"
            reason = trail_message(ctx.trail[-1]) if ctx.trail else ""
            if event == "on_saved":
                log.info("任务 %s《%s》已入库", ctx.task_id, title)
            else:
                log.warning("任务 %s《%s》%s：%s", ctx.task_id, title,
                            "待人工处理" if ctx.state == TaskState.NEED_MANUAL else "失败", reason[:200])
        for listener in self.reg.listeners_for(event, self.task_config(ctx)):
            self._stage("event", event, self.reg.extension_name(listener), ctx)
        if persist:
            self.store.save_task(ctx)

    async def notify_all(self, ctx: PipelineContext, event: str, *, persist: bool = True) -> None:
        # 「Bot 通知」关闭时不推送审批卡片与入库通知（在管理台处理）；需要处理的提醒照常发送。
        if event in ("pending_approval", "saved") and not ctx.source_rule.get("bot_notify", True):
            return
        names = self.task_config(ctx).get("providers", {}).get("notify", ["console"])
        for name in names:
            self._stage("notify", event, name, ctx)
        if persist:
            self.store.save_task(ctx)

    def start_deliveries(self, limit: int = 20) -> list[asyncio.Task]:
        """领取到期的投递并各自开始发送，返回发送任务（Worker 的投递器同时跑多个，不必等一批全部送完）。"""
        return [asyncio.create_task(self._deliver(row)) for row in self.store.claim_deliveries(limit)]

    async def _deliver(self, row: dict) -> None:
        """送出一条投递；失败按 Outbox 的退避重试，不影响其他投递。"""
        try:
            if row["kind"] == "notice":
                # 系统通知（告警、审批汇总、日报）不绑定任务；渠道不支持则跳过。
                obj = self.reg.get_provider("notify", row["target"])
                if not hasattr(obj, "notice"):
                    self.store.finish_delivery(row["id"], skipped=True)
                    return
                notice = json.loads(row["snapshot"])
                if row["event"] == "alert" and time.time() - row["created_at"] >= LATE_ALERT_SEC:
                    # 断线期间发不出、恢复后补发的告警：写明发生的时间，不当成新的故障
                    notice["text"] += (f"\n（{time.strftime('%m-%d %H:%M', time.localtime(row['created_at']))} "
                                       "发生，当时发不出，恢复后补发）")
                accepts = inspect.signature(obj.notice).parameters
                extra = {"buttons": notice["buttons"]} if notice.get("buttons") and "buttons" in accepts else {}
                if not notice.get("html"):
                    callback = obj.notice(notice["text"], **extra)
                elif "html" in accepts:
                    callback = obj.notice(notice["text"], html=True, **extra)
                else:  # 渠道只收纯文字
                    callback = obj.notice(messages.plain(notice["text"]), **extra)
                cfg = self.cfg
            else:
                ctx = _load_ctx(json.loads(row["snapshot"]))
                cfg = self.task_config(ctx)
                # 已处理的审批不再推过时按钮；接收器看到的是独立事件快照。
                if row["kind"] == "notify":
                    current = self.store.get_task(ctx.task_id)
                    stale_generation = (not current or current.meta.get("task", {}).get("generation", 0)
                                        != ctx.meta.get("task", {}).get("generation", 0))
                    stale_approval = (row["event"] == "pending_approval" and current
                                      and current.state != TaskState.PENDING_APPROVAL)
                    if stale_generation or stale_approval:
                        self.store.finish_delivery(row["id"], skipped=True)
                        return
                    obj = self.reg.get_provider("notify", row["target"])
                    callback = obj.notify(ctx, row["event"])
                else:
                    obj = next((obj for obj in self.reg.listeners_for(row["event"], cfg)
                                if self.reg.extension_name(obj) == row["target"]), None)
                    if obj is None:  # 监听的扩展已经关闭或卸载：这条事件没有人接收了
                        self.store.finish_delivery(row["id"], skipped=True)
                        return
                    callback = obj.handle(ctx)
            timeout = (DAILY_DELIVERY_TIMEOUT_SEC
                       if row["kind"] == "event" and row["event"] == "on_daily" else DELIVERY_TIMEOUT_SEC)
            with self.scope(cfg):
                await asyncio.wait_for(callback, timeout=timeout)
        except Exception as exc:
            category = type(exc).__name__
            seconds = getattr(exc, "seconds", None)
            delay = (min(seconds, 86400)
                     if type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0 else None)
            self.store.finish_delivery(row["id"], error=category, retry_after=delay)
            log.warning("旁路投递失败 %s/%s，独立退避重试：%s", row["kind"], row["target"], category)
        else:
            self.store.finish_delivery(row["id"])
