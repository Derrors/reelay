"""阶段 1 与阶段 2：消息接收、识别解析、确定性置信度、决策与审批回调。"""
from __future__ import annotations

from .. import confidence, ignored, parse_rules, release, subscriptions, works
from ..contracts import Decision, PipelineContext, TaskState
from ..media import is_episodic, is_video, planned_pairs, resolution_label
from .hooks import _DeliveryMixin

_DEFAULT_CONFIDENCE_THRESHOLD = 0.5


class _IngestMixin(_DeliveryMixin):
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

    @staticmethod
    def _backfill_bare_ed2k(ctx: PipelineContext) -> None:
        """裸 ed2k 链接无片名时，直接从链接内文件名回填缺失元数据，保证后续 TMDB 补全与置信度生效。"""
        p = ctx.parsed
        if not (p and p.is_media and not p.is_ad and p.ed2k) or (p.title and p.title.strip()):
            return
        video_names = [x["name"] for x in p.ed2k if isinstance(x, dict) and x.get("name") and is_video(x["name"])]
        names = video_names or [x["name"] for x in p.ed2k if isinstance(x, dict) and x.get("name")]
        if not names:
            return
        guessed = parse_rules.guess_from_filenames(names)
        filled: list[str] = []
        if guessed.get("title"):
            p.title = guessed["title"]
            filled.append(f"片名「{p.title}」")
        if p.year is None and guessed.get("year") is not None:
            p.year = guessed["year"]
            filled.append(f"年份 {p.year}")
        if not p.media_type and guessed.get("media_type"):
            p.media_type = guessed["media_type"]
        if p.season is None and guessed.get("season") is not None:
            p.season = guessed["season"]
        if not p.episodes and guessed.get("episodes") and guessed.get("season") is not None:
            p.episodes = list(guessed["episodes"])
        if not p.resolution:
            res = next((resolution_label(name) for name in names if resolution_label(name)), None)
            if res:
                p.resolution = res
        extra_release = release.from_text(names[0])
        if extra_release:
            p.release = release.fill(p.release, extra_release)
        if filled:
            ctx.log(f"从电驴文件名自动回填元数据：{'、'.join(filled)}")

    def _manual_auto_approve_blocker(self, ctx: PipelineContext) -> str | None:
        """检查手动投递自动放行转存的全部护栏；返回 None 表示全部通过，否则返回阻断原因。"""
        if (ctx.meta.get("parse") or {}).get("fallback"):
            return "LLM 降级解析结果"
        p = ctx.parsed
        if not p or not (p.title and p.title.strip()):
            return "未识别出有效片名"
        threshold = float((ctx.source_rule or {}).get("confidence_threshold", _DEFAULT_CONFIDENCE_THRESHOLD))
        if p.confidence < threshold:
            return f"识别置信度过低（{p.confidence:.2f} < {threshold:.2f}）"
        if (ctx.meta.get("share") or {}).get("status") == "unavailable":
            return "分享链接已失效或无法访问"
        ext = ctx.meta.get("external_library") or {}
        if ext.get("unavailable"):
            return "外部影视库索引暂不可用"
        if ext.get("ask_upgrade") or ext.get("movie_in_library") or ext.get("duplicate_in_library"):
            return "命中已有影视库同片或洗版确认"
        # 兜底核对外部影视库与本地已知剧集库存（覆盖未匹配 TMDB 时决策层跳过的场景），绝不绕过 InventoryGate 护栏
        view = self.external_library_view(ctx)
        pairs = sorted(set(planned_pairs(ctx)))
        episodic = is_episodic(p, ctx.meta.get("tmdb"), pairs=pairs)
        work = works.of(p, ctx.meta.get("tmdb"))
        if episodic:
            if view["episode_unavailable"]:
                ctx.ns("external_library")["unavailable"] = True
                return "外部影视库索引暂不可用"
            if pairs:
                stored = self.known_series(ctx, _snaps=view["snaps"])
                if any(ep in works.episodes(stored, work, s) for s, ep in pairs):
                    ctx.ns("external_library")["duplicate_in_library"] = True
                    return "命中已有剧集库存或待洗版确认"
        else:
            if view["movie_unavailable"]:
                ctx.ns("external_library")["unavailable"] = True
                return "外部影视库索引暂不可用"
            if any(
                policy.get("movie_policy", "skip_same_or_lower") != "off"
                and item.get("work") and works.same(item["work"], work)
                for item, policy in view["movies"]
            ):
                ctx.ns("external_library")["movie_in_library"] = True
                return "外部影视库已存在同片"
        return None

    # ------------------------------------------------------------------ #
    # 阶段 2：识别（由 Worker 消费 RECEIVED）
    # ------------------------------------------------------------------ #
    async def process_received(self, ctx: PipelineContext) -> None:
        """从 RECEIVED 推进到 rejected / pending_approval / queued。"""
        if ctx.state != TaskState.RECEIVED:
            return
        if not await self.run_hooks("before_parse", ctx):
            ctx.state = TaskState.SKIPPED
            ctx.ns("task").setdefault("skip_reason", "hook")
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
        # 裸 ed2k 链接在 after_parse 之前回填，确保即使关闭 share_probe 也能正常走 TMDB 补全
        self._backfill_bare_ed2k(ctx)
        self.store.save_task(ctx)

        if not await self.run_hooks("after_parse", ctx):
            ctx.state = TaskState.SKIPPED
            ctx.ns("task").setdefault("skip_reason", "hook")
            self.store.save_task(ctx)
            return

        # 决策只看确定性信号算出的置信度；TMDB 等补全 Hook 已在上面跑完。
        confidence.apply(ctx)
        ctx.ns("task").pop("skip_reason", None)
        is_manual = ctx.raw.source == "manual"
        blocked = None if is_manual else ignored.match(self.store.ignored_works(), ctx.parsed, ctx.meta.get("tmdb", {}))
        if blocked:
            ctx.decision = Decision.SKIP
            ctx.ns("task")["skip_reason"] = "ignored"
            ctx.log(f"你已设置不再接收《{blocked['title']}》，直接忽略")
        else:
            ctx.decision = await self.decide(ctx)

        if is_manual and ctx.decision != Decision.SKIP:
            if ctx.ns("task").get("manual_auto_approve"):
                blocker = self._manual_auto_approve_blocker(ctx)
                if blocker is None:
                    ctx.decision = Decision.SAVE
                    ctx.ns("task")["approved_by_user"] = True
                    ctx.log("手动投递已通过护栏检查，自动放行转存")
                else:
                    ctx.decision = Decision.ASK
                    ctx.ns("task").pop("approved_by_user", None)
                    ctx.log(f"手动投递未自动放行（{blocker}），转人工确认")
            elif ctx.decision == Decision.SAVE:
                ctx.decision = Decision.ASK

        ctx.log(f"决策 = {ctx.decision.value}")

        if ctx.decision == Decision.SKIP:
            if ctx.parsed and ctx.parsed.is_ad:
                ctx.state = TaskState.REJECTED
                ctx.ns("task").pop("skip_reason", None)
            else:
                ctx.state = TaskState.SKIPPED
                if not ctx.ns("task").get("skip_reason"):
                    ctx.ns("task")["skip_reason"] = (
                        "prefilter" if (ctx.meta.get("parse") or {}).get("prefilter") else "decision"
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
        ctx.ns("task").pop("skip_reason", None)
        if ctx.source_rule.get("subscriptions_only") and ctx.raw.source != "manual":
            p = ctx.parsed
            # 明确指定季时，转存本就只取该季；没指定则按读取到的资源范围核对每一季。
            seasons = {p.season} if p and p.season is not None else {season for season, _ in planned_pairs(ctx)}
            active = [item for item in self.store.subscriptions() if not item.get("finished")]
            if not seasons or not all(subscriptions.match(active, p, ctx.meta.get("tmdb", {}),
                                                          seasons={season}, auto_only=False) for season in seasons):
                ctx.ns("task")["skip_reason"] = "unsubscribed"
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
