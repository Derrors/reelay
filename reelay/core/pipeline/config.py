"""管线配置管理、任务作用域、元数据补跑与目标目录路径展示。"""
from __future__ import annotations

import asyncio
import copy
import logging
import sys
from typing import Any

from .. import confidence, runtime
from ..config import config_revision, find_source, merge_config, normalize_config
from ..contracts import PipelineContext, TaskState

log = logging.getLogger("reelay.pipeline")


class _ConfigMixin:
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

    def apply_config(self, config: dict) -> None:
        cfg = normalize_config(config)
        self.reg.validate_config(cfg)
        self.cfg, self.save_dirs = cfg, cfg["save_dirs"]
        runtime.set_process_config(cfg)
        self.revision = config_revision(cfg)
        self.store.put_config_snapshot(self.revision, cfg)
        self.config_error = None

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
            loader = sys.modules[__package__].load_config
            cfg = loader(self.config_path)
            revision = config_revision(cfg)
            if revision == self.revision:
                self.config_error = None
                return False
            self.apply_config(cfg)
            return True
        except Exception as exc:  # noqa: BLE001 - 原因交给管理台显示，用户据此修改文件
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
            for row in self.store.list_by_state(state, 100_000):
                if await self._refresh_task(row["task_id"], state, row["updated_at"]):
                    refreshed += 1
                await asyncio.sleep(0)  # 已入库的任务可能很多，逐条让出事件循环，不拖住监听与投递
        return refreshed

    async def refresh_task(self, task_id: str) -> bool:
        """人工修正识别结果后为待审批任务补跑元数据补全：修正后的片名同样要经过 TMDB 等事实源核对。"""
        record = self.store.get_task_record(task_id)
        if not record or record["state"] != TaskState.PENDING_APPROVAL.value:
            return False
        return await self._refresh_task(task_id, TaskState.PENDING_APPROVAL, record["updated_at"])

    async def _refresh_task(self, task_id: str, state: TaskState, updated_at: float) -> bool:
        ctx = self.store.get_task(task_id)
        if not ctx or not ctx.parsed:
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
        return self.store.refresh_snapshot(ctx, updated_at=updated_at)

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
        """不手动改目录时任务将存入的位置（含二级分类），供审批卡片与管理台展示。"""
        with self.scope(ctx):
            for hook in self.reg.hooks_for("before_save", self.task_config(ctx)):
                if hasattr(hook, "preview"):
                    return hook.preview(ctx)
        return ctx.save_dir_alias or ctx.source_rule.get("save_to") or "默认"

    def rule_for(self, source: str) -> dict[str, Any]:
        merged = copy.deepcopy(self.cfg["defaults"])
        merged["forward"] = copy.deepcopy(self.cfg["forward"])
        rule = find_source(self.cfg["sources"], source)  # 一张卡片可以写多个来源，共用它的设置
        return merge_config(merged, rule) if rule else merged
