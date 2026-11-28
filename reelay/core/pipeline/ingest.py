"""阶段 1 与阶段 2：消息接收、识别解析、确定性置信度、决策与审批回调。"""
from __future__ import annotations

from .. import confidence, ignored, subscriptions
from ..contracts import Decision, PipelineContext, TaskState
from ..media import planned_pairs


class _IngestMixin:
    """消息接收、识别决策与审批状态流转。"""

    # ------------------------------------------------------------------ #
    # 阶段 1：快速接收（监听回调只去重+落库，不等待 AI）
    # ------------------------------------------------------------------ #
    async def accept(self, ctx: PipelineContext) -> PipelineContext | None:
        """快速接收新消息并落为 RECEIVED；返回 None 表示消息级重复。"""
        ctx.source_rule = self.rule_for(ctx.raw.source)
        self.stamp_config(ctx)
        await self.emit("on_message", ctx, persist=False)
        ctx.state = TaskState.RECEIVED
        ctx.log("消息已接收并落库")
        if not self.store.accept_task(ctx):
            return None
        return ctx

    # ------------------------------------------------------------------ #
    # 阶段 2：识别（由 Worker 消费 RECEIVED）
    # ------------------------------------------------------------------ #
    async def process_new(self, ctx: PipelineContext) -> None:
        """接收后立即解析（不经 Worker 队列）；dry-run 与单元测试使用。"""
        accepted = await self.accept(ctx)
        if accepted:
            await self.process_received(accepted)

    async def process_received(self, ctx: PipelineContext) -> None:
        """从 RECEIVED 推进到 rejected / pending_approval / queued。"""
        if ctx.state != TaskState.RECEIVED:
            return
        if not await self.run_hooks("before_parse", ctx):
            ctx.state = TaskState.SKIPPED
            self.store.save_task(ctx)
            return

        parser = self.reg.get_provider("parser", ctx.source_rule.get("parser", self.cfg["defaults"]["parser"]))
        try:
            with self.scope(ctx):
                ctx.parsed = await parser.parse(ctx)
        except Exception as exc:
            ctx.state = TaskState.FAILED
            ctx.ns("task")["retry_from"] = TaskState.RECEIVED.value
            ctx.log(f"解析失败：{exc}")
            await self.emit("on_failed", ctx, persist=False)
            await self.notify_all(ctx, "failed", persist=False)
            self.store.save_task(ctx, error=str(exc))
            return

        ctx.state = TaskState.PARSED
        ctx.log(
            f"解析完成 is_media={ctx.parsed.is_media} is_ad={ctx.parsed.is_ad} "
            f"conf={ctx.parsed.confidence:.2f}"
        )
        self.store.save_task(ctx)

        if not await self.run_hooks("after_parse", ctx):
            ctx.state = TaskState.SKIPPED
            self.store.save_task(ctx)
            return

        # 决策只看确定性信号算出的置信度；TMDB 等补全 Hook 已在上面跑完。
        confidence.apply(ctx)
        blocked = ignored.match(self.store.ignored_works(), ctx.parsed, ctx.meta.get("tmdb", {}))
        if blocked:
            ctx.decision = Decision.SKIP
            ctx.log(f"你已设置不再接收《{blocked['title']}》，直接忽略")
        else:
            ctx.decision = await self.decide(ctx)
        ctx.log(f"决策 = {ctx.decision.value}")

        if ctx.decision == Decision.SKIP:
            ctx.state = (
                TaskState.REJECTED
                if (ctx.parsed and ctx.parsed.is_ad)
                else TaskState.SKIPPED
            )
            await self.emit("on_rejected", ctx, persist=False)
            self.store.save_task(ctx)
            return

        if ctx.decision == Decision.ASK:
            ctx.state = TaskState.PENDING_APPROVAL
            # 审批卡片展示实际去向（网盘真实路径）
            ctx.ns("library")["preview"] = self.display_target(self.target_preview(ctx))
            ctx.log("转人工确认（审批态已落库，可跨重启）")
        else:
            ctx.state = TaskState.QUEUED
        await self.emit("on_identified", ctx, persist=False)
        await self.notify_all(ctx, "identified", persist=False)
        # 补拉的历史消息不逐条推送确认卡片：长时间停机后会一次补进上百条，刷屏且多已过时；
        # 它们照常进入管理台「待审批」，超时后由审批汇总提醒覆盖。
        if ctx.decision == Decision.ASK and not ctx.raw.extra.get("backfill"):
            await self.notify_all(ctx, "pending_approval", persist=False)
        self.store.save_task(ctx)

    async def decide(self, ctx: PipelineContext) -> Decision:
        """正式识别与测试预览共用的决策入口：订阅白名单不能被放行方式或自定义决策器绕过。"""
        if ctx.source_rule.get("subscriptions_only"):
            p = ctx.parsed
            # 明确指定季时，转存本就只取该季；没指定则按读取到的资源范围核对每一季。
            seasons = {p.season} if p and p.season is not None else {season for season, _ in planned_pairs(ctx)}
            active = [item for item in self.store.subscriptions() if not item.get("finished")]
            if not seasons or not all(subscriptions.match(active, p, ctx.meta.get("tmdb", {}),
                                                          seasons={season}, auto_only=False) for season in seasons):
                ctx.log("仅处理订阅：未匹配到覆盖资源所属季的有效订阅，直接忽略")
                return Decision.SKIP
            if p.season is None and len(seasons) == 1:
                # 即使审批模式为 auto，也不能顺带转存分享中的其他未订阅季。
                p.season = next(iter(seasons))
                ctx.log(f"仅处理订阅：转存范围限定为第 {p.season} 季")
        decider = self.reg.get_provider("decision", ctx.source_rule.get("decision", self.cfg["defaults"]["decision"]))
        with self.scope(ctx):
            decision = await decider.decide(ctx)
        if decision == Decision.SAVE and ctx.meta.get("parse", {}).get("fallback"):
            return Decision.ASK
        return decision

    # ------------------------------------------------------------------ #
    # 审批回调（控制 bot / 收藏夹点击后调用）
    # ------------------------------------------------------------------ #
    async def approve(self, task_id: str) -> bool:
        ctx = self.store.get_task(task_id)
        if not ctx or ctx.state != TaskState.PENDING_APPROVAL:
            return False
        return self.store.set_state(task_id, TaskState.QUEUED, expected=TaskState.PENDING_APPROVAL)

    async def reject(self, task_id: str) -> bool:
        ctx = self.store.get_task(task_id)
        if not ctx or ctx.state != TaskState.PENDING_APPROVAL:
            return False
        return self.store.set_state(task_id, TaskState.SKIPPED, expected=TaskState.PENDING_APPROVAL)
