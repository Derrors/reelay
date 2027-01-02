"""外部影视库门禁与强类型检查点视图。

将电影/剧集外部库洗版判定、清单文件签名比对、外部库索引不可用（掉盘）二次确认、退回人工审批，
以及 ``storage`` / ``organize`` / ``external_library`` 元数据命名空间的读写收敛在此模块，
底层 JSON 快照结构与历史任务 100% 字节/语义兼容。
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Iterator

from .. import runtime, works
from ..contracts import PipelineContext, TaskState, UpgradeReview
from ..media import (
    RESOLUTION_LABELS,
    file_resolution_rank,
    incoming_movie_rank,
    incoming_pair_rank,
    is_episodic,
    is_subtitle_entry,
    pairs_label,
    pairs_text,
    summarize_pairs,
)

if TYPE_CHECKING:
    from . import Pipeline

log = logging.getLogger("reelay.pipeline")


# --------------------------------------------------------------------------- #
# 强类型检查点与元数据视图（底层保持与 ctx.meta JSON 快照 100% 兼容）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TargetBinding:
    """绑定人工批准/二次确认时的存储 Provider 与目标目录实际 CID。"""

    provider: str = ""
    cid: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> TargetBinding | None:
        if not isinstance(raw, dict) or not raw.get("cid"):
            return None
        return cls(
            provider=str(raw.get("provider") or ""),
            cid=str(raw.get("cid") or ""),
        )

    def to_dict(self) -> dict[str, str]:
        return {"provider": self.provider, "cid": self.cid}

    def differs_from(self, provider: str | None, cid: str | None) -> bool:
        return self.provider != str(provider or "") or self.cid != str(cid or "")

    def matches_if_present(self, provider: str | None, cid: str | None) -> bool:
        if provider and self.provider != str(provider):
            return False
        if cid not in (None, "") and self.cid != str(cid):
            return False
        return True


@dataclass(frozen=True)
class FileSignature:
    """选中清单文件的可核对签名（ID、文件名、体积、sha1 与实测画质等级）。"""

    id: str
    name: str
    size: int | None
    sha1: str | None
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "size": self.size,
            "sha1": self.sha1,
            "rank": self.rank,
        }

    @classmethod
    def from_manifest_files(cls, manifest_files: Any) -> list[FileSignature]:
        items: list[FileSignature] = []
        for entry in manifest_files or ():
            if not isinstance(entry, dict) or is_subtitle_entry(entry):
                continue
            items.append(cls(
                id=str(entry["id"]) if entry.get("id") is not None else "",
                name=str(entry.get("name") or ""),
                size=entry.get("size") if type(entry.get("size")) is int else None,
                sha1=str(entry["sha1"]).upper() if entry.get("sha1") else None,
                rank=file_resolution_rank(entry),
            ))
        items.sort(key=lambda item: (item.id, item.name))
        return items


def manifest_files_of(ctx: PipelineContext) -> list[dict[str, Any]]:
    files = ((ctx.meta.get("storage") or {}).get("manifest") or {}).get("files") or []
    return files if isinstance(files, list) else []


def manifest_signature(ctx: PipelineContext) -> list[dict[str, Any]]:
    """提取本次清单中选中文件的可核对签名，用于把二次确认精确绑定到用户看到的具体文件。"""
    return [sig.to_dict() for sig in FileSignature.from_manifest_files(manifest_files_of(ctx))]


def describe_manifest_files(ctx: PipelineContext) -> str:
    files = [f for f in manifest_files_of(ctx) if not is_subtitle_entry(f)]
    if len(files) == 1:
        return str(files[0].get("name") or "")
    return "、".join(str(f.get("name") or "") for f in files[:3] if f.get("name"))


def _resolution_label(rank: int, fallback: str = "库中版本") -> str:
    return RESOLUTION_LABELS.get(rank) or (str(rank) if rank > 0 else fallback)


@dataclass(frozen=True)
class ExternalLibraryState:
    """``ctx.meta["external_library"]`` 与审批标记的只读强类型视图。"""

    APPROVAL_CLEAR_KEYS: ClassVar[tuple[str, ...]] = (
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
    )

    approved_by_user: bool = False
    unavailable_approved: bool = False
    unavailable_approved_target: TargetBinding | None = None
    unavailable_approved_share: str | None = None
    unavailable_approved_files: list[dict[str, Any]] | None = None
    movie_force_approved: bool = False
    movie_force_target: TargetBinding | None = None
    movie_force_files: list[dict[str, Any]] | None = None
    movie_upgrade_approved: bool = False
    movie_upgrade_target: TargetBinding | None = None
    movie_in_library_approved: bool = False
    movie_baseline_rank: int = 0
    actual_resolution: str = "未知"
    actual_rank: int = 0
    actual_file: str = ""
    upgrade_basis: str = ""
    upgrade_approved: bool = False
    upgrade_approved_target: TargetBinding | None = None
    upgrade_approved_share: str | None = None
    upgrade_pairs: tuple[tuple[int, int], ...] = ()
    baseline_task_ids: frozenset[str] = frozenset()
    baseline_ranks: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_ctx(cls, ctx: PipelineContext) -> ExternalLibraryState:
        ext = ctx.meta.get("external_library") or {}
        task = ctx.meta.get("task") or {}
        raw_unavail_files = ext.get("unavailable_approved_files")
        raw_force_files = ext.get("movie_force_files")
        raw_baseline_ranks = ext.get("baseline_ranks")
        return cls(
            approved_by_user=bool(task.get("approved_by_user")),
            unavailable_approved=bool(ext.get("unavailable_approved")),
            unavailable_approved_target=TargetBinding.from_dict(ext.get("unavailable_approved_target")),
            unavailable_approved_share=str(ext["unavailable_approved_share"]) if ext.get("unavailable_approved_share") else None,
            unavailable_approved_files=raw_unavail_files if isinstance(raw_unavail_files, list) else None,
            movie_force_approved=bool(ext.get("movie_force_approved")),
            movie_force_target=TargetBinding.from_dict(ext.get("movie_force_target")),
            movie_force_files=raw_force_files if isinstance(raw_force_files, list) else None,
            movie_upgrade_approved=bool(ext.get("movie_upgrade_approved")),
            movie_upgrade_target=TargetBinding.from_dict(ext.get("movie_upgrade_target")),
            movie_in_library_approved=bool(ext.get("movie_in_library_approved")),
            movie_baseline_rank=int(ext.get("movie_baseline_rank") or 0),
            actual_resolution=str(ext.get("actual_resolution") or "未知"),
            actual_rank=int(ext.get("actual_rank") or 0),
            actual_file=str(ext.get("actual_file") or ""),
            upgrade_basis=str(ext.get("upgrade_basis") or ""),
            upgrade_approved=bool(ext.get("upgrade_approved")),
            upgrade_approved_target=TargetBinding.from_dict(ext.get("upgrade_approved_target")),
            upgrade_approved_share=str(ext["upgrade_approved_share"]) if ext.get("upgrade_approved_share") else None,
            upgrade_pairs=tuple((int(s), int(e)) for s, e in (ext.get("upgrade_pairs") or ())),
            baseline_task_ids=frozenset(str(x) for x in (ext.get("baseline_task_ids") or ()) if x),
            baseline_ranks={
                k: int(v) for k, v in raw_baseline_ranks.items() if int(v or 0) > 0
            } if isinstance(raw_baseline_ranks, dict) else {},
        )

    @classmethod
    def clear_approval(cls, ctx: PipelineContext) -> None:
        ctx.ns("task").pop("approved_by_user", None)
        ext_ns = ctx.ns("external_library")
        for key in cls.APPROVAL_CLEAR_KEYS:
            ext_ns.pop(key, None)

    @staticmethod
    def apply_patch(ctx: PipelineContext, patch: dict[str, Any] | None) -> None:
        if patch:
            ctx.ns("external_library").update(patch)


@dataclass
class StorageCheckpoint:
    """``ctx.ns("storage")`` 转存检查点的强类型视图，所有读写直接落回原 dict 键保持快照兼容。"""

    ctx: PipelineContext
    _ns: dict[str, Any] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._ns = self.ctx.ns("storage")

    @property
    def raw(self) -> dict[str, Any]:
        return self._ns

    @property
    def provider(self) -> str | None:
        return self._ns.get("provider")

    @provider.setter
    def provider(self, value: str) -> None:
        self._ns["provider"] = value

    @property
    def phase(self) -> str | None:
        return self._ns.get("phase")

    @phase.setter
    def phase(self, value: str) -> None:
        self._ns["phase"] = value

    @property
    def manifest(self) -> dict[str, Any] | None:
        return self._ns.get("manifest")

    @manifest.setter
    def manifest(self, value: dict[str, Any]) -> None:
        self._ns["manifest"] = value

    @property
    def identity(self) -> dict[str, Any] | None:
        return self._ns.get("identity")

    @identity.setter
    def identity(self, value: dict[str, Any]) -> None:
        self._ns["identity"] = value

    @property
    def resource_key(self) -> str:
        return self._ns["resource_key"]

    @property
    def content_keys(self) -> list[str]:
        return self._ns.get("content_keys") or []

    @content_keys.setter
    def content_keys(self, value: list[str]) -> None:
        self._ns["content_keys"] = value

    @property
    def is_abandoning(self) -> bool:
        return bool(self._ns.get("abandon") and self.phase == "receiving")

    @property
    def accept_partial(self) -> bool:
        return bool(self._ns.get("accept_partial"))

    @property
    def pending_dedup_commit(self) -> bool:
        return bool(self._ns.get("pending_dedup_commit"))

    @property
    def auto_recheck_eligible(self) -> bool:
        return (
            self.phase == "receiving"
            and bool(self.manifest)
            and not (self._ns.get("auto_recheck") or {}).get("gave_up")
        )

    def pop_auto_recheck_run(self) -> bool:
        return bool(self._ns.pop("auto_recheck_run", False))

    def mark_stored(self, receipt: dict[str, Any]) -> None:
        self._ns["landed"] = receipt["landed"]
        self._ns["phase"] = "stored"
        # 标记本次首次去重提交尚未落库：若下方 finish_transfer 遇 SQLite 错误中断，重试进入 _organize 时仍按覆盖模式补交，
        # 同时与升级前已提交但不含 dedup_committed 字段的旧快照严格区分。
        self._ns["pending_dedup_commit"] = True

    def set_partial(self, partial: Any) -> None:
        if partial:
            self._ns["partial"] = partial
        else:
            self._ns.pop("partial", None)

    def clear_partial_flags(self) -> None:
        self._ns.pop("accept_partial", None)
        self._ns.pop("partial", None)

    def clear_recheck_flags(self) -> None:
        for key in ("auto_recheck", "partial", "accept_partial"):
            self._ns.pop(key, None)

    def mark_abandoned(self) -> None:
        for key in ("abandon", "partial", "accept_partial", "auto_recheck"):
            self._ns.pop(key, None)
        self._ns["phase"] = "abandoned"

    def clear_preparing(self) -> None:
        for key in ("phase", "identity"):
            self._ns.pop(key, None)

    def record_message_hints(self) -> None:
        p = self.ctx.parsed
        self._ns["message_hints"] = {
            "season": p.season,
            "episodes": list(p.episodes),
            "media_type": p.media_type,
        }

    def drop_plan(self) -> None:
        """丢掉这次转存的清单与检查点：任务回到准备之前，并还原清单改写过的季与集。"""
        for key in ("manifest", "phase", "identity", "content_keys", "cloud_busy"):
            self._ns.pop(key, None)
        hints = self._ns.pop("message_hints", None)
        if hints is not None:
            self.ctx.parsed.season = hints["season"]
            self.ctx.parsed.episodes = list(hints["episodes"])
            self.ctx.parsed.media_type = hints["media_type"]

    @contextmanager
    def temporary_selection(
        self,
        stored_episodes: list[list[int]],
        upgrade_baselines: dict[str, int],
    ) -> Iterator[None]:
        """准备阶段向 StorageProvider 注入临时选集输入，退出时必清，防止写入待审/失败快照。"""
        self._ns["stored_episodes"] = stored_episodes
        if upgrade_baselines:
            self._ns["upgrade_check"] = upgrade_baselines
        else:
            self._ns.pop("upgrade_check", None)
        try:
            yield
        finally:
            self._ns.pop("stored_episodes", None)
            self._ns.pop("upgrade_check", None)


@dataclass(frozen=True)
class OrganizeCheckpoint:
    """``ctx.meta["organize"]`` 与存储目标目录的整理核验视图。"""

    applied: bool
    base_cid: str
    dir_changed: bool
    pending_conflict: Any
    resolve: Any
    resolve_target: Any
    identity_cid: Any

    @classmethod
    def from_ctx(cls, ctx: PipelineContext) -> OrganizeCheckpoint:
        org = ctx.meta.get("organize") or {}
        identity_cid = (ctx.meta.get("storage") or {}).get("identity", {}).get("cid")
        return cls(
            applied=org.get("applied") is True,
            base_cid=str(org.get("base_cid") or ""),
            dir_changed=bool(org.get("dir_changed")),
            pending_conflict=org.get("pending_conflict"),
            resolve=org.get("resolve"),
            resolve_target=org.get("resolve_target"),
            identity_cid=identity_cid,
        )

    def requires_verified_move(self, save_dir_cid: str | None) -> bool:
        needs_dir_migration = self.dir_changed or (
            self.identity_cid not in (None, "") and str(self.identity_cid) != str(save_dir_cid or "")
        )
        needs_conflict_resolution = bool(self.pending_conflict or self.resolve or self.resolve_target)
        return needs_dir_migration or needs_conflict_resolution

    def is_applied_for(self, save_dir_cid: str | None) -> bool:
        return self.applied and self.base_cid == str(save_dir_cid or "")


@dataclass(frozen=True)
class InventoryDecision:
    """外部库/执行前去重复核结论：``skip``、``ask`` 或 ``ask_mismatch``。"""

    action: str
    reason: str
    ext_patch: dict[str, Any] = field(default_factory=dict)
    clear_approval: bool = False

    @property
    def needs_approval(self) -> bool:
        return self.action in ("ask", "ask_mismatch")


# --------------------------------------------------------------------------- #
# 外部影视库与洗版/掉盘二次确认门禁
# --------------------------------------------------------------------------- #
class InventoryGate:
    """封装电影/剧集外部影视库洗版判定、清单签名比对、掉盘二次确认与退回审批逻辑。"""

    def __init__(self, pipeline: Pipeline) -> None:
        self._pl = pipeline

    @staticmethod
    def is_movie(ctx: PipelineContext) -> bool:
        p = ctx.parsed
        if not p or not (ctx.meta.get("tmdb") or {}).get("matched"):
            return False
        return not is_episodic(p, ctx.meta.get("tmdb"))

    @staticmethod
    def movie_manifest_signature(ctx: PipelineContext) -> list[dict[str, Any]]:
        return manifest_signature(ctx)

    @staticmethod
    def approved_upgrade_pairs(
        ctx: PipelineContext,
        *,
        provider_name: str | None = None,
        cid: str | None = None,
    ) -> set[tuple[int, int]]:
        """人工明确批准洗版的具体 (季, 集)，绑定目标目录与分享标识，不对其他目标或整个合集豁免去重。"""
        state = ExternalLibraryState.from_ctx(ctx)
        if not state.upgrade_approved:
            return set()
        if state.upgrade_approved_target is not None:
            eff_prov = provider_name or (ctx.meta.get("storage") or {}).get("provider")
            eff_cid = cid if cid is not None else ctx.save_dir_cid
            if not state.upgrade_approved_target.matches_if_present(eff_prov, eff_cid):
                return set()
        cur_share = ctx.parsed.link_code() if ctx.parsed else None
        if state.upgrade_approved_share and cur_share and state.upgrade_approved_share != str(cur_share):
            return set()
        return set(state.upgrade_pairs)

    def unavailable_approval_valid(
        self,
        ctx: PipelineContext,
        provider_name: str | None = None,
        *,
        from_manifest: bool = False,
    ) -> bool:
        """核验「忽略核对仍转存」授权是否仍匹配当前目标目录、存储 Provider、分享标识及已确认清单文件。"""
        state = ExternalLibraryState.from_ctx(ctx)
        if not state.unavailable_approved:
            return False
        eff_prov = (
            provider_name
            or (ctx.meta.get("storage") or {}).get("provider")
            or runtime.storage_name(ctx, self._pl.task_config(ctx))
        )
        if state.unavailable_approved_target is not None and state.unavailable_approved_target.differs_from(
            eff_prov, ctx.save_dir_cid
        ):
            return False
        cur_share = ctx.parsed.link_code() if ctx.parsed else None
        if state.unavailable_approved_share and cur_share and state.unavailable_approved_share != str(cur_share):
            return False
        if from_manifest and state.unavailable_approved_files:
            if manifest_signature(ctx) != state.unavailable_approved_files:
                return False
        return True

    def check_pre_prepare(
        self,
        ctx: PipelineContext,
        *,
        provider_name: str,
        episodic: bool,
    ) -> tuple[InventoryDecision | None, dict[str, Any] | None]:
        """准备清单前的外部影视库复核：电影按片判定，剧集检查掉盘与忽略核对绑定。"""
        movie_decision = self.movie_dedup_action(ctx, provider_name=provider_name)
        if movie_decision is not None:
            return movie_decision, None
        if not episodic:
            return None, None
        ext_view = self._pl.external_library_view(ctx)
        state = ExternalLibraryState.from_ctx(ctx)
        if state.unavailable_approved and not self.unavailable_approval_valid(ctx, provider_name):
            return InventoryDecision(
                action="ask",
                reason="执行前复核：保存目标目录或分享标识已变更，与上次忽略核对确认时不一致，请重新确认",
                ext_patch={"unavailable": True} if ext_view["episode_unavailable"] else {},
                clear_approval=True,
            ), ext_view
        if not self.unavailable_approval_valid(ctx, provider_name) and ext_view["episode_unavailable"]:
            return InventoryDecision(
                action="ask",
                reason="执行前复核：本地影视库当前配置的索引代次不可用，暂转人工确认",
                ext_patch={"unavailable": True},
                clear_approval=True,
            ), ext_view
        return None, ext_view

    def movie_dedup_action(
        self,
        ctx: PipelineContext,
        *,
        from_manifest: bool = False,
        provider_name: str | None = None,
    ) -> InventoryDecision | None:
        """电影任务在执行前及清单核验阶段按任务快照策略与最新外部库存做复核。

        - 先区分「外部库存可读但没有该片」与「外部库存代次不可用」，绝不在 ``ext_movies == []`` 时提前放行；
        - 区分「无条件人工确认」「基于更高画质依据的洗版批准」与「绑定目标目录及具体正片签名的强制二次确认」：
          实测正片画质未严格高于基线，或强制二次确认后目标目录/分享正片清单发生变更时，一律停止发送并退回人工再次确认。
        """
        if not self.is_movie(ctx):
            return None
        p = ctx.parsed
        eff_prov = (
            provider_name
            or (ctx.meta.get("storage") or {}).get("provider")
            or runtime.storage_name(ctx, self._pl.task_config(ctx))
        )
        view = self._pl.external_library_view(ctx)
        ext_movies = view["movies"]
        lib_unavailable = bool(view["movie_unavailable"])
        work = works.of(p, ctx.meta.get("tmdb"))
        candidates = [
            (item, policy) for item, policy in ext_movies
            if policy.get("movie_policy", "skip_same_or_lower") != "off"
            and item.get("work") and works.same(item["work"], work)
        ]
        state = ExternalLibraryState.from_ctx(ctx)
        if state.approved_by_user:
            return self._check_approved_movie(
                ctx,
                state=state,
                candidates=candidates,
                lib_unavailable=lib_unavailable,
                eff_prov=eff_prov,
                from_manifest=from_manifest,
            )
        return self._check_unapproved_movie(
            ctx,
            candidates=candidates,
            lib_unavailable=lib_unavailable,
            from_manifest=from_manifest,
        )

    @staticmethod
    def _mismatch_decision(
        reason: str,
        *,
        required_baseline: int,
        actual_rank: int,
        actual_file: str,
        mismatch_files: list[dict[str, Any]],
        actual_resolution: str | None = None,
        mismatch_changed: bool = False,
    ) -> InventoryDecision:
        base_label = _resolution_label(required_baseline)
        actual_label = actual_resolution if actual_resolution is not None else (
            RESOLUTION_LABELS.get(actual_rank) if actual_rank > 0 else "未知"
        )
        patch: dict[str, Any] = {
            "movie_in_library": True,
            "existing_resolution": base_label,
            "existing_rank": required_baseline,
            "movie_baseline_rank": required_baseline,
            "actual_resolution": actual_label,
            "actual_rank": actual_rank,
            "actual_file": actual_file,
            "mismatch_files": mismatch_files,
            "ask_upgrade": True,
            "upgrade_basis": "mismatch_reconfirm",
        }
        if mismatch_changed:
            patch["mismatch_changed"] = True
        return InventoryDecision(
            action="ask_mismatch",
            reason=reason,
            ext_patch=patch,
            clear_approval=True,
        )

    def _check_approved_movie(
        self,
        ctx: PipelineContext,
        *,
        state: ExternalLibraryState,
        candidates: list[tuple[dict[str, Any], dict[str, Any]]],
        lib_unavailable: bool,
        eff_prov: str,
        from_manifest: bool,
    ) -> InventoryDecision | None:
        current_best = max((int(item.get("best_rank") or 0) for item, _ in candidates), default=0)
        required_baseline = max(state.movie_baseline_rank, current_best)
        title = (candidates[0][0].get("name") if candidates else None) or ctx.parsed.title
        base_label = _resolution_label(required_baseline)

        # 1) 已绑定「忽略核对仍转存」的文件与目标签名：发送前独立校验，不依赖索引是否仍不可用
        if state.unavailable_approved:
            if not self.unavailable_approval_valid(ctx, eff_prov, from_manifest=from_manifest):
                current_sig = manifest_signature(ctx) if from_manifest else []
                if lib_unavailable:
                    patch_u: dict[str, Any] = {"unavailable": True}
                    if from_manifest:
                        patch_u["unavailable_files"] = current_sig
                    return InventoryDecision(
                        action="ask",
                        reason="执行前复核：分享正片或目标目录已变更，且本地影视库索引仍不可用，请重新确认",
                        ext_patch=patch_u,
                        clear_approval=True,
                    )
                if candidates and from_manifest:
                    actual_file = describe_manifest_files(ctx)
                    actual_rank = incoming_movie_rank(ctx, strict_file=True)
                    actual_label = RESOLUTION_LABELS.get(actual_rank) if actual_rank > 0 else "未知"
                    file_note = f"「{actual_file}」" if actual_file else ""
                    return self._mismatch_decision(
                        f"执行前复核：分享正片已变更为{file_note}（{actual_label}），与上次忽略核对确认时不一致，"
                        f"且库中已有《{title}》（{base_label}），请重新确认",
                        required_baseline=required_baseline,
                        actual_rank=actual_rank,
                        actual_file=actual_file,
                        mismatch_files=current_sig,
                        actual_resolution=actual_label,
                        mismatch_changed=True,
                    )
                return InventoryDecision(
                    action="ask",
                    reason="执行前复核：分享正片或目标目录已变更，与上次忽略核对确认时不一致，请重新确认",
                    clear_approval=True,
                )
            return None

        if not candidates and not state.movie_force_approved and lib_unavailable:
            patch: dict[str, Any] = {"unavailable": True}
            if from_manifest:
                patch["unavailable_files"] = manifest_signature(ctx)
            return InventoryDecision(
                action="ask",
                reason="执行前复核：本地影视库当前配置的索引代次不可用，暂转人工确认",
                ext_patch=patch,
                clear_approval=True,
            )

        if state.movie_force_approved:
            target_changed = (
                state.movie_force_target is not None
                and state.movie_force_target.differs_from(eff_prov, ctx.save_dir_cid)
            )
            if not from_manifest:
                if target_changed:
                    return self._mismatch_decision(
                        "执行前复核：保存目标目录或存储配置已变更，与上次二次确认不一致，请重新确认是否转存",
                        required_baseline=required_baseline,
                        actual_rank=state.actual_rank,
                        actual_file=state.actual_file,
                        mismatch_files=list(state.movie_force_files or []),
                        actual_resolution=state.actual_resolution,
                        mismatch_changed=True,
                    )
                return None
            current_sig = manifest_signature(ctx)
            confirmed_sig = state.movie_force_files
            sig_ok = (
                (isinstance(confirmed_sig, list) and bool(confirmed_sig) and current_sig == confirmed_sig)
                or (not current_sig and not confirmed_sig)
            )
            if sig_ok and not target_changed:
                return None
            actual_file = describe_manifest_files(ctx)
            file_note = f"「{actual_file}」" if actual_file else ""
            actual_rank = incoming_movie_rank(ctx, strict_file=True)
            actual_label = RESOLUTION_LABELS.get(actual_rank) if actual_rank > 0 else "未知"
            changed_only = required_baseline <= 0 or actual_rank > required_baseline
            if target_changed and sig_ok:
                reason = "执行前复核：保存目标目录或存储配置已变更，与上次二次确认不一致，请重新确认是否转存"
            elif changed_only:
                reason = f"执行前复核：分享正片已变更为{file_note}（{actual_label}），与上次二次确认的文件不一致，请重新确认是否转存"
            else:
                reason = (
                    f"执行前复核：分享正片已变更为{file_note}（{actual_label}），"
                    f"且未高于库中《{title}》（{base_label}），请重新确认是否仍要转存"
                )
            return self._mismatch_decision(
                reason,
                required_baseline=required_baseline,
                actual_rank=actual_rank,
                actual_file=actual_file,
                mismatch_files=current_sig,
                actual_resolution=actual_label,
                mismatch_changed=True,
            )

        # 2) 条件洗版或同库电影批准均绑定实际目标 CID / Provider（别名映射变更必须重新确认）
        if state.movie_upgrade_target is not None and state.movie_upgrade_target.differs_from(eff_prov, ctx.save_dir_cid):
            upgrade_patch = (
                {
                    "movie_in_library": True,
                    "existing_resolution": base_label,
                    "existing_rank": required_baseline,
                    "ask_upgrade": True,
                    "upgrade_basis": state.upgrade_basis or "higher_quality",
                }
                if (candidates or required_baseline > 0)
                else {}
            )
            return InventoryDecision(
                action="ask",
                reason="执行前复核：保存目标目录实际 CID 或存储配置已变更，与批准时不一致，请重新确认是否转存",
                ext_patch=upgrade_patch,
                clear_approval=True,
            )

        if state.movie_in_library_approved:
            return None

        if not from_manifest:
            return None

        # 3) 实测清单阶段：获洗版批准或虽经批准但库中存在该片且无无条件放行授权时，必须校验实测画质严格高于基线
        if not state.movie_upgrade_approved and not candidates:
            return None
        if required_baseline <= 0:
            if not candidates:
                return None
            best_pol = max(candidates, key=lambda pair: pair[1].get("movie_policy") == "skip_all")[1].get(
                "movie_policy", "skip_same_or_lower"
            )
            if best_pol != "skip_all":
                return None
        current_sig = manifest_signature(ctx)
        actual_file = describe_manifest_files(ctx)
        file_note = f"「{actual_file}」" if actual_file else ""
        actual_rank = incoming_movie_rank(ctx, strict_file=True)
        if required_baseline <= 0 or actual_rank <= 0 or actual_rank <= required_baseline:
            actual_label = RESOLUTION_LABELS.get(actual_rank) if actual_rank > 0 else "未知"
            return self._mismatch_decision(
                f"执行前复核：实际选中正片{file_note}清晰度（{actual_label}）未高于库中《{title}》（{base_label}），"
                f"与批准时的洗版依据不符，请确认是否仍要转存",
                required_baseline=required_baseline,
                actual_rank=actual_rank,
                actual_file=actual_file,
                mismatch_files=current_sig,
                actual_resolution=actual_label,
                mismatch_changed=False,
            )
        return None

    def _check_unapproved_movie(
        self,
        ctx: PipelineContext,
        *,
        candidates: list[tuple[dict[str, Any], dict[str, Any]]],
        lib_unavailable: bool,
        from_manifest: bool,
    ) -> InventoryDecision | None:
        p = ctx.parsed
        if not candidates:
            if lib_unavailable:
                patch: dict[str, Any] = {"unavailable": True}
                if from_manifest:
                    patch["unavailable_files"] = manifest_signature(ctx)
                return InventoryDecision(
                    action="ask",
                    reason="执行前复核：本地影视库当前配置的索引代次不可用，暂转人工确认",
                    ext_patch=patch,
                    clear_approval=True,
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
            return InventoryDecision(action="skip", reason=f"本地影视库已有电影《{title}》")
        if policy == "ask":
            res_note = f"（{existing_res}）" if existing_res else ""
            return InventoryDecision(
                action="ask",
                reason=f"执行前复核：本地影视库已有电影《{title}》{res_note}，转人工确认",
                ext_patch={
                    "movie_in_library": True,
                    "existing_resolution": existing_res,
                    "existing_rank": existing_rank,
                    "ask_upgrade": True,
                },
            )
        # skip_same_or_lower（默认）：清晰度明确不高于库中版本跳过；更高画质或任一方未知转人工确认
        if existing_rank > 0 and incoming_rank > 0 and incoming_rank <= existing_rank:
            return InventoryDecision(
                action="skip",
                reason=f"本地影视库已有电影《{title}》（{existing_res}），当前清晰度不高于库中版本",
            )
        if existing_rank > 0 and incoming_rank > existing_rank:
            return InventoryDecision(
                action="ask",
                reason=f"执行前复核：本地影视库已有电影《{title}》（{existing_res}），当前为 {incoming_label}，转人工确认是否洗版",
                ext_patch={
                    "movie_in_library": True,
                    "existing_resolution": existing_res,
                    "existing_rank": existing_rank,
                    "ask_upgrade": True,
                    "upgrade_basis": "higher_quality",
                },
            )
        res_note = f"（{existing_res}）" if existing_res else "（清晰度未知）"
        return InventoryDecision(
            action="ask",
            reason=f"执行前复核：本地影视库已有电影《{title}》{res_note}，无法确定是否更高画质，转人工确认",
            ext_patch={
                "movie_in_library": True,
                "existing_resolution": existing_res,
                "existing_rank": existing_rank,
                "ask_upgrade": True,
            },
        )

    def stored_episode_pairs(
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
          ``baseline_ranks``，防止跨目标目录或外部删集后降级误发。
        """
        approved = self.approved_upgrade_pairs(ctx, provider_name=provider_name, cid=cid)
        state = ExternalLibraryState.from_ctx(ctx)
        strict = file_ranks is not None

        pairs: set[tuple[int, int]] = set()
        for pair, owners_list in self._pl.store.stored_episode_owner_ranks(work, cid, provider_name).items():
            owner_ids = {tid for tid, _ in owners_list}
            max_internal_rank = max((r for _, r in owners_list), default=0)
            if pair in approved and owner_ids and owner_ids.issubset(state.baseline_task_ids):
                in_rank = incoming_pair_rank(ctx, pair[0], pair[1], file_ranks=file_ranks, strict_file=strict)
                # 必须确认本次画质严格高于内部已落库版本（最终复核时只认实际选中文件，不回退广告文案）
                if in_rank > 0 and max_internal_rank > 0 and in_rank > max_internal_rank:
                    continue
            pairs.add(pair)

        raw_ext = self._pl.external_series(ctx) if ext_series is None else ext_series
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

        if strict and approved and state.baseline_ranks:
            for pair in approved:
                base_r = state.baseline_ranks.get(f"{pair[0]}:{pair[1]}", 0)
                if base_r > 0:
                    in_rank = incoming_pair_rank(ctx, pair[0], pair[1], file_ranks=file_ranks, strict_file=True)
                    if in_rank <= 0 or in_rank <= base_r:
                        pairs.add(pair)

        return [list(pair) for pair in sorted(pairs)]

    def episode_upgrade_baselines(
        self,
        ctx: PipelineContext,
        work: dict,
        *,
        provider_name: str | None = None,
        cid: str | None = None,
        ext_view: dict | None = None,
    ) -> dict[str, int]:
        """当外部影视库开启剧集洗版时，计算尚未获洗版批准的各已入库集的全局画质基线 ``{'s:ep': max_rank}``。"""
        view = ext_view if ext_view is not None else self._pl.external_library_view(ctx)
        ext_entries = [
            entry for entry in view["series"]
            if entry.get("upgrade_better_quality") and works.same(entry["work"], work)
        ]
        if not ext_entries:
            return {}
        approved = self.approved_upgrade_pairs(ctx, provider_name=provider_name, cid=cid)
        stored = self._pl.known_series(ctx, _snaps=view["snaps"])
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

    async def bounce_to_pending_approval(
        self,
        ctx: PipelineContext,
        reason: str,
        *,
        ext_patch: dict[str, Any] | None = None,
        clear_approval: bool = False,
        drop_plan: bool = False,
    ) -> None:
        """退回人工确认：递增任务 generation 与 approval_round，使旧轮次回调失效并产生独立的新 Outbox 卡片投递。"""
        cp = StorageCheckpoint(ctx)
        if drop_plan:
            cp.drop_plan()
        else:
            cp.raw.pop("phase", None)
        if clear_approval:
            ExternalLibraryState.clear_approval(ctx)
        ExternalLibraryState.apply_patch(ctx, ext_patch)
        task_ns = ctx.ns("task")
        task_ns["generation"] = int(task_ns.get("generation") or 0) + 1
        task_ns["approval_round"] = int(task_ns.get("approval_round") or 0) + 1
        task_ns.pop("approval_reminders", None)
        ctx.state = TaskState.PENDING_APPROVAL
        ctx.log(reason)
        await self._pl.notify_all(ctx, "pending_approval", persist=False)
        self._pl.store.save_task(ctx)

    async def apply_decision(
        self,
        ctx: PipelineContext,
        decision: InventoryDecision,
        *,
        drop_plan: bool = False,
    ) -> None:
        """落库执行前复核结论：``ask`` / ``ask_mismatch`` 退回待审批，``skip`` 标记重复跳过。"""
        if decision.needs_approval:
            await self.bounce_to_pending_approval(
                ctx,
                decision.reason or "执行前复核需人工确认",
                ext_patch=decision.ext_patch,
                clear_approval=decision.clear_approval,
                drop_plan=drop_plan,
            )
            return
        ctx.state = TaskState.SKIPPED
        ctx.ns("task")["skip_reason"] = "duplicate"
        ctx.log(f"执行前去重命中：{decision.reason}")
        self._pl.store.save_task(ctx)

    def _build_episode_upgrade_patch(
        self,
        ctx: PipelineContext,
        *,
        work: dict,
        upgrade_pairs: list[tuple[int, int]],
        baselines: dict[str, int],
        up_rank: int,
        provider_name: str | None = None,
        cid: str | None = None,
    ) -> tuple[str, str, dict[str, Any]]:
        state = ExternalLibraryState.from_ctx(ctx)
        prev_approved = self.approved_upgrade_pairs(ctx, provider_name=provider_name, cid=cid)
        merged_pairs = sorted(prev_approved | {(int(s), int(e)) for s, e in upgrade_pairs})
        baseline_ranks = dict(state.baseline_ranks)
        for s, e in upgrade_pairs:
            k = f"{int(s)}:{int(e)}"
            if k in baselines:
                baseline_ranks[k] = max(baseline_ranks.get(k, 0), int(baselines[k]))
        low_rank = min(
            (int(baselines[f"{int(s)}:{int(e)}"]) for s, e in upgrade_pairs if f"{int(s)}:{int(e)}" in baselines),
            default=0,
        )
        low_label = RESOLUTION_LABELS.get(low_rank) or str(low_rank)
        up_label = RESOLUTION_LABELS.get(up_rank) or str(up_rank)
        ext_patch = {
            "ask_upgrade": True,
            "upgrade_pairs": [list(p) for p in merged_pairs],
            "existing_resolution": low_label,
            "baseline_task_ids": self._pl.store.stored_episode_task_ids(work),
            "baseline_ranks": baseline_ranks,
        }
        return low_label, up_label, ext_patch

    async def bounce_upgrade_review(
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
        low_label, up_label, ext_patch = self._build_episode_upgrade_patch(
            ctx,
            work=work,
            upgrade_pairs=list(exc.upgrade_pairs),
            baselines=upgrade_baselines,
            up_rank=max(exc.file_ranks.values()) if exc.file_ranks else 0,
        )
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
        await self.bounce_to_pending_approval(ctx, reason, ext_patch=ext_patch, clear_approval=True, drop_plan=False)

    async def recheck_manifest(
        self,
        ctx: PipelineContext,
        storage,
        provider_name: str,
        *,
        adopt_manifest: Callable[[PipelineContext, dict[str, Any]], None],
        content_keys: Callable[[str, PipelineContext], list[str]],
    ) -> bool:
        """远端写操作前按最新库存与外部影视库复核已生成的清单；返回 False 表示停止发送并已落库。"""
        cp = StorageCheckpoint(ctx)
        manifest = cp.manifest or {}
        decision: InventoryDecision | None = None

        if not manifest.get("episodes"):
            if self._pl.store.saved_share(ctx.parsed.link_code(), ctx.save_dir_cid, provider_name):
                decision = InventoryDecision(action="skip", reason="分享已转存到该目录")
            else:
                decision = self.movie_dedup_action(ctx, from_manifest=True, provider_name=provider_name)
        elif ctx.parsed.title:
            ext_view = self._pl.external_library_view(ctx)
            state = ExternalLibraryState.from_ctx(ctx)
            if state.unavailable_approved and not self.unavailable_approval_valid(ctx, provider_name, from_manifest=True):
                decision = InventoryDecision(
                    action="ask",
                    reason="执行前复核：分享文件或目标目录已变更，与上次忽略核对确认时不一致，请重新确认",
                    ext_patch=(
                        {"unavailable": True, "unavailable_files": manifest_signature(ctx)}
                        if ext_view["episode_unavailable"]
                        else {}
                    ),
                    clear_approval=True,
                )
            elif not self.unavailable_approval_valid(ctx, provider_name, from_manifest=True) and ext_view["episode_unavailable"]:
                decision = InventoryDecision(
                    action="ask",
                    reason="执行前复核：本地影视库当前配置的索引代次不可用，暂转人工确认",
                    ext_patch={"unavailable": True, "unavailable_files": manifest_signature(ctx)},
                    clear_approval=True,
                )
            else:
                work = (cp.identity or {}).get("work") or works.of(ctx.parsed, ctx.meta.get("tmdb"))
                file_ranks = {
                    (int(f["season"]), int(f["episode"])): file_resolution_rank(f)
                    for f in manifest.get("files") or ()
                    if not is_subtitle_entry(f) and type(f.get("season")) is int and type(f.get("episode")) is int
                }
                # 自定义存储绕过 ShareStorage._select 时同样在核验清单阶段兜底发现未获批的高画质洗版候选
                baselines = self.episode_upgrade_baselines(
                    ctx, work, provider_name=provider_name, cid=ctx.save_dir_cid, ext_view=ext_view
                )
                up_hits = [
                    pair for pair, f_rank in sorted(file_ranks.items())
                    if f_rank > 0 and (b_rank := baselines.get(f"{pair[0]}:{pair[1]}", 0)) > 0 and f_rank > b_rank
                ]
                if up_hits:
                    all_pairs = [[s, e] for s, e in sorted(file_ranks)]
                    share_season, share_eps = summarize_pairs(all_pairs)
                    ctx.ns("share").update(
                        status="ok",
                        season=share_season,
                        episodes=share_eps,
                        pairs=all_pairs,
                        pair_ranks={f"{s}:{e}": r for (s, e), r in file_ranks.items()},
                    )
                    low_lbl, up_lbl, ext_patch = self._build_episode_upgrade_patch(
                        ctx,
                        work=work,
                        upgrade_pairs=up_hits,
                        baselines=baselines,
                        up_rank=max(file_ranks[p] for p in up_hits),
                        provider_name=provider_name,
                        cid=ctx.save_dir_cid,
                    )
                    decision = InventoryDecision(
                        action="ask",
                        reason=(
                            f"执行前复核：本地影视库已有 {pairs_text(up_hits, with_season=True)}（{low_lbl}），"
                            f"实际文件为 {up_lbl}，转人工确认是否洗版"
                        ),
                        ext_patch=ext_patch,
                        clear_approval=True,
                    )
                else:
                    stored = {
                        tuple(pair)
                        for pair in self.stored_episode_pairs(
                            ctx, work, ctx.save_dir_cid, provider_name,
                            file_ranks=file_ranks, ext_series=ext_view["series"],
                        )
                    }
                    remaining_videos = [
                        f for f in manifest["files"]
                        if not is_subtitle_entry(f) and (f.get("season"), f.get("episode")) not in stored
                    ]
                    if not remaining_videos:
                        decision = InventoryDecision(action="skip", reason="分享内的集数均已入库或实际文件清晰度不高于库中版本")
                    else:
                        kept_video_names = {f.get("name") for f in remaining_videos if f.get("name")}
                        kept_video_ids = {str(f.get("id")) for f in remaining_videos if f.get("id") is not None}
                        remaining = [
                            f for f in manifest["files"]
                            if (not is_subtitle_entry(f) and (f.get("season"), f.get("episode")) not in stored)
                            or (
                                is_subtitle_entry(f)
                                and (
                                    (f.get("paired_video_id") is not None and str(f["paired_video_id"]) in kept_video_ids)
                                    or (f.get("paired_video") and f["paired_video"] in kept_video_names)
                                )
                            )
                        ]
                        if len(remaining) < len(manifest["files"]):
                            manifest["files"] = remaining
                            manifest["pairs"] = [[f["season"], f["episode"]] for f in remaining_videos]
                            manifest["season"], manifest["episodes"] = summarize_pairs(manifest["pairs"])
                            adopt_manifest(ctx, manifest)
                            cp.content_keys = content_keys(storage.name, ctx)
                            ctx.log(
                                "部分集已由其他任务入库或无需洗版，本次只转存 "
                                + (str(manifest["episodes"]) if manifest["season"] is not None else pairs_label(manifest["pairs"]))
                            )
                            self._pl.store.save_task(ctx)

        if decision is None:
            return True
        if hasattr(storage, "discard"):
            try:
                with self._pl.scope(ctx):
                    await storage.discard(ctx)
            except Exception as exc:  # 空暂存目录残留不影响去重结果
                log.warning("清理未使用的暂存目录失败：%s", exc)
        await self.apply_decision(ctx, decision, drop_plan=True)
        return False
