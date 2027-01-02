"""阶段 3：转存、恢复核验、部分接收、放弃清理与媒体库整理。"""
from __future__ import annotations

import asyncio
import logging
import time

from .. import runtime, works
from ..contracts import (
    AlreadyStored,
    NeedsManual,
    PipelineContext,
    ShareUnavailable,
    StorageBusy,
    TaskState,
    TransferRejected,
    TransferUncertain,
    UpgradeReview,
)
from ..media import (
    RESOLUTION_LABELS,
    file_resolution_rank,
    incoming_movie_rank,
    incoming_pair_rank,
    is_episodic,
    pairs_label,
    pairs_text,
    summarize_pairs,
)
from .hooks import _DeliveryMixin

log = logging.getLogger("reelay.pipeline")


class _TransferMixin(_DeliveryMixin):
    """转存检查点、只读核验、去重占位与串行整理。"""

    def _resolve_directory(self, ctx: PipelineContext, storage=None, provider_name: str | None = None) -> None:
        alias = ctx.save_dir_alias or ctx.source_rule.get("save_to") or self.cfg["defaults"]["save_to"]
        if alias not in self.save_dirs:
            raise ValueError(f"目标目录别名不存在：{alias}")
        cid = str(self.save_dirs[alias])  # 配置校验已保证非空、不含冒号与控制字符
        if storage is None:
            storage = self.reg.providers.get("storage", {}).get(provider_name or runtime.storage_name(ctx, self.task_config(ctx)))
        if storage is not None and hasattr(storage, "validate_dir_id"):
            try:
                cid = storage.validate_dir_id(cid)
            except ValueError as exc:
                raise ValueError(f"目标目录 CID 无效：{alias}") from exc
        ctx.save_dir_alias, ctx.save_dir_cid = alias, cid

    async def execute_save(self, ctx: PipelineContext) -> None:
        """转存和整理分别有持久化边界；未知写结果仅核验，绝不重发。"""
        if ctx.state in (TaskState.STORED, TaskState.ORGANIZING):
            await self._organize(ctx)
            return
        if ctx.state != TaskState.QUEUED:
            return
        ns = ctx.ns("storage")
        if ctx.ns("task").get("action") == "organize_only":
            self._resolve_directory(ctx)
            ctx.ns("task").pop("action")
            ctx.ns("task")["retry_from"] = TaskState.STORED.value
            ctx.state = TaskState.STORED
            self.store.save_task(ctx)
            await self._organize(ctx)
            return

        provider_name = runtime.storage_name(ctx, self.task_config(ctx))
        storage = self.reg.get_provider("storage", provider_name)
        ns["provider"] = provider_name
        if ns.get("abandon") and ns.get("phase") == "receiving":
            await self._abandon(ctx, storage)
            return
        step = self._resume_transfer if ns.get("manifest") else self._prepare_transfer
        if not await step(ctx, storage, provider_name):
            return
        receipt = await self._send_or_verify(ctx, storage)
        if receipt is None:
            return

        ctx.result = receipt
        ns["landed"] = receipt["landed"]
        ns["phase"] = "stored"
        # 标记本次首次去重提交尚未落库：若下方 finish_transfer 遇 SQLite 错误中断，重试进入 _organize 时仍按覆盖模式补交，
        # 同时与升级前已提交但不含 dedup_committed 字段的旧快照严格区分。
        ns["pending_dedup_commit"] = True
        ctx.state = TaskState.STORED
        ctx.ns("task")["retry_from"] = TaskState.STORED.value
        ctx.log("全部转存文件已核验，回执持久化后进入整理")
        self.store.finish_transfer(ctx)
        await self._organize(ctx)

    async def _prepare_transfer(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        """第一次执行：前置 Hook、占位、去重，列出分享并把清单落库。返回 False 表示这次不发送（任务已落库）。"""
        ns = ctx.ns("storage")
        if not await self.run_hooks("before_save", ctx):
            ctx.state = TaskState.SKIPPED
            ctx.ns("task").setdefault("skip_reason", "hook")
            self.store.save_task(ctx)
            return False
        self._resolve_directory(ctx, storage=storage, provider_name=provider_name)
        # 没有任何可转存链接时不能构造 "...:None" 资源键去占位（正常决策层已拦截无链接消息；
        # 这里兜底人工修正把链接清空的边界）：确定性失败、不自动重试，交回人工修正。
        code = ctx.parsed.link_code() if ctx.parsed else None
        if not code:
            await self._fail(ctx, "缺少可转存的分享或电驴链接，请修正识别结果",
                             retry_from=TaskState.QUEUED, auto_retry=False)
            return False
        ctx.state = TaskState.SAVING
        ns["phase"] = "preparing"
        # 资源键：分享码、电驴哈希摘要或第三方存储 Provider 链接键（见 ParsedResource.link_code）
        key = f"{storage.name}:{ctx.save_dir_cid}:{code}"
        # 先按消息提示的集数占位，尽早串行化同一集的不同分享；清单确定后再按实际集数占位。
        if not self.store.claim_resource(ctx, key, content_keys=self._content_keys(storage.name, ctx)):
            ctx.state = TaskState.QUEUED
            self.store.save_task(ctx)  # 移到轮询末尾，避免等待资源的任务阻塞新任务
            return False
        # 剧集分享链接常在追更中原地增加新集：剧集按集去重，其他按分享去重。
        if not self._episodic(ctx) and self.store.saved_share(
                ctx.parsed.link_code(), ctx.save_dir_cid, provider_name):
            ctx.state = TaskState.SKIPPED
            ctx.ns("task")["skip_reason"] = "duplicate"
            ctx.log("执行前去重命中，分享已转存到该目录")
            self.store.save_task(ctx)
            return False
        movie_verdict = self._movie_dedup_action(ctx, provider_name=provider_name)
        if movie_verdict is not None:
            action, reason, ext_patch = movie_verdict
            if action in ("ask", "ask_mismatch"):
                await self._bounce_to_pending_approval(
                    ctx,
                    reason,
                    ext_patch=ext_patch,
                    clear_approval=(
                        action == "ask_mismatch"
                        or bool(ext_patch.get("unavailable"))
                        or bool(ext_patch.pop("_clear_approval", False))
                    ),
                )
                return False
            ctx.state = TaskState.SKIPPED
            ctx.ns("task")["skip_reason"] = "duplicate"
            ctx.log(f"执行前去重命中：{reason}")
            self.store.save_task(ctx)
            return False
        ext_view = self.external_library_view(ctx) if self._episodic(ctx) else None
        if self._episodic(ctx):
            ext_meta = ctx.meta.get("external_library") or {}
            if ext_meta.get("unavailable_approved") and not self._unavailable_approval_valid(ctx, provider_name):
                await self._bounce_to_pending_approval(
                    ctx,
                    "执行前复核：保存目标目录或分享标识已变更，与上次忽略核对确认时不一致，请重新确认",
                    ext_patch={"unavailable": True} if ext_view["episode_unavailable"] else {},
                    clear_approval=True,
                )
                return False
            if not self._unavailable_approval_valid(ctx, provider_name) and ext_view["episode_unavailable"]:
                await self._bounce_to_pending_approval(
                    ctx,
                    "执行前复核：本地影视库当前配置的索引代次不可用，暂转人工确认",
                    ext_patch={"unavailable": True},
                    clear_approval=True,
                )
                return False
        # work 是作品身份（TMDB ID、规范片名与年份）：同名的不同作品不会互相当成已入库
        ns["identity"] = {
            "provider": provider_name,
            "cid": ctx.save_dir_cid, "share_code": ctx.parsed.link_code(),
            "title": ctx.parsed.title, "season": ctx.parsed.season,
            "episodes": list(ctx.parsed.episodes), "work": works.of(ctx.parsed, ctx.meta.get("tmdb")),
        }
        ns.pop("stored_episodes", None)
        ns.pop("upgrade_check", None)
        stored_episodes = (
            self._stored_episode_pairs(
                ctx, ns["identity"]["work"], ctx.save_dir_cid, provider_name,
                ext_series=ext_view["series"] if ext_view is not None else None,
            )
            if ctx.parsed.title else []
        )
        upgrade_baselines = (
            self._episode_upgrade_baselines(
                ctx, ns["identity"]["work"], provider_name=provider_name, cid=ctx.save_dir_cid,
                ext_view=ext_view,
            )
            if self._episodic(ctx) and ctx.parsed.title
            else {}
        )
        try:
            ns["stored_episodes"] = stored_episodes
            if upgrade_baselines:
                ns["upgrade_check"] = upgrade_baselines
            try:
                with self.scope(ctx):
                    manifest = await storage.prepare(ctx)
            finally:
                # 临时选集输入绝不写入待审/失败快照，防止下轮 prepare 继承过期基线
                ns.pop("stored_episodes", None)
                ns.pop("upgrade_check", None)
        except UpgradeReview as exc:
            # 正式准备清单时发现已入库集有更高画质文件（如关闭 share_probe 且消息未标分辨率）：
            # 尚未创建暂存目录，直接补全分享画质事实并退回人工确认洗版。
            await self._bounce_upgrade_review(ctx, ns["identity"]["work"], upgrade_baselines, exc)
            return False
        except AlreadyStored as exc:
            ctx.state = TaskState.SKIPPED
            ctx.ns("task")["skip_reason"] = "duplicate"
            ctx.log(f"执行前去重命中：{exc}")
            self.store.save_task(ctx)
            return False
        except ShareUnavailable as exc:
            # 读不到分享就无法按清单去重；消息写明的集都已入库时，这条只是重复消息，不算失败
            declared = ctx.episode_pairs()
            stored = {tuple(pair) for pair in stored_episodes}
            if self._episodic(ctx) and declared and stored.issuperset(declared):
                ctx.state = TaskState.SKIPPED
                ctx.ns("task")["skip_reason"] = "duplicate"
                ctx.log(f"执行前去重命中：分享不可用（{exc}），但消息写明的 {pairs_label(declared)} 均已入库")
                self.store.save_task(ctx)
                return False
            await self._fail(ctx, f"分享不可用，无法转存：{exc}", retry_from=TaskState.QUEUED, auto_retry=False)
            return False
        except NeedsManual as exc:
            # 确定性校验失败：重试不会改变结果，不自动重试，修正后由人工重试。
            await self._fail(ctx, f"转存前校验未通过，需人工处理：{exc}", retry_from=TaskState.QUEUED,
                             auto_retry=False)
            return False
        except StorageBusy:
            raise
        except Exception as exc:
            await self._fail(ctx, f"转存准备失败：{exc}", retry_from=TaskState.QUEUED)
            return False
        # 清单会改写识别出的季与集；记下消息原本的写法，丢掉清单重新准备时据此还原（见 _drop_transfer_plan）
        p = ctx.parsed
        ns["message_hints"] = {"season": p.season, "episodes": list(p.episodes), "media_type": p.media_type}
        self._adopt_manifest(ctx, manifest)
        ns["manifest"] = manifest
        ns["phase"] = "ready"
        ns["content_keys"] = self._content_keys(storage.name, ctx)
        self.store.save_task(ctx)
        if not self.store.claim_resource(ctx, key, content_keys=ns["content_keys"]):
            # 释放全部占位再排队，避免两个任务各持一集、互相等待。
            self.store.release_resource(ctx.task_id)
            ctx.state = TaskState.QUEUED
            ctx.log("分享中的部分集正由其他任务转存，稍后重新核对")
            self.store.save_task(ctx)
            return False
        # 慢分享列目录期间可能已有其他任务完成或本地库更新：外部写操作前按最新库存复核清单
        if not await self._recheck_manifest(ctx, storage, provider_name):
            return False
        return True

    async def _resume_transfer(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        """已有清单：重新占位；还没发送的话，发送前重新核对。返回 False 表示这次不发送（任务已落库）。"""
        ns = ctx.ns("storage")
        ctx.state = TaskState.SAVING
        ns["content_keys"] = self._content_keys(storage.name, ctx)  # 集数已按清单确定
        if not self.store.claim_resource(ctx, ns["resource_key"], content_keys=ns["content_keys"]):
            ctx.state = TaskState.QUEUED
            self.store.save_task(ctx)
            return False
        # 尚未发送：等待期间其他任务可能已入库同一分享或部分集，发送前重新核对。
        return ns["phase"] != "ready" or await self._recheck_manifest(ctx, storage, provider_name)

    async def _send_or_verify(self, ctx: PipelineContext, storage) -> dict | None:
        """发送一次转存或只读核验，返回完整核验的回执；结果不明时转待人工，已落库并返回 None。"""
        ns = ctx.ns("storage")
        auto_recheck = ns.pop("auto_recheck_run", False)  # 这一轮是 Worker 的后台自动复查
        sending = ns["phase"] == "ready"
        try:
            if sending:
                ns["phase"] = "receiving"
                self.store.save_task(ctx)  # 必须在远端写请求之前提交
                try:
                    with self.scope(ctx):
                        receipt = await storage.save(ctx)
                except StorageBusy:
                    ns["phase"] = "ready"  # 只有 save() 自己抛 StorageBusy 才表示转存请求没有发出，回到发送前
                    raise
                except TransferRejected:
                    raise
                except Exception as error:
                    ctx.log(f"转存请求没有确认结果（{type(error).__name__}），改为只读核验，不重发")
                    if isinstance(error, TransferUncertain) and error.response:
                        ctx.log(f"网盘对这次转存请求的回应：{error.response}")
                    with self.scope(ctx):
                        receipt = await storage.reconcile(ctx)
            elif ns["phase"] == "receiving" and ns.get("accept_partial") and hasattr(storage, "reconcile_partial"):
                with self.scope(ctx):
                    receipt = await storage.reconcile_partial(ctx)
                self._accept_partial(ctx, receipt)
            elif ns["phase"] == "receiving":
                with self.scope(ctx):
                    receipt = await storage.reconcile(ctx)
            else:
                raise TransferUncertain("转存检查点状态异常，需人工核验")
            if receipt.get("storage_verified") is not True or not receipt.get("landed"):
                raise TransferUncertain("转存回执未确认全部文件落地")
        except StorageBusy:
            # 转存已经发出（或是恢复后的核验），只是核验被挡下：保持 receiving，到点只核验，绝不重发
            raise
        except TransferRejected as rejected:
            await self._transfer_rejected(ctx, storage, rejected)
            return None
        except Exception as exc:
            if getattr(storage, "is_auth_failure", None) and storage.is_auth_failure(str(exc)):
                # 凭证失效（如 cookie 过期）读不了网盘，与转存结果无关：保持检查点，Worker 暂停存储，
                # 重新登录后从这里继续只读核验，不消耗重试次数
                await self._fail(ctx, f"转存核验暂停：{exc}", retry_from=TaskState.QUEUED)
                return None
            ctx.state = TaskState.NEED_MANUAL
            # 只到了一部分（到的都对得上）：记下进度，管理台可选「按已到的文件继续」
            partial = getattr(exc, "partial", None)
            if partial:
                ns["partial"] = partial
            else:
                ns.pop("partial", None)
            ctx.log(f"转存结果待核验，不自动重发：{exc}")
            if not self.auto_rechecks(ctx):
                await self.notify_uncertain(ctx)
            elif auto_recheck:
                log.info("任务 %s 自动复查仍未核验通过：%s", ctx.task_id, exc)
            else:
                # 落地慢时多数几分钟内就能复查通过，这期间不提醒；24 小时仍未通过时 Worker 再通知
                log.info("任务 %s《%s》转存待核验，后台自动复查，24 小时内仍未通过再通知：%s",
                         ctx.task_id, ctx.parsed.title or "未识别片名", exc)
            self.store.save_task(ctx, error=str(exc))
            return None  # 保留资源占位，防止另一条消息绕过核验再次转存
        return receipt

    def _accept_partial(self, ctx: PipelineContext, receipt: dict) -> None:
        """按已到的文件继续：清单只留到了的文件，集数、去重身份随之缩小，没到的集不记为已入库。"""
        ns = ctx.ns("storage")
        missing = receipt.get("missing") or []
        ns.pop("accept_partial", None)
        ns.pop("partial", None)
        if not missing:
            return
        manifest = ns["manifest"]
        arrived = {x["name"] for x in receipt["landed"]}
        manifest["missing"] = missing
        manifest["files"] = [f for f in manifest["files"] if f["name"] in arrived]
        if manifest.get("episodes"):
            pairs = sorted({(f.get("season"), f["episode"]) for f in manifest["files"] if type(f.get("episode")) is int})
            seasons = {season for season, _ in pairs}
            manifest["episodes"] = sorted({ep for _, ep in pairs})
            manifest["season"] = seasons.pop() if len(seasons) == 1 else None
            if manifest.get("pairs") and manifest["season"] is None:
                manifest["pairs"] = [list(pair) for pair in pairs]  # 仍跨多季
            elif manifest.pop("pairs", None) is not None:
                ns.get("identity", {}).pop("pairs", None)  # 只剩一季：按季与集数记录
            self._adopt_manifest(ctx, manifest)
        ctx.log(f"按已到的 {len(arrived)} 个文件继续；没到的 {len(missing)} 个不转存、不记为已入库："
                f"{'、'.join(missing[:3])}{' 等' if len(missing) > 3 else ''}")

    def defer(self, ctx: PipelineContext, busy: StorageBusy) -> None:
        """网盘暂时拒绝一切请求（如风控冷却），这次请求没有发出：回到所在阶段，到点后 Worker 再领取。

        不算失败、不消耗自动重试次数、不发提醒。转存还没发出时放开资源占位，让其他任务也能排队。
        """
        ns = ctx.ns("storage")
        if ctx.state in (TaskState.STORED, TaskState.ORGANIZING) or ns.get("phase") == "stored":
            ctx.state = TaskState.STORED
        elif ctx.state in (TaskState.RECEIVED, TaskState.PARSED):
            ctx.state = TaskState.RECEIVED
        else:
            ctx.state = TaskState.QUEUED
            if ns.get("phase") == "preparing":
                for key in ("phase", "identity"):
                    ns.pop(key, None)
                self.store.release_resource(ctx.task_id)
        resume = time.strftime("%H:%M", time.localtime(busy.until))
        ctx.log(f"{busy}，{resume} 后自动继续")
        self.store.defer_task(ctx, until=busy.until)

    async def _abandon(self, ctx: PipelineContext, storage) -> None:
        """放弃这次转存：删除暂存目录（进回收站）并读回确认，然后忽略任务、释放占位。"""
        ns = ctx.ns("storage")
        if not hasattr(storage, "abandon"):
            ctx.state = TaskState.NEED_MANUAL
            ns.pop("abandon", None)
            ctx.log(f"存储 {storage.name} 不支持放弃转存，请到网盘里手动删除暂存目录")
            self.store.save_task(ctx, error="存储不支持放弃转存")
            return
        try:
            with self.scope(ctx):
                await storage.abandon(ctx)
        except StorageBusy:
            raise  # 网盘暂时推迟了删除（风控冷却、上一个操作还没执行完）：Worker 到点再执行这次放弃
        except Exception as exc:  # 删除结果不明：保留决定，再点一次会先读回再删
            ctx.state = TaskState.NEED_MANUAL
            ctx.log(f"删除暂存目录没有完成：{exc}")
            self.store.save_task(ctx, error=f"删除暂存目录没有完成：{exc}")
            return
        for key in ("abandon", "partial", "accept_partial", "auto_recheck"):
            ns.pop(key, None)
        ns["phase"] = "abandoned"
        ctx.state = TaskState.SKIPPED
        ctx.ns("task")["skip_reason"] = "abandoned"
        ctx.log("已放弃这次转存：暂存目录连同已到的文件移进回收站，不再处理")
        self.store.save_task(ctx)
        self.store.release_resource(ctx.task_id)

    async def _organize(self, ctx: PipelineContext) -> None:
        cid = ctx.save_dir_cid
        async with self._organize_locks.setdefault(cid, asyncio.Lock()):
            if ctx.ns("storage").get("phase") == "stored":
                ctx.state = TaskState.STORED
                # 仅当首次转存的 finish_transfer 中断未落库（带 pending_dedup_commit）时按覆盖模式补交；
                # 整理阶段重放与升级前旧任务重整一律不覆盖，绝不把新版本所有者回退给旧任务。
                overwrite = bool(ctx.ns("storage").get("pending_dedup_commit"))
                self.store.finish_transfer(ctx, overwrite=overwrite)
            ctx.state = TaskState.ORGANIZING
            ctx.result = dict(ctx.result or {})
            ctx.result["verified"] = True
            self.store.save_task(ctx)
            ok = await self.run_hooks("after_save", ctx)
            verified = ok and ctx.result.get("verified") is True
            org = ctx.meta.get("organize") or {}
            identity_cid = (ctx.meta.get("storage") or {}).get("identity", {}).get("cid")
            needs_dir_migration = bool(org.get("dir_changed")) or (
                identity_cid not in (None, "") and str(identity_cid) != str(ctx.save_dir_cid or "")
            )
            needs_conflict_resolution = bool(
                org.get("pending_conflict") or org.get("resolve") or org.get("resolve_target")
            )
            if verified and (needs_dir_migration or needs_conflict_resolution):
                if org.get("applied") is not True or str(org.get("base_cid") or "") != str(ctx.save_dir_cid or ""):
                    verified = False
                    ctx.ns("organize")["applied"] = False
                    ctx.ns("organize")["error"] = "整理插件未启用或未执行文件移动读回核验，文件仍在原位置，无法完成目录迁移或冲突处理"
                    ctx.result["verified"] = False
            if verified:
                self.store.reconcile_organize_conflicts(ctx)
            ctx.state = TaskState.DONE if verified else TaskState.NEED_MANUAL
            ctx.log("整理完成且已读回核验" if verified else "转存已完成，整理需人工处理")
            await self.notify_all(ctx, "saved" if verified else "organize_failed", persist=False)
            await self.emit("on_saved" if verified else "on_failed", ctx, persist=False)
            self.store.save_task(ctx)

    @staticmethod
    def auto_rechecks(ctx: PipelineContext) -> bool:
        """转存结果待核验的任务是否由 Worker 后台自动复查（已发出转存、有清单、还没放弃复查）。"""
        ns = ctx.ns("storage")
        return (ns.get("phase") == "receiving" and bool(ns.get("manifest"))
                and not (ns.get("auto_recheck") or {}).get("gave_up"))

    async def notify_uncertain(self, ctx: PipelineContext) -> None:
        """提醒转存结果待人工核验（通知渠道与 on_failed 事件）；由调用方保存任务。"""
        await self.notify_all(ctx, "transfer_uncertain", persist=False)
        await self.emit("on_failed", ctx, persist=False)

    @staticmethod
    def _episodic(ctx: PipelineContext) -> bool:
        p = ctx.parsed
        return bool(p and p.title) and is_episodic(p, ctx.meta.get("tmdb"))

    @staticmethod
    def _content_keys(storage_name: str, ctx: PipelineContext) -> list[str]:
        p = ctx.parsed
        if not p or not p.title:
            return []
        work = works.of(p, ctx.meta.get("tmdb"))
        keys: list[str] = []
        for season, ep in ctx.episode_pairs():
            keys.append(f"{storage_name}:{ctx.save_dir_cid}:episode:{works.claim_key(p.title, season, ep)}")
            if work.get("tmdb"):
                keys.append(f"{storage_name}:{ctx.save_dir_cid}:episode:tmdb:{work['tmdb']}|S{season:02d}|E{ep:02d}")
        return keys

    @staticmethod
    def _adopt_manifest(ctx: PipelineContext, manifest: dict) -> None:
        """分享清单是集数的事实来源；记录与消息提示的差异，去重身份随之更新。

        跨多季时识别结果的季记为 None、集为各季集号的并集；按季区分的（季, 集）以清单的 pairs 为准。
        """
        if not manifest.get("episodes"):
            return
        p = ctx.parsed
        if manifest.get("season") is None and manifest.get("pairs"):
            ctx.log(f"分享跨多季（{pairs_label(manifest['pairs'])}），按季分别转存与整理")
        elif p.episodes and sorted(p.episodes) != manifest["episodes"]:
            ctx.log(f"集数以分享文件为准：消息提示 {p.episodes} → 本次转存 {manifest['episodes']}")
        p.episodes = list(manifest["episodes"])
        p.season = manifest["season"]
        if p.media_type is None:
            p.media_type = "tv"
        identity = ctx.ns("storage").get("identity")
        if identity is not None:
            identity.update(episodes=list(p.episodes), season=p.season)
            if manifest.get("pairs"):
                identity["pairs"] = [list(pair) for pair in manifest["pairs"]]

    @staticmethod
    def _approved_upgrade_pairs(
        ctx: PipelineContext,
        *,
        provider_name: str | None = None,
        cid: str | None = None,
    ) -> set[tuple[int, int]]:
        """人工明确批准洗版的具体 (季, 集)，绑定目标目录与分享标识，不对其他目标或整个合集豁免去重。"""
        ext = ctx.meta.get("external_library") or {}
        if not ext.get("upgrade_approved"):
            return set()
        target = ext.get("upgrade_approved_target")
        if isinstance(target, dict) and target.get("cid"):
            eff_prov = provider_name or (ctx.meta.get("storage") or {}).get("provider")
            eff_cid = cid if cid is not None else ctx.save_dir_cid
            if eff_prov and str(target.get("provider") or "") != str(eff_prov):
                return set()
            if eff_cid not in (None, "") and str(target.get("cid") or "") != str(eff_cid):
                return set()
        approved_share = ext.get("upgrade_approved_share")
        cur_share = ctx.parsed.link_code() if ctx.parsed else None
        if approved_share and cur_share and str(approved_share) != str(cur_share):
            return set()
        return {(int(s), int(e)) for s, e in ext.get("upgrade_pairs") or ()}

    def _unavailable_approval_valid(
        self,
        ctx: PipelineContext,
        provider_name: str | None = None,
        *,
        from_manifest: bool = False,
    ) -> bool:
        """核验「忽略核对仍转存」授权是否仍匹配当前目标目录、存储 Provider、分享标识及已确认清单文件。"""
        ext = ctx.meta.get("external_library") or {}
        if not ext.get("unavailable_approved"):
            return False
        eff_prov = provider_name or (ctx.meta.get("storage") or {}).get("provider") or runtime.storage_name(ctx, self.task_config(ctx))
        target = ext.get("unavailable_approved_target")
        if isinstance(target, dict) and target.get("cid"):
            if str(target.get("provider") or "") != str(eff_prov or "") or str(target.get("cid") or "") != str(ctx.save_dir_cid or ""):
                return False
        approved_share = ext.get("unavailable_approved_share")
        cur_share = ctx.parsed.link_code() if ctx.parsed else None
        if approved_share and cur_share and str(approved_share) != str(cur_share):
            return False
        if from_manifest:
            approved_files = ext.get("unavailable_approved_files")
            if isinstance(approved_files, list) and approved_files:
                if self._movie_manifest_signature(ctx) != approved_files:
                    return False
        return True

    @staticmethod
    def _is_movie(ctx: PipelineContext) -> bool:
        p = ctx.parsed
        if not p or not (ctx.meta.get("tmdb") or {}).get("matched"):
            return False
        return not is_episodic(p, ctx.meta.get("tmdb"))

    @staticmethod
    def _movie_manifest_signature(ctx: PipelineContext) -> list[dict]:
        """提取本次清单中选中文件的可核对签名（ID、文件名、体积、sha1 与实测画质等级），
        用于把二次确认精确绑定到用户看到的具体文件，防止分享换片后沿用旧批准。"""
        manifest_files = ((ctx.meta.get("storage") or {}).get("manifest") or {}).get("files") or []
        sig: list[dict] = []
        for f in manifest_files:
            if not isinstance(f, dict):
                continue
            sig.append({
                "id": str(f["id"]) if f.get("id") is not None else "",
                "name": str(f.get("name") or ""),
                "size": f.get("size") if type(f.get("size")) is int else None,
                "sha1": str(f["sha1"]).upper() if f.get("sha1") else None,
                "rank": file_resolution_rank(f),
            })
        sig.sort(key=lambda item: (item["id"], item["name"]))
        return sig

    def _movie_dedup_action(
        self,
        ctx: PipelineContext,
        *,
        from_manifest: bool = False,
        provider_name: str | None = None,
    ) -> tuple[str, str, dict] | None:
        """电影任务在执行前及清单核验阶段按任务快照策略与最新外部库存做复核：
        返回 ``None``（继续）、``('skip', reason, {})``、``('ask', reason, ext_patch)`` 或
        ``('ask_mismatch', reason, ext_patch)``。

        - 必须先区分「外部库存可读但没有该片」与「外部库存代次不可用」，绝不能在 ``ext_movies == []`` 时提前放行；
        - 区分「无条件人工确认」「基于更高画质依据的洗版批准」与「绑定目标目录及具体正片签名的强制二次确认」：
          实测正片画质未严格高于基线，或强制二次确认后目标目录/分享正片清单发生变更时，一律停止发送并退回人工再次确认。
        """
        if not self._is_movie(ctx):
            return None
        p = ctx.parsed
        eff_prov = provider_name or (ctx.meta.get("storage") or {}).get("provider") or runtime.storage_name(ctx, self.task_config(ctx))
        view = self.external_library_view(ctx)
        ext_movies = view["movies"]
        lib_unavailable = bool(view["movie_unavailable"])
        work = works.of(p, ctx.meta.get("tmdb"))
        candidates = [
            (item, policy) for item, policy in ext_movies
            if policy.get("movie_policy", "skip_same_or_lower") != "off"
            and item.get("work") and works.same(item["work"], work)
        ]

        if ctx.ns("task").get("approved_by_user"):
            ext_meta = ctx.meta.get("external_library") or {}
            current_best = max((int(item.get("best_rank") or 0) for item, _ in candidates), default=0)
            required_baseline = max(int(ext_meta.get("movie_baseline_rank") or 0), current_best)
            title = (candidates[0][0].get("name") if candidates else None) or p.title

            # 1) 已绑定「忽略核对仍转存」的文件与目标签名：发送前独立校验，不依赖索引是否仍不可用
            if ext_meta.get("unavailable_approved"):
                if not self._unavailable_approval_valid(ctx, eff_prov, from_manifest=from_manifest):
                    current_sig = self._movie_manifest_signature(ctx) if from_manifest else []
                    if lib_unavailable:
                        patch_u: dict = {"unavailable": True, "_clear_approval": True}
                        if from_manifest:
                            patch_u["unavailable_files"] = current_sig
                        return (
                            "ask",
                            "执行前复核：分享正片或目标目录已变更，且本地影视库索引仍不可用，请重新确认",
                            patch_u,
                        )
                    if candidates and from_manifest:
                        manifest_files = ((ctx.meta.get("storage") or {}).get("manifest") or {}).get("files") or []
                        actual_file = (
                            str(manifest_files[0].get("name") or "")
                            if len(manifest_files) == 1
                            else "、".join(str(f.get("name") or "") for f in manifest_files[:3] if f.get("name"))
                        )
                        actual_rank = incoming_movie_rank(ctx, strict_file=True)
                        base_label = RESOLUTION_LABELS.get(required_baseline) or (str(required_baseline) if required_baseline > 0 else "库中版本")
                        actual_label = RESOLUTION_LABELS.get(actual_rank) if actual_rank > 0 else "未知"
                        file_note = f"「{actual_file}」" if actual_file else ""
                        return (
                            "ask_mismatch",
                            f"执行前复核：分享正片已变更为{file_note}（{actual_label}），与上次忽略核对确认时不一致，且库中已有《{title}》（{base_label}），请重新确认",
                            {
                                "movie_in_library": True,
                                "existing_resolution": base_label,
                                "existing_rank": required_baseline,
                                "movie_baseline_rank": required_baseline,
                                "actual_resolution": actual_label,
                                "actual_rank": actual_rank,
                                "actual_file": actual_file,
                                "mismatch_files": current_sig,
                                "mismatch_changed": True,
                                "ask_upgrade": True,
                                "upgrade_basis": "mismatch_reconfirm",
                                "_clear_approval": True,
                            },
                        )
                    return (
                        "ask",
                        "执行前复核：分享正片或目标目录已变更，与上次忽略核对确认时不一致，请重新确认",
                        {"_clear_approval": True},
                    )
                return None

            if not candidates and not ext_meta.get("movie_force_approved") and lib_unavailable:
                patch: dict = {"unavailable": True}
                if from_manifest:
                    patch["unavailable_files"] = self._movie_manifest_signature(ctx)
                return (
                    "ask",
                    "执行前复核：本地影视库当前配置的索引代次不可用，暂转人工确认",
                    patch,
                )

            if ext_meta.get("movie_force_approved"):
                force_target = ext_meta.get("movie_force_target")
                target_changed = (
                    isinstance(force_target, dict)
                    and bool(force_target.get("cid"))
                    and (
                        str(force_target.get("provider") or "") != str(eff_prov or "")
                        or str(force_target.get("cid") or "") != str(ctx.save_dir_cid or "")
                    )
                )
                if not from_manifest:
                    if target_changed:
                        base_label = RESOLUTION_LABELS.get(required_baseline) or (str(required_baseline) if required_baseline > 0 else "库中版本")
                        return (
                            "ask_mismatch",
                            "执行前复核：保存目标目录或存储配置已变更，与上次二次确认不一致，请重新确认是否转存",
                            {
                                "movie_in_library": True,
                                "existing_resolution": base_label,
                                "existing_rank": required_baseline,
                                "movie_baseline_rank": required_baseline,
                                "actual_resolution": ext_meta.get("actual_resolution") or "未知",
                                "actual_rank": int(ext_meta.get("actual_rank") or 0),
                                "actual_file": ext_meta.get("actual_file") or "",
                                "mismatch_files": list(ext_meta.get("movie_force_files") or []),
                                "mismatch_changed": True,
                                "ask_upgrade": True,
                                "upgrade_basis": "mismatch_reconfirm",
                            },
                        )
                    return None
                current_sig = self._movie_manifest_signature(ctx)
                confirmed_sig = ext_meta.get("movie_force_files")
                sig_ok = (
                    (isinstance(confirmed_sig, list) and bool(confirmed_sig) and current_sig == confirmed_sig)
                    or (not current_sig and not confirmed_sig)
                )
                if sig_ok and not target_changed:
                    return None
                manifest_files = ((ctx.meta.get("storage") or {}).get("manifest") or {}).get("files") or []
                actual_file = (
                    str(manifest_files[0].get("name") or "")
                    if len(manifest_files) == 1
                    else "、".join(str(f.get("name") or "") for f in manifest_files[:3] if f.get("name"))
                )
                file_note = f"「{actual_file}」" if actual_file else ""
                actual_rank = incoming_movie_rank(ctx, strict_file=True)
                base_label = RESOLUTION_LABELS.get(required_baseline) or (str(required_baseline) if required_baseline > 0 else "库中版本")
                actual_label = RESOLUTION_LABELS.get(actual_rank) if actual_rank > 0 else "未知"
                changed_only = required_baseline <= 0 or actual_rank > required_baseline
                if target_changed and sig_ok:
                    reason = "执行前复核：保存目标目录或存储配置已变更，与上次二次确认不一致，请重新确认是否转存"
                elif changed_only:
                    reason = f"执行前复核：分享正片已变更为{file_note}（{actual_label}），与上次二次确认的文件不一致，请重新确认是否转存"
                else:
                    reason = f"执行前复核：分享正片已变更为{file_note}（{actual_label}），且未高于库中《{title}》（{base_label}），请重新确认是否仍要转存"
                return (
                    "ask_mismatch",
                    reason,
                    {
                        "movie_in_library": True,
                        "existing_resolution": base_label,
                        "existing_rank": required_baseline,
                        "movie_baseline_rank": required_baseline,
                        "actual_resolution": actual_label,
                        "actual_rank": actual_rank,
                        "actual_file": actual_file,
                        "mismatch_files": current_sig,
                        "mismatch_changed": True,
                        "ask_upgrade": True,
                        "upgrade_basis": "mismatch_reconfirm",
                    },
                )

            # 2) 条件洗版或同库电影批准均绑定实际目标 CID / Provider（别名映射变更必须重新确认）
            up_target = ext_meta.get("movie_upgrade_target")
            if isinstance(up_target, dict) and up_target.get("cid"):
                if str(up_target.get("provider") or "") != str(eff_prov or "") or str(up_target.get("cid") or "") != str(ctx.save_dir_cid or ""):
                    base_label = RESOLUTION_LABELS.get(required_baseline) or (str(required_baseline) if required_baseline > 0 else "库中版本")
                    return (
                        "ask",
                        "执行前复核：保存目标目录实际 CID 或存储配置已变更，与批准时不一致，请重新确认是否转存",
                        {
                            **({"movie_in_library": True, "existing_resolution": base_label, "existing_rank": required_baseline,
                                "ask_upgrade": True, "upgrade_basis": ext_meta.get("upgrade_basis") or "higher_quality"}
                               if (candidates or required_baseline > 0) else {}),
                            "_clear_approval": True,
                        },
                    )

            if ext_meta.get("movie_in_library_approved"):
                return None

            if not from_manifest:
                return None

            # 3) 实测清单阶段：获洗版批准或虽经批准但库中存在该片且无无条件放行授权时，必须校验实测画质严格高于基线
            if not ext_meta.get("movie_upgrade_approved") and not candidates:
                return None
            if required_baseline <= 0:
                if not candidates:
                    return None
                best_pol = max(candidates, key=lambda pair: pair[1].get("movie_policy") == "skip_all")[1].get("movie_policy", "skip_same_or_lower")
                if best_pol != "skip_all":
                    return None
            current_sig = self._movie_manifest_signature(ctx)
            manifest_files = ((ctx.meta.get("storage") or {}).get("manifest") or {}).get("files") or []
            actual_file = (
                str(manifest_files[0].get("name") or "")
                if len(manifest_files) == 1
                else "、".join(str(f.get("name") or "") for f in manifest_files[:3] if f.get("name"))
            )
            file_note = f"「{actual_file}」" if actual_file else ""
            actual_rank = incoming_movie_rank(ctx, strict_file=True)
            if required_baseline <= 0 or actual_rank <= 0 or actual_rank <= required_baseline:
                base_label = RESOLUTION_LABELS.get(required_baseline) or (str(required_baseline) if required_baseline > 0 else "库中版本")
                actual_label = RESOLUTION_LABELS.get(actual_rank) if actual_rank > 0 else "未知"
                return (
                    "ask_mismatch",
                    f"执行前复核：实际选中正片{file_note}清晰度（{actual_label}）未高于库中《{title}》（{base_label}），"
                    f"与批准时的洗版依据不符，请确认是否仍要转存",
                    {
                        "movie_in_library": True,
                        "existing_resolution": base_label,
                        "existing_rank": required_baseline,
                        "movie_baseline_rank": required_baseline,
                        "actual_resolution": actual_label,
                        "actual_rank": actual_rank,
                        "actual_file": actual_file,
                        "mismatch_files": current_sig,
                        "ask_upgrade": True,
                        "upgrade_basis": "mismatch_reconfirm",
                    },
                )
            return None

        if not candidates:
            if lib_unavailable:
                patch: dict = {"unavailable": True}
                if from_manifest:
                    patch["unavailable_files"] = self._movie_manifest_signature(ctx)
                return (
                    "ask",
                    "执行前复核：本地影视库当前配置的索引代次不可用，暂转人工确认",
                    patch,
                )
            return None
        best_item, best_policy = max(
            candidates,
            key=lambda pair: (int(pair[0].get("best_rank") or 0), pair[1].get("movie_policy") == "skip_all"),
        )
        policy = best_policy.get("movie_policy", "skip_same_or_lower")
        existing_rank = int(best_item.get("best_rank") or 0)
        existing_res = best_item.get("resolution") or RESOLUTION_LABELS.get(existing_rank)
        incoming_rank = incoming_movie_rank(ctx)
        incoming_label = RESOLUTION_LABELS.get(incoming_rank) or (p.resolution if p else None)
        title = best_item.get("name") or p.title

        if policy == "skip_all":
            return "skip", f"本地影视库已有电影《{title}》", {}
        if policy == "ask":
            res_note = f"（{existing_res}）" if existing_res else ""
            return (
                "ask",
                f"执行前复核：本地影视库已有电影《{title}》{res_note}，转人工确认",
                {"movie_in_library": True, "existing_resolution": existing_res, "existing_rank": existing_rank, "ask_upgrade": True},
            )
        # skip_same_or_lower（默认）：清晰度明确不高于库中版本跳过；更高画质或任一方未知转人工确认
        if existing_rank > 0 and incoming_rank > 0 and incoming_rank <= existing_rank:
            return "skip", f"本地影视库已有电影《{title}》（{existing_res}），当前清晰度不高于库中版本", {}
        if existing_rank > 0 and incoming_rank > existing_rank:
            return (
                "ask",
                f"执行前复核：本地影视库已有电影《{title}》（{existing_res}），当前为 {incoming_label}，转人工确认是否洗版",
                {
                    "movie_in_library": True,
                    "existing_resolution": existing_res,
                    "existing_rank": existing_rank,
                    "ask_upgrade": True,
                    "upgrade_basis": "higher_quality",
                },
            )
        res_note = f"（{existing_res}）" if existing_res else "（清晰度未知）"
        return (
            "ask",
            f"执行前复核：本地影视库已有电影《{title}》{res_note}，无法确定是否更高画质，转人工确认",
            {"movie_in_library": True, "existing_resolution": existing_res, "existing_rank": existing_rank, "ask_upgrade": True},
        )

    def _stored_episode_pairs(
        self,
        ctx: PipelineContext,
        work: dict,
        cid: str,
        provider_name: str,
        *,
        file_ranks: dict[tuple[int, int], int] | None = None,
        ext_series: list[dict] | None = None,
    ) -> list[list[int]]:
        """目标目录已入库的集 ∪ 外部影视库中同一作品的集（按任务配置快照）。

        对人工批准洗版的具体 (季, 集)：
        - 目标目录内核去重记录：仅豁免批准时已存在的基线 task_id，绝不跳过批准后其他任务新入库的同集；
        - 外部影视库记录：仅在当前实际画质仍高于外部库当前记录时豁免；
        - 最终清单核验（``file_ranks is not None``）同时校验实际选中文件画质严格高于批准时展示给用户的综合基线
          ``baseline_ranks``，防止跨目标目录（如目录 X 已有 1080p、批准到目录 Y 时实际文件仅 1080p）或外部删集后降级误发。
        """
        approved = self._approved_upgrade_pairs(ctx, provider_name=provider_name, cid=cid)
        ext_meta = ctx.meta.get("external_library") or {}
        baseline_ids = {str(x) for x in (ext_meta.get("baseline_task_ids") or ()) if x}
        baseline_ranks = ext_meta.get("baseline_ranks") or {}
        strict = file_ranks is not None

        pairs: set[tuple[int, int]] = set()
        for pair, owners_list in self.store.stored_episode_owner_ranks(work, cid, provider_name).items():
            owner_ids = {tid for tid, _ in owners_list}
            max_internal_rank = max((r for _, r in owners_list), default=0)
            if pair in approved and owner_ids and owner_ids.issubset(baseline_ids):
                in_rank = incoming_pair_rank(ctx, pair[0], pair[1], file_ranks=file_ranks, strict_file=strict)
                # 必须确认本次画质严格高于内部已落库版本（最终复核时只认实际选中文件，不回退广告文案）
                if in_rank > 0 and max_internal_rank > 0 and in_rank > max_internal_rank:
                    continue
            pairs.add(pair)

        raw_ext = self.external_series(ctx) if ext_series is None else ext_series
        ext_entries = [entry for entry in raw_ext if works.same(entry["work"], work)]
        merged_ext = works.merge_series([], ext_entries) if ext_entries else []
        for entry in ext_entries:
            season = int(entry["season"])
            for ep in entry.get("episodes") or ():
                pair = (season, int(ep))
                if pair in approved:
                    in_rank = incoming_pair_rank(ctx, season, int(ep), file_ranks=file_ranks, strict_file=strict)
                    up_pairs, _ = works.episode_upgrade_pairs(merged_ext, work, [pair], in_rank)
                    if pair in up_pairs:
                        continue
                pairs.add(pair)

        if strict and approved and isinstance(baseline_ranks, dict):
            for pair in approved:
                base_r = int(baseline_ranks.get(f"{pair[0]}:{pair[1]}") or 0)
                if base_r > 0:
                    in_rank = incoming_pair_rank(ctx, pair[0], pair[1], file_ranks=file_ranks, strict_file=True)
                    if in_rank <= 0 or in_rank <= base_r:
                        pairs.add(pair)

        return [list(pair) for pair in sorted(pairs)]

    def _episode_upgrade_baselines(
        self,
        ctx: PipelineContext,
        work: dict,
        *,
        provider_name: str | None = None,
        cid: str | None = None,
        ext_view: dict | None = None,
    ) -> dict[str, int]:
        """当外部影视库开启剧集洗版时，计算尚未获洗版批准的各已入库集的全局画质基线 ``{'s:ep': max_rank}``。"""
        view = ext_view if ext_view is not None else self.external_library_view(ctx)
        ext_entries = [
            entry for entry in view["series"]
            if entry.get("upgrade_better_quality") and works.same(entry["work"], work)
        ]
        if not ext_entries:
            return {}
        approved = self._approved_upgrade_pairs(ctx, provider_name=provider_name, cid=cid)
        stored = self.known_series(ctx, _snaps=view["snaps"])
        baselines: dict[str, int] = {}
        for entry in ext_entries:
            season = int(entry["season"])
            for ep in entry.get("episodes") or ():
                ep_i = int(ep)
                if (season, ep_i) in approved:
                    continue
                rank, allow_up = works.external_episode_info(stored, work, season, ep_i)
                if allow_up and rank > 0:
                    key = f"{season}:{ep_i}"
                    if rank > baselines.get(key, 0):
                        baselines[key] = rank
        return baselines

    async def _bounce_to_pending_approval(
        self,
        ctx: PipelineContext,
        reason: str,
        *,
        ext_patch: dict | None = None,
        clear_approval: bool = False,
        drop_plan: bool = False,
    ) -> None:
        """退回人工确认：递增任务 generation 与 approval_round，使旧轮次回调失效并产生独立的新 Outbox 卡片投递。"""
        if drop_plan:
            self._drop_transfer_plan(ctx)
        else:
            ctx.ns("storage").pop("phase", None)
        task_ns = ctx.ns("task")
        if clear_approval:
            task_ns.pop("approved_by_user", None)
            ext_ns = ctx.ns("external_library")
            for k in (
                "movie_upgrade_approved",
                "movie_upgrade_target",
                "movie_in_library_approved",
                "movie_force_approved",
                "movie_force_files",
                "movie_force_target",
                "upgrade_approved",
                "upgrade_approved_target",
                "upgrade_approved_share",
                "unavailable_approved",
                "unavailable_approved_target",
                "unavailable_approved_share",
                "unavailable_approved_files",
                "unavailable_files",
                "unavailable",
                "upgrade_basis",
                "mismatch_changed",
            ):
                ext_ns.pop(k, None)
        if ext_patch:
            ctx.ns("external_library").update(ext_patch)
        task_ns["generation"] = int(task_ns.get("generation") or 0) + 1
        task_ns["approval_round"] = int(task_ns.get("approval_round") or 0) + 1
        task_ns.pop("approval_reminders", None)
        ctx.state = TaskState.PENDING_APPROVAL
        ctx.log(reason)
        await self.notify_all(ctx, "pending_approval", persist=False)
        self.store.save_task(ctx)

    async def _bounce_upgrade_review(
        self,
        ctx: PipelineContext,
        work: dict,
        upgrade_baselines: dict[str, int],
        exc: UpgradeReview,
    ) -> None:
        """准备阶段在未创建暂存目录前发现高画质洗版候选：补全分享实测画质并退回人工确认。"""
        share_season, share_eps = summarize_pairs(exc.share_pairs)
        ctx.ns("share").update(
            status="ok",
            season=share_season,
            episodes=share_eps,
            pairs=[list(p) for p in exc.share_pairs],
            pair_ranks=dict(exc.share_pair_ranks),
        )
        prev_ext = ctx.meta.get("external_library") or {}
        prev_approved = self._approved_upgrade_pairs(ctx)
        merged_pairs = sorted(prev_approved | {(int(s), int(e)) for s, e in exc.upgrade_pairs})
        baseline_ranks = {
            k: int(v) for k, v in (prev_ext.get("baseline_ranks") or {}).items() if int(v or 0) > 0
        }
        for s, e in exc.upgrade_pairs:
            k = f"{int(s)}:{int(e)}"
            if k in upgrade_baselines:
                baseline_ranks[k] = max(baseline_ranks.get(k, 0), int(upgrade_baselines[k]))
        low_rank = min(
            (int(upgrade_baselines[f"{s}:{e}"]) for s, e in exc.upgrade_pairs if f"{s}:{e}" in upgrade_baselines),
            default=0,
        )
        up_rank = max(exc.file_ranks.values()) if exc.file_ranks else 0
        low_label = RESOLUTION_LABELS.get(low_rank) or str(low_rank)
        up_label = RESOLUTION_LABELS.get(up_rank) or str(up_rank)
        if exc.missing_pairs:
            reason = (
                f"执行前复核：本地影视库已有 {pairs_text(exc.upgrade_pairs, with_season=True)}（{low_label}），"
                f"且包含未入库的 {pairs_text(exc.missing_pairs, with_season=True)}；"
                f"实际文件为 {up_label}，转人工确认是否一并洗版"
            )
        else:
            reason = (
                f"执行前复核：本地影视库已有 {pairs_text(exc.upgrade_pairs, with_season=True)}（{low_label}），"
                f"实际文件为 {up_label}，转人工确认是否洗版"
            )
        ext_patch = {
            "ask_upgrade": True,
            "upgrade_pairs": [list(p) for p in merged_pairs],
            "existing_resolution": low_label,
            "baseline_task_ids": self.store.stored_episode_task_ids(work),
            "baseline_ranks": baseline_ranks,
        }
        await self._bounce_to_pending_approval(ctx, reason, ext_patch=ext_patch, clear_approval=True, drop_plan=False)

    async def _recheck_manifest(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        ns = ctx.ns("storage")
        manifest = ns["manifest"]
        verdict_action: str | None = None
        reason: str | None = None
        ext_patch: dict = {}
        clear_approval = False
        if not manifest.get("episodes"):
            if self.store.saved_share(ctx.parsed.link_code(), ctx.save_dir_cid, provider_name):
                verdict_action, reason = "skip", "分享已转存到该目录"
            else:
                movie_verdict = self._movie_dedup_action(ctx, from_manifest=True, provider_name=provider_name)
                if movie_verdict is not None:
                    verdict_action, reason, ext_patch = movie_verdict
                    clear_approval = (
                        verdict_action == "ask_mismatch"
                        or bool(ext_patch.get("unavailable"))
                        or bool(ext_patch.pop("_clear_approval", False))
                    )
        elif ctx.parsed.title:
            ext_view = self.external_library_view(ctx)
            ext_meta = ctx.meta.get("external_library") or {}
            if ext_meta.get("unavailable_approved") and not self._unavailable_approval_valid(ctx, provider_name, from_manifest=True):
                verdict_action, reason = (
                    "ask",
                    "执行前复核：分享文件或目标目录已变更，与上次忽略核对确认时不一致，请重新确认",
                )
                ext_patch = (
                    {"unavailable": True, "unavailable_files": self._movie_manifest_signature(ctx)}
                    if ext_view["episode_unavailable"] else {}
                )
                clear_approval = True
            elif not self._unavailable_approval_valid(ctx, provider_name, from_manifest=True) and ext_view["episode_unavailable"]:
                verdict_action, reason, ext_patch = (
                    "ask",
                    "执行前复核：本地影视库当前配置的索引代次不可用，暂转人工确认",
                    {"unavailable": True, "unavailable_files": self._movie_manifest_signature(ctx)},
                )
                clear_approval = True
            else:
                work = ns.get("identity", {}).get("work") or works.of(ctx.parsed, ctx.meta.get("tmdb"))
                file_ranks = {
                    (int(f["season"]), int(f["episode"])): file_resolution_rank(f)
                    for f in manifest.get("files") or ()
                    if type(f.get("season")) is int and type(f.get("episode")) is int
                }
                # 自定义存储绕过 ShareStorage._select 时同样在核验清单阶段兜底发现未获批的高画质洗版候选
                baselines = self._episode_upgrade_baselines(
                    ctx, work, provider_name=provider_name, cid=ctx.save_dir_cid, ext_view=ext_view
                )
                up_hits = [
                    pair for pair, f_rank in sorted(file_ranks.items())
                    if f_rank > 0 and (b_rank := baselines.get(f"{pair[0]}:{pair[1]}", 0)) > 0 and f_rank > b_rank
                ]
                if up_hits:
                    prev_ext = ctx.meta.get("external_library") or {}
                    prev_approved = self._approved_upgrade_pairs(ctx, provider_name=provider_name, cid=ctx.save_dir_cid)
                    merged_pairs = sorted(prev_approved | set(up_hits))
                    b_ranks = {
                        k: int(v) for k, v in (prev_ext.get("baseline_ranks") or {}).items() if int(v or 0) > 0
                    }
                    for s, e in up_hits:
                        k = f"{s}:{e}"
                        b_ranks[k] = max(b_ranks.get(k, 0), int(baselines[k]))
                    low_r = min(baselines[f"{s}:{e}"] for s, e in up_hits)
                    up_r = max(file_ranks[p] for p in up_hits)
                    low_lbl = RESOLUTION_LABELS.get(low_r) or str(low_r)
                    up_lbl = RESOLUTION_LABELS.get(up_r) or str(up_r)
                    all_pairs = [[s, e] for s, e in sorted(file_ranks)]
                    share_season, share_eps = summarize_pairs(all_pairs)
                    ctx.ns("share").update(
                        status="ok",
                        season=share_season,
                        episodes=share_eps,
                        pairs=all_pairs,
                        pair_ranks={f"{s}:{e}": r for (s, e), r in file_ranks.items()},
                    )
                    verdict_action = "ask"
                    clear_approval = True
                    reason = (
                        f"执行前复核：本地影视库已有 {pairs_text(up_hits, with_season=True)}（{low_lbl}），"
                        f"实际文件为 {up_lbl}，转人工确认是否洗版"
                    )
                    ext_patch = {
                        "ask_upgrade": True,
                        "upgrade_pairs": [list(p) for p in merged_pairs],
                        "existing_resolution": low_lbl,
                        "baseline_task_ids": self.store.stored_episode_task_ids(work),
                        "baseline_ranks": b_ranks,
                    }
                if verdict_action is None:
                    stored = {
                        tuple(pair)
                        for pair in self._stored_episode_pairs(
                            ctx, work, ctx.save_dir_cid, provider_name,
                            file_ranks=file_ranks, ext_series=ext_view["series"],
                        )
                    }
                    remaining = [
                        f for f in manifest["files"]
                        if (f.get("season"), f.get("episode")) not in stored
                    ]
                    if not remaining:
                        verdict_action, reason = "skip", "分享内的集数均已入库或实际文件清晰度不高于库中版本"
                    elif len(remaining) < len(manifest["files"]):
                        manifest["files"] = remaining
                        manifest["pairs"] = [[f["season"], f["episode"]] for f in remaining]
                        manifest["season"], manifest["episodes"] = summarize_pairs(manifest["pairs"])
                        self._adopt_manifest(ctx, manifest)
                        ns["content_keys"] = self._content_keys(storage.name, ctx)
                        ctx.log("部分集已由其他任务入库或无需洗版，本次只转存 "
                                + (str(manifest["episodes"]) if manifest["season"] is not None else pairs_label(manifest["pairs"])))
                        self.store.save_task(ctx)
        if verdict_action is None:
            return True
        if hasattr(storage, "discard"):
            try:
                with self.scope(ctx):
                    await storage.discard(ctx)
            except Exception as exc:  # 空暂存目录残留不影响去重结果
                log.warning("清理未使用的暂存目录失败：%s", exc)
        if verdict_action in ("ask", "ask_mismatch"):
            await self._bounce_to_pending_approval(
                ctx,
                reason or "执行前复核需人工确认",
                ext_patch=ext_patch,
                clear_approval=clear_approval,
                drop_plan=True,
            )
            return False
        ctx.state = TaskState.SKIPPED
        ctx.ns("task")["skip_reason"] = "duplicate"
        ctx.log(f"执行前去重命中：{reason}")
        self.store.save_task(ctx)
        return False

    async def _transfer_rejected(self, ctx: PipelineContext, storage, exc: TransferRejected) -> None:
        """网盘明确拒绝且暂存目录为空：没有发生转存。分享已不可用时清掉暂存目录、不再重试；暂存目录已不在了
        （``exc.restage``）时丢掉清单，下次从准备开始；其他原因（如请求过于频繁）回到发送前，退避后重新发送。"""
        ns = ctx.ns("storage")
        label = getattr(storage, "display_name", None) or storage.name
        has_share = bool(ctx.parsed.share_code or ctx.parsed.links)
        # 上一轮「结果待核验」的复查记录与部分到达的进度说的是上一次发送，不论接下来怎么处理都作废
        for key in ("auto_recheck", "partial", "accept_partial"):
            ns.pop(key, None)
        if exc.permanent:
            if hasattr(storage, "discard"):
                try:
                    with self.scope(ctx):
                        await storage.discard(ctx)
                except Exception as error:  # 空暂存目录残留不影响结果
                    log.warning("清理未使用的暂存目录失败：%s", error)
            self._drop_transfer_plan(ctx)
            await self._fail(ctx, f"分享不可用，无法转存：{exc}" if has_share else f"无法转存：{exc}",
                             retry_from=TaskState.QUEUED, auto_retry=False)
            return
        if exc.restage:
            # 清单指着的暂存目录已经不在了（转存没有发出）：丢掉清单，下次重试从准备开始，重新列分享、
            # 建暂存目录，新清单先落库再发送。占位随失败状态在同一事务里释放（见 store.save_task）
            self._drop_transfer_plan(ctx)
            await self._fail(ctx, f"{exc}", retry_from=TaskState.QUEUED)
            return
        # 回到发送前
        ns["phase"] = "ready"
        if exc.busy:
            # 风控拒绝、冷却结束后确认什么都没转存：与冷却一样不算失败、不消耗重试次数，回到发送前直接重发
            ctx.state = TaskState.QUEUED
            ctx.log(f"{exc}；已确认没有转存，重新发送")
            self.store.defer_task(ctx, until=0)
            return
        await self._fail(ctx, f"{label} 拒绝转存：{exc}，稍后重试" if has_share else f"{exc}，稍后重试",
                         retry_from=TaskState.QUEUED)

    @staticmethod
    def _drop_transfer_plan(ctx: PipelineContext) -> None:
        """丢掉这次转存的清单与检查点：任务回到准备之前。清单改写过的季与集还原成消息原本的写法，
        否则重新准备时会把上一份清单的结果当成消息的提示（如跨多季的合集被当成「消息只写了集数」）。"""
        ns = ctx.ns("storage")
        for key in ("manifest", "phase", "identity", "content_keys", "cloud_busy"):
            ns.pop(key, None)
        hints = ns.pop("message_hints", None)
        if hints is not None:
            ctx.parsed.season = hints["season"]
            ctx.parsed.episodes = list(hints["episodes"])
            ctx.parsed.media_type = hints["media_type"]

    async def _fail(self, ctx: PipelineContext, message: str, *, retry_from: TaskState,
                    auto_retry: bool = True) -> None:
        ctx.state = TaskState.FAILED
        task = ctx.ns("task")
        task["retry_from"] = retry_from.value
        if auto_retry:
            task.pop("no_auto_retry", None)
        else:
            task["no_auto_retry"] = True
        ctx.log(message)
        await self.emit("on_failed", ctx, persist=False)
        await self.notify_all(ctx, "failed", persist=False)
        self.store.save_task(ctx, error=message)
