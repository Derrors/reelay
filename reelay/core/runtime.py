"""运行时共享上下文。

Hook / EventListener 的 ``run(ctx)`` 签名里只有单条任务的 ctx，拿不到全局配置。
Pipeline 用 ContextVar 注入当前任务的配置和内核服务，协程和 to_thread 互相隔离；
作用域之外读到的是进程配置（``set_process_config``）。

扩展通过 ``services()`` 使用内核能力，而不是直接持有 Store：

- ``notify(text)``：给所有通知渠道发一条系统通知（经 Outbox 持久化投递）；
- ``state(name)``：按扩展名称隔离的持久化 KV；
- ``storage(name)`` / ``storage_for(ctx)``：存储 Provider（如读取分享、整理用的网盘接口，见 contracts.StorageProvider）；
- ``health_status()`` / ``heartbeat(component, ...)``：读组件状态、回报自己的状态（如存储凭证）；
- ``query(capability, ...)``：调用其他扩展声明的能力（``provides``），没有扩展提供或已关闭时返回 None；
- 只读数据：``subscriptions()``、``ignored_works()``、``stored_series()``、``task(task_id)``、
  ``task_record(task_id)``、``title_media_types()``、``titles_since(since)``、``recent_feedback(...)``；
- ``finish_subscription(id, record)``：标记订阅的一季已播完。
"""

from __future__ import annotations

import inspect
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from . import works

log = logging.getLogger("reelay.runtime")

# 进程当前的有效配置（Pipeline 设置）：不在任务作用域里的调用（如 Web 发起的 TMDB 查询）读系统配置用
_PROCESS: dict[str, Any] = {}
_SCOPED: ContextVar[dict[str, Any] | None] = ContextVar("reelay_config", default=None)
_SERVICES: ContextVar["Services | None"] = ContextVar("reelay_services", default=None)


class PluginState:
    """单个扩展的持久化状态；值必须可 JSON 序列化。"""

    def __init__(self, store, plugin: str) -> None:
        self._store, self._plugin = store, plugin

    def get(self, key: str, default: Any = None) -> Any:
        return self._store.state_get(self._plugin, key, default)

    def set(self, key: str, value: Any) -> None:
        self._store.state_set(self._plugin, key, value)

    def delete(self, key: str) -> None:
        self._store.state_delete(self._plugin, key)

    def items(self) -> dict[str, Any]:
        return self._store.state_items(self._plugin)


