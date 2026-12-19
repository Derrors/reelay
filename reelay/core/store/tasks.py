"""任务快照与状态机：每次状态变更都落库，进程重启后按快照恢复。"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Callable

from ..contracts import PipelineContext, TaskState
from .base import DEDUP_MESSAGE, Database, _dump_ctx, _load_ctx, _locked


class TaskRepository(Database):
    """任务表的读写。"""

    def save_task(self, ctx: PipelineContext, *, error: str | None = None) -> None:
        """插入或更新任务快照 —— 每次状态变更都调它，保证库里是最新状态。

        Worker 执行任务时独占它（领取时检查过状态），所以不比较版本；人工操作等可能与 Worker 或另一个进程
        同时改同一个任务的写入用 ``update_task_context``。
        """
        with self._lock:
            with self._conn:
                staged = self._write_task(ctx, error=error)
            self._mark_staged(ctx, staged)

    def _write_task(self, ctx: PipelineContext, *, error: str | None = None) -> tuple[int, list[dict]]:
        """事务内写入，返回（新版本号, 新入 Outbox 的投递）；调用方负责提交，并在事务提交成功后
        再调用 ``_mark_staged`` 把它们写回 ctx。"""
        # 只把还没写进 Outbox 的投递意图入库，并在快照里标记 staged：已投递的行过期被清理后，
        # 再保存同一任务（重试、改识别、重新整理）不会把旧通知和事件重新放进队列。
        # 先在序列化副本里写入 staged，等外层事务真正 COMMIT 成功后再回写到原 ctx，
        # 这样同事务后续 SQL 或 COMMIT 失败回滚时，不会误把未入库的投递标成已入库。
        fresh = {key: delivery for key, delivery in ctx.meta.get("deliveries", {}).items()
                 if not delivery.get("staged")}
        data = _dump_ctx(ctx)
        if fresh:
            deliveries = {key: ({**delivery, "staged": True} if key in fresh else delivery)
                          for key, delivery in ctx.meta.get("deliveries", {}).items()}
            data = {**data, "meta": {**ctx.meta, "deliveries": deliveries}}
        version = self._write_task_row(ctx, fresh, json.dumps(data, ensure_ascii=False), error=error)
        return version, list(fresh.values())

    @staticmethod
    def _mark_staged(ctx: PipelineContext, written: tuple[int, list[dict]]) -> None:
        version, deliveries = written
        ctx.version = version
        for delivery in deliveries:
            delivery["staged"] = True

    def _write_task_row(self, ctx: PipelineContext, fresh: dict[str, dict], snapshot: str, *, error: str | None) -> int:
        parsed = ctx.parsed
        now = time.time()
        version = self._conn.execute(
            """
            INSERT INTO tasks (task_id, state, source, msg_id, title, snapshot,
                               error, retries, created_at, updated_at, version)
            VALUES (?,?,?,?,?,?,?,?,?,?,1)
            ON CONFLICT(task_id) DO UPDATE SET
                state=excluded.state,
                title=excluded.title,
                snapshot=excluded.snapshot,
                error=excluded.error,
                updated_at=excluded.updated_at,
                version=tasks.version+1
            RETURNING version
            """,
            (
                ctx.task_id,
                ctx.state.value,
                ctx.raw.source,
                ctx.raw.msg_id,
                parsed.title if parsed else None,
                snapshot,
                error,
                0,
                now,
                now,
            ),
        ).fetchone()[0]
        # 投递意图与权威任务状态同一事务提交，崩溃不会丢旁路事件。
        for key, delivery in fresh.items():
            self._conn.execute(
                """INSERT OR IGNORE INTO outbox
                (delivery_key, task_id, kind, event, target, snapshot, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (f"{ctx.task_id}:{key}", ctx.task_id, delivery["kind"], delivery["event"],
                 delivery["target"], snapshot, now, now),
            )
        # 尚未发送的准备阶段结束或退回待审批时，状态和释放占位一起提交，不能留下占位阻塞后续任务。
        if ctx.state in (TaskState.RECEIVED, TaskState.PENDING_APPROVAL, TaskState.SKIPPED,
                         TaskState.REJECTED, TaskState.FAILED) \
                and ctx.meta.get("storage", {}).get("phase") in (None, "preparing", "ready"):
            self._conn.execute("DELETE FROM resource_claims WHERE task_id=?", (ctx.task_id,))
        return version

    def defer_task(self, ctx: PipelineContext, *, until: float) -> None:
        """保存任务，并在 until 之前不让 Worker 领取（网盘暂时拒绝请求时用，不算失败）。"""
        with self._lock:
            with self._conn:
                written = self._write_task(ctx)
                self._conn.execute("UPDATE tasks SET not_before=? WHERE task_id=?", (until, ctx.task_id))
            self._mark_staged(ctx, written)

    def accept_task(self, ctx: PipelineContext) -> bool:
        """消息唯一键和任务快照一起提交；任一失败都回滚。"""
        key = f"{ctx.raw.source}:{ctx.raw.msg_id}"
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO dedup VALUES (?,?,?,?)",
                    (DEDUP_MESSAGE, key, ctx.task_id, time.time()),
                )
                if not cur.rowcount:
                    return False
                written = self._write_task(ctx)
            self._mark_staged(ctx, written)
        return True

    def set_state(self, task_id: str, state: TaskState, *, error: str | None = None,
                  expected: TaskState | None = None, version: int = 0, not_before: float = 0) -> bool:
        """原子更新状态列与快照，避免 Worker 从 snapshot 读到旧状态。

        expected / version 是调用方读出时的状态与版本号（version 为 0 不比较）：任务在这之后变了就不改，返回 False。
        依据读出的内容做决定的调用方（如人工忽略、审批超时）要带上 version，不能只比状态。
        """
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT snapshot, state, version FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if not row:
                return False
            if expected is not None and row["state"] != expected.value:
                return False
            if version and row["version"] != version:
                return False
            snapshot = json.loads(row["snapshot"])
            snapshot["state"] = state.value
            self._conn.execute(
                "UPDATE tasks SET state=?, snapshot=?, error=?, updated_at=?, not_before=?, version=version+1 "
                "WHERE task_id=?",
                (
                    state.value,
                    json.dumps(snapshot, ensure_ascii=False),
                    error,
                    time.time(),
                    not_before,
                    task_id,
                ),
            )
            return True

    def bump_retry(self, task_id: str) -> int:
        with self._lock, self._conn:
            row = self._conn.execute(
                "UPDATE tasks SET retries=retries+1, updated_at=? WHERE task_id=? RETURNING retries",
                (time.time(), task_id),
            ).fetchone()
        return int(row["retries"]) if row else 0

    def schedule_retry(
        self,
        task_id: str,
        retry_from: TaskState,
        *,
        max_retries: int,
        delay_for: Callable[[int], float],
        error: str | None = None,
    ) -> tuple[int, bool] | None:
        """把一个 FAILED 任务原子地计入自动重试并改回 retry_from、设置退避；或在超限时把计数钉到 max+1。

        整个“判断状态→自增计数→迁移状态/退避”在一个 BEGIN IMMEDIATE 事务里完成，避免 Worker 的
        bump_retry 与 set_state 两个事务之间被 Web/MCP 进程的人工重试（清零计数并改 QUEUED）插入，
        导致人工清零后又被盲增一次。任务在事务时已不是 FAILED（被人工处理/重试）则返回 None，不改任何计数。

        返回 ``(retries, scheduled)``：scheduled=True 表示已按退避重新排队；False 表示超过上限、
        保持 FAILED 且 retries=max_retries+1（failure_explainer 据此判定耗尽）。
        """
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT state, retries, snapshot FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if not row or row["state"] != TaskState.FAILED.value:
                return None
            count = int(row["retries"]) + 1
            if count <= max_retries:
                snapshot = json.loads(row["snapshot"])
                snapshot["state"] = retry_from.value
                self._conn.execute(
                    "UPDATE tasks SET state=?, snapshot=?, error=?, retries=?, updated_at=?, "
                    "not_before=?, version=version+1 WHERE task_id=?",
                    (retry_from.value, json.dumps(snapshot, ensure_ascii=False), error, count, now,
                     now + delay_for(count), task_id),
                )
                return count, True
            # 超限：保持 FAILED，把计数钉到 max+1（满足 retries > MAX_AUTO_RETRIES 的耗尽判定）。
            self._conn.execute(
                "UPDATE tasks SET retries=?, error=?, updated_at=?, version=version+1 WHERE task_id=?",
                (max_retries + 1, error, now, task_id),
            )
            return max_retries + 1, False

    @_locked
    def get_task(self, task_id: str) -> PipelineContext | None:
        row = self._conn.execute(
            "SELECT snapshot, version FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if not row:
            return None
        return _load_ctx(json.loads(row["snapshot"]), row["version"])

    @_locked
    def list_by_state(self, state: TaskState, limit: int = 50, *,
                      due_only: bool = False) -> list[sqlite3.Row]:
        """due_only=True 时跳过仍在退避期内的任务。"""
        due = " AND not_before<=?" if due_only else ""
        params = (state.value, time.time(), limit) if due_only else (state.value, limit)
        return self._conn.execute(
            "SELECT task_id, state, source, title, error, retries, updated_at, created_at "
            f"FROM tasks WHERE state=?{due} ORDER BY updated_at ASC LIMIT ?",
            params,
        ).fetchall()

    @_locked
    def list_task_contexts(
        self,
        states: list[TaskState],
        limit: int = 200,
        *,
        descending: bool = True,
    ) -> list[tuple[dict[str, Any], PipelineContext]]:
        """一次 SQL 取回任务摘要与完整快照，避免收件箱、建议上下文与订阅匹配的 N+1 get_task 查询。"""
        if not states:
            return []
        order = "DESC" if descending else "ASC"
        placeholders = ",".join("?" * len(states))
        rows = self._conn.execute(
            "SELECT task_id, state, source, title, error, retries, created_at, updated_at, version, snapshot "
            f"FROM tasks WHERE state IN ({placeholders}) ORDER BY updated_at {order} LIMIT ?",
            (*(item.value for item in states), max(1, min(int(limit), 5000))),
        ).fetchall()
        return [self._row_context(row) for row in rows]

    @_locked
    def task_shows(self, state: TaskState) -> list[tuple[str, str | None, Any]]:
        """某状态下各任务的 (task_id, 片名, TMDB 编号)：只读两列与一个 JSON 字段，不反序列化整个快照。"""
        return [tuple(row) for row in self._conn.execute(
            "SELECT task_id, title, json_extract(snapshot, '$.parsed.raw_fields.tmdbid') FROM tasks WHERE state=?",
            (state.value,))]

    @_locked
    def task_contexts(self, task_ids: list[str]) -> list[PipelineContext]:
        """按编号批量取任务快照（不存在的跳过）。"""
        out = []
        for start in range(0, len(task_ids), 500):
            chunk = task_ids[start:start + 500]
            rows = self._conn.execute(
                f"SELECT snapshot, version FROM tasks WHERE task_id IN ({','.join('?' * len(chunk))})", chunk)
            out += [_load_ctx(json.loads(row["snapshot"]), row["version"]) for row in rows]
        return out

    @staticmethod
    def _row_context(row: sqlite3.Row) -> tuple[dict[str, Any], PipelineContext]:
        item = dict(row)
        snapshot = item.pop("snapshot")
        return item, _load_ctx(json.loads(snapshot), item["version"])

    def iter_task_contexts(self, state: TaskState, *, batch: int = 200):
        """逐批读出某个状态的全部任务（摘要与完整快照），按更新时间从早到晚；不设总数上限，每批单独持锁，
        批与批之间别的写入照常进行。生成器：调用方可以在批与批之间让出事件循环。"""
        after: tuple[float, str] = (-1.0, "")
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT task_id, state, source, title, error, retries, created_at, updated_at, version, snapshot "
                    "FROM tasks WHERE state=? AND (updated_at, task_id) > (?, ?) ORDER BY updated_at, task_id LIMIT ?",
                    (state.value, *after, batch)).fetchall()
            if not rows:
                return
            for row in rows:
                yield self._row_context(row)
            after = (rows[-1]["updated_at"], rows[-1]["task_id"])

    @_locked
    def transfers_to_recheck(self, now: float, first_after: float, limit: int = 100
                             ) -> list[tuple[dict[str, Any], PipelineContext]]:
        """到了自动复查时间、转存请求已发出（有清单、停在 receiving）的待人工任务，最早到期的在前。

        没有复查记录的任务从转为待人工（updated_at）起 first_after 秒后到期；已经放弃复查的不再取出，
        所以积压很多放弃了的任务也不会挤掉新的待核验任务。
        """
        rows = self._conn.execute(
            "SELECT task_id, state, source, title, error, retries, created_at, updated_at, version, snapshot, "
            "coalesce(json_extract(snapshot,'$.meta.storage.auto_recheck.next_at'), "
            "         coalesce(json_extract(snapshot,'$.meta.storage.auto_recheck.since'), updated_at) + ?) AS due "
            "FROM tasks WHERE state=? "
            "AND json_extract(snapshot,'$.meta.storage.phase')='receiving' "
            "AND json_extract(snapshot,'$.meta.storage.manifest') IS NOT NULL "
            "AND coalesce(json_extract(snapshot,'$.meta.storage.auto_recheck.gave_up'), 0)=0 "
            "AND due<=? ORDER BY due LIMIT ?",
            (first_after, TaskState.NEED_MANUAL.value, now, limit)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item.pop("due")
            snapshot = item.pop("snapshot")
            out.append((item, _load_ctx(json.loads(snapshot), item["version"])))
        return out

    @_locked
    def list_tasks(
        self,
        *,
        state: TaskState | None = None,
        states: list[TaskState] | None = None,
        source: str | None = None,
        query: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """管理端任务列表；返回轻量摘要（含展示用的媒体字段），不泄露完整分享链接与凭证。"""
        clauses: list[str] = []
        params: list[Any] = []
        wanted = [*(states or []), *([state] if state else [])]
        if wanted:
            clauses.append(f"state IN ({','.join('?' * len(wanted))})")
            params.extend(item.value for item in wanted)
        if source:
            clauses.append("source=?")
            params.append(source)
        if query:
            clauses.append("(title LIKE ? OR source LIKE ? OR task_id LIKE ? OR error LIKE ?)")
            like = f"%{query}%"
            params.extend((like, like, like, like))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.extend((max(1, min(limit, 500)), max(0, offset)))
        rows = self._conn.execute(
            "SELECT task_id, state, source, msg_id, title, error, retries, created_at, updated_at, "
            "json_extract(snapshot,'$.parsed.media_type') AS media_type, "
            "json_extract(snapshot,'$.parsed.year') AS year, "
            "json_extract(snapshot,'$.parsed.season') AS season, "
            "json_extract(snapshot,'$.parsed.episodes') AS episodes, "
            "json_extract(snapshot,'$.parsed.resolution') AS resolution, "
            "json_extract(snapshot,'$.parsed.size') AS size, "
            "json_extract(snapshot,'$.parsed.raw_fields.poster_path') AS poster_path, "
            "json_extract(snapshot,'$.parsed.raw_fields.backdrop_path') AS backdrop_path, "
            "json_extract(snapshot,'$.parsed.raw_fields.rating') AS rating, "
            "json_extract(snapshot,'$.save_dir_alias') AS save_dir_alias, "
            "json_extract(snapshot,'$.meta.storage.manifest.pairs') AS episode_pairs "
            f"FROM tasks{where} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            tuple(params),
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["episodes"] = json.loads(item["episodes"]) if item["episodes"] else []
            item["episode_pairs"] = json.loads(item["episode_pairs"]) if item["episode_pairs"] else []
            items.append(item)
        return items

    @_locked
    def get_task_record(self, task_id: str) -> dict[str, Any] | None:
        """管理端任务详情：数据库列 + 上下文快照（交给外部 Agent 时由 agent_tools 去掉分享码与访问码）。"""
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["context"] = json.loads(data.pop("snapshot"))
        return data

    def update_task_context(self, ctx: PipelineContext, *, error: str | None = None,
                            expected: TaskState | None = None, reset_retries: bool = False) -> None:
        """人工操作或后台复查修改任务后持久化完整上下文（乐观并发）。

        expected 是读出时的状态；ctx.version 是读出时的版本号（从库里读出的 ctx 都带着）。任务在这期间被
        别处改过——状态变了，或同一状态下的其他修改（如另一个进程的批准、修正、超时提醒）——都抛 ValueError，
        不会悄悄覆盖对方的结果。
        """
        with self._lock:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute("SELECT state, version FROM tasks WHERE task_id=?",
                                         (ctx.task_id,)).fetchone()
                if expected is not None and (not row or row["state"] != expected.value):
                    raise ValueError("任务状态已变化，请刷新后重试")
                # ctx.version 为 0：上下文是新建的、没从库里读过（库里的任务版本从 1 起），没有可比的版本
                if row and ctx.version and row["version"] != ctx.version:
                    raise ValueError("任务已被其他操作修改，请刷新后重试")
                written = self._write_task(ctx, error=error)
                if reset_retries:
                    self._conn.execute("UPDATE tasks SET retries=0, not_before=0 WHERE task_id=?", (ctx.task_id,))
            self._mark_staged(ctx, written)

    def refresh_snapshot(self, ctx: PipelineContext) -> bool:
        """只替换片名与快照，不改状态和更新时间（审批超时计时、入库统计照旧）。

        按 ctx.version 比较：读出之后任务被任何其他写入改过则放弃，返回 False。
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "UPDATE tasks SET title=?, snapshot=?, version=version+1 WHERE task_id=? AND state=? AND version=? "
                "RETURNING version",
                (ctx.parsed.title if ctx.parsed else None, json.dumps(_dump_ctx(ctx), ensure_ascii=False),
                 ctx.task_id, ctx.state.value, ctx.version)).fetchone()
        if row is None:
            return False
        ctx.version = row[0]
        return True

    def prune_tasks(self, before: float) -> int:
        """删除这之前结束的已忽略、已拒绝任务（runtime.task_retention_days）。去重记录在 dedup 表，不受影响。
        已入库（媒体库由它们汇总）、失败与待人工处理的任务不删。"""
        with self._lock, self._conn:
            return self._conn.execute(
                "DELETE FROM tasks WHERE state IN (?,?) AND updated_at<? "
                "AND task_id NOT IN (SELECT task_id FROM resource_claims)",
                (TaskState.SKIPPED.value, TaskState.REJECTED.value, before)).rowcount

    def prune_orphans(self) -> int:
        """清掉已经没有用的附属记录：已过期的登录会话、任务已被清理的 Bot 审批卡片。返回删除的行数。"""
        with self._lock, self._conn:
            sessions = self._conn.execute("DELETE FROM web_sessions WHERE expires_at<?", (time.time(),)).rowcount
            cards = self._conn.execute("DELETE FROM bot_cards WHERE task_id NOT IN (SELECT task_id FROM tasks)").rowcount
        return sessions + cards

    @_locked
    def counts_by_state(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT state, COUNT(*) c FROM tasks GROUP BY state"
        ).fetchall()
        return {r["state"]: r["c"] for r in rows}

    @_locked
    def list_recent_updated(self, limit: int = 200) -> list[sqlite3.Row]:
        """最近更新任务的轻量指纹，供 SSE 观察者判断任务是否有推进。"""
        return self._conn.execute(
            "SELECT task_id, state, updated_at FROM tasks "
            "ORDER BY updated_at DESC LIMIT ?",
            (max(1, min(int(limit), 500)),),
        ).fetchall()

    # 中断时停在中间态的任务回到可以重新领取的阶段（见 recover_interrupted）
    _RECOVER = ((TaskState.PARSED, TaskState.RECEIVED), (TaskState.SAVING, TaskState.QUEUED),
                (TaskState.ORGANIZING, TaskState.STORED))

    def recover_interrupted(self) -> int:
        """主进程启动时把中断的中间态放回可领取的阶段：识别到一半的重新识别；没有转存清单的 saving 还没发出转存
        （清单先于写请求落库）、有清单的按检查点只核验；整理到一半的按文件实际位置续跑。

        只改状态，不改更新时间与 ``not_before``：退避中、被网盘推迟的任务仍要等到点，由 Worker 的轮询按时领取。
        返回改动的任务数。
        """
        changed = 0
        with self._lock, self._conn:
            for old, new in self._RECOVER:
                changed += self._conn.execute(
                    "UPDATE tasks SET state=?, snapshot=json_set(snapshot,'$.state',?), version=version+1 "
                    "WHERE state=?", (new.value, new.value, old.value)).rowcount
        return changed
