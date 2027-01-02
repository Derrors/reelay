"""只读统计：日报、媒体库、来源质量、统计页与追更用到的汇总查询。"""
from __future__ import annotations

from typing import Any

from .. import jsonlib
from ..contracts import TaskState
from ..media import planned_pairs
from .base import _load_ctx, _locked
from .tasks import TaskRepository


class ReportRepository(TaskRepository):
    """汇总查询。"""

    @_locked
    def done_snapshots(self, query: str | None = None, media_type: str | None = None) -> list[dict[str, Any]]:
        """已入库任务的快照与入库时间（媒体库用），最近入库在前；不限条数，按作品汇总后才是展示的单位。

        只含 ``library.group_library`` 用到的字段（轨迹、原文等大字段不读）；库没有变化时复用上一次的结果，
        结果是共享的，只能读。
        """
        return self._cached(("done_snapshots", query, media_type), lambda: self._load_done_snapshots(query, media_type))

    def _load_done_snapshots(self, query: str | None, media_type: str | None) -> list[dict[str, Any]]:
        where, args = "state=?", [TaskState.DONE.value]
        if query:
            where += " AND title LIKE ?"
            args.append(f"%{query}%")
        if media_type:
            where += " AND json_extract(snapshot,'$.parsed.media_type')=?"
            args.append(media_type)
        # 在 SQLite 里取出需要的子树，不把整份快照读进 Python 解析
        rows = self._conn.execute(
            "SELECT updated_at, json_extract(snapshot,'$.save_dir_alias') alias, "
            "json_extract(snapshot,'$.parsed') parsed, json_extract(snapshot,'$.meta.storage.landed') landed, "
            "COALESCE(json_extract(snapshot,'$.meta.storage.provider'),"
            " json_extract(snapshot,'$.meta.storage.identity.provider'), 'p115') provider, "
            "json_extract(snapshot,'$.meta.storage.manifest.pairs') pairs, "
            "json_extract(snapshot,'$.meta.storage.manifest.files') manifest_files, "
            "json_extract(snapshot,'$.meta.tmdb.kind') tmdb_kind, "
            "json_extract(snapshot,'$.meta.organize.plan') plan, "
            "json_extract(snapshot,'$.meta.organize.conflicts') conflicts, "
            "json_extract(snapshot,'$.meta.organize.skipped_ids') skipped_ids, "
            f"json_extract(snapshot,'$.meta.external_library.movie_force_approved') movie_force_approved FROM tasks WHERE {where} ORDER BY updated_at DESC", args)
        def load(text: str | None) -> Any:
            return jsonlib.loads(text) if text else None

        out = []
        for r in rows:
            out.append({"updated_at": r["updated_at"], "save_dir_alias": r["alias"], "parsed": load(r["parsed"]),
                        "meta": {"storage": {"provider": r["provider"], "landed": load(r["landed"]),
                                             "manifest": {"pairs": load(r["pairs"]), "files": load(r["manifest_files"])}},
                                 "tmdb": {"kind": r["tmdb_kind"]} if r["tmdb_kind"] else {},
                                 "external_library": {"movie_force_approved": True} if r["movie_force_approved"] else {},
                                 "organize": {"plan": load(r["plan"]), "conflicts": load(r["conflicts"]),
                                              "skipped_ids": load(r["skipped_ids"])}}})
        return out

    @_locked
    def task_stats(self, since: float) -> dict[str, Any]:
        """统计页：时间窗口内按天、按状态的任务数与任务最多的片名，以及已入库任务记下的体积（文本，如「15.1 GB」）。"""
        daily = [dict(r) for r in self._conn.execute(
            "SELECT substr(datetime(updated_at,'unixepoch','localtime'),1,10) d, state, COUNT(*) n FROM tasks "
            "WHERE updated_at>=? GROUP BY d, state ORDER BY d", (since,))]
        top = [dict(r) for r in self._conn.execute(
            "SELECT title, COUNT(*) count, SUM(state='done') done FROM tasks WHERE updated_at>=? AND title<>'' "
            "GROUP BY title ORDER BY count DESC LIMIT 15", (since,))]
        sizes = self._cached("done_sizes", lambda: tuple(r[0] for r in self._conn.execute(
            "SELECT json_extract(snapshot,'$.parsed.size') FROM tasks WHERE state='done' "
            "AND json_extract(snapshot,'$.parsed.size') IS NOT NULL")))
        return {"daily": daily, "top_titles": top, "done_sizes": list(sizes)}

    @_locked
    def snapshots_since(self, since: float, limit: int = 20000, *, include_raw: bool = False) -> list[dict[str, Any]]:
        """时间窗口内新收任务的轻量快照与当前状态（来源质量统计与建议用）。

        在 SQLite 侧通过 ``json_extract`` 只投影 ``library.source_quality`` 实际用到的字段，避免反序列化整份大快照；
        仅当旧快照缺失结构化 ``skip_reason`` 且 ``state='skipped'`` 时，用 ``json_each`` 兜底检查 ``trail``
        （自动解码历史上可能以 ``\\uXXXX`` 转义存储的中文）。``include_raw=True`` 时额外为被拒/跳过任务投影 ``raw.text``。
        """
        raw_col = (
            ", CASE WHEN state IN ('rejected','skipped') THEN json_extract(snapshot,'$.raw.text') END AS raw_text"
            if include_raw else ""
        )
        sql = (
            "SELECT state, source, "
            "json_extract(snapshot,'$.parsed.is_ad') AS is_ad, "
            "json_extract(snapshot,'$.parsed.is_media') AS is_media, "
            "json_extract(snapshot,'$.parsed.resolution') AS resolution, "
            "json_extract(snapshot,'$.meta.task.skip_reason') AS skip_reason, "
            "json_extract(snapshot,'$.meta.parse.prefilter') AS prefilter, "
            "json_extract(snapshot,'$.meta.parse.fallback') AS fallback, "
            "json_extract(snapshot,'$.meta.share.status') AS share_status, "
            "json_type(snapshot,'$.meta.tmdb.matched') IS NOT NULL AS tmdb_has_matched, "
            "json_extract(snapshot,'$.meta.tmdb.matched') AS tmdb_matched, "
            "json_extract(snapshot,'$.meta.tmdb.note') AS tmdb_note, "
            "json_extract(snapshot,'$.meta.tmdb.error') AS tmdb_error, "
            "CASE WHEN state='skipped' AND json_extract(snapshot,'$.meta.task.skip_reason') IS NULL "
            "  AND json_type(snapshot,'$.trail')='array' "
            "  THEN EXISTS(SELECT 1 FROM json_each(snapshot,'$.trail') WHERE instr(CAST(value AS TEXT),'去重命中')>0) "
            "  ELSE 0 END AS legacy_dup, "
            "CASE WHEN state='skipped' AND json_extract(snapshot,'$.meta.task.skip_reason') IS NULL "
            "  AND json_type(snapshot,'$.trail')='array' "
            "  THEN EXISTS(SELECT 1 FROM json_each(snapshot,'$.trail') WHERE instr(CAST(value AS TEXT),'过滤：')>0) "
            "  ELSE 0 END AS legacy_filtered"
            f"{raw_col} "
            "FROM tasks WHERE created_at>=? AND task_id NOT LIKE 'daily-%' "
            "ORDER BY created_at DESC LIMIT ?"
        )
        out: list[dict[str, Any]] = []
        for r in self._conn.execute(sql, (since, limit)):
            parsed: dict[str, Any] = {}
            if r["is_ad"]:
                parsed["is_ad"] = True
            if r["is_media"]:
                parsed["is_media"] = True
            if r["resolution"] is not None:
                parsed["resolution"] = r["resolution"]
            meta: dict[str, Any] = {}
            if r["skip_reason"] is not None:
                meta["task"] = {"skip_reason": r["skip_reason"]}
            parse_ns: dict[str, Any] = {}
            if r["prefilter"]:
                parse_ns["prefilter"] = r["prefilter"]
            if r["fallback"]:
                parse_ns["fallback"] = bool(r["fallback"])
            if parse_ns:
                meta["parse"] = parse_ns
            if r["share_status"] is not None:
                meta["share"] = {"status": r["share_status"]}
            tmdb_ns: dict[str, Any] = {}
            if r["tmdb_has_matched"]:
                tmdb_ns["matched"] = bool(r["tmdb_matched"])
            if r["tmdb_note"]:
                tmdb_ns["note"] = r["tmdb_note"]
            if r["tmdb_error"]:
                tmdb_ns["error"] = r["tmdb_error"]
            if tmdb_ns:
                meta["tmdb"] = tmdb_ns
            trail: list[str] = []
            if r["legacy_dup"]:
                trail.append("去重命中")
            elif r["legacy_filtered"]:
                trail.append("过滤：")
            snap: dict[str, Any] = {
                "state": r["state"],
                "source": r["source"],
                "parsed": parsed,
                "meta": meta,
                "trail": trail,
            }
            if include_raw and r["raw_text"] is not None:
                snap["raw"] = {"text": r["raw_text"]}
            out.append(snap)
        return out

    @_locked
    def titles_since(self, since: float) -> list[dict[str, Any]]:
        """时间窗口内收到的影视资源按片名汇总（不含广告与被过滤的），供日报写「本周新收几部剧」。"""
        return [dict(r) for r in self._conn.execute(
            "SELECT title, json_extract(snapshot,'$.parsed.media_type') media_type, COUNT(*) count, "
            "SUM(state='done') done FROM tasks WHERE created_at>=? AND title IS NOT NULL "
            "AND state NOT IN ('rejected','skipped') GROUP BY title ORDER BY count DESC", (since,))]

    @_locked
    def replaced_file_keys(self) -> frozenset[tuple[str, str]]:
        """按存储命名空间 ``(provider, file_id)`` 隔离的已移除文件键集合：避免不同网盘间相同 file_id 互相误隐藏。"""
        done = TaskState.DONE.value
        p_expr = (
            "COALESCE(json_extract(tasks.snapshot,'$.meta.storage.provider'),"
            " json_extract(tasks.snapshot,'$.meta.storage.identity.provider'), 'p115')"
        )
        return self._cached("replaced_file_keys", lambda: frozenset((str(r[0]), str(r[1])) for r in self._conn.execute(
            f"SELECT {p_expr}, json_extract(c.value,'$.existing_id') FROM tasks, "
            f"json_each(tasks.snapshot,'$.meta.organize.conflicts') c "
            f"WHERE tasks.state=? AND json_extract(c.value,'$.action') IN ('replace','upgrade') "
            f"UNION "
            f"SELECT {p_expr}, s.value FROM tasks, json_each(tasks.snapshot,'$.meta.organize.skipped_ids') s "
            f"WHERE tasks.state=? "
            f"UNION "
            f"SELECT {p_expr}, COALESCE(json_extract(c.value,'$.incoming_id'), json_extract(p.value,'$.src_id')) FROM tasks, "
            f"json_each(tasks.snapshot,'$.meta.organize.conflicts') c, "
            f"json_each(tasks.snapshot,'$.meta.organize.plan') p "
            f"WHERE tasks.state=? AND json_extract(c.value,'$.action')='skip' "
            f"AND (COALESCE(json_extract(p.value,'$.target_dir'),'') || '/' || COALESCE(json_extract(p.value,'$.target_name'),''))"
            f"=json_extract(c.value,'$.target')",
            (done, done, done)) if r[1] is not None))

    @_locked
    def title_media_types(self) -> dict[str, str]:
        """已入库片名 → 识别出的媒体类型（追更提醒显示类型图标用）。结果共享，调用方只读。"""
        return self._cached("title_media_types", lambda: {r["title"]: r["media_type"] for r in self._conn.execute(
            "SELECT title, json_extract(snapshot,'$.parsed.media_type') media_type FROM tasks "
            "WHERE state=? AND title IS NOT NULL AND media_type IS NOT NULL ORDER BY updated_at",
            (TaskState.DONE.value,))})

    @_locked
    def library_titles(self, media_type: str) -> list[str]:
        """已入库任务的片名（按识别出的媒体类型）。"""
        return list(self._cached(("library_titles", media_type), lambda: tuple(r["title"] for r in self._conn.execute(
            "SELECT DISTINCT title FROM tasks WHERE state=? AND title IS NOT NULL "
            "AND json_extract(snapshot,'$.parsed.media_type')=?", (TaskState.DONE.value, media_type)))))

    @_locked
    def work_genres(self, tmdbid: int | None, titles: list[str]) -> tuple[list[int], str | None] | None:
        """最近一条属于这部作品（同一 tmdbid，没有时同片名）的任务记下的（TMDB 题材 ID, 媒体类型）。"""
        if tmdbid:
            where, args = "json_extract(snapshot,'$.parsed.raw_fields.tmdbid')=?", [int(tmdbid)]
        elif titles:
            where, args = f"title IN ({','.join('?' * len(titles))})", list(titles)
        else:
            return None
        row = self._conn.execute(
            f"SELECT json_extract(snapshot,'$.parsed.genre_ids') g, json_extract(snapshot,'$.parsed.media_type') m "
            f"FROM tasks WHERE {where} ORDER BY updated_at DESC LIMIT 1", args).fetchone()
        return (jsonlib.loads(row["g"] or "[]"), row["m"]) if row else None


    @_locked
    def latest_backdrop(self) -> str | None:
        """最近入库、带 TMDB 剧照的作品的剧照路径（管理台的毛玻璃背景）；没有时为 None。"""
        row = self._conn.execute(
            "SELECT json_extract(snapshot,'$.parsed.raw_fields.backdrop_path') AS b FROM tasks "
            "WHERE state=? AND json_extract(snapshot,'$.parsed.raw_fields.backdrop_path') IS NOT NULL "
            "ORDER BY updated_at DESC LIMIT 1", (TaskState.DONE.value,)).fetchone()
        return row["b"] if row else None


    @_locked
    def recent_counts(self, since: float) -> dict[str, int]:
        """检片台过去 N 小时新收与入库条数：只做带索引的 COUNT(*)，不反序列化任务快照。"""
        received = self._conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE created_at>=?", (since,)).fetchone()[0]
        done = self._conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE state=? AND updated_at>=?",
            (TaskState.DONE.value, since)).fetchone()[0]
        return {"received_24h": int(received), "done_24h": int(done)}

    @_locked
    def subscription_metadata(self, tmdbids: list[int], titles: list[str]) -> dict[str, Any]:
        """批量查订阅列表所需的历史片名、海报剧照与题材，替代逐条循环里的三次全表 JSON 扫描。"""
        by_tmdbid: dict[int, dict[str, Any]] = {}
        unique_ids = sorted({int(x) for x in tmdbids if x})
        if unique_ids:
            placeholders = ",".join("?" * len(unique_ids))
            rows = self._conn.execute(
                "SELECT json_extract(snapshot,'$.parsed.raw_fields.tmdbid') AS tid, title, "
                "json_extract(snapshot,'$.parsed.raw_fields.poster_path') AS poster_path, "
                "json_extract(snapshot,'$.parsed.raw_fields.backdrop_path') AS backdrop_path, "
                "json_extract(snapshot,'$.parsed.genre_ids') AS g, "
                "json_extract(snapshot,'$.parsed.media_type') AS m "
                f"FROM tasks WHERE json_extract(snapshot,'$.parsed.raw_fields.tmdbid') IN ({placeholders}) "
                "ORDER BY updated_at DESC",
                unique_ids,
            ).fetchall()
            for row in rows:
                tid = int(row["tid"])
                entry = by_tmdbid.setdefault(tid, {
                    "titles": set(), "poster_path": None, "backdrop_path": None, "genres": None,
                })
                if row["title"]:
                    entry["titles"].add(row["title"])
                if entry["genres"] is None:
                    entry["genres"] = (jsonlib.loads(row["g"] or "[]"), row["m"])
                if entry["poster_path"] is None and row["poster_path"] is not None:
                    entry["poster_path"] = row["poster_path"]
                    entry["backdrop_path"] = row["backdrop_path"]
        by_title: dict[str, tuple[list[int], str | None]] = {}
        unique_titles = sorted({t for t in titles if t})
        if unique_titles:
            placeholders = ",".join("?" * len(unique_titles))
            rows = self._conn.execute(
                "SELECT title, json_extract(snapshot,'$.parsed.genre_ids') AS g, "
                "json_extract(snapshot,'$.parsed.media_type') AS m "
                f"FROM tasks WHERE title IN ({placeholders}) ORDER BY updated_at DESC",
                unique_titles,
            ).fetchall()
            for row in rows:
                if row["title"] not in by_title:
                    by_title[row["title"]] = (jsonlib.loads(row["g"] or "[]"), row["m"])
        return {"by_tmdbid": by_tmdbid, "by_title": by_title}

    @_locked
    def summary_since(self, since: float) -> dict[str, Any]:
        """日报数据：时间窗口内新收与完成的任务，以及当前待处理积压。"""
        received = {r["state"]: r["c"] for r in self._conn.execute(
            "SELECT state, COUNT(*) c FROM tasks WHERE created_at>=? GROUP BY state", (since,))}
        done = []
        for r in self._conn.execute(
                "SELECT task_id, title, source, snapshot FROM tasks WHERE state=? AND updated_at>=? "
                "ORDER BY updated_at DESC LIMIT 20", (TaskState.DONE.value, since)):
            ctx = _load_ctx(jsonlib.loads(r["snapshot"]))
            done.append({"task_id": r["task_id"], "title": r["title"], "source": r["source"],
                         "media_type": ctx.parsed.media_type if ctx.parsed else None,
                         "pairs": [list(pair) for pair in planned_pairs(ctx)]})
        current = self.counts_by_state()
        return {
            "since": since,
            "received": sum(received.values()),
            "received_by_state": received,
            "done": done,
            "done_count": self._conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE state=? AND updated_at>=?",
                (TaskState.DONE.value, since)).fetchone()[0],
            "pending_approval": current.get(TaskState.PENDING_APPROVAL.value, 0),
            "need_manual": current.get(TaskState.NEED_MANUAL.value, 0),
            "failed": current.get(TaskState.FAILED.value, 0),
        }