class Services:
    """内核暴露给扩展的能力集。``store`` 只供内核模块使用，扩展用下面的方法。"""

    def __init__(self, store, notify_targets, registry=None) -> None:
        self.store = store
        self._targets = notify_targets
        self._registry = registry
        self._known_series_cache: tuple[Any, Any, list[dict[str, Any]]] | None = None

    def data_dir(self) -> Path | None:
        """当前 Store 所在的数据目录（内存库返回 None，供扩展把大索引文件写在数据目录下）。"""
        db_path = getattr(self.store, "db_path", None)
        if not db_path or db_path == ":memory:":
            return None
        return Path(db_path).resolve().parent

    def notify(self, text: str, *, key: str = "plugin", html: bool = False, buttons: list | None = None) -> None:
        targets = self._targets()
        if targets:
            self.store.stage_notice(key, text, targets, html=html, buttons=buttons)

    def state(self, plugin: str) -> PluginState:
        return PluginState(self.store, plugin)

    def storage(self, name: str):
        """名为 name 的存储 Provider；没有注册时抛 KeyError。"""
        if self._registry is None:
            raise KeyError(f"未找到 provider storage/{name}")
        return self._registry.get_provider("storage", name)

    def storage_for(self, ctx):
        """这个任务使用的存储 Provider（见 ``storage_name``）；没有注册时抛 KeyError。"""
        return self.storage(storage_name(ctx))

    def health_status(self) -> dict[str, Any]:
        """各组件最近的心跳与调用结果（只读），如存储 Provider 的路由回报凭证状态时使用。"""
        return self.store.health_status()

    def heartbeat(self, component: str, **payload: Any) -> None:
        """写入组件心跳（管理台检片台的「运行状态与连接」读取）；内容不变时最多 10 秒写一次库。"""
        self.store.heartbeat(component, **payload)

    def query(self, capability: str, *args: Any, **kwargs: Any) -> Any:
        """调用某个已启用的扩展声明的能力（``provides = {能力名: 方法名}``）；没有扩展提供时返回 None。"""
        method = self._registry.capability(capability, get_config()) if self._registry is not None else None
        return method(*args, **kwargs) if method else None

    def query_all(self, capability: str, *args: Any, **kwargs: Any) -> list[Any]:
        """调用所有已启用的扩展声明的同一能力（单个扩展失败会被隔离并记日志）。"""
        if self._registry is None:
            return []
        results: list[Any] = []
        for method in self._registry.capabilities(capability, get_config()):
            try:
                value = method(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 外部扩展失败隔离
                log.warning("调用扩展能力 %s 失败（已隔离）：%s", capability, exc)
                continue
            if value is not None:
                results.append(value)
        return results

    def external_libraries(self) -> list[dict[str, Any]]:
        """所有已启用的外部影视库插件返回的只读库存快照。"""
        if self.store is None:
            return []
        return [snap for snap in self.query_all("external_library") if isinstance(snap, dict)]

    def external_library_view(self) -> dict[str, Any]:
        """单次原子读取全部已启用外部影视库快照，同时产出电影、剧集与可用性判定，杜绝跨代次拼装。"""
        snaps = self.external_libraries()
        movies: list[tuple[dict[str, Any], dict[str, Any]]] = []
        series: list[dict[str, Any]] = []
        movie_unavailable = False
        episode_unavailable = False
        for snap in snaps:
            policy = snap.get("policy") or {}
            if snap.get("unavailable"):
                if policy.get("movie_policy", "skip_same_or_lower") != "off":
                    movie_unavailable = True
                if bool(policy.get("dedup_episodes", True)):
                    episode_unavailable = True
            if policy.get("movie_policy", "skip_same_or_lower") != "off":
                for entry in snap.get("movies") or ():
                    movies.append((entry, policy))
            if policy.get("dedup_episodes", True):
                allow_upgrade = bool(policy.get("upgrade_better_quality", False))
                for entry in snap.get("series") or ():
                    series.append({**entry, "upgrade_better_quality": allow_upgrade})
        return {
            "snaps": snaps,
            "movies": movies,
            "series": series,
            "movie_unavailable": movie_unavailable,
            "episode_unavailable": episode_unavailable,
        }

    def external_series(self) -> list[dict[str, Any]]:
        """外部影视库中参与剧集去重与订阅进度的（作品, 季）列表（每条附带其所属扩展的洗版策略）。"""
        return self.external_library_view()["series"]

    async def refresh_external_libraries(self, *, token: str | None = None) -> bool:
        """显式触发所有已启用外部影视库的同步刷新，返回是否全部成功且未降级为保留旧快照。"""
        if self._registry is None:
            return True
        all_fresh = True
        for method in self._registry.capabilities("external_library_refresh", get_config()):
            try:
                params = inspect.signature(method).parameters
                res = method(token=token) if "token" in params else method()
                if inspect.isawaitable(res):
                    res = await res
                if res is False:
                    all_fresh = False
            except Exception as exc:  # noqa: BLE001 - 外部扩展失败隔离，但标记本轮外部库存不可信
                log.warning("刷新外部影视库失败（已隔离）：%s", exc)
                all_fresh = False
        return all_fresh

    def external_libraries_unavailable(self, *, for_movie: bool = False, for_episode: bool = False) -> bool:
        """是否存在已启用且参与当前去重策略的外部影视库尚未就绪/对应配置代次不可用。"""
        for snap in self.external_libraries():
            if not snap.get("unavailable"):
                continue
            policy = snap.get("policy") or {}
            if for_movie and policy.get("movie_policy", "skip_same_or_lower") != "off":
                return True
            if for_episode and bool(policy.get("dedup_episodes", True)):
                return True
        return False

    def active_task_configs(self) -> list[dict[str, Any]]:
        """所有尚未终结的任务引用的配置快照，供外部库 GC 保留对应索引代次。"""
        if self.store is None or not hasattr(self.store, "active_task_configs"):
            return []
        return self.store.active_task_configs()

    def active_config_seq(self) -> int:
        """当前存储中最新权威配置的递增序号（供跨进程异步请求防过时回调误取消）。"""
        if self.store is None or not hasattr(self.store, "active_config_state"):
            return 0
        state = self.store.active_config_state()
        return int(state.get("seq") or 0) if isinstance(state, dict) else 0

    def known_series(
        self,
        *,
        complete_only: bool = False,
        _snaps: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """合并后的已知剧集库存（Reelay 自身入库 ∪ 外部影视库），只读且带进程内缓存。

        ``complete_only=True`` 时仅合并完整且可用的外部库快照（供每日订阅完结判定使用，避免读取到降级/不完整代次）。
        传入 ``_snaps`` 时复用调用方同一次采集的外部库快照，避免同次决策/核验跨代次拼装。
        """
        if self.store is None:
            return []
        internal = self.store.stored_series()
        raw_snaps = self.external_libraries() if _snaps is None else _snaps
        snaps = [
            snap for snap in raw_snaps
            if (snap.get("policy") or {}).get("dedup_episodes", True)
            and (not complete_only or (not snap.get("unavailable") and snap.get("complete", True) is True))
        ]
        if not snaps:
            return [{**entry, "episodes": frozenset(entry["episodes"])} for entry in internal]
        ext_sig = (
            complete_only,
            tuple(
                (snap.get("plugin"), snap.get("version"), bool((snap.get("policy") or {}).get("upgrade_better_quality", False)))
                for snap in snaps
            ),
        )
        cached = self._known_series_cache
        if not complete_only and cached is not None and cached[0] is internal and cached[1] == ext_sig:
            return cached[2]
        external = [
            {**entry, "upgrade_better_quality": bool((snap.get("policy") or {}).get("upgrade_better_quality", False))}
            for snap in snaps for entry in (snap.get("series") or ())
        ]
        merged = works.merge_series(internal, external)
        frozen = [{**entry, "episodes": frozenset(entry["episodes"])} for entry in merged]
        if not complete_only:
            self._known_series_cache = (internal, ext_sig, frozen)
        return frozen

    def external_movies(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """外部影视库电影清单与对应策略：``[(movie_entry, policy), ...]``。"""
        out: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for snap in self.external_libraries():
            policy = snap.get("policy") or {}
            for item in snap.get("movies") or ():
                out.append((item, policy))
        return out

    def external_library_groups(self) -> list[dict[str, Any]]:
        """外部影视库中开启了「合并展示到媒体库」的作品分组列表。"""
        out: list[dict[str, Any]] = []
        for snap in self.external_libraries():
            policy = snap.get("policy") or {}
            if not policy.get("merge_into_library", True):
                continue
            out.extend(snap.get("groups") or ())
        return out

    def external_artwork(self, token: str) -> tuple[Path, tuple[str, ...], str] | None:
        """通过扩展提供的 ``external_artwork`` 能力按白名单 token 解析 ``(可信根路径, 相对路径段, 固定 MIME)``。"""
        for found in self.query_all("external_artwork", token):
            if (
                isinstance(found, tuple)
                and len(found) == 3
                and isinstance(found[0], Path)
                and isinstance(found[1], tuple)
                and isinstance(found[2], str)
            ):
                return found
        return None

    def subscriptions(self) -> list[dict[str, Any]]:
        return self.store.subscriptions()

    def finish_subscription(self, subscription_id: int, record: dict[str, Any] | None) -> bool:
        return self.store.set_subscription_finished(subscription_id, record)

    def ignored_works(self) -> list[dict[str, Any]]:
        return self.store.ignored_works()

    def stored_series(self) -> list[dict[str, Any]]:
        """按（作品, 季）汇总的已入库集：[{work, name, season, episodes}]；某部作品某一季用 works.episodes 查。"""
        # Store 对这份汇总做了缓存并共享给内部调用方；给插件的是副本，插件改动不会影响其他人
        return [{**entry, "episodes": set(entry["episodes"])} for entry in self.store.stored_series()]

    def stored_episode_task_ids(self, work: dict[str, Any]) -> list[str]:
        """这部作品在内核 dedup 中已有记录的 task_id 列表（用于洗版审批绑定基线）。"""
        return self.store.stored_episode_task_ids(work) if self.store is not None else []

    def save_task(self, ctx) -> None:
        """持久化任务快照（供有中途检查点需求的 Hook 使用，避免直接访问内部 store）。"""
        self.store.save_task(ctx)

    def save_dir_paths(self) -> dict[str, dict[str, Any]]:
        """各保存目录别名在网盘中的路径缓存（Worker 定期更新）。"""
        return self.store.state_get("kernel", "save_dir_paths", {}) or {}

    def task(self, task_id: str):
        return self.store.get_task(task_id)

    def task_record(self, task_id: str) -> dict[str, Any] | None:
        return self.store.get_task_record(task_id)

    def title_media_types(self) -> dict[str, str]:
        return dict(self.store.title_media_types())  # 缓存结果共享，给扩展一份副本

    def titles_since(self, since: float) -> list[dict[str, Any]]:
        return self.store.titles_since(since)

    def recent_feedback(self, *, source: str | None, kinds: tuple[str, ...], limit: int,
                        exclude_task: str | None = None) -> list[dict[str, Any]]:
        return self.store.recent_feedback(source=source, kinds=kinds, limit=limit, exclude_task=exclude_task)


@contextmanager
def scope(cfg: dict[str, Any], services: Services | None = None):
    """配置属于当前协程/应用；to_thread 也会继承它。"""
    token = _SCOPED.set(cfg)
    service_token = _SERVICES.set(services) if services is not None else None
    try:
        yield
    finally:
        if service_token is not None:
            _SERVICES.reset(service_token)
        _SCOPED.reset(token)


def services() -> Services:
    current = _SERVICES.get()
    if current is None:
        raise RuntimeError("当前不在 Pipeline 作用域内，无法使用内核服务")
    return current


def observe(component: str, status: str, error: str = "") -> None:
    """记录一次真实调用的结果（如 LLM、TMDB），管理台「运行状态与连接」显示最近一次结果。

    这类观察只在实际调用时产生，不会因为一段时间没有调用而过期；不在管线作用域内时忽略。
    """
    current = _SERVICES.get()
    if current is not None:
        current.store.heartbeat(component, status=status, error=error, event_driven=True)


def storage_name(ctx, cfg: dict[str, Any] | None = None) -> str:
    """任务使用的存储 Provider 名：已绑定的（转存检查点里记下的）优先，其次来源规则，最后默认存储。

    cfg 省略时用当前作用域的配置。内核、Worker 与扩展都按这一条规则取，不各自写默认值。
    """
    bound = (ctx.meta.get("storage") or {}).get("provider") if ctx is not None else None
    if bound:
        return str(bound)
    rule = ctx.source_rule.get("storage") if ctx is not None else None
    if rule:
        return str(rule)
    return str(((get_config() if cfg is None else cfg).get("defaults") or {}).get("storage") or "")


def set_process_config(cfg: dict[str, Any]) -> None:
    global _PROCESS
    _PROCESS = cfg or {}


def get_config() -> dict[str, Any]:
    scoped = _SCOPED.get()
    if scoped is not None:
        return scoped
    return _PROCESS


def plugin_config(name: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """插件自己的设置 ``plugins.<name>``（不含 enabled）；cfg 省略时用当前作用域的配置。"""
    section = ((get_config() if cfg is None else cfg).get("plugins") or {}).get(name) or {}
    return {key: value for key, value in section.items() if key != "enabled"} if isinstance(section, dict) else {}


def get(path: str, default: Any = None) -> Any:
    """点路径取配置，如 get('plugins.organizer.naming.tv')。"""
    cur: Any = get_config()
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur
