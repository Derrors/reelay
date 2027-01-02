"""管线配置管理、任务作用域、元数据补跑与目标目录路径展示。"""
from __future__ import annotations

import asyncio
import copy
import logging
from typing import Any

from .. import confidence, runtime
from ..config import config_revision, find_source, load_config, merge_config, normalize_config
from ..contracts import PipelineContext, TaskState
from .base import _PipelineState

log = logging.getLogger("reelay.pipeline")


class _ConfigMixin(_PipelineState):
    """配置快照、热加载、元数据补跑与来源规则合并。"""

    def notify_targets(self) -> list[str]:
        return list(self.cfg["providers"]["notify"])

    def scope(self, ctx_or_cfg=None):
        """内核服务与配置的作用域：传任务时用任务接收时的配置，省略时用当前配置。"""
        cfg = self.task_config(ctx_or_cfg) if isinstance(ctx_or_cfg, PipelineContext) else (ctx_or_cfg or self.cfg)
        return runtime.scope(cfg, self.services)

    def query(self, capability: str, *args, **kwargs):
        """调用某个已启用扩展声明的能力（见 Registry.capability），不在任务作用域里时也可以用。"""
        with self.scope():
            return self.services.query(capability, *args, **kwargs)

    def known_series(self, ctx=None, *, _snaps: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """合并后的已知剧集库存（Reelay 自身入库 ∪ 已启用外部影视库）；传 ctx 时沿用任务快照配置。"""
        with self.scope(ctx):
            return self.services.known_series(_snaps=_snaps)

    def external_library_view(self, ctx=None) -> dict[str, Any]:
        """单次原子读取全部已启用外部影视库快照（电影、剧集与可用性同代一致）；传 ctx 时沿用任务快照配置。"""
        with self.scope(ctx):
            return self.services.external_library_view()

    def external_series(self, ctx=None) -> list[dict[str, Any]]:
        with self.scope(ctx):
            return self.services.external_series()

    def external_movies(self, ctx=None) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        with self.scope(ctx):
            return self.services.external_movies()

    def external_library_groups(self) -> list[dict[str, Any]]:
        with self.scope():
            return self.services.external_library_groups()

    def external_library_groups_with_signature(self) -> tuple[tuple[Any, ...], list[dict[str, Any]]]:
        with self.scope():
            return self.services.external_library_groups_with_signature()

    def external_artwork(self, token: str):
        with self.scope():
            return self.services.external_artwork(token)

    def apply_config(
        self,
        config: dict,
        *,
        authoritative: bool = False,
        config_seq: int | None = None,
    ) -> None:
        prev_revision = getattr(self, "revision", None)
        cfg = normalize_config(config)
        self.reg.validate_config(cfg)
        self.cfg, self.save_dirs = cfg, cfg["save_dirs"]
        runtime.set_process_config(cfg)
        self.revision = config_revision(cfg)
        self.store.put_config_snapshot(self.revision, cfg)
        self.config_error = None
        if authoritative and config_seq is None and hasattr(self.store, "record_active_config"):
            config_seq = self.store.record_active_config(self.revision)
        if prev_revision is not None and self.revision != prev_revision:
            notify_seq = self._authoritative_seq_for_notify(authoritative=authoritative, config_seq=config_seq)
            if notify_seq is not None:
                self._notify_config_changed(cfg, config_seq=notify_seq)

    def _authoritative_seq_for_notify(self, *, authoritative: bool, config_seq: int | None) -> int | None:
        """核验本进程刚应用的修订是否仍是最新权威配置；若已被其他进程（如 Web 保存）推进到更新修订，返回 None 跳过过时回调。"""
        active = self.store.active_config_state() if hasattr(self.store, "active_config_state") else None
        active_rev = active.get("revision") if isinstance(active, dict) else None
        active_seq = int(active.get("seq") or 0) if isinstance(active, dict) else 0
        if not authoritative:
            # 1) 磁盘配置文件若已推进到更新修订，说明本进程手里的是过时快照
            if self.config_path is not None and self.config_path.exists():
                try:
                    disk_rev = config_revision(load_config(self.config_path))
                except Exception:
                    disk_rev = None
                if disk_rev is not None and disk_rev != self.revision:
                    self._config_stamp = None
                    return None
                if disk_rev == self.revision and active_rev and active_rev != self.revision:
                    # 用户直接编辑了磁盘上的配置文件（未经过 save_config）：以最新磁盘文件推进权威修订
                    return self.store.record_active_config(self.revision)
            # 2) 无磁盘文件或磁盘未更新但存储已有更新的权威修订：本进程回调已过时
            if active_rev and active_rev != self.revision:
                return None
            return active_seq
        if active_rev and active_rev != self.revision:
            return None
        if config_seq is not None and active_seq > config_seq:
            return None
        return config_seq if config_seq is not None else active_seq

    def _notify_config_changed(self, cfg: dict, *, config_seq: int | None = None) -> None:
        """权威配置变更后通知声明了 ``on_config_changed`` 能力的扩展（含新近禁用的扩展），以便终止已被取代的旧配置异步任务。"""
        import inspect

        seen: set[int] = set()
        for obj in self.reg.instances():
            if id(obj) in seen:
                continue
            method_name = (getattr(obj, "provides", None) or {}).get("on_config_changed")
            if not method_name:
                continue
            seen.add(id(obj))
            try:
                method = getattr(obj, method_name)
                params = inspect.signature(method).parameters
                with self.scope(cfg):
                    if "config_seq" in params:
                        method(cfg, config_seq=config_seq)
                    else:
                        method(cfg)
            except Exception as exc:  # 扩展配置变更回调隔离，不阻塞配置生效
                log.warning("扩展配置变更回调失败 %s: %s", self.reg.extension_name(obj), exc)

    def reload_config(self) -> bool:
        if self.config_path is None:
            return False
        try:
            # 删除运行配置不等于授权恢复到内置 CID=0。
            if not self.config_path.exists():
                raise ValueError("运行配置文件不存在")
            # Worker 每秒调用：文件没变就不解析（解析要占事件循环约 10ms），也保留上次的错误说明
            info = self.config_path.stat()
            stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
            if stamp == self._config_stamp:
                return False
            self._config_stamp = stamp
            cfg = load_config(self.config_path)
            revision = config_revision(cfg)
            if revision == self.revision:
                self.config_error = None
                return False
            self.apply_config(cfg)
            return True
        except Exception as exc:  # 原因交给管理台显示，用户据此修改文件
            self.config_error = f"配置文件 {self.config_path} 无效，继续使用上一有效版本：{str(exc)[:300]}"
            if not self.config_path.exists():
                self._config_stamp = None  # 恢复原文件时要重新读取
            return False

    def task_config(self, ctx: PipelineContext) -> dict:
        """任务接收时的配置（按快照里的配置版本号取）；没有记录时用当前配置。"""
        revision = ctx.meta.get("runtime", {}).get("revision")
        if revision is None or revision == self.revision:
            return self.cfg
        return self.store.config_snapshot(revision) or self.cfg

    def stamp_config(self, ctx: PipelineContext) -> None:
        """任务从此按当前配置执行（接收、重新识别、重新整理时）。"""
        ctx.ns("runtime")["revision"] = self.revision

    async def refresh_metadata(self) -> int:
        """补跑元数据补全（如配置 TMDB 之前识别的任务），不重新调用 LLM；返回更新的任务数。

        由声明 ``needs_refresh(ctx)`` 的 after_parse Hook 决定哪些任务需要补跑。待审批任务整体
        采用新结果并重算置信度；已入库任务的片名、路径与去重键都已落地，只在片名不变时补海报。
        """
        refreshed = 0
        for state in (TaskState.PENDING_APPROVAL, TaskState.DONE):
            for _, ctx in self.store.iter_task_contexts(state):
                if await self._refresh_task(ctx, state):
                    refreshed += 1
                await asyncio.sleep(0)  # 已入库的任务可能很多，逐条让出事件循环，不拖住监听与投递
        return refreshed

    async def refresh_task(self, task_id: str) -> bool:
        """人工修正识别结果后为待审批任务补跑元数据补全：修正后的片名同样要经过 TMDB 等事实源核对。"""
        ctx = self.store.get_task(task_id)
        if not ctx or ctx.state != TaskState.PENDING_APPROVAL:
            return False
        return await self._refresh_task(ctx, TaskState.PENDING_APPROVAL)

    async def _refresh_task(self, ctx: PipelineContext, state: TaskState) -> bool:
        """ctx 是刚从库里读出的任务（带版本号）；期间任务被改过时放弃，返回 False。"""
        if not ctx.parsed:
            return False
        with self.scope(ctx):
            hooks = [hook for hook in self.reg.hooks_for("after_parse", self.cfg)
                     if hasattr(hook, "needs_refresh") and hook.needs_refresh(ctx)]
        if not hooks:
            return False
        fresh = copy.deepcopy(ctx)
        fresh.log("补跑元数据补全（未重新调用 LLM）")
        for hook in hooks:
            try:
                with self.scope(fresh):
                    await hook.run(fresh)
            except Exception as exc:  # 与识别阶段一样失败隔离
                log.warning("补跑 %s 失败：%s", self.reg.extension_name(hook), exc)
        if state == TaskState.PENDING_APPROVAL:
            confidence.apply(fresh)
            fresh.ns("library")["preview"] = self.display_target(self.target_preview(fresh))
            ctx = fresh
        else:
            if fresh.parsed.title == ctx.parsed.title:
                for key in ("poster_path", "backdrop_path"):
                    if fresh.parsed.raw_fields.get(key):
                        ctx.parsed.raw_fields[key] = fresh.parsed.raw_fields[key]
            ctx.meta, ctx.trail = fresh.meta, fresh.trail
        return self.store.refresh_snapshot(ctx)

    def dir_paths(self) -> dict[str, str]:
        """各目录别名在网盘中的路径（Worker 读取后记录）；目录 CID 已改过的记录不用。"""
        saved = self.store.state_get("kernel", "save_dir_paths", {}) or {}
        return {alias: item["path"] for alias, item in saved.items()
                if str(self.cfg["save_dirs"].get(alias)) == item.get("cid")}

    def display_target(self, label: str, *, paths: dict[str, str] | None = None) -> str:
        """把「别名/分类」换成网盘真实路径，如「剧集/国产剧集」→「/测试/剧集/国产剧集」；未知时原样返回。"""
        alias, _, rest = label.partition("/")
        root = (self.dir_paths() if paths is None else paths).get(alias)
        if not root:
            return label
        return f"{root.rstrip('/')}/{rest}" if rest else root

    def target_preview(self, ctx: PipelineContext) -> str:
        """不手动改目录时任务将存入的位置（已固定目录优先，否则按二级分类），供审批卡片与管理台展示。"""
        pinned = (ctx.meta.get("library") or {}).get("pinned")
        if pinned:
            return pinned
        with self.scope(ctx):
            for hook in self.reg.hooks_for("before_save", self.task_config(ctx)):
                if hasattr(hook, "preview"):
                    return hook.preview(ctx)
        return ctx.save_dir_alias or ctx.source_rule.get("save_to") or "默认"

    def rule_for(self, source: str) -> dict[str, Any]:
        merged = copy.deepcopy(self.cfg["defaults"])
        merged["forward"] = copy.deepcopy(self.cfg["forward"])
        if source == "manual":
            # 手动投递不受频道级关键词/结构化规则、仅处理订阅和自然语言偏好拦截
            merged["filters"] = {}
            merged["subscriptions_only"] = False
            merged["preferences"] = ""
            return merged
        rule = find_source(self.cfg["sources"], source)  # 一张卡片可以写多个来源，共用它的设置
        return merge_config(merged, rule) if rule else merged
