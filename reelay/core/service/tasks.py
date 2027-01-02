"""任务操作：批准、忽略、重试、重新识别、重新整理、核验转存、修正识别结果。

人工裁决（批准、忽略、修正）在这里记成带标签的样本（``feedback`` 表），供解析示例、偏好决策、通过率统计与本地评测使用。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import asdict
from typing import Any

from .. import ignored, messages, parse_rules, runtime, subscriptions, works
from ..contracts import ParsedResource, PipelineContext, RawMessage, TaskState
from ..media import RESOLUTION_LABELS, incoming_movie_rank, incoming_pair_rank, is_episodic, planned_pairs
from ..validation import MEDIA_SCHEMA, validate_resource
from .base import _BUSY, ConflictError, NotFoundError, ServiceBase

log = logging.getLogger("reelay.service")
MANUAL_TEXT_LIMIT = 16000

class TaskOpsMixin(ServiceBase):
    """任务的人工操作；只改任务状态，115 操作由 Worker 执行。"""

    def _effective_target_binding(self, ctx: PipelineContext, target_preview: str | None = None) -> dict[str, str]:
        """解析本次批准所绑定的有效目标（存储 Provider + 目标目录 CID + 别名），用于二次/洗版确认防串目标。"""
        task_cfg = self.pipeline.task_config(ctx)
        provider = runtime.storage_name(ctx, task_cfg)
        pinned = (ctx.meta.get("library") or {}).get("pinned")
        alias = pinned
        if not alias and target_preview:
            head = target_preview.split("/", 1)[0]
            if head in self.pipeline.save_dirs:
                alias = head
        alias = alias or ctx.save_dir_alias or ctx.source_rule.get("save_to") or self.pipeline.cfg["defaults"]["save_to"]
        cid = str(self.pipeline.save_dirs.get(alias) or ctx.save_dir_cid or "")
        return {"provider": str(provider or ""), "cid": cid, "alias": str(alias or "")}

    def _apply_movie_upgrade_basis(self, ctx: PipelineContext, *, target_binding: dict[str, str]) -> None:
        """按最新外部电影库存重算电影洗版依据并绑定目标 CID（供修正识别后批准或失败重试复用）。"""
        if not (ctx.parsed and ctx.parsed.title) or is_episodic(ctx.parsed, ctx.meta.get("tmdb")):
            return
        work = works.of(ctx.parsed, ctx.meta.get("tmdb"))
        view = self.pipeline.external_library_view(ctx)
        candidates = [
            (item, policy) for item, policy in view["movies"]
            if policy.get("movie_policy", "skip_same_or_lower") != "off"
            and item.get("work") and works.same(item["work"], work)
        ]
        if not candidates:
            return
        best_item, best_policy = max(
            candidates,
            key=lambda pair: (int(pair[0].get("best_rank") or 0), pair[1].get("movie_policy") == "skip_all"),
        )
        existing_rank = int(best_item.get("best_rank") or 0)
        existing_res = best_item.get("resolution") or RESOLUTION_LABELS.get(existing_rank)
        incoming_rank = incoming_movie_rank(ctx)
        if best_policy.get("movie_policy", "skip_same_or_lower") == "skip_same_or_lower" \
                and existing_rank > 0 and incoming_rank > existing_rank:
            ctx.ns("external_library").update(
                movie_in_library=True,
                existing_resolution=existing_res,
                existing_rank=existing_rank,
                ask_upgrade=True,
                upgrade_basis="higher_quality",
                movie_upgrade_approved=True,
                movie_baseline_rank=existing_rank,
                movie_upgrade_target=target_binding,
            )

    async def approve(self, task_id: str, *, save_dir_alias: str | None = None,
                      confirm_mismatch: bool = False, confirm_unavailable: bool = False,
                      approval_round: int | None = None,
                      _advice_context: dict[str, Any] | None = None) -> None:
        """save_dir_alias 是手动指定的目录：与自动分类不一致时直接存入，不套用分类子目录。

        当任务已进入新的确认轮次（``approval_round > 0``，含电影实测画质不符 ``mismatch_reconfirm``、
        本地影视库索引不可用 ``unavailable``、执行前发现高画质洗版等）时，普通批准与批量批准（以及缺少或过期轮次的请求）
        都会被拒绝；必须携带匹配的 ``approval_round``（以及对应的独立确认标志）才放行，并绑定当前目标目录与文件签名。
        """
        ctx = self._require_context(task_id)
        if ctx.state != TaskState.PENDING_APPROVAL:
            raise ConflictError("任务不是待审批状态")
        current_round = int(ctx.ns("task").get("approval_round") or 0)
        if approval_round is not None and int(approval_round) != current_round:
            raise ConflictError("该审批操作对应的确认轮次已失效，请使用最新提示操作")
        ext_meta = ctx.meta.get("external_library") or {}
        is_mismatch_reconfirm = bool(ext_meta.get("movie_in_library") and ext_meta.get("upgrade_basis") == "mismatch_reconfirm")
        is_unavailable_reconfirm = bool(ext_meta.get("unavailable"))
        if confirm_mismatch and not is_mismatch_reconfirm:
            raise ConflictError("该实测画质二次确认操作已失效，任务状态已变更，请使用最新提示操作")
        if confirm_unavailable and not is_unavailable_reconfirm:
            raise ConflictError("该忽略核对确认操作已失效，任务状态已变更，请使用最新提示操作")
        if is_mismatch_reconfirm:
            if not confirm_mismatch:
                actual = ext_meta.get("actual_resolution") or "未知"
                base = ext_meta.get("existing_resolution") or "库中版本"
                if ext_meta.get("mismatch_changed"):
                    file_part = f"「{ext_meta['actual_file']}」" if ext_meta.get("actual_file") else ""
                    raise ConflictError(
                        f"分享正片已变更为{file_part}（{actual}），与上次确认的文件不一致，请在最新确认提示中明确确认「仍要转存」"
                    )
                raise ConflictError(
                    f"实际正片清晰度（{actual}）未高于库中版本（{base}），原批准请求已失效，请在最新确认提示中明确确认「仍要转存」"
                )
            if approval_round is None:
                raise ConflictError("实测画质二次确认必须携带当前审批轮次，请在最新确认提示中操作")
        if is_unavailable_reconfirm:
            if not confirm_unavailable:
                raise ConflictError(
                    "本地影视库当前索引不可用，无法核对库中已有版本，原批准或批量批准请求不可跳过核对，请在最新确认提示中明确确认「忽略核对仍转存」"
                )
            if approval_round is None:
                raise ConflictError("忽略本地库存核对的确认必须携带当前审批轮次，请在最新确认提示中操作")
        if current_round > 0 and approval_round is None:
            raise ConflictError("该任务已进入新的确认轮次，原批准或批量批准请求已失效，请在最新确认提示中操作")
        is_reconfirm = is_mismatch_reconfirm or is_unavailable_reconfirm or current_round > 0
        advice = self.advice_action(ctx, context=_advice_context)
        target = self.pipeline.target_preview(ctx)
        if save_dir_alias:
            self._validate_alias(save_dir_alias, ctx)
            ctx.save_dir_alias = save_dir_alias
            ctx.ns("library")["pinned"] = save_dir_alias
        elif not is_reconfirm and ctx.ns("library").pop("pinned", None):
            ctx.save_dir_alias = None  # 撤销此前手动指定的目录，重新按分类（二次确认不改目录时保留原固定目录）
        target_binding = self._effective_target_binding(ctx, target_preview=target)
        share_code = ctx.parsed.link_code() if ctx.parsed else None
        ctx.ns("task")["approved_by_user"] = True
        if is_unavailable_reconfirm:
            ext_ns = ctx.ns("external_library")
            ext_ns["unavailable_approved"] = True
            ext_ns["unavailable_approved_target"] = target_binding
            if share_code:
                ext_ns["unavailable_approved_share"] = share_code
            if isinstance(ext_meta.get("unavailable_files"), list) and ext_meta["unavailable_files"]:
                ext_ns["unavailable_approved_files"] = [dict(x) for x in ext_meta["unavailable_files"] if isinstance(x, dict)]
            else:
                ext_ns.pop("unavailable_approved_files", None)
            ext_ns.pop("unavailable", None)
            ext_ns.pop("unavailable_files", None)
        if is_mismatch_reconfirm:
            ext_ns = ctx.ns("external_library")
            ext_ns["movie_force_approved"] = True
            ext_ns["movie_force_target"] = target_binding
            if isinstance(ext_meta.get("mismatch_files"), list) and ext_meta["mismatch_files"]:
                ext_ns["movie_force_files"] = [dict(x) for x in ext_meta["mismatch_files"] if isinstance(x, dict)]
            else:
                ext_ns.pop("movie_force_files", None)
            if ext_meta.get("existing_rank"):
                ext_ns["movie_baseline_rank"] = max(
                    int(ext_ns.get("movie_baseline_rank") or 0),
                    int(ext_meta.get("existing_rank") or 0),
                )
            ext_ns.pop("movie_upgrade_approved", None)
            ext_ns.pop("movie_upgrade_target", None)
            ext_ns.pop("movie_in_library_approved", None)
            ext_ns.pop("upgrade_basis", None)
            ext_ns.pop("mismatch_changed", None)
        elif ext_meta.get("movie_in_library"):
            ext_ns = ctx.ns("external_library")
            ext_ns["movie_upgrade_target"] = target_binding
            if ext_meta.get("upgrade_basis") == "higher_quality":
                ext_ns["movie_upgrade_approved"] = True
                ext_ns["movie_baseline_rank"] = int(ext_meta.get("existing_rank") or 0)
            else:
                ext_ns["movie_in_library_approved"] = True
        elif ctx.parsed and ctx.parsed.title and not is_episodic(ctx.parsed, ctx.meta.get("tmdb")):
            self._apply_movie_upgrade_basis(ctx, target_binding=target_binding)
        if ext_meta.get("ask_upgrade") and ext_meta.get("upgrade_pairs"):
            ext_ns = ctx.ns("external_library")
            ext_ns["upgrade_approved"] = True
            ext_ns["upgrade_approved_target"] = target_binding
            if share_code:
                ext_ns["upgrade_approved_share"] = share_code
            if ctx.parsed and ctx.parsed.title:
                work = works.of(ctx.parsed, ctx.meta.get("tmdb"))
                if "baseline_task_ids" not in ext_ns:
                    ext_ns["baseline_task_ids"] = self.store.stored_episode_task_ids(work)
                stored = self.pipeline.known_series(ctx)
                prev_ranks = dict(ext_ns.get("baseline_ranks") or {})
                for s, ep in ext_meta.get("upgrade_pairs") or ():
                    cur_r = works.external_episode_info(stored, work, int(s), int(ep))[0]
                    key = f"{int(s)}:{int(ep)}"
                    prev_ranks[key] = max(int(prev_ranks.get(key) or 0), cur_r)
                ext_ns["baseline_ranks"] = prev_ranks
        elif ctx.parsed and ctx.parsed.title:
            pairs = sorted(set(planned_pairs(ctx)))
            if pairs:
                stored = self.pipeline.known_series(ctx)
                work = works.of(ctx.parsed, ctx.meta.get("tmdb"))
                owned = [(s, ep) for s, ep in pairs if ep in works.episodes(stored, work, s)]

                def rank_fn(s, ep):
                    return incoming_pair_rank(ctx, s, ep)

                upgrade_pairs, _ = works.episode_upgrade_pairs(stored, work, owned, rank_fn)
                if upgrade_pairs:
                    baseline_ranks = {
                        f"{s}:{ep}": works.external_episode_info(stored, work, s, ep)[0]
                        for s, ep in upgrade_pairs
                    }
                    ext_up = {
                        "ask_upgrade": True,
                        "upgrade_pairs": [list(x) for x in upgrade_pairs],
                        "upgrade_approved": True,
                        "upgrade_approved_target": target_binding,
                        "baseline_task_ids": self.store.stored_episode_task_ids(work),
                        "baseline_ranks": baseline_ranks,
                    }
                    if share_code:
                        ext_up["upgrade_approved_share"] = share_code
                    ctx.ns("external_library").update(ext_up)
        ctx.state = TaskState.QUEUED
        ctx.log("管理端二次确认仍要转存" if is_reconfirm else "管理端批准转存")
        self._update(ctx, expected=TaskState.PENDING_APPROVAL)
        self._record(
            ctx, "approve",
            {"save_dir_alias": (save_dir_alias or (ctx.save_dir_alias if is_reconfirm else None)) or None, "target": target},
            advice,
        )
        try:
            self._suggest_subscription(ctx)
        except Exception as exc:  # 订阅建议不影响批准
            log.warning("订阅建议生成失败：%s", exc)

    def task_actions(self, ctx: PipelineContext, *, subs: list[dict[str, Any]] | None = None,
                     ignored_works: list[dict[str, Any]] | None = None) -> list[str]:
        """这条任务现在允许的人工操作（管理台按它显示按钮）；判断与各操作自己的检查一致。"""
        state, storage = ctx.state, ctx.meta.get("storage") or {}
        unknown_transfer = storage.get("phase") == "receiving" and bool(storage.get("manifest"))
        out: list[str] = []
        if state == TaskState.PENDING_APPROVAL:
            out += ["approve", "reject"]
            if subscriptions.subscribable(ctx):
                active_subs = self.store.subscriptions() if subs is None else subs
                if not subscriptions.subscribed(active_subs, ctx):
                    out.append("subscribe")
        if state in (TaskState.PENDING_APPROVAL, TaskState.SKIPPED, TaskState.DONE, TaskState.FAILED) \
                and ctx.parsed and ctx.parsed.is_media and not ctx.parsed.is_ad \
                and ctx.parsed.title and ctx.parsed.title.strip():
            active_ignored = self.store.ignored_works() if ignored_works is None else ignored_works
            if ignored.match(active_ignored, ctx.parsed, ctx.meta.get("tmdb", {})) is None:
                out.append("ignore_work")
        if state == TaskState.FAILED:
            out.append("retry")
        if state == TaskState.NEED_MANUAL:
            if unknown_transfer:
                out += ["reconcile", *(["accept_partial"] if storage.get("partial") else []), "abandon"]
            elif storage.get("landed"):
                out.append("reorganize")
                if (ctx.meta.get("organize") or {}).get("pending_conflict"):
                    out.append("resolve_conflict")
        if state in (TaskState.FAILED, TaskState.NEED_MANUAL) and not unknown_transfer and not storage.get("landed"):
            out.append("dismiss")
        if state not in _BUSY and not storage.get("manifest") and not storage.get("landed"):
            out.append("reparse")
        if messages.correctable(ctx):
            out.append("correct")
        return out

    async def bulk(self, action: str, task_ids: list[str], *, save_dir_alias: str | None = None) -> list[dict[str, Any]]:
        """逐条批准 / 忽略 / 重试 / 重新识别，一条失败不影响其余（管理台、控制 Bot 与 MCP 共用）。

        每条返回 ``{task_id, ok, state}``，失败时 ``{task_id, ok: False, error, stale}``：stale 表示任务不在可操作的
        状态（多半是期间已被处理）或已不存在。
        """
        unique_ids = list(dict.fromkeys(task_ids))
        shared_advice = (self._advice_context()
                         if action in ("approve", "reject") and len(unique_ids) > 1 and self.pipeline.cfg["ai"]["advice"]
                         else None)
        shared_stored = (shared_advice["stored"] if shared_advice is not None
                         else (self.pipeline.known_series() if action == "reject" and len(unique_ids) > 1 else None))
        operations = {
            "approve": lambda task_id: self.approve(task_id, save_dir_alias=save_dir_alias, _advice_context=shared_advice),
            "reject": lambda task_id: self.reject(task_id, _advice_context=shared_advice, _stored_series=shared_stored),
            "retry": self.retry,
            "reparse": self.reparse,
        }
        if action not in operations:
            raise ValueError(f"批量操作只能是 {'、'.join(operations)}")
        results = []
        for task_id in unique_ids:
            try:
                await operations[action](task_id)
            except (ConflictError, NotFoundError) as exc:
                results.append({"task_id": task_id, "ok": False, "error": str(exc), "stale": True})
                continue
            except Exception as exc:  # 逐条报告，不中断其余任务
                if not isinstance(exc, ValueError):
                    log.exception("批量操作 %s %s 出错", action, task_id)
                results.append({"task_id": task_id, "ok": False, "error": str(exc) or type(exc).__name__,
                                "stale": False})
                continue
            ctx = self.store.get_task(task_id)
            results.append({"task_id": task_id, "ok": True, "state": ctx.state.value if ctx else None})
        return results

    async def reject(self, task_id: str, *, _advice_context: dict[str, Any] | None = None,
                     _stored_series: list[dict[str, Any]] | None = None) -> None:
        """忽略：待审批的资源不转存；失败或待人工的任务不再处理（见 dismiss）。"""
        ctx = self.store.get_task(task_id)
        if not ctx:
            raise NotFoundError("任务不存在")
        if ctx.state in (TaskState.FAILED, TaskState.NEED_MANUAL):
            self.dismiss(ctx)
            return
        if ctx.state != TaskState.PENDING_APPROVAL:
            raise ConflictError("任务不是待审批状态")
        advice = self.advice_action(ctx, context=_advice_context)
        if not self.store.set_state(task_id, TaskState.SKIPPED, expected=TaskState.PENDING_APPROVAL,
                                    version=ctx.version, skip_reason="manual"):
            raise ConflictError("任务已被其他操作修改，请刷新后重试")
        # 分享已失效、库中已有该电影（仅拒绝换版本而非讨厌该片）、或消息里的集都已入库（重复）时忽略，
        # 不说明你不想要这部资源：不记为样本，以免影响偏好参考（AI 会当成你不想要这部作品）、通过率与来源质量建议
        stored = self.pipeline.known_series() if _stored_series is None else _stored_series
        ext_meta = ctx.meta.get("external_library") or {}
        if (ctx.meta.get("share") or {}).get("status") != "unavailable" and \
                not ext_meta.get("movie_in_library") and \
                not works.already_stored(stored, ctx):
            self._record(ctx, "reject", {}, advice)

    def dismiss(self, ctx: PipelineContext) -> None:
        """失败或待人工的任务不再处理，转为已忽略（如分享已失效）。

        只限网盘里没有留下这次转存的任务：结果不明（receiving）的要先核验，文件已转存的要整理或删除
        转存文件。115 明确拒绝时阶段已退回 ready、暂存目录已清理，可以忽略。
        不记为反馈样本：这不代表你不想要这部资源。
        """
        storage = ctx.ns("storage")
        if storage.get("phase") == "receiving":
            raise ConflictError("转存结果还没核验，不能直接忽略；请先核验转存")
        if storage.get("landed"):
            raise ConflictError("文件已经转存，不能直接忽略；请重新整理或删除转存文件")
        previous = ctx.state
        ctx.state = TaskState.SKIPPED
        ctx.ns("task")["skip_reason"] = "manual"
        ctx.log("管理端忽略了这条任务，不再处理")
        self._update(ctx, expected=previous)

    async def retry(self, task_id: str) -> None:
        ctx = self._require_context(task_id)
        if ctx.state != TaskState.FAILED:
            raise ConflictError("只有失败任务可以重试")
        retry_from = ctx.ns("task").get("retry_from", TaskState.QUEUED.value)
        try:
            next_state = TaskState(retry_from)
        except ValueError:
            next_state = TaskState.QUEUED
        if next_state not in (TaskState.RECEIVED, TaskState.QUEUED, TaskState.STORED):
            raise ConflictError("任务重试阶段无效，请核验检查点")
        if next_state == TaskState.QUEUED and ctx.ns("task").get("approved_by_user") and not ctx.ns("storage").get("manifest"):
            if not (ctx.meta.get("external_library") or {}):
                target = self.pipeline.target_preview(ctx)
                self._apply_movie_upgrade_basis(ctx, target_binding=self._effective_target_binding(ctx, target_preview=target))
        ctx.state = next_state
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.ns("task").pop("no_auto_retry", None)  # 人工已介入，之后的失败可再自动重试
        ctx.log("管理端请求重试")
        self._update(ctx, expected=TaskState.FAILED, reset_retries=True)

    async def reparse(self, task_id: str) -> None:
        ctx = self._require_context(task_id)
        self._require_editable(ctx)
        if ctx.ns("storage").get("manifest") or ctx.ns("storage").get("landed"):
            raise ConflictError("已有转存检查点，不能重新解析；请核验转存或重新整理")
        previous = ctx.state
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.parsed = None
        ctx.decision = None
        ctx.result = None
        ctx.source_rule = self.pipeline.rule_for(ctx.raw.source)
        self.pipeline.stamp_config(ctx)
        ctx.meta.pop("parse", None)
        ctx.meta.pop("preference", None)
        ctx.meta.pop("external_library", None)
        ctx.meta.pop("share", None)  # 重新识别后不再沿用旧分享探测清单，避免关闭 share_probe 时误用旧 pairs 跳过新集
        ctx.meta.pop("storage", None)  # 无远端写检查点，显式重新解析可重新选择 Provider。
        ctx.ns("task").pop("approved_by_user", None)
        ctx.meta["parse_request"] = {"bypass_cache": True}  # 人工要求重新解析，不复用缓存结果
        ctx.state = TaskState.RECEIVED
        ctx.ns("task")["retry_from"] = TaskState.RECEIVED.value
        ctx.log("由管理端请求重新解析")
        self._update(ctx, expected=previous, reset_retries=True)

    async def requeue_organize(self, task_id: str, *, save_dir_alias: str | None = None,
                               conflict: str | None = None) -> None:
        """conflict 是库里已有同一集 / 同一部时人工的选择：skip 删除本次转存的文件，replace 覆盖保存。"""
        ctx = self._require_context(task_id)
        if ctx.state != TaskState.NEED_MANUAL:
            raise ConflictError("只有待人工整理任务可以重新整理")
        organize = ctx.ns("organize")
        if conflict is not None:
            if conflict not in ("skip", "replace"):
                raise ValueError("conflict 只能是 skip 或 replace")
            if not organize.get("pending_conflict"):
                raise ConflictError("任务没有待处理的文件冲突")
            if save_dir_alias and save_dir_alias != ctx.save_dir_alias:
                raise ConflictError("处理冲突时不能同时更换保存目录")
        if save_dir_alias and save_dir_alias != ctx.save_dir_alias:
            self._validate_alias(save_dir_alias, ctx)
            ctx.save_dir_alias = save_dir_alias
            ctx.save_dir_cid = self.pipeline.cfg["save_dirs"][save_dir_alias]
            ctx.meta.pop("library", None)  # 改到其他目录后不再套用分类子目录
            organize["dir_changed"] = True
        # 按当前的命名模板重新生成整理计划；整理按文件 ID 读取实际位置续跑，已移动、改名的文件会挪到新位置
        organize.pop("plan", None)
        organize.pop("base_cid", None)
        if not ctx.ns("storage").get("landed"):
            raise ConflictError("任务没有已落地文件记录，不能只重新整理")
        pending = organize.pop("pending_conflict", None)
        if conflict:
            organize["resolve"] = conflict
            organize["resolve_target"] = {
                "target": f"{pending.get('target_dir') or ''}/{pending.get('target_name') or ''}",
                "existing_id": str((pending.get("existing") or {}).get("id") or ""),
                "incoming_id": str((pending.get("incoming") or {}).get("id") or ""),
            }
            existing = (pending.get("existing") or {}).get("name")
            ctx.log(f"管理端选择删除本次转存的文件，保留库里的「{existing}」" if conflict == "skip"
                    else f"管理端选择覆盖保存，替换库里的「{existing}」")
        else:
            organize.pop("resolve", None)
            organize.pop("resolve_target", None)
        ctx.state = TaskState.QUEUED
        ctx.ns("task")["action"] = "organize_only"
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        self.pipeline.stamp_config(ctx)
        ctx.ns("task")["retry_from"] = TaskState.QUEUED.value
        ctx.log("由管理端请求按当前命名重新整理，不重复转存")
        self._update(ctx, expected=TaskState.NEED_MANUAL, reset_retries=True)

    def _require_unknown_transfer(self, task_id: str) -> PipelineContext:
        ctx = self._require_context(task_id)
        storage = ctx.ns("storage")
        if ctx.state != TaskState.NEED_MANUAL or storage.get("phase") != "receiving" \
                or not storage.get("manifest"):
            raise ConflictError("只有转存结果未知且有清单的任务可以核验")
        return ctx

    async def accept_partial_transfer(self, task_id: str) -> None:
        """转存只到了一部分：按已到的文件继续整理入库，没到的不补转存、不记为已入库（以后可再转存）。"""
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        if not storage.get("partial"):
            raise ConflictError("核验时暂存目录里没有能对上清单的部分文件，不能按已到的文件继续")
        storage.pop("abandon", None)
        storage["accept_partial"] = True
        ctx.state = TaskState.QUEUED
        ctx.log("管理端选择按已到的文件继续，只读核验后整理，不补转存没到的文件")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    async def abandon_transfer(self, task_id: str) -> None:
        """放弃这次转存：删除暂存目录（进 115 回收站）后忽略任务。由 Worker 执行并读回确认。"""
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        storage.pop("accept_partial", None)
        storage["abandon"] = True
        ctx.state = TaskState.QUEUED
        ctx.log("管理端选择放弃这次转存，删除暂存目录后忽略")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    async def reconcile_transfer(self, task_id: str) -> None:
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        storage.pop("accept_partial", None)
        storage.pop("abandon", None)
        ctx.state = TaskState.QUEUED
        ctx.log("管理端请求只读核验转存，不重发转存请求")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    def patch_parsed(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        ctx = self._require_context(task_id)
        self._require_editable(ctx)
        storage = ctx.ns("storage")
        if storage.get("manifest") and storage.get("phase") != "stored":
            raise ConflictError("转存结果未核验，不能修改解析结果")
        validate_resource(patch)
        if "ed2k" in patch:
            raise ValueError("电驴链接按消息原文识别，不能修改")
        if storage.get("landed") and set(patch) & {"share_code", "receive_code", "links"}:
            raise ConflictError("已转存任务不能修改分享标识")
        before = asdict(ctx.parsed or ParsedResource())
        values = dict(before)
        values.update(patch)
        ctx.parsed = ParsedResource(**validate_resource(values))
        if patch.get("is_ad"):
            ctx.ns("parse")["ad_by_user"] = True  # 随后重新匹配 TMDB 时不撤销人工判断；重新解析时随 parse 一起清掉
        if any(before.get(key) != getattr(ctx.parsed, key) for key in ("title", "year", "media_type")):
            # 片名或类型改了，原来的 TMDB 匹配（含 tmdbid、海报）不再可信；待审批任务随后按新片名重新匹配
            ctx.meta.pop("tmdb", None)
            for key in ("tmdbid", "poster_path", "backdrop_path", "rating", "languages", "cast", "original_title",
                        "overview"):
                ctx.parsed.raw_fields.pop(key, None)
        share_changed = any(before.get(key) != getattr(ctx.parsed, key) for key in ("share_code", "receive_code", "links"))
        identity_changed = any(before.get(key) != getattr(ctx.parsed, key) for key in ("title", "year", "media_type"))
        qual_or_ep_changed = any(before.get(key) != getattr(ctx.parsed, key) for key in ("resolution", "season", "episodes"))
        if share_changed or identity_changed or qual_or_ep_changed:
            ctx.meta.pop("external_library", None)
            task_ns = ctx.ns("task")
            cur_round = int(task_ns.get("approval_round") or 0)
            if ctx.state == TaskState.PENDING_APPROVAL and (share_changed or cur_round > 0):
                # 授权对象（分享链接）变更或已进入二次确认轮次后再改识别信息：作废旧轮次卡片/动作
                task_ns["approval_round"] = cur_round + 1
                task_ns["generation"] = int(task_ns.get("generation") or 0) + 1
            if not storage.get("landed") and (share_changed or identity_changed):
                task_ns.pop("approved_by_user", None)
        if share_changed:
            ctx.meta.pop("share", None)
        ctx.ns("organize").pop("plan", None)
        ctx.log("管理端修正了解析结果")
        self._update(ctx, expected=ctx.state)
        after = asdict(ctx.parsed)
        changes = {key: [before[key], after[key]] for key in MEDIA_SCHEMA["properties"]
                   if key in after and before.get(key) != after[key]}
        if changes:
            # result 是修正后的完整识别结果，作为同来源后续解析的示例与本地评测的标准答案。
            self._record(ctx, "correct", {"changes": changes, "result": {
                key: after[key] for key in MEDIA_SCHEMA["properties"] if key in after}})
        return self.get_task(task_id)

    async def correct_parsed(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """修正识别结果，待审批任务随后按修正后的片名重新核对 TMDB 并重算置信度（不调用 LLM）。"""
        self.patch_parsed(task_id, patch)
        await self.pipeline.refresh_task(task_id)
        return self.get_task(task_id)

    def _validate_manual_input(self, text: Any, urls: list[str] | None = None) -> tuple[str, list[str]]:
        """校验手动投递文本并抽取可被当前默认存储识别的链接，避免写入无链接的脏任务。"""
        if not isinstance(text, str):
            raise ValueError("投递内容必须是文本")
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("请输入包含有效链接的资源文本或链接")
        if len(cleaned) > MANUAL_TEXT_LIMIT:
            raise ValueError(f"投递内容不能超过 {MANUAL_TEXT_LIMIT} 个字符")
        extracted_urls = parse_rules.extract_urls(cleaned, urls)
        storage_name = self.pipeline.cfg["defaults"]["storage"]
        storage = self.pipeline.reg.providers.get("storage", {}).get(storage_name)
        if hasattr(storage, "extract_links"):
            extracted = storage.extract_links(cleaned, extracted_urls) or {}
            has_link = False
            if isinstance(extracted, dict):
                own = extracted.get("links")
                if not isinstance(own, dict):
                    own = {storage_name: {k: v for k, v in extracted.items() if k != "links" and v}}
                links = {k: v for k, v in own.items() if v and (not isinstance(v, dict) or any(v.values()))}
                has_link = bool(links)
            if not has_link:
                raise ValueError("未检测到有效的分享链接")
        else:
            _, share_code, _ = parse_rules.parse_115_url(cleaned, extracted_urls)
            ed2k = [] if share_code else parse_rules.parse_ed2k(cleaned, extracted_urls)
            if not share_code and not ed2k:
                raise ValueError("未检测到有效的 115 分享链接或 ed2k 链接")
        return cleaned, extracted_urls

    def validate_manual_text(self, text: Any, *, urls: list[str] | None = None) -> tuple[str, list[str]]:
        """对外公开的手动投递输入校验（供 Agent 工具与 Bot 复核链接有效性）。"""
        self.pipeline.reload_config()
        return self._validate_manual_input(text, urls)

    def has_manual_link(self, text: str | None, *, urls: list[str] | None = None) -> bool:
        """快速判断文本或附加链接中是否包含当前默认存储可受理的有效资源链接。"""
        body = (text or "").strip()
        if not body and urls:
            body = "\n".join(u for u in urls if isinstance(u, str) and u.strip())
        if not body:
            return False
        try:
            self._validate_manual_input(body, urls)
            return True
        except ValueError:
            return False

    async def submit_manual(
        self,
        text: str,
        *,
        save_dir_alias: str | None = None,
        auto_approve: bool = False,
        urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """手动投递资源消息或裸链接：校验链接与目录别名后直接入库，交由 Worker 异步识别。"""
        self.pipeline.reload_config()
        cleaned, extracted_urls = self._validate_manual_input(text, urls)
        alias: str | None = None
        if save_dir_alias is not None:
            if not isinstance(save_dir_alias, str):
                raise ValueError("保存目录别名必须是字符串")
            alias = save_dir_alias.strip() or None
        raw = RawMessage(
            source="manual",
            msg_id=f"manual-{uuid.uuid4().hex[:12]}",
            text=cleaned,
            urls=extracted_urls,
        )
        ctx = PipelineContext(raw=raw)
        if alias:
            self._validate_alias(alias, ctx)
            ctx.save_dir_alias = alias
            ctx.ns("library")["pinned"] = alias
        if auto_approve:
            ctx.ns("task")["manual_auto_approve"] = True
        accepted = await self.pipeline.accept(ctx)
        if accepted is None:
            raise ConflictError("该手动投递任务已存在")
        return {"ok": True, "task_id": accepted.task_id, "state": accepted.state.value}
