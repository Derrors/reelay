"""后台 Worker：消费 RECEIVED（识别）、QUEUED（转存）、STORED（整理）。

监听回调只做消息级去重和落库，AI 与网盘请求都在 Worker 中执行，避免外部服务变慢时阻塞 Telegram 更新接收。
失败任务保留 ``retry_from``，手动或自动重试回到正确阶段。

- 识别与转存/整理各走一条队列、各有 ``concurrency`` 个并发：停机后补拉的几百条消息排队识别时，已批准的转存不用排在后面；
- 自动重试写入 ``not_before``，到期后才会被领取，退避期间不占用并发槽；主进程重启也不会提前领取；
- 每个阶段一次执行有时长上限（``STAGE_TIMEOUT_SEC``）：超时按异常处理、从所在阶段重试——转存已发出的按检查点
  只核验、不重发，整理按文件实际位置续跑；超时后仍停不下来（同步调用卡死）的任务写进心跳，健康检查据此判为不健康；
- 存储凭证失效或缺失时暂停转存/整理的领取（识别照常），只告警一次；凭证恢复后自动继续并发送恢复通知。
  任务不会因鉴权失效耗尽重试次数；
- 存储触发风控冷却时同样暂停转存/整理，冷却结束自动继续；冷却期间被拒的请求没有发出，任务回到原阶段等待。
  冷却记录在数据库里（见 ``core/cooldown.py``），启动时先同步再开始领取，重启不会在冷却期内发出请求；
- 存储 Provider 的 ``task_interval(cfg)`` 大于 0 时（如 115 的 ``p115.task_interval_sec``），相邻两个任务开始
  转存/整理至少隔这么多秒（所有并发共用一个间隔，改了立即生效），拉开同一批任务集中发出的请求；间隔没到的任务
  留在原阶段不入队、不占并发槽。识别不受影响；自动只读核验也算一个任务（核验通过会接着整理）；
- 转存请求已发出、暂存目录还没到齐而转为待人工的任务，后台按退避间隔自动只读核验（见 ``recheck_transfers``）：
  网盘在后台落地文件有时要十几分钟，到齐后自动入库，并释放它占着的集，排在后面的任务随之继续；
  连续几次核验结果都没有变化（比如一个文件都没到）时提前提醒一次，后台仍继续复查；
- 通知与事件由投递器从 Outbox 领取后并发发送（最多 ``MAX_DELIVERIES`` 条同时进行），一条慢的投递不拖住其他的。

Worker 不认识具体的网盘：凭证探活、风控冷却、告警键与任务间隔都由存储 Provider 提供（见 contracts.StorageProvider
的可选钩子）。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import random
import time
from typing import Callable

from . import cooldown, runtime
from .contracts import AUTH_CHECK_SEC, AUTH_PAUSED_CHECK_SEC, MAX_AUTO_RETRIES, StorageBusy, TaskState
from .pipeline import Pipeline
from .store import Store
from .supervise import Tolerance

log = logging.getLogger("reelay.worker")

POLL_INTERVAL = 1.0
# 需要网盘凭证的阶段；鉴权不可用时暂停领取
STORAGE_STATES = (TaskState.QUEUED, TaskState.STORED)
# 转存结果待核验的任务：首次在转为待人工 5 分钟后自动复查，之后间隔翻倍（最长 1 小时），持续 24 小时
RECHECK_FIRST_SEC = 300
RECHECK_MAX_INTERVAL_SEC = 3600
RECHECK_WINDOW_SEC = 86400
# 只到了一部分、连续这么多次复查到达数都没变：多半不会再到，不等 24 小时，提前提醒
RECHECK_STABLE_TIMES = 3
RECHECK_SCAN_SEC = 60
RECHECK_BATCH = 100  # 每轮最多复查多少个到期的任务（最早到期的先查），其余下一轮
# 自动重试的等待（秒），按第几次失败取：115 或网络抖动常持续几十秒到几分钟，退避要覆盖这个量级；
# 个数与 MAX_AUTO_RETRIES 一致，各自再浮动 ±20%，避免同时失败的任务在同一秒一起重试
RETRY_BACKOFF_SEC = (30, 120, 600)
# 一个阶段一次执行最多多久（秒）：识别含 AI 与 TMDB、分享预读；转存含准备、发送、等落地与核验，接着整理
STAGE_TIMEOUT_SEC = {TaskState.RECEIVED: 600, TaskState.QUEUED: 3600, TaskState.STORED: 3600}
# 超时后再过这么久任务还没结束（同步的网盘调用卡住、取消不了）：心跳里标记为卡住，健康检查判为不健康
STALL_GRACE_SEC = 600
MONITOR_INTERVAL = 1.0   # 监控循环间隔（秒）
PULSE_INTERVAL = 1.0     # 心跳与配置热加载间隔（秒）；心跳内容不变时 store 最多 10 秒写一次库
DISPATCH_INTERVAL = 0.5  # 投递器查看 Outbox 的间隔（秒）；没有到期的投递时只读一次
MAX_DELIVERIES = 20      # 同时进行的投递数
# 监控循环里单个外部调用（凭证探活、目录路径读取）的上限：底层已有 socket 超时（约 30s），
# 这里是第二道防线，保证任何未预见的挂死都不会让整个监控循环停摆。
MONITOR_STEP_TIMEOUT_SEC = 120
# 监控循环超过这么久没有推进完一轮，判定为卡死：常态单轮远小于此（探活本身有间隔节流），
# 只有连续多轮被超时/挂死拖住才会触发。
MONITOR_STALL_SEC = 300


def retry_delay(count: int) -> float:
    """第 count 次（从 1 起）自动重试前等多久，带抖动。"""
    return RETRY_BACKOFF_SEC[min(count, len(RETRY_BACKOFF_SEC)) - 1] * random.uniform(0.8, 1.2)


STALL_ALERT_KEY = "worker_stalled"


class StageTimeout(RuntimeError):
    """一个阶段执行超过 STAGE_TIMEOUT_SEC：按普通异常失败，从所在阶段重试。"""


class Worker:
    def __init__(
        self,
        pipeline: Pipeline,
        store: Store,
        concurrency: int = 3,
        *,
        on_activity: Callable[[], None] | None = None,
    ):
        self.pipeline = pipeline
        self.store = store
        self.concurrency = max(1, concurrency)
        self._on_activity = on_activity
        # 识别一条队列，转存与整理一条队列（见模块说明）
        self._queues: dict[str, asyncio.Queue[tuple[str, TaskState]]] = {
            "parse": asyncio.Queue(), "storage": asyncio.Queue()}
        self._seen_inflight: set[str] = set()
        self._running: dict[str, tuple[float, TaskState]] = {}  # 正在执行的任务 → (开始时间, 阶段)
        self._stop = asyncio.Event()
        # 转存/整理暂停的原因：auth（网盘凭证失效）、cooldown（网盘风控冷却）；只有 _monitor 与鉴权失败会修改。
        self._paused: dict[str, str] = {}
        self._paused_storage: dict[str, str] = {}  # kind → 触发暂停的存储名（多存储混用时恢复与探活对齐同一存储）
        self._cooldown_checked = False  # 启动后是否检查过冷却（第一次检查时清掉上次留下的告警）
        # 上次告警的卡住任务；None 表示没有告警。启动时为 False：第一次检查时清掉上次进程留下的告警
        self._stall_alerted: str | None | bool = False
        self._next_auth_check = 0.0
        self._dir_paths_revision: str | None = None  # 已记录目录路径的配置版本
        self._next_dir_paths = 0.0
        self._next_recheck = 0.0
        # 监控循环最近一次推进完一轮的 monotonic 时刻；None 表示尚未开始。只在内存里，不放进心跳时间戳。
        self._monitor_at: float | None = None
        self._last_start: float | None = None  # 上一个任务开始转存/整理的时刻（monotonic），供任务间隔使用
        self._periodic_tasks: dict[int, tuple[asyncio.Task, float, bool]] = {}  # key → (task, started_monotonic, warned)

    @property
    def storage_paused(self) -> str | None:
        """转存与整理暂停时的原因（多个原因用分号连接）；没有暂停时为 None。"""
        return "；".join(self._paused.values()) or None

    async def run(self, *, drain: bool = False) -> None:
        """常驻运行；drain=True 时把当前能处理的任务与投递都处理完就返回（模拟运行与测试）。"""
        self.store.acquire_worker()
        tasks: list[asyncio.Task] = []
        try:
            self.store.recover_interrupted()  # 只改状态：到期的由 _poll 领取，退避中的照旧等到点
            self.check_cooldown()  # 先同步冷却再领取：重启不会在风控冷却期内发出请求

            async def produce():
                await self._poll(drain=drain)
                if drain:
                    await asyncio.gather(*(queue.join() for queue in self._queues.values()))
                    self._stop.set()

            consumers = [asyncio.create_task(self._consume(queue))
                         for queue in self._queues.values() for _ in range(self.concurrency)]
            tasks = [asyncio.create_task(produce()), *consumers, asyncio.create_task(self._dispatch(drain=drain))]
            if not drain:
                tasks += [asyncio.create_task(self._pulse()), asyncio.create_task(self._monitor()),
                          asyncio.create_task(self._refresh_metadata())]
            await asyncio.gather(*tasks)  # 持久层故障不能让消费者悄悄退出、留下空转进程
        finally:
            self._stop.set()
            pending = [*tasks, *(entry[0] for entry in self._periodic_tasks.values())]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._periodic_tasks.clear()
            try:
                self.store.heartbeat("worker", status="stopped", config_revision=self.pipeline.revision)
            finally:
                self.store.release_worker()

    def stop(self) -> None:
        self._stop.set()

    def _notify_activity(self) -> None:
        if self._on_activity is None:
            return
        try:
            self._on_activity()
        except Exception:
            log.debug("活动唤醒回调失败（已忽略）", exc_info=True)

    # ------------------------------------------------------------------ #
    # 领取与执行
    # ------------------------------------------------------------------ #
    async def _enqueue(self, task_id: str, state: TaskState) -> bool:
        if task_id in self._seen_inflight:
            return False
        self._seen_inflight.add(task_id)
        await self._queues["parse" if state == TaskState.RECEIVED else "storage"].put((task_id, state))
        return True

    async def _poll(self, *, drain: bool) -> None:
        """按状态领取到期的任务入队。偶发的库错误记录后继续，连续失败才让进程退出。"""
        tolerance = Tolerance("Worker 领取任务")
        while not self._stop.is_set():
            try:
                held = await self._poll_once()
            except Exception as exc:  # 如库被另一个进程短暂锁住；下一轮再领取
                tolerance.failed(exc)
                held = True
            else:
                tolerance.ok()
            if drain and not held and not self._seen_inflight and all(q.empty() for q in self._queues.values()):
                return
            await asyncio.sleep(POLL_INTERVAL if not drain else 0.05)

    async def _poll_once(self) -> bool:
        """领取一轮；返回是否有转存任务因为任务间隔没到而暂时留着。"""
        spacing = held = False
        for state in (TaskState.STORED, TaskState.RECEIVED, TaskState.QUEUED):
            if self.storage_paused and state in STORAGE_STATES:
                continue
            rows = self.store.list_by_state(state, limit=100, due_only=True)
            if state in STORAGE_STATES and (spacing or self.spacing_wait() > 0):
                # 任务间隔没到：先不入队，免得排队的任务轮番占着并发槽又放回去
                spacing, held = True, held or bool(rows)
                continue
            for row in rows:
                await self._enqueue(row["task_id"], state)
        return held

    async def _consume(self, queue: asyncio.Queue) -> None:
        while not self._stop.is_set() or not queue.empty():
            try:
                task_id, expected_state = await asyncio.wait_for(queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                if self._stop.is_set():
                    return
                continue
            try:
                await self._handle(task_id, expected_state)
            finally:
                self._seen_inflight.discard(task_id)
                queue.task_done()

    async def _handle(self, task_id: str, expected_state: TaskState) -> None:
        ctx = self.store.get_task(task_id)
        if not ctx or ctx.state != expected_state:
            return
        if self.storage_paused and expected_state in STORAGE_STATES:
            return  # 已入队但随后暂停：保持原状态，恢复后再领取
        if expected_state in STORAGE_STATES and not self._claim_start():
            return  # 同一轮入队的其他任务先开始了：保持原状态，间隔到了再领取
        self._running[task_id] = (time.time(), expected_state)
        try:
            await self._run_stage(ctx, expected_state)
        except StorageBusy as busy:
            # 网盘暂时拒绝一切请求，这次请求没有发出：回到原阶段，到点再领取，不算失败
            self.pipeline.defer(ctx, busy)
            return
        except Exception as exc:
            log.warning("任务执行异常 %s: %s", task_id, exc)
            # 从异常发生的阶段重试：转存已核验落库后才出错的回到 stored（不重发转存），其余回到领取时的阶段。
            # _organize 在通知或落库前已将 state 置为 DONE / NEED_MANUAL，所以同时检查 storage.phase。
            # 直接覆盖而不是 setdefault：早先某次失败留下的旧 retry_from 会让任务退回更早的阶段。
            stored = (ctx.state in (TaskState.STORED, TaskState.ORGANIZING)
                      or ctx.meta.get("storage", {}).get("phase") == "stored")
            failed_at = TaskState.STORED if stored else expected_state
            ctx.state = TaskState.FAILED
            ctx.ns("task")["retry_from"] = failed_at.value
            ctx.log(f"任务执行异常：{exc}")
            await self.pipeline.emit("on_failed", ctx, persist=False)
            await self.pipeline.notify_all(ctx, "failed", persist=False)
            self.store.save_task(ctx, error=str(exc))
        finally:
            self._running.pop(task_id, None)
            self._notify_activity()
        self._schedule_retry(task_id, expected_state)
        self._notify_activity()

    async def _run_stage(self, ctx, state: TaskState) -> None:
        """执行一个阶段，超过 STAGE_TIMEOUT_SEC 时取消并抛 StageTimeout（检查点保证取消后可以安全地重试）。"""
        limit = STAGE_TIMEOUT_SEC[state]
        step = self.pipeline.process_received(ctx) if state == TaskState.RECEIVED else self.pipeline.execute_save(ctx)
        try:
            await asyncio.wait_for(step, timeout=limit)
        except asyncio.TimeoutError:
            raise StageTimeout(f"执行超过 {limit // 60} 分钟仍未完成，已中止，稍后从这一阶段继续") from None

    def check_stalled(self, now: float | None = None) -> None:
        """有任务超时后迟迟停不下来时告警一次（多半卡在不响应取消的网络调用里，只有重启主进程能解开）；
        它结束后发送恢复通知。重启后没有卡住的任务，上次留下的告警随之恢复。"""
        task_id = self.stalled(now)
        if task_id == self._stall_alerted:
            return  # 每秒检查一次：状态没变时不碰库（告警的读写都要拿写锁）
        targets = self.pipeline.notify_targets()
        if task_id:
            self.store.raise_alert(STALL_ALERT_KEY, f"任务 {task_id} 执行超时后仍未结束，后续任务可能被拖住："
                                                    "请重启主进程（Docker 部署执行 docker compose restart worker）", targets)
        else:
            self.store.clear_alert(STALL_ALERT_KEY, "超时卡住的任务已结束，处理恢复正常", targets)
        self._stall_alerted = task_id

    def stalled(self, now: float | None = None) -> str | None:
        """超时后迟迟停不下来的任务（见 STALL_GRACE_SEC）；没有时为 None。"""
        now = time.time() if now is None else now
        for task_id, (since, state) in self._running.items():
            if now - since > STAGE_TIMEOUT_SEC[state] + STALL_GRACE_SEC:
                return task_id
        return None

    def _schedule_retry(self, task_id: str, expected_state: TaskState) -> None:
        fresh = self.store.get_task(task_id)
        if not fresh or fresh.state != TaskState.FAILED:
            return
        retry_from_value = fresh.ns("task").get("retry_from", expected_state.value)
        try:
            retry_from = TaskState(retry_from_value)
        except ValueError:
            retry_from = expected_state
        error = self.store.get_task_record(task_id)["error"]
        storage_name = self._storage_name(fresh)
        if retry_from in STORAGE_STATES and self._is_auth_failure(error, storage_name):
            # 鉴权失效不是任务本身的问题：回到原阶段等待恢复，不消耗重试次数。
            self.pause_storage(f"{self._storage_label(storage_name)} 返回鉴权失败（需要重新登录），转存与整理已暂停；"
                               f"请{self._relogin_hint(storage_name)}，恢复后自动继续",
                               storage_name=storage_name)
            # 按暂停期间的间隔再探活：刚失败就立刻探活，探活与写接口看的凭证稍有不一致时会反复暂停又恢复
            self._next_auth_check = time.time() + AUTH_PAUSED_CHECK_SEC
            self.store.set_state(task_id, retry_from, expected=TaskState.FAILED, error=error)
            return
        if fresh.ns("task").get("no_auto_retry"):
            log.info("任务 %s 需人工修正，不自动重试", task_id)
            return
        result = self.store.schedule_retry(
            task_id, retry_from, max_retries=MAX_AUTO_RETRIES, delay_for=retry_delay, error=error)
        if result is None:
            # 原子事务时任务已不是 FAILED：可能刚被 Web/MCP 人工重试或处理，不能再盲增计数/改状态。
            return
        count, scheduled = result
        if scheduled:
            log.info("任务 %s 失败，第 %d 次退避重试", task_id, count)
        else:
            log.warning("任务 %s 超过重试上限，保持 FAILED，待人工处理", task_id)

    # ------------------------------------------------------------------ #
    # 任务间隔
    # ------------------------------------------------------------------ #
    def _task_interval(self) -> float:
        """相邻两个任务开始转存/整理至少间隔的秒数（存储 Provider 的 task_interval）；每次现读配置，改了立即生效。"""
        method = getattr(self._storage(), "task_interval", None)
        if method is None:
            return 0.0
        try:
            return max(0.0, float(method(self.pipeline.cfg)))
        except (TypeError, ValueError):
            return 0.0

    def spacing_wait(self, now: float | None = None) -> float:
        """距离下一个任务可以开始转存/整理还要等几秒；0 表示现在就可以。"""
        interval = self._task_interval()
        if interval <= 0 or self._last_start is None:
            return 0.0
        now = time.monotonic() if now is None else now
        return max(0.0, self._last_start + interval - now)

    def _claim_start(self) -> bool:
        """占用下一个开始名额：间隔已到就记下开始时刻并返回 True。

        检查与记录之间没有 await，多个消费者协程同时领取时也只有一个拿到名额。
        """
        now = time.monotonic()
        if self.spacing_wait(now) > 0:
            return False
        self._last_start = now
        return True

    # ------------------------------------------------------------------ #
    # 投递
    # ------------------------------------------------------------------ #
    async def _dispatch(self, *, drain: bool) -> None:
        """从 Outbox 领取到期的投递并发发送；drain 时停止后再把当前可投递的都送完（退避中的留待下次）。"""
        tolerance = Tolerance("Outbox 投递")
        inflight: set[asyncio.Task] = set()

        def start() -> int:
            room = MAX_DELIVERIES - len(inflight)
            if room <= 0:
                return 0
            started = self.pipeline.start_deliveries(room)
            for task in started:
                inflight.add(task)
                task.add_done_callback(_finished)
            return len(started)

        def _finished(task: asyncio.Task) -> None:
            inflight.discard(task)
            if not task.cancelled() and task.exception() is not None:
                # 投递结果没能落库（如库被锁）：租约到期后会重新投递
                log.warning("投递结果记录失败，租约到期后重新投递：%s", task.exception())
            self._notify_activity()

        try:
            while not self._stop.is_set():
                try:
                    start()
                except Exception as exc:  # 如库被另一个进程短暂锁住；下一轮再领取
                    tolerance.failed(exc)
                else:
                    tolerance.ok()
                await asyncio.sleep(0.05 if drain else DISPATCH_INTERVAL)
            while drain:
                if not start() and not inflight:
                    break
                if inflight:
                    await asyncio.wait(set(inflight), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in list(inflight):
                task.cancel()
            await asyncio.gather(*inflight, return_exceptions=True)

    # ------------------------------------------------------------------ #
    # 周期任务：心跳、监控、复查
    # ------------------------------------------------------------------ #
    async def _refresh_metadata(self) -> None:
        """启动时补跑一次元数据补全：刚配好 TMDB 时，已有任务也能补上规范元数据与海报。"""
        try:
            count = await self.pipeline.refresh_metadata()
        except Exception as exc:  # 补全失败不影响主链路
            log.warning("补全已有任务的元数据失败：%s", exc)
            return
        if count:
            log.info("已为 %d 条已有任务补全元数据", count)

    async def _pulse(self) -> None:
        """心跳与配置热加载：只做本地的读写，独立于会等外部网盘响应的 _monitor，
        网盘请求变慢时心跳不会过期（健康检查据此判断 Worker 是否存活），改配置也仍然很快生效。"""
        tolerance = Tolerance("Worker 心跳")
        while not self._stop.is_set():
            try:
                self.pipeline.reload_config()
                from .health import WORKER_STATUS_RUNNING
                self.store.heartbeat("worker", status=WORKER_STATUS_RUNNING, pid=os.getpid(),
                                     config_revision=self.pipeline.revision,
                                     config_error=self.pipeline.config_error,
                                     inflight=len(self._seen_inflight), concurrency=self.concurrency,
                                     paused=self.storage_paused, stalled=self.stalled(),
                                     monitor_stalled=self.monitor_stalled())
            except Exception as exc:  # 偶发的库锁冲突等；连续失败才让进程退出
                tolerance.failed(exc)
            else:
                tolerance.ok()
            await asyncio.sleep(PULSE_INTERVAL)

    async def _monitor(self) -> None:
        """周期检查：风控冷却、凭证探活、目录路径、待核验转存复查、每日事件。偶发错误记录后继续。"""
        tolerance = Tolerance("Worker 监控循环")
        self._monitor_at = time.monotonic()
        while not self._stop.is_set():
            try:
                await self._monitor_once()
            except Exception as exc:  # 这些检查都可以下一轮重试
                tolerance.failed(exc)
            else:
                tolerance.ok()
            finally:
                # 一轮（含其中的超时兜底）结束就推进；只有 _monitor_once 永久卡在某个调用上时才停止更新。
                self._monitor_at = time.monotonic()
            await asyncio.sleep(MONITOR_INTERVAL)

    def monitor_stalled(self, now: float | None = None) -> bool:
        """监控循环是否超过 MONITOR_STALL_SEC 没有推进完一轮（探针/目录读取挂死且超时兜底也失效时）。"""
        if self._monitor_at is None:
            return False
        now = time.monotonic() if now is None else now
        return now - self._monitor_at > MONITOR_STALL_SEC

    async def _monitor_once(self) -> None:
        self.check_stalled()
        self.check_cooldown()
        if time.time() >= self._next_auth_check and "cooldown" not in self._paused:
            await self.check_auth()
        if self._dir_paths_revision != self.pipeline.revision and time.time() >= self._next_dir_paths:
            await self.record_dir_paths()
        if not self.storage_paused and time.time() >= self._next_recheck:
            self._next_recheck = time.time() + RECHECK_SCAN_SEC
            try:
                await self.recheck_transfers()
            except Exception as exc:  # 复查失败不影响主链路
                log.warning("自动复查待核验转存失败：%s", exc)
        try:
            await self.pipeline.emit_daily()
        except Exception as exc:  # 日报失败不影响主链路
            log.warning("每日系统事件发送失败：%s", exc)
        self.start_periodic_extensions()

    def start_periodic_extensions(self) -> None:
        """触发声明了 ``periodic_tick`` 能力的已启用扩展。

        真实执行结束前保留在途标记，不因超时提前清除而重复开线程（避免慢盘持续阻塞默认线程池）；
        超过 ``MONITOR_STEP_TIMEOUT_SEC`` 仍在执行时仅告警一次。
        """
        now_mono = time.monotonic()
        for method in self.pipeline.reg.capabilities("periodic_tick", self.pipeline.cfg):
            key = id(getattr(method, "__self__", method))
            entry = self._periodic_tasks.get(key)
            if entry is not None:
                running, started_at, warned = entry
                if not running.done():
                    if not warned and now_mono - started_at > MONITOR_STEP_TIMEOUT_SEC:
                        log.warning("扩展周期任务运行已超过 %ss，继续等待其自然结束（不重复启动）", MONITOR_STEP_TIMEOUT_SEC)
                        self._periodic_tasks[key] = (running, started_at, True)
                    continue

            async def _run(fn=method, task_key=key) -> None:
                try:
                    with self.pipeline.scope():
                        result = fn()
                        if inspect.isawaitable(result):
                            await result
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # 扩展周期任务失败隔离
                    log.warning("扩展周期任务执行失败（已隔离）：%s", exc)
                finally:
                    cur = self._periodic_tasks.get(task_key)
                    if cur is not None and cur[0] is asyncio.current_task():
                        self._periodic_tasks.pop(task_key, None)

            self._periodic_tasks[key] = (asyncio.create_task(_run()), now_mono, False)

    async def record_dir_paths(self) -> None:
        """记录各目录别名在网盘中的路径，管理台与审批卡片据此显示真实去向。

        启动和配置变更后各读一次；失败时 60 秒后重试，期间页面退回显示别名。
        """
        revision, cfg = self.pipeline.revision, self.pipeline.cfg
        paths = {}
        try:
            storage = self.pipeline.reg.get_provider("storage", runtime.storage_name(None, cfg))
            for alias, cid in cfg["save_dirs"].items() if hasattr(storage, "dir_path") else ():
                path = await asyncio.wait_for(
                    asyncio.to_thread(storage.dir_path, str(cid)), timeout=MONITOR_STEP_TIMEOUT_SEC)
                if path:
                    paths[alias] = {"cid": str(cid), "path": path}
        except Exception as exc:  # 只影响展示
            if self._next_dir_paths == 0.0:
                # wait_for 超时抛的 TimeoutError 文本为空，退化成异常类型名，避免日志冒号后空白。
                log.warning("读取保存目录的网盘路径失败，页面暂时显示目录别名：%s", exc or type(exc).__name__)
            self._next_dir_paths = time.time() + 60
            return
        self.store.state_set("kernel", "save_dir_paths", paths)
        self._dir_paths_revision, self._next_dir_paths = revision, 0.0

    async def recheck_transfers(self, now: float | None = None) -> int:
        """转存请求已发出、核验时暂存目录没到齐的待人工任务：到点后放回队列做一次只读核验（不重发转存）。

        复查记录在 storage.auto_recheck（since / count / next_at，以及 result / stable：上次的核验结果、
        连续几次一样）。复查期间不提醒；连续 RECHECK_STABLE_TIMES 次核验结果都一样时（只到了一部分、一个文件
        都没到、到的文件对不上），等下去多半不会变，提前提醒一次（notified），之后照常复查；超过 24 小时仍未
        核验通过就不再自动复查（gave_up），没提醒过的这时才通知。
        返回本次放回队列的任务数。
        """
        now = time.time() if now is None else now
        queued = 0
        for row, ctx in self.store.transfers_to_recheck(now, RECHECK_FIRST_SEC, RECHECK_BATCH):
            ns = ctx.ns("storage")
            record = ns.get("auto_recheck") or {}
            since = record.get("since", row["updated_at"])
            if now - since > RECHECK_WINDOW_SEC:
                ns["auto_recheck"] = {**record, "since": since, "gave_up": True}
                ctx.log("24 小时内自动复查都没有核验通过，停止自动复查，请到网盘确认后处理")
                log.warning("任务 %s 自动复查 24 小时仍未核验通过，留给人工处理", ctx.task_id)
                if not record.get("notified"):
                    await self.pipeline.notify_uncertain(ctx)  # 复查期间没有提醒过，现在才通知
                self._save_recheck(ctx, error=row["error"])
                continue
            result = row["error"] or ""  # 上一次核验的结果，如「暂存目录有 0 项……」「已到 1/2 个文件……」
            if not record.get("notified"):
                stable = record.get("stable", 0) + 1 if record.get("result") == result else 1
                record = {**record, "since": since, "result": result, "stable": stable}
                ns["auto_recheck"] = record
            if not record.get("notified") and record["stable"] >= RECHECK_STABLE_TIMES:
                ns["auto_recheck"] = {**record, "notified": True}
                ctx.log(f"连续 {record['stable']} 次核验结果都没有变化，先提醒你处理，后台仍继续复查")
                log.info("任务 %s 转存连续 %d 次核验结果没有变化，提前提醒：%s", ctx.task_id, record["stable"], result)
                await self.pipeline.notify_uncertain(ctx)
                self._save_recheck(ctx, error=row["error"])
                continue
            count = record.get("count", 0) + 1
            ns["auto_recheck"] = {**record, "since": since, "count": count,
                                  "next_at": now + min(RECHECK_FIRST_SEC * 2 ** count, RECHECK_MAX_INTERVAL_SEC)}
            ns["auto_recheck_run"] = True
            ctx.state = TaskState.QUEUED
            ctx.log(f"自动只读核验转存（第 {count} 次），不重发转存请求")
            if not self._save_recheck(ctx, error=None):
                continue
            log.info("任务 %s 转存待核验，第 %d 次自动复查", ctx.task_id, count)
            queued += 1
        return queued

    def _save_recheck(self, ctx, *, error: str | None) -> bool:
        """保存复查记录；期间被人工处理了（状态或版本变了）就放弃，返回 False。"""
        try:
            self.store.update_task_context(ctx, expected=TaskState.NEED_MANUAL, error=error)
        except ValueError:
            return False
        return True

    # ------------------------------------------------------------------ #
    # 存储 Provider：凭证与风控冷却
    # ------------------------------------------------------------------ #
    def _storage(self, name: str | None = None):
        """按存储名查找 Provider（为空时取默认存储）；未注册时（如精简单元测试）返回 None。"""
        target = name or runtime.storage_name(None, self.pipeline.cfg)
        return self.pipeline.reg.providers.get("storage", {}).get(target) if target else None

    def _storage_name(self, ctx=None) -> str:
        return runtime.storage_name(ctx, self.pipeline.cfg)

    def _storage_label(self, name: str | None = None) -> str:
        storage = self._storage(name)
        if storage is not None and getattr(storage, "display_name", None):
            return str(storage.display_name)
        return name or self._storage_name()

    def _relogin_hint(self, name: str | None = None) -> str:
        """凭证失效时去哪里重新登录：存储 Provider 的 ``relogin_hint``，没有时给通用说明。"""
        storage = self._storage(name)
        return str(getattr(storage, "relogin_hint", None) or "到管理台检查存储凭证并重新登录")

    def _alert_key(self, kind: str, name: str | None = None) -> str:
        storage = self._storage(name)
        attr = "auth_alert_key" if kind == "auth" else "cooldown_alert_key"
        if storage is not None and getattr(storage, attr, None):
            return str(getattr(storage, attr))
        return f"{name or self._storage_name()}_{kind}"

    def _is_auth_failure(self, error: str | None, name: str | None = None) -> bool:
        storage = self._storage(name)
        return bool(storage is not None and hasattr(storage, "is_auth_failure") and storage.is_auth_failure(error))

    async def check_auth(self) -> None:
        """探活存储凭证并据此暂停/恢复转存；暂停期间缩短探活间隔以便尽快恢复。"""
        target = self._paused_storage.get("auth")
        storage = self._storage(target)
        if storage is not None and hasattr(storage, "probe_auth"):
            try:
                result = await asyncio.wait_for(
                    storage.probe_auth(), timeout=MONITOR_STEP_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                # 探活挂死：交给监控循环的 Tolerance 记录，本轮后续检查下一轮再做，不能卡死整个 _monitor。
                log.warning("存储 %s 凭证探活超过 %ss 未返回，本轮跳过", target or self._storage_name(),
                            MONITOR_STEP_TIMEOUT_SEC)
                raise
            if result.get("pause_reason"):
                self.pause_storage(result["pause_reason"], storage_name=target)
            elif result.get("resume"):
                self.resume_storage()
            interval = AUTH_PAUSED_CHECK_SEC if self.storage_paused else AUTH_CHECK_SEC
            self._next_auth_check = time.time() + interval
            for component, payload in result.get("heartbeats") or ():
                data = dict(payload)
                if data.pop("with_interval", False):
                    data["check_interval"] = interval
                self.store.heartbeat(component, **data)
            return
        self._next_auth_check = time.time() + AUTH_CHECK_SEC  # 这个存储没有凭证探活：只按间隔再检查

    def pause_storage(self, reason: str, kind: str = "auth", *, storage_name: str | None = None) -> None:
        if kind not in self._paused:
            log.warning("暂停转存/整理：%s", reason)
        self._paused[kind] = reason
        if storage_name:
            self._paused_storage[kind] = storage_name
        else:
            self._paused_storage.pop(kind, None)
        self.store.raise_alert(self._alert_key(kind, storage_name), reason, self.pipeline.notify_targets())

    def resume_storage(self, kind: str = "auth") -> None:
        name = self._paused_storage.pop(kind, None)
        label = self._storage_label(name)
        if self._paused.pop(kind, None):
            log.info("%s，继续转存/整理", f"{label} 凭证已恢复" if kind == "auth" else f"{label} 风控冷却结束")
        text = (f"{label} 凭证已恢复，转存与整理继续执行"
                if kind == "auth" else f"{label} 风控冷却结束，转存与整理继续执行")
        self.store.clear_alert(self._alert_key(kind, name), text, self.pipeline.notify_targets())

    def check_cooldown(self) -> None:
        """存储风控冷却期间暂停转存与整理（请求本来也会被拒），结束后自动继续。

        冷却记录在数据库里（见 core/cooldown.py）：先采用库里的（主进程重启前或 Web 进程触发的），再把本进程新触发的
        写回去。启动时已经没有冷却，就清掉上次留下的告警，否则它一直显示生效中，下次真的触发风控也不会再提醒。
        """
        storage = self._storage()
        if not cooldown.supported(storage):
            return
        starting, self._cooldown_checked = not self._cooldown_checked, True
        services = self.pipeline.services
        cooldown.pull(services, storage)
        cooling = cooldown.push(services, storage)
        if cooling:
            until, reason = cooling
            self.pause_storage(f"{self._storage_label()} 触发风控（{reason[:60]}），转存与整理暂停到 "
                               f"{time.strftime('%H:%M', time.localtime(until))}，之后自动继续", kind="cooldown")
        elif starting or "cooldown" in self._paused:
            self.resume_storage("cooldown")
