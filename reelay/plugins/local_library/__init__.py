"""本地影视库索引 —— 扫描本地视频文件与 STRM + NFO，向内核提供外部影视库库存。

- 默认关闭（需先配置目录并在 Docker 中只读挂载）；
- 通过 ``provides`` 向内核声明四项通用能力：
  - ``external_library``：按当前配置指纹提供标准化剧集/电影库存、媒体库展示分组与去重策略；
  - ``external_library_refresh``：供每日缺集追更巡检在判断完结前显式触发同步刷新，并返回库存完整性；
  - ``external_artwork``：按安全白名单 token 返回 ``(可信根路径, 相对路径段, 固定 MIME)``；
  - ``periodic_tick``：由 Worker 后台按配置间隔增量扫描，并承接 Web 端发起的扫描请求。
- 发布采用代次命名不可变文件（``local_library_gens/index.<ver>.json``、``cache.<ver>.json``），
  写入后同步文件与目录项（``fsync``），再原子切换 SQLite ``meta``（按 ``config_fp`` 索引完整代次并保留在途任务引用）；
- 同一进程内使用单线程执行器 + single-flight 合并在途扫描，且对超时取消后在退避期完成的扫描按 token 复用结果；
- Worker 在线（心跳为 ``health.WORKER_STATUS_RUNNING``）时由 Worker 统一作为扫描写入者，
  请求按 ``config_fp`` 隔离排队、保留独立 ``inflight`` 槽位（崩溃重启不丢 ``force``）并记录按序号的独立终态。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import errno
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ...core import filelock, health, runtime
from ...core.contracts import PipelineContext
from ...core.registry import register
from . import scanner, settings

log = logging.getLogger("reelay.plugin.local_library")

NAME = "local_library"
INDEX_FILE = "local_library_index.json"
CACHE_FILE = "local_library_cache.json"
GEN_DIR = "local_library_gens"
LOCK_FILE = "local_library.scan.lock"
REQ_LOCK_FILE = "local_library.req.lock"
MAX_KEEP_FPS = 4
MAX_REQ_HISTORY = 24
CANCELLED_REUSE_TTL_SEC = 3600.0
MIN_ERROR_BACKOFF_SEC = 120.0
WORKER_ALIVE_SEC = 60.0  # Worker 心跳在此窗口内视为在线（Docker 双进程下由 Worker 统一执行正式扫描）


_DIR_FSYNC_UNSUPPORTED = frozenset({
    errno.EINVAL,
    errno.ENOSYS,
    errno.EOPNOTSUPP,
    getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
})


def _fsync_dir(dir_path: Path) -> None:
    """同步目录项到磁盘（用于原子 rename 后的崩溃一致性保障）。

    仅在底层文件系统/平台明确不支持目录 fsync（EINVAL/ENOSYS/EOPNOTSUPP/ENOTSUP）时容忍降级；
    真实持久化错误（如 EIO / ENOSPC / EROFS 等）必须向上传播，绝不伪报代次发布成功。
    """
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(dir_path, flags)
    except OSError as exc:
        if exc.errno in _DIR_FSYNC_UNSUPPORTED:
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _DIR_FSYNC_UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    created_dir = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        replaced = True
        _fsync_dir(path.parent)
        if created_dir:
            _fsync_dir(path.parent.parent)
    except Exception:
        if replaced:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        raise
    finally:
        tmp.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _index_gen_path(data_dir: Path, version: str) -> Path:
    return data_dir / GEN_DIR / f"index.{version}.json"


def _cache_gen_path(data_dir: Path, version: str) -> Path:
    return data_dir / GEN_DIR / f"cache.{version}.json"


def _config_fingerprint(cfg: dict[str, Any]) -> str:
    relevant = {
        "roots": cfg.get("roots") or [],
        "include_strm": cfg.get("include_strm", True),
        "include_video": cfg.get("include_video", True),
        "exclude_dirs": cfg.get("exclude_dirs") or [],
    }
    return hashlib.sha256(json.dumps(relevant, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _worker_alive(services) -> bool:
    """检查主进程 Worker 是否有新鲜心跳（使用与 Worker/Health 一致的状态常量）。"""
    try:
        worker = (services.health_status() or {}).get("worker") or {}
    except Exception:  # noqa: BLE001
        return False
    updated_at = worker.get("updated_at") or 0.0
    status = worker.get("status")
    return status == health.WORKER_STATUS_RUNNING and (time.time() - float(updated_at)) <= WORKER_ALIVE_SEC


@register(kind="event", event="on_daily")
class LocalLibraryPlugin:
    name = NAME
    default_enabled = False
    event = "on_daily"
    ui_label = "本地影视库索引"
    ui_description = (
        "读取本地已整理影视库（支持视频文件、.strm 与 Emby/MP 刮削的 NFO），"
        "让去重过滤、合集剔除、追剧订阅进度、收件箱建议与媒体库问答都能看到完整影视库存。"
    )
    ui_config_type = "local_library"
    ui_actions = ("status", "scan", "test_root")
    provides = {
        "external_library": "snapshot",
        "external_library_refresh": "refresh_for_check",
        "external_artwork": "artwork_path",
        "periodic_tick": "tick",
        "on_config_changed": "on_config_changed",
    }

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._inflight_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-lib-scan")
        self._inflight: tuple[str, str, bool, concurrent.futures.Future[dict[str, Any]]] | None = None
        # 记录因调用方 wait_for 超时/取消而留下的在途扫描：退避期内完成后，同 token 重试可直接复用结果
        self._cancelled_scans: dict[tuple[str, str, str], tuple[float, concurrent.futures.Future[dict[str, Any]]]] = {}
        self._scanning = False
        self._instance_id = uuid.uuid4().hex[:12]
        self._loaded_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._next_tick_at: float = 0.0

    # ------------------------------------------------------------------ #
    # 持久化、不可变代次发布与按 config_fp 隔离读取
    # ------------------------------------------------------------------ #
    @staticmethod
    def _scope_id(services) -> str:
        data_dir = services.data_dir()
        return str(data_dir) if data_dir is not None else f"mem:{id(services.store)}"

    @contextlib.contextmanager
    def _req_lock_cm(self, services):
        data_dir = services.data_dir()
        with self._req_lock:
            cm = filelock.exclusive(str(data_dir / REQ_LOCK_FILE)) if data_dir is not None else contextlib.nullcontext()
            with cm:
                yield

    def _read_index_gen(self, services, data_dir: Path | None, version: str) -> dict[str, Any] | None:
        if data_dir is not None:
            raw = _read_json(_index_gen_path(data_dir, version))
            if raw is not None:
                return raw
            return _read_json(data_dir / INDEX_FILE)
        state = services.state(self.name)
        raw = state.get(f"index:{version}")
        if raw is not None:
            return raw
        return state.get("index")

    def _read_cache_gen(self, services, data_dir: Path | None, version: str) -> dict[str, Any] | None:
        if data_dir is not None:
            raw = _read_json(_cache_gen_path(data_dir, version))
            if raw is not None:
                return raw
            return _read_json(data_dir / CACHE_FILE)
        state = services.state(self.name)
        raw = state.get(f"cache:{version}")
        if raw is not None:
            return raw
        return state.get("cache")

    def _active_pinned_fps(self, services, current_fp: str) -> tuple[set[str], bool]:
        """收集当前配置以及所有尚未终结任务所依赖的 local_library 配置指纹；读取异常时返回 ``ok=False`` 跳过本轮 GC。"""
        pinned = {current_fp}
        try:
            task_cfgs = services.active_task_configs()
        except Exception as exc:  # noqa: BLE001
            log.warning("读取在途任务配置引用失败，本轮跳过旧代次回收以防误删：%s", exc)
            return pinned, False
        for task_cfg in task_cfgs:
            pl_sec = (task_cfg.get("plugins") or {}).get(self.name)
            if isinstance(pl_sec, dict) and pl_sec.get("enabled") is True:
                merged = {**settings.DEFAULTS, **{k: v for k, v in pl_sec.items() if k != "enabled"}}
                if merged.get("roots"):
                    pinned.add(_config_fingerprint(merged))
        return pinned, True

    def _gc_old_generations(self, services, data_dir: Path | None, keep_versions: set[str]) -> None:
        if data_dir is not None:
            gen_dir = data_dir / GEN_DIR
            if not gen_dir.is_dir():
                return
            try:
                for entry in gen_dir.iterdir():
                    name = entry.name
                    if name.startswith("index.") and name.endswith(".json"):
                        ver = name[len("index."):-len(".json")]
                    elif name.startswith("cache.") and name.endswith(".json"):
                        ver = name[len("cache."):-len(".json")]
                    else:
                        continue
                    if ver not in keep_versions:
                        with contextlib.suppress(OSError):
                            entry.unlink(missing_ok=True)
            except OSError:
                return
            return
        state = services.state(self.name)
        for key in list(state.items()):
            if key.startswith("index:"):
                ver = key[len("index:"):]
            elif key.startswith("cache:"):
                ver = key[len("cache:"):]
            else:
                continue
            if ver not in keep_versions:
                state.delete(key)

    def _load_index(self, services, cfg_fp: str) -> dict[str, Any] | None:
        """按配置指纹读取匹配代次的完整索引；若当前配置尚未产生对应代次则返回 None，绝不借用其他根目录库存。"""
        state = services.state(self.name)
        data_dir = services.data_dir()
        for _attempt in range(2):
            meta = state.get("meta")
            if not isinstance(meta, dict):
                return None
            by_fp = meta.get("by_fp")
            entry = by_fp.get(cfg_fp) if isinstance(by_fp, dict) else None
            if isinstance(entry, dict) and entry.get("version"):
                version = str(entry["version"])
            elif meta.get("config_fp") == cfg_fp and meta.get("version"):
                version = str(meta["version"])
            else:
                return None

            scope_key = (self._scope_id(services), version)
            with self._lock:
                cached = self._loaded_cache.get(scope_key)
                if cached is not None:
                    return cached

            raw = self._read_index_gen(services, data_dir, version)
            if not isinstance(raw, dict) or str(raw.get("version") or "") != version:
                continue
            hydrated = self._hydrate(raw)
            with self._lock:
                self._loaded_cache[scope_key] = hydrated
                while len(self._loaded_cache) > MAX_KEEP_FPS + 8:
                    self._loaded_cache.pop(next(iter(self._loaded_cache)))
            return hydrated
        return None

    @staticmethod
    def _hydrate(raw: dict[str, Any]) -> dict[str, Any]:
        series = [
            {**entry, "episodes": frozenset(int(e) for e in entry.get("episodes") or ())}
            for entry in (raw.get("series") or ())
        ]
        return {
            "version": str(raw.get("version") or ""),
            "scanned_at": float(raw.get("scanned_at") or 0.0),
            "series": series,
            "movies": list(raw.get("movies") or ()),
            "groups": list(raw.get("groups") or ()),
            "artwork": dict(raw.get("artwork") or {}),
            "stats": dict(raw.get("stats") or {}),
        }

    # ------------------------------------------------------------------ #
    # 按 config_fp 隔离的扫描请求队列（独立 inflight 槽位 + 按序号终态历史）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _read_queue(state) -> dict[str, Any]:
        raw = state.get("scan_queue")
        if isinstance(raw, dict) and isinstance(raw.get("pending"), dict) and isinstance(raw.get("history"), dict):
            return {
                "next_seq": max(1, int(raw.get("next_seq") or 1)),
                "pending": dict(raw["pending"]),
                "inflight": dict(raw["inflight"]) if isinstance(raw.get("inflight"), dict) else None,
                "history": dict(raw["history"]),
            }
        # 兼容旧版 meta.handled_seq 起点
        meta = state.get("meta") or {}
        start_seq = int(meta.get("handled_seq") or 0) + 1
        return {"next_seq": max(1, start_seq), "pending": {}, "inflight": None, "history": {}}

    @staticmethod
    def _write_queue(state, queue: dict[str, Any]) -> None:
        # 裁剪历史终态记录，避免 state 无限增长
        hist = queue.get("history") or {}
        if len(hist) > MAX_REQ_HISTORY:
            keep_keys = sorted(hist, key=lambda k: int((hist[k] or {}).get("seq") or 0), reverse=True)[:MAX_REQ_HISTORY]
            queue["history"] = {k: hist[k] for k in keep_keys}
        state.set("scan_queue", queue)

    @staticmethod
    def _supersede_pending_locked(
        q: dict[str, Any],
        *,
        active_fp: str,
        before_seq: int | None = None,
        before_at: float | None = None,
        max_config_seq: int | None = None,
    ) -> bool:
        """将已被新配置永久取代的旧配置待处理请求标记为 superseded 并移出 pending，防止残留或回切配置时误补跑。"""
        changed = False
        now = time.time()
        for other_fp, item in list((q.get("pending") or {}).items()):
            if other_fp == active_fp or not isinstance(item, dict):
                continue
            seqs = sorted({int(s) for s in (item.get("seqs") or ([item["seq"]] if item.get("seq") else [])) if s})
            item_at = float(item.get("at") or 0.0)
            item_cfg_seq = int(item.get("config_seq") or 0)
            if before_seq is not None and seqs and max(seqs) >= before_seq:
                continue
            if before_at is not None and item_at > before_at:
                continue
            if max_config_seq is not None and max_config_seq > 0 and item_cfg_seq > max_config_seq:
                continue
            q["pending"].pop(other_fp, None)
            for s in seqs:
                q["history"][str(s)] = {
                    "seq": s,
                    "config_fp": other_fp,
                    "status": "superseded",
                    "error": "扫描目录或配置已变更，该扫描请求已取消",
                    "version": None,
                    "stats": None,
                    "finished_at": now,
                }
            changed = True
        return changed

    def on_config_changed(self, full_cfg: dict[str, Any], *, config_seq: int | None = None) -> None:
        """权威配置切换/保存后立即终止已被取代的旧配置待执行扫描请求（即使新配置未再次点击扫描或已关闭插件）。
        若存储中已存在更新的配置序号，则忽略过时回调，绝不误取消新配置请求。"""
        services = runtime.services()
        latest_seq = services.active_config_seq() if hasattr(services, "active_config_seq") else 0
        if config_seq is not None and latest_seq > 0 and config_seq < latest_seq:
            return
        eff_seq = config_seq if (config_seq is not None and config_seq > 0) else (latest_seq if latest_seq > 0 else None)
        pl_sec = (full_cfg.get("plugins") or {}).get(self.name)
        if isinstance(pl_sec, dict) and pl_sec.get("enabled") is True:
            merged = {**settings.DEFAULTS, **{k: v for k, v in pl_sec.items() if k != "enabled"}}
            active_fp = _config_fingerprint(merged) if merged.get("roots") else ""
        else:
            active_fp = ""
        state = services.state(self.name)
        with self._req_lock_cm(services):
            q = self._read_queue(state)
            changed = self._supersede_pending_locked(q, active_fp=active_fp, max_config_seq=eff_seq)
            inflight = q.get("inflight")
            if isinstance(inflight, dict):
                inf_fp = str(inflight.get("config_fp") or "")
                inf_cfg_seq = int(inflight.get("config_seq") or 0)
                if inf_fp != active_fp and not (eff_seq is not None and inf_cfg_seq > eff_seq):
                    inf_seqs = [int(s) for s in (inflight.get("seqs") or ()) if s]
                    now = time.time()
                    for s in inf_seqs:
                        q["history"][str(s)] = {
                            "seq": s,
                            "config_fp": inf_fp,
                            "status": "superseded",
                            "error": "扫描目录或配置已变更，该扫描请求已取消",
                            "version": None,
                            "stats": None,
                            "finished_at": now,
                        }
                    if inflight.get("claimed_by") != self._instance_id:
                        q["inflight"] = None
                    changed = True
            if changed:
                self._write_queue(state, q)

    def _enqueue_scan_request(self, services, *, cfg_fp: str, force: bool) -> dict[str, Any]:
        state = services.state(self.name)
        cfg_seq = services.active_config_seq() if hasattr(services, "active_config_seq") else 0
        with self._req_lock_cm(services):
            q = self._read_queue(state)
            existing = q["pending"].get(cfg_fp)
            # 仅合并同一 config_fp 且尚未被 Worker 认领的请求，并保留更强的 force；绝不覆盖 inflight 槽位
            if isinstance(existing, dict):
                updated = {
                    **existing,
                    "force": bool(existing.get("force", False)) or force,
                    "config_seq": max(int(existing.get("config_seq") or 0), cfg_seq),
                    "at": time.time(),
                }
                q["pending"][cfg_fp] = updated
                self._supersede_pending_locked(
                    q, active_fp=cfg_fp, before_seq=int(updated.get("seq") or 0),
                    max_config_seq=cfg_seq if cfg_seq > 0 else None,
                )
                self._write_queue(state, q)
                return updated
            seq = int(q["next_seq"])
            q["next_seq"] = seq + 1
            created = {
                "seq": seq,
                "seqs": [seq],
                "id": str(seq),
                "config_fp": cfg_fp,
                "config_seq": cfg_seq,
                "force": force,
                "at": time.time(),
            }
            q["pending"][cfg_fp] = created
            # 当前已保存配置发起扫描时，比它更早的旧配置 pending 请求已被永久取代
            self._supersede_pending_locked(
                q, active_fp=cfg_fp, before_seq=seq,
                max_config_seq=cfg_seq if cfg_seq > 0 else None,
            )
            self._write_queue(state, q)
            return created

    def _claim_scan_request(self, services, *, cfg_fp: str) -> tuple[list[int], bool] | None:
        """只认领与当前 Worker 配置指纹 cfg_fp 一致的待执行请求；崩溃重启后回收孤儿 inflight 并继承其 force。"""
        state = services.state(self.name)
        with self._req_lock_cm(services):
            q = self._read_queue(state)
            inflight = q.get("inflight")
            dirty = False

            if isinstance(inflight, dict):
                if inflight.get("claimed_by") == self._instance_id:
                    return None  # 本进程仍在执行
                # 另一个已退出 Worker 留下的孤儿 inflight：同配置回收并保留 force；
                # 仅当当前 cfg_fp 确实有更新的显式待处理请求（max(pend_seqs) > max(inf_seqs)）时才将其标为 superseded，
                # 避免尚未热重载新配置的旧 Worker 误取消新配置的孤儿请求。
                inf_fp = str(inflight.get("config_fp") or "")
                inf_seqs = [int(s) for s in (inflight.get("seqs") or ()) if s]
                inf_force = bool(inflight.get("force", False))
                if inf_fp == cfg_fp:
                    pend = q["pending"].pop(cfg_fp, None)
                    pend_seqs = [int(s) for s in (pend.get("seqs") or ([pend["seq"]] if pend else [])) if s] if isinstance(pend, dict) else []
                    seqs = sorted(set(inf_seqs) | set(pend_seqs))
                    force = inf_force or bool((pend or {}).get("force", False))
                    cfg_seq = max(int(inflight.get("config_seq") or 0), int((pend or {}).get("config_seq") or 0))
                    q["inflight"] = {
                        "seqs": seqs,
                        "config_fp": cfg_fp,
                        "config_seq": cfg_seq,
                        "force": force,
                        "claimed_by": self._instance_id,
                        "claimed_at": time.time(),
                    }
                    self._write_queue(state, q)
                    return seqs, force
                cur_pend = q["pending"].get(cfg_fp)
                cur_pend_seqs = (
                    [int(s) for s in (cur_pend.get("seqs") or ([cur_pend["seq"]] if cur_pend else [])) if s]
                    if isinstance(cur_pend, dict) else []
                )
                if cur_pend_seqs and (not inf_seqs or max(cur_pend_seqs) > max(inf_seqs)):
                    if inf_fp and inf_seqs:
                        now = time.time()
                        for s in inf_seqs:
                            q["history"][str(s)] = {
                                "seq": s,
                                "config_fp": inf_fp,
                                "status": "superseded",
                                "error": "扫描目录或配置已变更，该扫描请求已取消",
                                "version": None,
                                "stats": None,
                                "finished_at": now,
                            }
                    q["inflight"] = None
                    dirty = True
                else:
                    return None

            pend = q["pending"].pop(cfg_fp, None)
            if not isinstance(pend, dict):
                if dirty:
                    self._write_queue(state, q)
                return None
            seqs = sorted({int(s) for s in (pend.get("seqs") or [pend["seq"]]) if s})
            force = bool(pend.get("force", False))
            q["inflight"] = {
                "seqs": seqs,
                "config_fp": cfg_fp,
                "config_seq": int(pend.get("config_seq") or 0),
                "force": force,
                "claimed_by": self._instance_id,
                "claimed_at": time.time(),
            }
            self._write_queue(state, q)
            return seqs, force

    def _record_request_outcomes_locked(
        self,
        state,
        *,
        seqs: list[int],
        cfg_fp: str,
        status: str,
        error: str,
        version: str | None,
        stats: dict[str, Any] | None,
    ) -> None:
        q = self._read_queue(state)
        inflight = q.get("inflight")
        if (
            isinstance(inflight, dict)
            and inflight.get("claimed_by") == self._instance_id
            and inflight.get("config_fp") == cfg_fp
        ):
            q["inflight"] = None
        finished_at = time.time()
        for s in seqs:
            existing_hist = q["history"].get(str(s))
            if isinstance(existing_hist, dict) and existing_hist.get("status") == "superseded":
                continue
            q["history"][str(s)] = {
                "seq": int(s),
                "config_fp": cfg_fp,
                "status": status,
                "error": error,
                "version": version,
                "stats": stats,
                "finished_at": finished_at,
            }
        self._write_queue(state, q)

    def _save_scan(
        self,
        services,
        index: dict[str, Any],
        next_cache: dict[str, Any],
        cfg_fp: str,
        *,
        handled_seqs: list[int] | None = None,
    ) -> dict[str, Any]:
        """先写并 fsync 不可变代次文件与目录项，全部成功后再原子提交 SQLite meta；中途任一写入失败均不破坏旧代。"""
        state = services.state(self.name)
        data_dir = services.data_dir()
        ver = str(index["version"])

        if data_dir is not None:
            idx_path = _index_gen_path(data_dir, ver)
            cache_path = _cache_gen_path(data_dir, ver)
            _atomic_write_json(idx_path, index)
            try:
                _atomic_write_json(cache_path, next_cache)
            except Exception:
                with contextlib.suppress(OSError):
                    idx_path.unlink(missing_ok=True)
                raise
        else:
            state.set(f"index:{ver}", index)
            try:
                state.set(f"cache:{ver}", next_cache)
            except Exception:
                state.delete(f"index:{ver}")
                raise

        pinned_fps, pinned_ok = self._active_pinned_fps(services, cfg_fp)
        with self._req_lock_cm(services):
            prev_meta = state.get("meta") or {}
            by_fp = dict(prev_meta.get("by_fp") or {}) if isinstance(prev_meta.get("by_fp"), dict) else {}
            by_fp[cfg_fp] = {
                "version": ver,
                "scanned_at": index["scanned_at"],
                "stats": index["stats"],
            }
            if pinned_ok:
                non_pinned = [fp for fp in by_fp if fp not in pinned_fps]
                if len(non_pinned) > MAX_KEEP_FPS:
                    keep_non_pinned = set(sorted(
                        non_pinned,
                        key=lambda fp: float((by_fp[fp] or {}).get("scanned_at") or 0.0),
                        reverse=True,
                    )[:MAX_KEEP_FPS])
                    by_fp = {fp: val for fp, val in by_fp.items() if fp in pinned_fps or fp in keep_non_pinned}

            errors_by_fp = dict(prev_meta.get("errors_by_fp") or {}) if isinstance(prev_meta.get("errors_by_fp"), dict) else {}
            errors_by_fp.pop(cfg_fp, None)
            if pinned_ok:
                errors_by_fp = {fp: msg for fp, msg in errors_by_fp.items() if fp in by_fp or fp in pinned_fps}

            prev_handled_seq = int(prev_meta.get("handled_seq") or 0)
            max_seq = max(handled_seqs) if handled_seqs else 0
            new_handled_seq = max(prev_handled_seq, max_seq)
            meta = {
                "version": ver,
                "scanned_at": index["scanned_at"],
                "config_fp": cfg_fp,
                "stats": index["stats"],
                "error": "",
                "errors_by_fp": errors_by_fp,
                "by_fp": by_fp,
                "handled_seq": new_handled_seq,
                "handled_request_id": str(new_handled_seq) if new_handled_seq else prev_meta.get("handled_request_id"),
            }
            state.set("meta", meta)
            if handled_seqs:
                self._record_request_outcomes_locked(
                    state,
                    seqs=handled_seqs,
                    cfg_fp=cfg_fp,
                    status="done",
                    error="",
                    version=ver,
                    stats=index["stats"],
                )
            # 绝不凭 scan_started_at 取消其他 config_fp 的 pending 请求：晚热加载的旧 Worker 周期扫描
            # 不能把 Web 刚保存的新配置全量请求标成 superseded（旧配置 pending 仅在显式新请求入队时按 seq 淘汰）。

        hydrated = self._hydrate(index)
        scope_key = (self._scope_id(services), ver)
        with self._lock:
            self._loaded_cache[scope_key] = hydrated
            while len(self._loaded_cache) > MAX_KEEP_FPS + 8:
                self._loaded_cache.pop(next(iter(self._loaded_cache)))

        if pinned_ok:
            keep_versions = {ver} | {
                str(e["version"]) for e in meta["by_fp"].values() if isinstance(e, dict) and e.get("version")
            }
            self._gc_old_generations(services, data_dir, keep_versions)
        return meta

    def _read_prev_cache(self, services, cfg_fp: str) -> dict[str, Any] | None:
        state = services.state(self.name)
        data_dir = services.data_dir()
        meta = state.get("meta") or {}
        by_fp = meta.get("by_fp") if isinstance(meta.get("by_fp"), dict) else {}
        entry = by_fp.get(cfg_fp)
        candidates: list[str] = []
        if isinstance(entry, dict) and entry.get("version"):
            candidates.append(str(entry["version"]))
        if meta.get("version") and str(meta["version"]) not in candidates:
            candidates.append(str(meta["version"]))
        for ver in candidates:
            raw = self._read_cache_gen(services, data_dir, ver)
            if isinstance(raw, dict):
                return raw
        if data_dir is not None:
            return _read_json(data_dir / CACHE_FILE)
        return state.get("cache")

    def _read_prev_index_and_stats(
        self,
        services,
        cfg_fp: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """读取同配置指纹已发布的原始索引与统计（仅当增量缓存不可读时用于掉盘保护兜底）。"""
        state = services.state(self.name)
        data_dir = services.data_dir()
        meta = state.get("meta") or {}
        by_fp = meta.get("by_fp") if isinstance(meta.get("by_fp"), dict) else {}
        entry = by_fp.get(cfg_fp)
        if not isinstance(entry, dict) and meta.get("config_fp") == cfg_fp:
            entry = meta
        if not isinstance(entry, dict):
            return None, None
        fp_stats = entry.get("stats") if isinstance(entry.get("stats"), dict) else None
        ver = str(entry.get("version") or "")
        raw_index = self._read_index_gen(services, data_dir, ver) if ver else None
        if isinstance(raw_index, dict) and str(raw_index.get("version") or "") == ver:
            return raw_index, fp_stats
        return None, fp_stats

    # ------------------------------------------------------------------ #
    # 扫描执行与进程内 single-flight 合并（含超时后退避期完成结果复用）
    # ------------------------------------------------------------------ #
    def _run_scan_sync(
        self,
        services,
        cfg: dict[str, Any],
        *,
        force: bool = False,
        request_seqs: list[int] | None = None,
    ) -> dict[str, Any]:
        data_dir = services.data_dir()
        cfg_fp = _config_fingerprint(cfg)
        with self._scan_lock:
            self._scanning = True
            try:
                lock_cm = (
                    filelock.exclusive(str(data_dir / LOCK_FILE))
                    if data_dir is not None
                    else contextlib.nullcontext()
                )
                with lock_cm:
                    prev_cache = self._read_prev_cache(services, cfg_fp)
                    prev_index, prev_meta_stats = (
                        self._read_prev_index_and_stats(services, cfg_fp)
                        if prev_cache is None else (None, None)
                    )
                    index, next_cache = scanner.scan_library(
                        cfg,
                        previous_cache=prev_cache,
                        previous_index=prev_index,
                        previous_meta_stats=prev_meta_stats,
                        force=force,
                    )
                    meta = self._save_scan(
                        services, index, next_cache, cfg_fp,
                        handled_seqs=request_seqs,
                    )
                    st = index["stats"]
                    log.info(
                        "本地影视库扫描完成：%d 部作品（剧集 %d / 电影 %d，%d 集），耗时 %d ms（扫描 %d 目录 / 缓存 %d 目录）",
                        st["works"], st["tv_shows"], st["movies"], st["episodes"],
                        st["duration_ms"], st["dirs_scanned"], st["dirs_cached"],
                    )
                    if st["warnings"]:
                        log.warning("本地影视库扫描提示：%s", "；".join(st["warnings"][:3]))
                    return meta
            finally:
                self._scanning = False

    async def _run_or_join_scan(
        self,
        services,
        cfg: dict[str, Any],
        *,
        force: bool = False,
        request_seqs: list[int] | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        """在专用单线程执行器中运行扫描：
        - 同一 (scope_id, cfg_fp) 在途扫描直接复用；
        - 回调必须在锁外注册，防止快完成/快失败的 Future 同步重入锁死事件循环；
        - 若前一次调用被 wait_for 超时取消且该扫描在退避期内成功完成，同 token 重试直接复用结果避免反复超时。
        """
        scope_id = self._scope_id(services)
        cfg_fp = _config_fingerprint(cfg)
        tok_key = (scope_id, cfg_fp, token or "__default__")
        reuse_cancelled = (not force) and (request_seqs is None)

        created_fut: concurrent.futures.Future[dict[str, Any]] | None = None
        completed_reuse: concurrent.futures.Future[dict[str, Any]] | None = None
        fut: concurrent.futures.Future[dict[str, Any]] | None = None

        with self._inflight_lock:
            now = time.time()
            expired = [k for k, (ts, _) in self._cancelled_scans.items() if now - ts > CANCELLED_REUSE_TTL_SEC]
            for k in expired:
                self._cancelled_scans.pop(k, None)

            if reuse_cancelled and tok_key in self._cancelled_scans:
                _, prev_fut = self._cancelled_scans[tok_key]
                if not prev_fut.done():
                    fut = prev_fut
                else:
                    if token is None:
                        self._cancelled_scans.pop(tok_key, None)
                    if prev_fut.exception() is None:
                        completed_reuse = prev_fut
                    else:
                        self._cancelled_scans.pop(tok_key, None)

            if completed_reuse is None and fut is None:
                inflight = self._inflight
                if (
                    inflight is not None
                    and not inflight[3].done()
                    and inflight[0] == scope_id
                    and inflight[1] == cfg_fp
                    and (inflight[2] or not force)
                    and request_seqs is None
                ):
                    fut = inflight[3]
                else:
                    fut = self._executor.submit(
                        self._run_scan_sync, services, cfg, force=force, request_seqs=request_seqs,
                    )
                    self._inflight = (scope_id, cfg_fp, force, fut)
                    created_fut = fut

        if completed_reuse is not None:
            return completed_reuse.result()

        # 必须在 _inflight_lock 之外注册完成回调，避免已快速结束的 Future 在当前线程同步重入死锁
        if created_fut is not None:
            def _clear(done_fut: concurrent.futures.Future[dict[str, Any]]) -> None:
                with self._inflight_lock:
                    if self._inflight is not None and self._inflight[3] is done_fut:
                        self._inflight = None

            created_fut.add_done_callback(_clear)

        assert fut is not None
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[dict[str, Any]] = loop.create_future()

        def _deliver(done_fut: concurrent.futures.Future[dict[str, Any]]) -> None:
            if waiter.done():
                return
            try:
                res = done_fut.result()
            except BaseException as exc:  # noqa: BLE001
                loop.call_soon_threadsafe(lambda e=exc: not waiter.done() and waiter.set_exception(e))
            else:
                loop.call_soon_threadsafe(lambda r=res: not waiter.done() and waiter.set_result(r))

        fut.add_done_callback(_deliver)
        try:
            return await waiter
        except asyncio.CancelledError:
            if reuse_cancelled:
                with self._inflight_lock:
                    self._cancelled_scans[tok_key] = (time.time(), fut)
                    while len(self._cancelled_scans) > 16:
                        self._cancelled_scans.pop(next(iter(self._cancelled_scans)))
            raise

    # ------------------------------------------------------------------ #
    # provides 能力实现
    # ------------------------------------------------------------------ #
    def snapshot(self) -> dict[str, Any] | None:
        """内核通过 ``services.query_all('external_library')`` 读取的只读快照（严格按当前配置指纹匹配）。

        已配置根目录但当前配置指纹尚未产生可用代次（未扫描或旧代缺失）时，显式返回 ``unavailable=True``，
        让内核回退人工确认而非当作空库自动放行。
        """
        services = runtime.services()
        cfg = {**settings.DEFAULTS, **runtime.plugin_config(self.name)}
        if not cfg.get("roots"):
            return None
        policy = {
            "dedup_episodes": bool(cfg.get("dedup_episodes", True)),
            "movie_policy": cfg.get("movie_policy", "skip_same_or_lower"),
            "upgrade_better_quality": bool(cfg.get("upgrade_better_quality", False)),
            "merge_into_library": bool(cfg.get("merge_into_library", True)),
        }
        cfg_fp = _config_fingerprint(cfg)
        loaded = self._load_index(services, cfg_fp)
        if loaded is None:
            return {
                "plugin": self.name,
                "config_fp": cfg_fp,
                "unavailable": True,
                "complete": False,
                "version": None,
                "scanned_at": 0.0,
                "series": [],
                "movies": [],
                "groups": [],
                "policy": policy,
            }
        st = loaded.get("stats") or {}
        unverified = st.get("unverified_roots")
        if unverified is None:
            unverified = [r.get("path") for r in (st.get("roots") or ()) if not r.get("ok") and not r.get("preserved")]
        # 区分「可信的空库（complete=True）」与「从未成功读过的根目录/未兜底的读取错误」
        has_unknown = bool(unverified) or int(st.get("unrecovered_errors") or 0) > 0
        return {
            "plugin": self.name,
            "config_fp": cfg_fp,
            "unavailable": has_unknown,
            "complete": bool(st.get("complete", False)),
            "version": loaded["version"],
            "scanned_at": loaded["scanned_at"],
            "series": loaded["series"],
            "movies": loaded["movies"],
            "groups": loaded["groups"],
            "policy": policy,
        }

    async def refresh_for_check(self, *, token: str | None = None) -> bool:
        """供每日缺集追更巡检在判断订阅完结前显式调用：复用在途/刚完成的超时扫描或发起增量刷新，返回库存是否完整可信。"""
        services = runtime.services()
        cfg = {**settings.DEFAULTS, **runtime.plugin_config(self.name)}
        if not cfg.get("roots"):
            return True
        try:
            meta = await self._run_or_join_scan(services, cfg, force=False, token=token)
        except Exception as exc:  # noqa: BLE001
            log.warning("追更巡检刷新本地影视库失败，本轮暂不凭本地库完结订阅：%s", exc)
            return False
        if not bool((meta.get("stats") or {}).get("complete", False)):
            return False
        # 若复用了退避期内完成的旧代次，须核对当前已发布代次本身也完整，防止用旧代 True 放行后来掉盘的不完整代次
        cfg_fp = _config_fingerprint(cfg)
        cur_meta = services.state(self.name).get("meta") or {}
        by_fp = cur_meta.get("by_fp") if isinstance(cur_meta.get("by_fp"), dict) else {}
        fp_entry = by_fp.get(cfg_fp) if isinstance(by_fp.get(cfg_fp), dict) else None
        if fp_entry is None and cur_meta.get("config_fp") == cfg_fp:
            fp_entry = cur_meta
        return bool(isinstance(fp_entry, dict) and (fp_entry.get("stats") or {}).get("complete", False))

    def artwork_path(self, token: str) -> tuple[Path, tuple[str, ...], str] | None:
        """白名单 token → ``(可信配置根目录, 相对路径段, 固定 MIME)``；由 Web 路由从根 fd 逐层 O_NOFOLLOW 打开。"""
        if not token or not token.isalnum() or len(token) > 40:
            return None
        services = runtime.services()
        cfg = {**settings.DEFAULTS, **runtime.plugin_config(self.name)}
        if not cfg.get("roots"):
            return None
        loaded = self._load_index(services, _config_fingerprint(cfg))
        if not loaded:
            return None
        raw = loaded["artwork"].get(token)
        if not raw:
            return None
        raw_path = Path(raw)
        mime = scanner.ALLOWED_ARTWORK_MIME.get(raw_path.suffix.lower())
        if not mime:
            return None
        for root_cfg in cfg.get("roots") or ():
            root_path = Path(root_cfg["path"])
            try:
                rel = raw_path.relative_to(root_path)
            except ValueError:
                continue
            parts = rel.parts
            if not parts or any(p in ("", ".", "..") or "/" in p or "\\" in p for p in parts):
                continue
            return root_path, parts, mime
        return None

    async def tick(self) -> None:
        """Worker 后台周期钩子：按当前 cfg_fp 精确认领匹配请求、响应配置变更或到期增量扫描。"""
        now = time.time()
        if self._scanning or now < self._next_tick_at:
            return
        services = runtime.services()
        cfg = {**settings.DEFAULTS, **runtime.plugin_config(self.name)}
        roots = cfg.get("roots") or []
        if not roots:
            self._next_tick_at = now + 30.0
            return

        state = services.state(self.name)
        meta = state.get("meta") or {}
        cfg_fp = _config_fingerprint(cfg)
        by_fp = meta.get("by_fp") if isinstance(meta.get("by_fp"), dict) else {}
        fp_entry = by_fp.get(cfg_fp) if isinstance(by_fp.get(cfg_fp), dict) else None
        scanned_at = float((fp_entry or {}).get("scanned_at") or (meta.get("scanned_at") if meta.get("config_fp") == cfg_fp else 0.0) or 0.0)

        claimed = self._claim_scan_request(services, cfg_fp=cfg_fp)
        req_seqs = claimed[0] if claimed else None
        force_req = claimed[1] if claimed else False
        cfg_changed = fp_entry is None and meta.get("config_fp") != cfg_fp
        interval_min = int(cfg.get("scan_interval_minutes", 15))
        due = interval_min > 0 and (now - scanned_at >= interval_min * 60)

        if not (req_seqs is not None or cfg_changed or due or scanned_at == 0.0):
            self._next_tick_at = now + 2.0
            return

        try:
            await self._run_or_join_scan(services, cfg, force=force_req, request_seqs=req_seqs)
            self._next_tick_at = time.time() + 2.0
        except Exception as exc:  # noqa: BLE001 - 不拖垮 Worker 监控循环
            log.warning("本地影视库后台扫描失败：%s", exc)
            err_msg = str(exc)[:300]
            with self._req_lock_cm(services):
                cur_meta = state.get("meta") or {}
                prev_handled_seq = int(cur_meta.get("handled_seq") or 0)
                max_seq = max(req_seqs) if req_seqs else 0
                new_handled_seq = max(prev_handled_seq, max_seq)
                errors_by_fp = dict(cur_meta.get("errors_by_fp") or {}) if isinstance(cur_meta.get("errors_by_fp"), dict) else {}
                errors_by_fp[cfg_fp] = err_msg
                state.set("meta", {
                    **cur_meta,
                    "error": err_msg,
                    "errors_by_fp": errors_by_fp,
                    "handled_seq": new_handled_seq,
                    "handled_request_id": str(new_handled_seq) if new_handled_seq else cur_meta.get("handled_request_id"),
                })
                if req_seqs:
                    self._record_request_outcomes_locked(
                        state,
                        seqs=req_seqs,
                        cfg_fp=cfg_fp,
                        status="error",
                        error=err_msg,
                        version=None,
                        stats=None,
                    )
            self._next_tick_at = time.time() + MIN_ERROR_BACKOFF_SEC

    # ------------------------------------------------------------------ #
    # on_daily：保底刷新（复用在途或刚完成的同日扫描，不与追更巡检重复扫描）
    # ------------------------------------------------------------------ #
    async def handle(self, ctx: PipelineContext) -> None:
        services = runtime.services()
        cfg = {**settings.DEFAULTS, **runtime.plugin_config(self.name)}
        if not cfg.get("roots"):
            return
        scope_id = self._scope_id(services)
        cfg_fp = _config_fingerprint(cfg)
        tok_key = (scope_id, cfg_fp, ctx.task_id)
        with self._inflight_lock:
            joining = (
                (
                    self._inflight is not None
                    and not self._inflight[3].done()
                    and self._inflight[0] == scope_id
                    and self._inflight[1] == cfg_fp
                )
                or tok_key in self._cancelled_scans
            )
        if not joining:
            meta = services.state(self.name).get("meta") or {}
            by_fp = meta.get("by_fp") if isinstance(meta.get("by_fp"), dict) else {}
            fp_entry = by_fp.get(cfg_fp) if isinstance(by_fp.get(cfg_fp), dict) else None
            scanned_at = float((fp_entry or {}).get("scanned_at") or (meta.get("scanned_at") if meta.get("config_fp") == cfg_fp else 0.0) or 0.0)
            if time.time() - scanned_at < 120:
                return
        await self._run_or_join_scan(services, cfg, force=False, token=ctx.task_id)

    # ------------------------------------------------------------------ #
    # 管理台动作（ui_actions）
    # ------------------------------------------------------------------ #
    def status(self, payload: dict[str, Any]) -> dict[str, Any]:
        services = runtime.services()
        cfg = {**settings.DEFAULTS, **runtime.plugin_config(self.name)}
        cfg_fp = _config_fingerprint(cfg)
        state = services.state(self.name)
        meta = state.get("meta") or {}
        by_fp = meta.get("by_fp") if isinstance(meta.get("by_fp"), dict) else {}
        fp_entry = by_fp.get(cfg_fp) if isinstance(by_fp.get(cfg_fp), dict) else None
        if fp_entry is None and meta.get("config_fp") == cfg_fp:
            fp_entry = meta

        q = self._read_queue(state)
        pend = q["pending"].get(cfg_fp)
        inflight = q.get("inflight")
        inflight_match = inflight if (isinstance(inflight, dict) and inflight.get("config_fp") == cfg_fp) else None
        pending = bool(pend or inflight_match)
        pending_seq = int(pend["seq"]) if isinstance(pend, dict) and pend.get("seq") else (
            max(inflight_match["seqs"]) if inflight_match and inflight_match.get("seqs") else None
        )
        history = q.get("history") or {}
        handled_seq = max(
            (int(v["seq"]) for v in history.values() if isinstance(v, dict) and v.get("config_fp") == cfg_fp),
            default=0,
        )
        req_seq_param = payload.get("request_seq") if isinstance(payload, dict) else None
        req_seq_int = int(req_seq_param) if isinstance(req_seq_param, int) and req_seq_param > 0 else (
            int(req_seq_param) if isinstance(req_seq_param, str) and req_seq_param.isdigit() and int(req_seq_param) > 0 else None
        )
        req_result = history.get(str(req_seq_int)) if req_seq_int is not None else None
        req_state: str | None = None
        if req_seq_int is not None:
            if isinstance(req_result, dict):
                req_state = str(req_result.get("status") or "done")
            else:
                active_seqs: set[int] = set()
                for item in (q.get("pending") or {}).values():
                    if isinstance(item, dict):
                        active_seqs.update(int(s) for s in (item.get("seqs") or ([item["seq"]] if item.get("seq") else [])) if s)
                if isinstance(inflight, dict):
                    active_seqs.update(int(s) for s in (inflight.get("seqs") or ()) if s)
                if req_seq_int in active_seqs:
                    req_state = "pending"
                elif req_seq_int < int(q.get("next_seq") or 1):
                    req_state = "expired"
                else:
                    req_state = "unknown"
        # 概览 error 严格反映当前配置最近一次实际扫描（含周期与手动）的结果，与按 seq 查询的请求历史解耦
        errors_by_fp = meta.get("errors_by_fp")
        if isinstance(errors_by_fp, dict):
            err_text = str(errors_by_fp.get(cfg_fp) or "")
        else:
            err_text = str(meta.get("error") or "") if meta.get("config_fp") == cfg_fp else ""
        return {
            "scanned_at": (fp_entry or {}).get("scanned_at"),
            "version": (fp_entry or {}).get("version"),
            "stats": (fp_entry or {}).get("stats"),
            "error": err_text,
            "scan_pending": pending,
            "pending_seq": pending_seq if pending else None,
            "handled_seq": handled_seq,
            "handled_request_id": str(handled_seq) if handled_seq else None,
            "request_state": req_state,
            "request_result": req_result,
            "recent_results": history,
            "saved_roots": cfg.get("roots") or [],
            "saved_config_fp": cfg_fp,
        }

    async def scan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """管理台点击「立即扫描」或「全量重建」。

        - 插件未启用时拒绝委托（避免无人消费的排队请求）；
        - Worker 在线时始终按当前配置指纹 cfg_fp 委托 Worker 排队执行，不同配置不合并也不互相确认；
        - 无 Worker 运行（如单测或纯 Web 调试）时在专用工作线程中直接扫描。
        """
        if runtime.get(f"plugins.{self.name}.enabled", self.default_enabled) is not True:
            raise ValueError("请先启用「本地影视库索引」插件并保存配置，再执行扫描")
        services = runtime.services()
        cfg = {**settings.DEFAULTS, **runtime.plugin_config(self.name)}
        roots = cfg.get("roots") or []
        if not roots:
            raise ValueError("请先添加并保存至少一个影视库目录，再执行扫描")
        force = bool(payload.get("force", False))
        cfg_fp = _config_fingerprint(cfg)

        if _worker_alive(services):
            req = self._enqueue_scan_request(services, cfg_fp=cfg_fp, force=force)
            return {
                "queued": True,
                "request_id": req["id"],
                "request_seq": req["seq"],
                "config_fp": cfg_fp,
                "force": req["force"],
                "message": "已提交给主进程执行扫描，界面会自动刷新进度",
            }

        # 无在线 Worker：把目录预检放到线程里，不阻塞 Web 事件循环
        checks = await asyncio.to_thread(lambda: [scanner.inspect_root(r["path"]) for r in roots])
        prev_meta = services.state(self.name).get("meta") or {}
        by_fp = prev_meta.get("by_fp") if isinstance(prev_meta.get("by_fp"), dict) else {}
        fp_entry = by_fp.get(cfg_fp) if isinstance(by_fp.get(cfg_fp), dict) else prev_meta
        prev_works = int(((fp_entry or {}).get("stats") or {}).get("works") or 0)
        if not any(c["ok"] for c in checks) or (prev_works > 0 and all(c["empty"] for c in checks if c["ok"])):
            req = self._enqueue_scan_request(services, cfg_fp=cfg_fp, force=force)
            return {
                "queued": True,
                "request_id": req["id"],
                "request_seq": req["seq"],
                "config_fp": cfg_fp,
                "force": req["force"],
                "message": "当前管理进程无法读取目录或目录为空，已保留已有索引并写入后台扫描请求；请确认主进程已启动且目录挂载正确",
                "roots": checks,
            }

        meta = await self._run_or_join_scan(services, cfg, force=force)
        return {"queued": False, **meta}

    async def test_root(self, payload: dict[str, Any]) -> dict[str, Any]:
        """管理台测试单个目录路径是否存在、可读及是否为网盘挂载点（放工作线程，不阻塞事件循环）。"""
        raw = payload.get("path")
        if type(raw) is not str or not raw.strip():
            raise ValueError("目录路径不能为空")
        return await asyncio.to_thread(scanner.inspect_root, raw.strip())
