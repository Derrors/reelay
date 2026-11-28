"""总览：运行概况、连接状态、任务列表与任务详情。"""
from __future__ import annotations

import asyncio
import time
import logging
from typing import Any


from ... import __version__
from .. import secret_store, updates, upgrade
from ..contracts import PipelineContext, TaskState
from .base import ConflictError, NotFoundError, ServiceBase

log = logging.getLogger("reelay.service")


class OverviewMixin(ServiceBase):
    """运行概况与任务查询。"""

    async def update_status(self, *, force: bool = False) -> dict[str, Any]:
        """检查更新的结果（见 core/updates.py），附源码部署能否一键升级与升级进度（见 core/upgrade.py）；
        插件 update_check 关掉时不联网。"""
        self.pipeline.reload_config()
        cfg = self.pipeline.cfg
        steps = await asyncio.to_thread(upgrade.status, self.store, self.config_path.parent)
        if not self._update_check_enabled():
            return {**updates.cached(self.store), "enabled": False, "available": False, "upgrade": steps}
        with self.pipeline.scope(cfg):  # 代理设置随配置读取；作用域会带进工作线程
            result = await asyncio.to_thread(updates.check, self.store, force=force)
        return {**result, "enabled": True, "upgrade": steps}

    def _update_check_enabled(self) -> bool:
        return any(item.name == updates.NAME for item in self.pipeline.reg.listeners_for("on_daily", self.pipeline.cfg))

    async def start_upgrade(self) -> dict[str, Any]:
        """源码部署升级到已查到的最新正式版，在后台执行；Docker 部署与不满足条件时说明原因。"""
        self.pipeline.reload_config()
        if not self._update_check_enabled():
            raise ConflictError("版本更新检查已关闭")
        latest = updates.cached(self.store)
        if not latest["available"]:
            raise ConflictError("没有可升级的新版本")
        try:
            with self.pipeline.scope(self.pipeline.cfg):  # 读取 GitHub 的代理设置
                await asyncio.to_thread(upgrade.start, self.store, latest["latest"], data_dir=self.config_path.parent)
        except upgrade.UpgradeError as exc:
            raise ConflictError(str(exc)) from None
        return await self.update_status()

    def dashboard(self) -> dict[str, Any]:
        counts = self.store.counts_by_state()
        pending = counts.get(TaskState.PENDING_APPROVAL.value, 0) + counts.get(
            TaskState.NEED_MANUAL.value, 0
        )
        active = sum(counts.get(state.value, 0) for state in (
            TaskState.RECEIVED, TaskState.PARSED, TaskState.QUEUED,
            TaskState.SAVING, TaskState.STORED, TaskState.ORGANIZING,
        ))
        connections = self.connection_status()
        storage_key = self._default_storage_name()
        storage_conn = connections.get(storage_key) or connections.get("p115") or {}
        live_ready = connections["telegram"]["configured"] and bool(storage_conn.get("configured"))
        health = self.store.health_status()
        worker = health.get("worker", {})
        source = health.get("source", {})
        live_running = (worker.get("status") == "running" and not worker.get("stale", True)
                        and source.get("status") == "connected" and not source.get("stale", True))
        self.pipeline.reload_config()
        return {
            "counts": counts,
            "pending": pending,
            "active": active,
            "failed": counts.get(TaskState.FAILED.value, 0),
            "done": counts.get(TaskState.DONE.value, 0),
            "connections": connections,
            "runtime": health,
            "alerts": self.store.active_alerts(),
            "recent": self._recent(),
            "deliveries": self.store.delivery_counts(),
            "config_revision": self.pipeline.revision,
            "mode": "live" if live_running else ("not_running" if live_ready else "not_configured"),
            "version": __version__,
            "backdrop": self.store.latest_backdrop(),  # 管理台背景：最近入库作品的剧照
        }

    def _recent(self) -> dict[str, int]:
        return self.store.recent_counts(time.time() - 86400)

    def _default_storage_name(self) -> str:
        return str((self.pipeline.cfg.get("defaults") or {}).get("storage") or "p115")

    def _storage_connection(self, health: dict[str, Any]) -> tuple[str, dict[str, Any], str | None]:
        """返回默认存储的连接摘要：(connections 键, 基础字典, runtime_health 观察键)。"""
        name = self._default_storage_name()
        storage = self.pipeline.reg.providers.get("storage", {}).get(name)
        if storage is not None and hasattr(storage, "connection_info"):
            info = dict(storage.connection_info(health))
            observed = info.pop("health_key", None)
            return name, info, observed
        if name == "p115":
            return "p115", {"configured": self._p115_configured(), "label": "115 网盘"}, "p115_cookie"
        ready = bool(getattr(storage, "ready", lambda: True)()) if storage is not None else False
        label = getattr(storage, "display_name", None) or name
        return name, {"configured": ready, "label": str(label)}, f"{name}_auth"

    def connection_status(self) -> dict[str, dict[str, Any]]:
        health = self.store.health_status()
        storage_key, storage_entry, storage_health_key = self._storage_connection(health)
        connections: dict[str, dict[str, Any]] = {
            "telegram": {
                "configured": bool(secret_store.get("telegram_api_id") and secret_store.get("telegram_api_hash")),
                "label": "Telegram 监听",
            },
            "control_bot": {
                "configured": bool(secret_store.get("control_bot_token") and self.pipeline.cfg["telegram"]["owner_id"]),
                "label": "控制 Bot",
            },
            storage_key: storage_entry,
            "llm": {
                "configured": bool(secret_store.get("llm_api_key")),
                "label": "AI 解析",
            },
            "tmdb": {
                "configured": bool(secret_store.get("tmdb_api_key")),
                "label": "TMDB 元数据",
            },
        }
        observed_as = {"telegram": "source"}
        if storage_health_key:
            observed_as[storage_key] = storage_health_key
        for key, conn in connections.items():
            if "status" in conn:
                continue
            conn["status"] = "unverified" if conn["configured"] else "not_configured"
            observation = health.get(observed_as.get(key, key))
            if observation and observation.get("status") != "unknown":
                stale = observation["stale"]
                if observation.get("check_interval"):  # 定时探活：超过两个探活周期没有新结果才算过期
                    stale = time.time() - observation["updated_at"] > 2 * observation["check_interval"]
                elif observation.get("event_driven"):  # 只在真实调用时记录，显示最近一次结果
                    stale = False
                conn["status"] = "stale" if stale else observation.get("status", "unverified")
                conn["observed_at"] = observation["updated_at"]
                if observation.get("error"):
                    conn["error"] = observation["error"]
        return connections

    @staticmethod
    def _p115_configured() -> bool:
        """转存主链路依赖cookie；只有OAuth不能当成主流程就绪。"""
        from ..auth115 import get_store
        return get_store().has_cookie

    def list_tasks(self, **filters: Any) -> list[dict[str, Any]]:
        """state 可以是逗号分隔的多个状态，如 "received,queued,saving"。"""
        state_value = filters.pop("state", None)
        states = [TaskState(item.strip()) for item in str(state_value).split(",") if item.strip()] \
            if state_value else None
        return self.store.list_tasks(states=states, **filters)

    def explanation(self, task_id: str, state: str | None = None) -> dict | None:
        """失败解释扩展写下的原因与建议操作（见 plugins/failure_explainer/）；与任务当前状态不符的旧解释不返回。"""
        found = self.pipeline.query("task_explanation", task_id)
        return found if found and (state is None or found.get("state") == state) else None

    def _auto_target(self, ctx: PipelineContext | None, *, paths: dict[str, str] | None = None) -> dict[str, str | None]:
        """待审批任务不改目录时的去向：auto_dir 是「别名/分类」，auto_path 是网盘真实路径（未知时为 None）。"""
        if not ctx:
            return {"auto_dir": None, "auto_path": None}
        label = self.pipeline.target_preview(ctx)
        path = self.pipeline.display_target(label, paths=paths)
        return {"auto_dir": label, "auto_path": path if path != label else None}

    def get_task(self, task_id: str) -> dict[str, Any]:
        record = self.store.get_task_record(task_id)
        if not record:
            raise NotFoundError("任务不存在")
        ctx = self.store.get_task(task_id)
        record["actions"] = self.task_actions(ctx)
        record.update(self._auto_target(ctx if record["state"] == TaskState.PENDING_APPROVAL.value else None))
        if record["state"] in (TaskState.FAILED.value, TaskState.NEED_MANUAL.value):
            record["explanation"] = self.explanation(task_id, record["state"])
        return record
