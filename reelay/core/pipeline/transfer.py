"""阶段 3：转存、恢复核验、部分接收、放弃清理与媒体库整理。

外部影视库洗版判定、清单签名比对、掉盘二次确认与退回审批已抽离至 ``inventory.py``（``InventoryGate``），
本模块专注转存主干状态机与检查点边界。
"""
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
from ..media import is_episodic, is_subtitle_entry, pairs_label
from .hooks import _DeliveryMixin
from .inventory import InventoryGate, OrganizeCheckpoint, StorageCheckpoint

log = logging.getLogger("reelay.pipeline")


class _TransferMixin(_DeliveryMixin):
    """转存检查点、只读核验、去重占位与串行整理。"""

    @property
    def _inventory(self) -> InventoryGate:
        gate = getattr(self, "_inventory_gate", None)
        if gate is None:
            gate = InventoryGate(self)  # type: ignore[arg-type]
            self._inventory_gate = gate
        return gate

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
        cp = StorageCheckpoint(ctx)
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
        cp.provider = provider_name
        if cp.is_abandoning:
            await self._abandon(ctx, storage)
            return
        step = self._resume_transfer if cp.manifest else self._prepare_transfer
        if not await step(ctx, storage, provider_name):
            return
        receipt = await self._send_or_verify(ctx, storage)
        if receipt is None:
            return

        ctx.result = receipt
        cp.mark_stored(receipt)
        ctx.state = TaskState.STORED
        ctx.ns("task")["retry_from"] = TaskState.STORED.value
        ctx.log("全部转存文件已核验，回执持久化后进入整理")
        self.store.finish_transfer(ctx)
        await self._organize(ctx)

    async def _prepare_transfer(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        """第一次执行：前置 Hook、占位、去重，列出分享并把清单落库。返回 False 表示这次不发送（任务已落库）。"""
        cp = StorageCheckpoint(ctx)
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
        cp.phase = "preparing"
        # 资源键：分享码、电驴哈希摘要或第三方存储 Provider 链接键（见 ParsedResource.link_code）
        key = f"{storage.name}:{ctx.save_dir_cid}:{code}"
        # 先按消息提示的集数占位，尽早串行化同一集的不同分享；清单确定后再按实际集数占位。
        if not self.store.claim_resource(ctx, key, content_keys=self._content_keys(storage.name, ctx)):
            ctx.state = TaskState.QUEUED
            self.store.save_task(ctx)  # 移到轮询末尾，避免等待资源的任务阻塞新任务
            return False
        episodic = self._episodic(ctx)
        # 剧集分享链接常在追更中原地增加新集：剧集按集去重，其他按分享去重。
        if not episodic and self.store.saved_share(code, ctx.save_dir_cid, provider_name):
            ctx.state = TaskState.SKIPPED
            ctx.ns("task")["skip_reason"] = "duplicate"
            ctx.log("执行前去重命中，分享已转存到该目录")
            self.store.save_task(ctx)
            return False
        decision, ext_view = self._inventory.check_pre_prepare(
            ctx, provider_name=provider_name, episodic=episodic,
        )
        if decision is not None:
            await self._inventory.apply_decision(ctx, decision, drop_plan=False)
            return False
        # work 是作品身份（TMDB ID、规范片名与年份）：同名的不同作品不会互相当成已入库
        work = works.of(ctx.parsed, ctx.meta.get("tmdb"))
        cp.identity = {
            "provider": provider_name,
            "cid": ctx.save_dir_cid,
            "share_code": code,
            "title": ctx.parsed.title,
            "season": ctx.parsed.season,
            "episodes": list(ctx.parsed.episodes),
            "work": work,
        }
        stored_episodes = (
            self._inventory.stored_episode_pairs(
                ctx, work, ctx.save_dir_cid, provider_name,
                ext_series=ext_view["series"] if ext_view is not None else None,
            )
            if ctx.parsed.title else []
        )
        upgrade_baselines = (
            self._inventory.episode_upgrade_baselines(
                ctx, work, provider_name=provider_name, cid=ctx.save_dir_cid, ext_view=ext_view,
            )
            if episodic and ctx.parsed.title
            else {}
        )
        try:
            with cp.temporary_selection(stored_episodes, upgrade_baselines):
                with self.scope(ctx):
                    manifest = await storage.prepare(ctx)
        except UpgradeReview as exc:
            # 正式准备清单时发现已入库集有更高画质文件（如关闭 share_probe 且消息未标分辨率）：
            # 尚未创建暂存目录，直接补全分享画质事实并退回人工确认洗版。
            await self._inventory.bounce_upgrade_review(ctx, work, upgrade_baselines, exc)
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
            if episodic and declared and stored.issuperset(declared):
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
        cp.record_message_hints()
        self._adopt_manifest(ctx, manifest)
        cp.manifest = manifest
        cp.phase = "ready"
        cp.content_keys = self._content_keys(storage.name, ctx)
        self.store.save_task(ctx)
        if not self.store.claim_resource(ctx, key, content_keys=cp.content_keys):
            # 释放全部占位再排队，避免两个任务各持一集、互相等待。
            self.store.release_resource(ctx.task_id)
            ctx.state = TaskState.QUEUED
            ctx.log("分享中的部分集正由其他任务转存，稍后重新核对")
            self.store.save_task(ctx)
            return False
        # 慢分享列目录期间可能已有其他任务完成或本地库更新：外部写操作前按最新库存复核清单
        return await self._recheck_manifest(ctx, storage, provider_name)

    async def _resume_transfer(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        """已有清单：重新占位；还没发送的话，发送前重新核对。返回 False 表示这次不发送（任务已落库）。"""
        cp = StorageCheckpoint(ctx)
        ctx.state = TaskState.SAVING
        cp.content_keys = self._content_keys(storage.name, ctx)  # 集数已按清单确定
        if not self.store.claim_resource(ctx, cp.resource_key, content_keys=cp.content_keys):
            ctx.state = TaskState.QUEUED
            self.store.save_task(ctx)
            return False
        # 尚未发送：等待期间其他任务可能已入库同一分享或部分集，发送前重新核对。
        return cp.phase != "ready" or await self._recheck_manifest(ctx, storage, provider_name)

    async def _send_or_verify(self, ctx: PipelineContext, storage) -> dict | None:
        """发送一次转存或只读核验，返回完整核验的回执；结果不明时转待人工，已落库并返回 None。"""
        cp = StorageCheckpoint(ctx)
        auto_recheck = cp.pop_auto_recheck_run()  # 这一轮是 Worker 的后台自动复查
        sending = cp.phase == "ready"
        try:
            if sending:
                cp.phase = "receiving"
                self.store.save_task(ctx)  # 必须在远端写请求之前提交
                try:
                    with self.scope(ctx):
                        receipt = await storage.save(ctx)
                except StorageBusy:
                    cp.phase = "ready"  # 只有 save() 自己抛 StorageBusy 才表示转存请求没有发出，回到发送前
                    raise
                except TransferRejected:
                    raise
                except Exception as error:
                    ctx.log(f"转存请求没有确认结果（{type(error).__name__}），改为只读核验，不重发")
                    if isinstance(error, TransferUncertain) and error.response:
                        ctx.log(f"网盘对这次转存请求的回应：{error.response}")
                    with self.scope(ctx):
                        receipt = await storage.reconcile(ctx)
            elif cp.phase == "receiving" and cp.accept_partial and hasattr(storage, "reconcile_partial"):
                with self.scope(ctx):
                    receipt = await storage.reconcile_partial(ctx)
                self._accept_partial(ctx, receipt)
            elif cp.phase == "receiving":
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
            cp.set_partial(getattr(exc, "partial", None))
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
        if not any(not is_subtitle_entry(x) for x in receipt.get("landed") or ()):
            raise TransferUncertain("暂存目录中尚未有正片视频落地（仅有伴随字幕），不能按已到的文件继续")
        cp = StorageCheckpoint(ctx)
        missing = receipt.get("missing") or []
        cp.clear_partial_flags()
        if not missing:
            return
        manifest = cp.manifest
        arrived = {x["name"] for x in receipt["landed"]}
        manifest["missing"] = missing
        manifest["files"] = [f for f in manifest["files"] if f["name"] in arrived]
        if manifest.get("episodes"):
            pairs = sorted({
                (f.get("season"), f["episode"])
                for f in manifest["files"]
                if not is_subtitle_entry(f) and type(f.get("episode")) is int
            })
            seasons = {season for season, _ in pairs}
            manifest["episodes"] = sorted({ep for _, ep in pairs})
            manifest["season"] = seasons.pop() if len(seasons) == 1 else None
            if manifest.get("pairs") and manifest["season"] is None:
                manifest["pairs"] = [list(pair) for pair in pairs]  # 仍跨多季
            elif manifest.pop("pairs", None) is not None:
                (cp.identity or {}).pop("pairs", None)  # 只剩一季：按季与集数记录
            self._adopt_manifest(ctx, manifest)
        ctx.log(f"按已到的 {len(arrived)} 个文件继续；没到的 {len(missing)} 个不转存、不记为已入库："
                f"{'、'.join(missing[:3])}{' 等' if len(missing) > 3 else ''}")

    def defer(self, ctx: PipelineContext, busy: StorageBusy) -> None:
        """网盘暂时拒绝一切请求（如风控冷却），这次请求没有发出：回到所在阶段，到点后 Worker 再领取。

        不算失败、不消耗自动重试次数、不发提醒。转存还没发出时放开资源占位，让其他任务也能排队。
        """
        cp = StorageCheckpoint(ctx)
        if ctx.state in (TaskState.STORED, TaskState.ORGANIZING) or cp.phase == "stored":
            ctx.state = TaskState.STORED
        elif ctx.state in (TaskState.RECEIVED, TaskState.PARSED):
            ctx.state = TaskState.RECEIVED
        else:
            ctx.state = TaskState.QUEUED
            if cp.phase == "preparing":
                cp.clear_preparing()
                self.store.release_resource(ctx.task_id)
        resume = time.strftime("%H:%M", time.localtime(busy.until))
        ctx.log(f"{busy}，{resume} 后自动继续")
        self.store.defer_task(ctx, until=busy.until)

    async def _abandon(self, ctx: PipelineContext, storage) -> None:
        """放弃这次转存：删除暂存目录（进回收站）并读回确认，然后忽略任务、释放占位。"""
        cp = StorageCheckpoint(ctx)
        if not hasattr(storage, "abandon"):
            ctx.state = TaskState.NEED_MANUAL
            cp.raw.pop("abandon", None)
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
        cp.mark_abandoned()
        ctx.state = TaskState.SKIPPED
        ctx.ns("task")["skip_reason"] = "abandoned"
        ctx.log("已放弃这次转存：暂存目录连同已到的文件移进回收站，不再处理")
        self.store.save_task(ctx)
        self.store.release_resource(ctx.task_id)

    async def _organize(self, ctx: PipelineContext) -> None:
        cid = ctx.save_dir_cid
        async with self._organize_locks.setdefault(cid, asyncio.Lock()):
            cp = StorageCheckpoint(ctx)
            if cp.phase == "stored":
                ctx.state = TaskState.STORED
                # 仅当首次转存的 finish_transfer 中断未落库（带 pending_dedup_commit）时按覆盖模式补交；
                # 整理阶段重放与升级前旧任务重整一律不覆盖，绝不把新版本所有者回退给旧任务。
                self.store.finish_transfer(ctx, overwrite=cp.pending_dedup_commit)
            ctx.state = TaskState.ORGANIZING
            ctx.result = dict(ctx.result or {})
            ctx.result["verified"] = True
            self.store.save_task(ctx)
            ok = await self.run_hooks("after_save", ctx)
            verified = ok and ctx.result.get("verified") is True
            org = OrganizeCheckpoint.from_ctx(ctx)
            if verified and org.requires_verified_move(ctx.save_dir_cid):
                if not org.is_applied_for(ctx.save_dir_cid):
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
        return StorageCheckpoint(ctx).auto_recheck_eligible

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
        identity = StorageCheckpoint(ctx).identity
        if identity is not None:
            identity.update(episodes=list(p.episodes), season=p.season)
            if manifest.get("pairs"):
                identity["pairs"] = [list(pair) for pair in manifest["pairs"]]

    async def _recheck_manifest(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        return await self._inventory.recheck_manifest(
            ctx,
            storage,
            provider_name,
            adopt_manifest=self._adopt_manifest,
            content_keys=self._content_keys,
        )

    async def _transfer_rejected(self, ctx: PipelineContext, storage, exc: TransferRejected) -> None:
        """网盘明确拒绝且暂存目录为空：没有发生转存。分享已不可用时清掉暂存目录、不再重试；暂存目录已不在了
        （``exc.restage``）时丢掉清单，下次从准备开始；其他原因（如请求过于频繁）回到发送前，退避后重新发送。"""
        cp = StorageCheckpoint(ctx)
        label = getattr(storage, "display_name", None) or storage.name
        has_share = bool(ctx.parsed.share_code or ctx.parsed.links)
        # 上一轮「结果待核验」的复查记录与部分到达的进度说的是上一次发送，不论接下来怎么处理都作废
        cp.clear_recheck_flags()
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
        cp.phase = "ready"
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
        StorageCheckpoint(ctx).drop_plan()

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
