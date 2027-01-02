"""三层去重与资源占位：消息级、资源级（分享）、内容级（集）。

内容级的键是「目标前缀:规范片名|年份|TMDB|Sxx|Exx」（作品部分见 core/works.py）：同名的不同作品（如翻拍剧）
不会互相当成已入库；判断是不是同一部按 works.same。
"""
from __future__ import annotations

import re
import time

from .. import jsonlib, works
from ..contracts import PipelineContext
from ..media import episode_of, file_resolution_rank, is_subtitle_entry, resolution_rank
from .base import DEDUP_EPISODE, DEDUP_MESSAGE, DEDUP_SHARE, _locked
from .tasks import TaskRepository


def _snapshot_work(data: dict) -> dict | None:
    """从任务快照解析作品身份（用于 skip 回滚与迁移校验，防止不同 TMDB 的同名翻拍串认所有权）。"""
    meta = data.get("meta") or {}
    storage = meta.get("storage") or {}
    identity = storage.get("identity") or {}
    if isinstance(identity.get("work"), dict) and identity["work"].get("title"):
        return identity["work"]
    p = data.get("parsed") or {}
    title = p.get("title") or identity.get("title")
    if not title:
        return None
    raw = p.get("raw_fields") or {}
    tmdb_ns = meta.get("tmdb") or {}
    kind = tmdb_ns.get("kind") or ("tv" if p.get("media_type") != "movie" else "movie")
    return works.identity(title, p.get("year"), raw.get("tmdbid"), kind=kind)


def _snapshot_file_matches_pair(data: dict, file_id: str, season: int, ep: int) -> bool:
    """核验任务快照中的 ``file_id`` 确实对应指定的 ``(season, ep)``。"""
    meta = data.get("meta") or {}
    storage = meta.get("storage") or {}
    fid = str(file_id)
    manifest_files = (storage.get("manifest") or {}).get("files") or ()
    matched_mf = [
        f for f in manifest_files
        if isinstance(f, dict) and not is_subtitle_entry(f) and f.get("id") is not None and str(f["id"]) == fid
    ]
    if matched_mf:
        for f in matched_mf:
            if type(f.get("season")) is int and type(f.get("episode")) is int:
                return (int(f["season"]), int(f["episode"])) == (season, ep)
    landed = storage.get("landed") or ()
    for f in landed:
        if isinstance(f, dict) and not is_subtitle_entry(f) and f.get("id") is not None and str(f["id"]) == fid:
            name = f.get("name") or ""
            if name:
                file_s, file_e = episode_of(name)
                if file_e is not None:
                    p = data.get("parsed") or {}
                    eff_s = file_s if file_s is not None else (p.get("season") if p.get("season") is not None else 1)
                    return (int(eff_s), int(file_e)) == (season, ep)
    identity = storage.get("identity") or {}
    pairs = identity.get("pairs")
    if pairs:
        return any(int(ps) == season and int(pe) == ep for ps, pe in pairs)
    p = data.get("parsed") or {}
    p_eps = p.get("episodes") or identity.get("episodes") or ()
    p_season = p.get("season") if p.get("season") is not None else (identity.get("season") if identity.get("season") is not None else 1)
    return int(p_season) == season and ep in p_eps


def _snapshot_file_pair(data: dict, file_id: str) -> tuple[int, int] | None:
    """从任务快照反查具体 ``file_id`` 所属的 ``(season, ep)``（用于精确撤销被覆盖删掉的单集去重归属）。"""
    meta = data.get("meta") or {}
    storage = meta.get("storage") or {}
    fid = str(file_id)
    for f in (storage.get("manifest") or {}).get("files") or ():
        if isinstance(f, dict) and not is_subtitle_entry(f) and f.get("id") is not None and str(f["id"]) == fid:
            if type(f.get("season")) is int and type(f.get("episode")) is int:
                return int(f["season"]), int(f["episode"])
    p = data.get("parsed") or {}
    identity = storage.get("identity") or {}
    default_s = p.get("season") if p.get("season") is not None else (identity.get("season") if identity.get("season") is not None else 1)
    for f in storage.get("landed") or ():
        if isinstance(f, dict) and not is_subtitle_entry(f) and f.get("id") is not None and str(f["id"]) == fid:
            name = f.get("name") or ""
            if name:
                file_s, file_e = episode_of(name)
                if file_e is not None:
                    return int(file_s if file_s is not None else default_s), int(file_e)
    pairs = identity.get("pairs")
    if isinstance(pairs, list) and len(pairs) == 1 and len(pairs[0]) == 2:
        return int(pairs[0][0]), int(pairs[0][1])
    eps = p.get("episodes") or identity.get("episodes") or ()
    if len(eps) == 1:
        return int(default_s), int(eps[0])
    return None


def _snapshot_pair_file_ids(data: dict, season: int, ep: int) -> set[str]:
    """从任务快照取出具体 ``(season, ep)`` 对应的落地文件 ID 集合（合集内其余集仍存活不代替本集作证）。"""
    meta = data.get("meta") or {}
    storage = meta.get("storage") or {}
    landed = [f for f in (storage.get("landed") or []) if isinstance(f, dict) and not is_subtitle_entry(f)]
    landed_ids = {str(f.get("id")) for f in landed if f.get("id") is not None}
    manifest_files = (storage.get("manifest") or {}).get("files") or ()
    has_mf_pairs = False
    mf_ids: set[str] = set()
    for f in manifest_files:
        if isinstance(f, dict) and not is_subtitle_entry(f) and type(f.get("season")) is int and type(f.get("episode")) is int:
            has_mf_pairs = True
            if (int(f["season"]), int(f["episode"])) == (season, ep) and f.get("id") is not None:
                mf_ids.add(str(f["id"]))
    if has_mf_pairs:
        return mf_ids
    p = data.get("parsed") or {}
    identity = storage.get("identity") or {}
    default_s = p.get("season") if p.get("season") is not None else (identity.get("season") if identity.get("season") is not None else 1)
    has_name_pairs = False
    name_ids: set[str] = set()
    for f in landed:
        if f.get("id") is None:
            continue
        name = f.get("name") or ""
        if not name:
            continue
        file_s, file_e = episode_of(name)
        if file_e is not None:
            has_name_pairs = True
            eff_s = int(file_s if file_s is not None else default_s)
            if (eff_s, int(file_e)) == (season, ep):
                name_ids.add(str(f["id"]))
    if has_name_pairs:
        return name_ids
    return landed_ids


def _task_rank_index(snapshot_json: str | None) -> tuple[dict[tuple[int, int], int], int]:
    """一次解码任务快照，产出 ``({(season, ep): rank}, fallback_rank)``，避免合集每集重复解码与线性扫描。"""
    if not snapshot_json:
        return {}, 0
    try:
        data = jsonlib.loads(snapshot_json)
    except ValueError:
        return {}, 0
    meta = data.get("meta") or {}
    storage = meta.get("storage") or {}
    manifest = storage.get("manifest") or {}
    by_pair: dict[tuple[int, int], int] = {}
    for f in manifest.get("files") or ():
        if is_subtitle_entry(f):
            continue
        s, e = f.get("season"), f.get("episode")
        if type(s) is int and type(e) is int:
            rank = file_resolution_rank(f)
            if rank > 0:
                prev = by_pair.get((s, e), 0)
                if rank > prev:
                    by_pair[(s, e)] = rank
    fallback = 0
    landed = [f for f in (storage.get("landed") or []) if not is_subtitle_entry(f)]
    if len(landed) == 1:
        fallback = file_resolution_rank(landed[0])
    if fallback <= 0:
        parsed = data.get("parsed") or {}
        fallback = resolution_rank(parsed.get("resolution"))
    return by_pair, fallback


def _lookup_task_rank(
    cache: dict[str, tuple[dict[tuple[int, int], int], int]],
    task_id: str | None,
    snapshot_json: str | None,
    season: int,
    ep: int,
) -> int:
    key = task_id or ""
    entry = cache.get(key)
    if entry is None:
        entry = _task_rank_index(snapshot_json)
        cache[key] = entry
    by_pair, fallback = entry
    return by_pair.get((season, ep)) or fallback


class DedupRepository(TaskRepository):
    """去重记录与转存时的资源占位。"""

    def claim_resource(self, ctx: PipelineContext, key: str, *,
                       content_keys: list[str] | None = None) -> bool:
        """分享和剧集一起占位，防止不同分享重复入库；崩溃后所有权保留。"""
        keys = sorted(set([key, *(content_keys or [])]))
        with self._lock:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                for resource_key in keys:
                    row = self._conn.execute(
                        "SELECT task_id FROM resource_claims WHERE resource_key=?", (resource_key,)
                    ).fetchone()
                    if row and row["task_id"] != ctx.task_id:
                        return False
                self._conn.executemany(
                    "INSERT OR IGNORE INTO resource_claims VALUES (?,?,?)",
                    [(resource_key, ctx.task_id, time.time()) for resource_key in keys],
                )
                ctx.ns("storage")["resource_key"] = key
                written = self._write_task(ctx)
            self._mark_staged(ctx, written)
        return True

    def release_resource(self, task_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM resource_claims WHERE task_id=?", (task_id,))

    def finish_transfer(self, ctx: PipelineContext, *, overwrite: bool = True) -> None:
        """转存回执、去重记录和释放占位原子提交，整理可以独立恢复。

        - ``overwrite=True``（默认，首次核验落盘）：覆盖为最新所有者，并在 ``storage.prev_dedup_owners`` 记录被覆盖的旧所有者，
          以便整理冲突选择「保留旧版」时精确回滚对应集的内部去重基线；
        - ``overwrite=False``（整理阶段重放或旧任务重整）：一律按 ``INSERT OR IGNORE`` 幂等补齐，
          即使旧版持久化快照没有 ``dedup_committed`` 字段，也绝不把新版本所有者回退给旧任务。
        """
        identity = ctx.ns("storage").get("identity") or {}
        cid = identity.get("cid")
        provider = identity.get("provider") or ctx.ns("storage").get("provider")
        if not provider:
            raise ValueError("转存回执缺少存储 Provider，无法提交去重记录")
        prefix = target_prefix(cid, provider)
        if not identity.get("share_code") or cid is None or (ctx.result or {}).get("storage_verified") is not True:
            raise ValueError("只有完整核验的转存回执可以提交去重记录")
        storage_ns = ctx.ns("storage")
        already_committed = bool(storage_ns.get("dedup_committed"))
        should_overwrite = overwrite and not already_committed
        had_pending_commit = "pending_dedup_commit" in storage_ns
        pending_commit_backup = storage_ns.get("pending_dedup_commit")
        had_prev_owners = "prev_dedup_owners" in storage_ns
        prev_owners_backup = dict(storage_ns["prev_dedup_owners"]) if had_prev_owners else None
        pairs = identity.get("pairs") or [[identity["season"], ep] for ep in identity["episodes"]]
        work = identity.get("work") or works.of(ctx.parsed, ctx.meta.get("tmdb"))
        ep_entries = [
            (int(season), int(ep), f"{prefix}:{self.episode_key(work, season, ep)}")
            for season, ep in pairs if identity["title"]
        ]
        keys = [(DEDUP_SHARE, f"{prefix}:{identity['share_code']}")] + [
            (DEDUP_EPISODE, key) for _, _, key in ep_entries
        ]
        with self._lock:
            try:
                with self._conn:
                    if should_overwrite:
                        prev_owners: dict[str, dict] = {}
                        for season, ep, ep_key in ep_entries:
                            row = self._conn.execute(
                                "SELECT task_id, created_at FROM dedup WHERE kind=? AND key=?",
                                (DEDUP_EPISODE, ep_key),
                            ).fetchone()
                            if row and row["task_id"] and row["task_id"] != ctx.task_id:
                                prev_owners[f"{season}:{ep}"] = {
                                    "key": ep_key,
                                    "task_id": str(row["task_id"]),
                                    "created_at": float(row["created_at"]),
                                }
                        if prev_owners:
                            storage_ns["prev_dedup_owners"] = prev_owners
                        storage_ns["dedup_committed"] = True
                    elif not already_committed:
                        storage_ns["dedup_committed"] = True
                    storage_ns.pop("pending_dedup_commit", None)
                    written = self._write_task(ctx)
                    sql = (
                        "INSERT OR REPLACE INTO dedup VALUES (?,?,?,?)"
                        if should_overwrite
                        else "INSERT OR IGNORE INTO dedup VALUES (?,?,?,?)"
                    )
                    self._conn.executemany(
                        sql,
                        [(kind, key, ctx.task_id, time.time()) for kind, key in keys],
                    )
                    self._conn.execute("DELETE FROM resource_claims WHERE task_id=?", (ctx.task_id,))
                self._mark_staged(ctx, written)
            except Exception:
                if not already_committed:
                    storage_ns.pop("dedup_committed", None)
                if had_pending_commit:
                    storage_ns["pending_dedup_commit"] = pending_commit_backup
                else:
                    storage_ns.pop("pending_dedup_commit", None)
                if had_prev_owners:
                    storage_ns["prev_dedup_owners"] = prev_owners_backup
                else:
                    storage_ns.pop("prev_dedup_owners", None)
                raise

    _PROVIDER_EXPR = (
        "COALESCE(json_extract(tasks.snapshot,'$.meta.storage.provider'),"
        " json_extract(tasks.snapshot,'$.meta.storage.identity.provider'), 'p115')"
    )

    def _deleted_file_ids_locked(self, ctx: PipelineContext | None = None, *, provider: str) -> set[str]:
        """同一存储 Provider 内已被 replace/upgrade 覆盖删除或被 skip 主动删除的文件 ID 集合（含当前正在提交的 ctx）。"""
        deleted: set[str] = set()
        p_expr = self._PROVIDER_EXPR
        for r in self._conn.execute(
            f"SELECT json_extract(c.value,'$.existing_id') FROM tasks, "
            f"json_each(tasks.snapshot,'$.meta.organize.conflicts') c "
            f"WHERE tasks.state='done' AND {p_expr}=? AND json_extract(c.value,'$.action') IN ('replace','upgrade') "
            f"UNION "
            f"SELECT s.value FROM tasks, json_each(tasks.snapshot,'$.meta.organize.skipped_ids') s "
            f"WHERE tasks.state='done' AND {p_expr}=? "
            f"UNION "
            f"SELECT COALESCE(json_extract(c.value,'$.incoming_id'), json_extract(p.value,'$.src_id')) FROM tasks, "
            f"json_each(tasks.snapshot,'$.meta.organize.conflicts') c, "
            f"json_each(tasks.snapshot,'$.meta.organize.plan') p "
            f"WHERE tasks.state='done' AND {p_expr}=? AND json_extract(c.value,'$.action')='skip' "
            f"AND (COALESCE(json_extract(p.value,'$.target_dir'),'') || '/' || COALESCE(json_extract(p.value,'$.target_name'),''))"
            f"=json_extract(c.value,'$.target')",
            (provider, provider, provider),
        ):
            if r[0] is not None:
                deleted.add(str(r[0]))
        if ctx is not None:
            ctx_storage = ctx.meta.get("storage") or {}
            ctx_prov = (ctx_storage.get("identity") or {}).get("provider") or ctx_storage.get("provider") or "p115"
            if ctx_prov == provider:
                org = ctx.meta.get("organize") or {}
                for sid in org.get("skipped_ids") or ():
                    if sid is not None:
                        deleted.add(str(sid))
                plan_by_target = {
                    f"{item['target_dir']}/{item['target_name']}": item.get("src_id")
                    for item in (org.get("plan") or ())
                    if isinstance(item, dict) and "target_dir" in item and "target_name" in item
                }
                for c in (org.get("conflicts") or ()):
                    if not isinstance(c, dict):
                        continue
                    act = c.get("action")
                    if act in ("replace", "upgrade") and c.get("existing_id") is not None:
                        deleted.add(str(c["existing_id"]))
                    elif act == "skip":
                        inc = c.get("incoming_id") if c.get("incoming_id") is not None else plan_by_target.get(c.get("target") or "")
                        if inc is not None:
                            deleted.add(str(inc))
        return deleted

    def _find_live_owner_by_file_id_locked(
        self,
        file_id: str | None,
        deleted_ids: set[str],
        *,
        provider: str,
        work: dict | None = None,
        season: int | None = None,
        ep: int | None = None,
    ) -> tuple[str, float] | None:
        if not file_id or str(file_id) in deleted_ids:
            return None
        fid = str(file_id)
        for row in self._conn.execute(
            f"SELECT tasks.task_id, tasks.updated_at, tasks.snapshot FROM tasks, "
            f"json_each(tasks.snapshot,'$.meta.storage.landed') f "
            f"WHERE tasks.state IN ('done','stored','organizing') "
            f"AND {self._PROVIDER_EXPR}=? AND CAST(json_extract(f.value,'$.id') AS TEXT)=? "
            f"ORDER BY tasks.updated_at DESC",
            (provider, fid),
        ):
            if work is not None or (season is not None and ep is not None):
                try:
                    data = jsonlib.loads(row["snapshot"] or "{}")
                except ValueError:
                    continue
                if work is not None:
                    cand_work = _snapshot_work(data)
                    if cand_work is None or not works.same(cand_work, work):
                        continue
                if season is not None and ep is not None:
                    if not _snapshot_file_matches_pair(data, fid, season, ep):
                        continue
                    cand_conflicts = ((data.get("meta") or {}).get("organize") or {}).get("conflicts") or ()
                    if any(
                        isinstance(c, dict) and c.get("action") == "skip"
                        and c.get("season") == season and c.get("episode") == ep
                        for c in cand_conflicts
                    ):
                        continue
            return str(row["task_id"]), float(row["updated_at"] or time.time())
        return None

    def _task_pair_deleted_locked(
        self,
        task_id: str,
        season: int,
        ep: int,
        deleted_ids: set[str],
        kept_existing_id: str | None = None,
        *,
        work: dict | None = None,
        expected_cid: str | None = None,
    ) -> tuple[bool, dict | None]:
        """判断候选任务 task_id 在 (season, ep) 上的文件是否已被删除/迁离/非当前盘上保留件（或非同一作品）；顺带返回其 prev_dedup_owners 条目。"""
        row = self._conn.execute("SELECT snapshot FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row or not row["snapshot"]:
            return True, None
        try:
            data = jsonlib.loads(row["snapshot"])
        except ValueError:
            return True, None
        meta = data.get("meta") or {}
        storage = meta.get("storage") or {}
        prev_map = storage.get("prev_dedup_owners") or {}
        next_prev = prev_map.get(f"{season}:{ep}") if isinstance(prev_map, dict) else None
        if work is not None:
            cand_work = _snapshot_work(data)
            if cand_work is None or not works.same(cand_work, work):
                return True, next_prev
        if expected_cid not in (None, ""):
            cand_org = meta.get("organize") or {}
            cand_cid = (
                cand_org.get("base_cid")
                if cand_org.get("applied") is True and cand_org.get("base_cid") not in (None, "")
                else (storage.get("identity") or {}).get("cid")
            )
            if cand_cid not in (None, "") and str(cand_cid) != str(expected_cid):
                return True, next_prev
        # 若该任务自身已对本集执行了 skip，则其入件已删
        conflicts = (meta.get("organize") or {}).get("conflicts") or ()
        for c in conflicts:
            if isinstance(c, dict) and c.get("action") == "skip" and c.get("season") == season and c.get("episode") == ep:
                return True, next_prev
        landed = storage.get("landed") or []
        if landed:
            landed_ids = {str(f.get("id")) for f in landed if f.get("id") is not None}
            if kept_existing_id:
                if (
                    str(kept_existing_id) not in landed_ids
                    or str(kept_existing_id) in deleted_ids
                    or not _snapshot_file_matches_pair(data, str(kept_existing_id), season, ep)
                ):
                    return True, next_prev
            else:
                pair_ids = _snapshot_pair_file_ids(data, season, ep)
                if not pair_ids or pair_ids.issubset(deleted_ids):
                    return True, next_prev
        return False, next_prev

    def reconcile_organize_conflicts(self, ctx: PipelineContext) -> None:
        """整理核验通过后，按本轮读回确认的实际目标目录与盘上真实留存文件同步 SQLite 去重所有权：

        - 若改目录重新整理（仅当 ``organize.applied is True`` 且 ``organize.base_cid`` 与原回执 ``identity.cid`` 不同），
          按逐文件计划证据将仍存留的集从旧目录迁出并落到新目录前缀下；未执行整理绝不虚构目录迁移；
        - ``action in ('replace', 'upgrade')``：本任务已读回确认替换旧文件，所有权移交给本任务，并按被删文件自身的
          作品身份与季集撤销旧拥有方的失效去重行（含同名不同 TMDB ID 翻拍覆盖与跨目录迁移场景）；
        - ``action == 'skip'``：本任务已删除入件并保留 ``existing_id``，仅在同存储 Provider 且同一作品同一季集的前提下找回存活拥有方，
          不同 TMDB ID 翻拍撞名绝不转授去重键；找不到存活同作品拥有方时移除对应记录。
        """
        org = ctx.meta.get("organize") or {}
        conflicts = org.get("conflicts") or []
        resolved_conflicts = [
            c for c in conflicts if isinstance(c, dict) and c.get("action") in ("skip", "replace", "upgrade")
        ]
        storage_ns = ctx.ns("storage")
        identity = storage_ns.get("identity") or {}
        orig_cid = identity.get("cid")
        org_applied = org.get("applied") is True
        org_base_cid = org.get("base_cid")
        if org_applied and org_base_cid not in (None, ""):
            effective_cid = org_base_cid
        else:
            effective_cid = orig_cid if orig_cid not in (None, "") else ctx.save_dir_cid
        provider = identity.get("provider") or storage_ns.get("provider")
        if not provider or effective_cid in (None, "") or not identity.get("title"):
            return
        moved_dir = bool(org_applied and org_base_cid not in (None, "") and orig_cid not in (None, "") and str(effective_cid) != str(orig_cid))
        if not resolved_conflicts and not moved_dir:
            return
        prefix = target_prefix(effective_cid, provider)
        orig_prefix = target_prefix(orig_cid, provider) if moved_dir else prefix
        work = identity.get("work") or works.of(ctx.parsed, ctx.meta.get("tmdb"))
        # 从冲突条目本身或 organize.plan + manifest.files 反查 (season, ep) 与入件 ID
        manifest_files = ((storage_ns.get("manifest") or {}).get("files") or [])
        by_src_name = {
            f.get("name"): (int(f["season"]), int(f["episode"]))
            for f in manifest_files
            if f.get("name") and type(f.get("season")) is int and type(f.get("episode")) is int
        }
        plan_by_target = {
            f"{item['target_dir']}/{item['target_name']}": item
            for item in (org.get("plan") or ())
            if isinstance(item, dict) and "target_dir" in item and "target_name" in item
        }
        replaced_pairs: dict[tuple[int, int], tuple[str | None, set[str]]] = {}
        skipped_pairs: dict[tuple[int, int], str | None] = {}
        for c in resolved_conflicts:
            s, e = c.get("season"), c.get("episode")
            pair: tuple[int, int] | None = None
            plan_item = plan_by_target.get(c.get("target") or "")
            if type(s) is int and type(e) is int:
                pair = (s, e)
            elif plan_item and plan_item.get("src_name") in by_src_name:
                pair = by_src_name[plan_item["src_name"]]
            if pair is None:
                continue
            action = c["action"]
            existing_id = str(c["existing_id"]) if c.get("existing_id") is not None else None
            incoming_id = str(c["incoming_id"]) if c.get("incoming_id") is not None else (
                str(plan_item["src_id"]) if plan_item and plan_item.get("src_id") is not None else None
            )
            if action in ("replace", "upgrade"):
                prev_inc, prev_ex = replaced_pairs.get(pair, (incoming_id, set()))
                if existing_id:
                    prev_ex.add(existing_id)
                replaced_pairs[pair] = (incoming_id or prev_inc, prev_ex)
            elif action == "skip":
                skipped_pairs[pair] = existing_id
        # 若同集既曾出现旧意图又被最终 skip 覆盖，以最终 skip 为准（防止冲突顺序影响）
        for pair in skipped_pairs:
            replaced_pairs.pop(pair, None)

        task_pairs: set[tuple[int, int]] = set(replaced_pairs) | set(skipped_pairs)
        raw_pairs = identity.get("pairs") or [
            [identity.get("season") if identity.get("season") is not None else 1, ep]
            for ep in (identity.get("episodes") or ())
        ]
        for pair_raw in raw_pairs:
            if isinstance(pair_raw, (list, tuple)) and len(pair_raw) == 2:
                task_pairs.add((int(pair_raw[0]), int(pair_raw[1])))
        for f in manifest_files:
            if type(f.get("season")) is int and type(f.get("episode")) is int:
                task_pairs.add((int(f["season"]), int(f["episode"])))
        if not replaced_pairs and not skipped_pairs and not (moved_dir and task_pairs):
            return

        prev_owners = storage_ns.get("prev_dedup_owners") or {}
        now = time.time()
        with self._lock, self._conn:
            deleted_ids = self._deleted_file_ids_locked(ctx, provider=provider)

            # 0) 改目录重整：先清掉旧目录中仍指向本任务的失效去重行，再按读回核验过的整理计划把实际迁入新目录且未跳过的集登记到新目录
            if moved_dir:
                verified_plan_ids = {
                    str(item["src_id"])
                    for item in (org.get("plan") or ())
                    if isinstance(item, dict) and item.get("src_id") is not None
                }
                pair_src_ids: dict[tuple[int, int], set[str]] = {}
                for f in manifest_files:
                    if type(f.get("season")) is int and type(f.get("episode")) is int and f.get("id") is not None:
                        pair_src_ids.setdefault((int(f["season"]), int(f["episode"])), set()).add(str(f["id"]))
                for (season, ep) in sorted(task_pairs):
                    old_key = f"{orig_prefix}:{self.episode_key(work, season, ep)}"
                    old_row = self._conn.execute(
                        "SELECT task_id FROM dedup WHERE kind=? AND key=?",
                        (DEDUP_EPISODE, old_key),
                    ).fetchone()
                    if old_row and str(old_row["task_id"]) == ctx.task_id:
                        restored: tuple[str, float] | None = None
                        visited_old: set[str] = {ctx.task_id}
                        cand = prev_owners.get(f"{season}:{ep}") if isinstance(prev_owners, dict) else None
                        for _ in range(32):
                            if not isinstance(cand, dict) or not cand.get("task_id"):
                                break
                            cand_id = str(cand["task_id"])
                            if cand_id in visited_old:
                                break
                            visited_old.add(cand_id)
                            dead, next_cand = self._task_pair_deleted_locked(
                                cand_id, season, ep, deleted_ids, work=work, expected_cid=str(orig_cid)
                            )
                            if not dead:
                                restored = (cand_id, float(cand.get("created_at") or now))
                                break
                            cand = next_cand
                        if restored is not None:
                            self._conn.execute(
                                "UPDATE dedup SET task_id=?, created_at=? WHERE kind=? AND key=? AND task_id=?",
                                (restored[0], restored[1], DEDUP_EPISODE, old_key, ctx.task_id),
                            )
                        else:
                            self._conn.execute(
                                "DELETE FROM dedup WHERE kind=? AND key=? AND task_id=?",
                                (DEDUP_EPISODE, old_key, ctx.task_id),
                            )
                    if (season, ep) in skipped_pairs:
                        continue
                    src_ids = pair_src_ids.get((season, ep))
                    if src_ids:
                        if src_ids.issubset(deleted_ids):
                            continue
                        if verified_plan_ids and not (src_ids & verified_plan_ids):
                            continue
                    new_key = f"{prefix}:{self.episode_key(work, season, ep)}"
                    self._conn.execute(
                        "INSERT OR IGNORE INTO dedup VALUES (?,?,?,?)",
                        (DEDUP_EPISODE, new_key, ctx.task_id, now),
                    )
                identity["cid"] = str(effective_cid)

            # 1) 真实覆盖/洗版：确认本任务文件留在盘上且未被更新任务替换时，移交本轮目标目录的去重所有权给本任务，
            #    并按被删旧文件自身的作品身份与季集撤销其失效去重行（覆盖同名不同 TMDB 翻拍与跨目录清理）
            for (season, ep), (incoming_id, doomed_ids) in sorted(replaced_pairs.items()):
                if incoming_id and incoming_id in deleted_ids:
                    continue
                ep_key = f"{prefix}:{self.episode_key(work, season, ep)}"
                self._conn.execute(
                    "INSERT OR REPLACE INTO dedup VALUES (?,?,?,?)",
                    (DEDUP_EPISODE, ep_key, ctx.task_id, now),
                )
                if doomed_ids:
                    doomed_records: list[tuple[str, dict | None, tuple[int, int], set[str], dict | None]] = []
                    for did in doomed_ids:
                        for r in self._conn.execute(
                            f"SELECT DISTINCT tasks.task_id, tasks.snapshot FROM tasks, "
                            f"json_each(tasks.snapshot,'$.meta.storage.landed') f "
                            f"WHERE {self._PROVIDER_EXPR}=? AND CAST(json_extract(f.value,'$.id') AS TEXT)=?",
                            (provider, did),
                        ):
                            tid = str(r["task_id"]) if r["task_id"] else ""
                            if not tid or tid == ctx.task_id:
                                continue
                            try:
                                d_data = jsonlib.loads(r["snapshot"] or "{}")
                            except ValueError:
                                d_data = {}
                            d_work = _snapshot_work(d_data)
                            d_pair = _snapshot_file_pair(d_data, did) or (season, ep)
                            d_meta = d_data.get("meta") or {}
                            d_org = d_meta.get("organize") or {}
                            d_cid = (
                                d_org.get("base_cid")
                                if d_org.get("applied") is True and d_org.get("base_cid") not in (None, "")
                                else ((d_meta.get("storage") or {}).get("identity") or {}).get("cid")
                            )
                            prefixes = {prefix}
                            if moved_dir:
                                prefixes.add(orig_prefix)
                            if d_cid not in (None, ""):
                                prefixes.add(target_prefix(d_cid, provider))
                            d_prev = ((d_meta.get("storage") or {}).get("prev_dedup_owners") or {}).get(f"{d_pair[0]}:{d_pair[1]}")
                            doomed_records.append((tid, d_work, d_pair, prefixes, d_prev if isinstance(d_prev, dict) else None))
                    for d_tid, d_work, d_pair, prefixes, d_prev in doomed_records:
                        d_suffixes = {f"|S{d_pair[0]:02d}|E{d_pair[1]:02d}", f"|S{season:02d}|E{ep:02d}"}
                        for pfx in prefixes:
                            p_pref = f"{pfx}:"
                            p_upper = p_pref[:-1] + chr(ord(p_pref[-1]) + 1)
                            for r in self._conn.execute(
                                "SELECT key, task_id FROM dedup WHERE kind=? AND key>=? AND key<?",
                                (DEDUP_EPISODE, p_pref, p_upper),
                            ):
                                if r["key"] == ep_key or str(r["task_id"]) != d_tid:
                                    continue
                                matched_sfx = next((sfx for sfx in d_suffixes if r["key"].endswith(sfx)), None)
                                if matched_sfx is None:
                                    continue
                                other_work = works.parse_key(r["key"][len(p_pref):-len(matched_sfx)])
                                same_as_doomed = d_work is not None and works.same(other_work, d_work)
                                same_as_new = works.same(other_work, work)
                                if not (same_as_doomed or same_as_new):
                                    continue
                                # 若仅清同集被删旧作（非新作品键），先确认前任链是否另有同作品存活版本；否则直接撤销
                                restored_d: tuple[str, float] | None = None
                                if same_as_doomed and not same_as_new and d_prev:
                                    visited_d: set[str] = {ctx.task_id, d_tid}
                                    cand_d = d_prev
                                    for _ in range(32):
                                        if not isinstance(cand_d, dict) or not cand_d.get("task_id"):
                                            break
                                        cid_d = str(cand_d["task_id"])
                                        if cid_d in visited_d:
                                            break
                                        visited_d.add(cid_d)
                                        dead_d, next_d = self._task_pair_deleted_locked(
                                            cid_d, d_pair[0], d_pair[1], deleted_ids, work=other_work
                                        )
                                        if not dead_d:
                                            restored_d = (cid_d, float(cand_d.get("created_at") or now))
                                            break
                                        cand_d = next_d
                                if restored_d is not None:
                                    self._conn.execute(
                                        "UPDATE dedup SET task_id=?, created_at=? WHERE kind=? AND key=? AND task_id=?",
                                        (restored_d[0], restored_d[1], DEDUP_EPISODE, r["key"], r["task_id"]),
                                    )
                                else:
                                    self._conn.execute(
                                        "DELETE FROM dedup WHERE kind=? AND key=? AND task_id=?",
                                        (DEDUP_EPISODE, r["key"], r["task_id"]),
                                    )

            # 2) 保留旧版（skip）：按盘上实际保留的 existing_id 找回同存储 Provider、同作品且同季集的存活拥有方；找不到时沿前任链跳过已删任务
            for (season, ep), kept_existing_id in sorted(skipped_pairs.items()):
                ep_key = f"{prefix}:{self.episode_key(work, season, ep)}"
                cur_row = self._conn.execute(
                    "SELECT task_id FROM dedup WHERE kind=? AND key=?",
                    (DEDUP_EPISODE, ep_key),
                ).fetchone()
                if not cur_row:
                    continue
                cur_owner = str(cur_row["task_id"])
                if cur_owner != ctx.task_id:
                    # 仅当当前去重所有者本身也是已删版本时才顺带修正，否则尊重尚在盘上的所有者
                    cur_dead, _ = self._task_pair_deleted_locked(cur_owner, season, ep, deleted_ids, work=work)
                    if not cur_dead:
                        continue
                live = self._find_live_owner_by_file_id_locked(
                    kept_existing_id, deleted_ids, provider=provider, work=work, season=season, ep=ep
                )
                if live is None:
                    visited: set[str] = {ctx.task_id}
                    cand = prev_owners.get(f"{season}:{ep}") if isinstance(prev_owners, dict) else None
                    for _ in range(32):
                        if not isinstance(cand, dict) or not cand.get("task_id"):
                            break
                        cand_id = str(cand["task_id"])
                        if cand_id in visited:
                            break
                        visited.add(cand_id)
                        dead, next_cand = self._task_pair_deleted_locked(
                            cand_id, season, ep, deleted_ids, kept_existing_id=kept_existing_id, work=work
                        )
                        if not dead:
                            live = (cand_id, float(cand.get("created_at") or now))
                            break
                        cand = next_cand
                if live is not None:
                    self._conn.execute(
                        "UPDATE dedup SET task_id=?, created_at=? WHERE kind=? AND key=? AND task_id=?",
                        (live[0], live[1], DEDUP_EPISODE, ep_key, cur_owner),
                    )
                else:
                    self._conn.execute(
                        "DELETE FROM dedup WHERE kind=? AND key=? AND task_id=?",
                        (DEDUP_EPISODE, ep_key, cur_owner),
                    )

    def prune_message_keys(self, before: float) -> int:
        """删除这之前记下、任务也已被清理的消息级去重记录（资源级与内容级去重永久保留）。

        调用方保证 before 早于补拉窗口：更早的消息不会再被补拉，留着记录也拦不到任何东西。"""
        with self._lock, self._conn:
            return self._conn.execute(
                "DELETE FROM dedup WHERE kind=? AND created_at<? "
                "AND (task_id IS NULL OR task_id NOT IN (SELECT task_id FROM tasks))",
                (DEDUP_MESSAGE, before)).rowcount

    def saved_share(self, share: str, cid: str, provider: str) -> bool:
        return self.seen(DEDUP_SHARE, f"{target_prefix(cid, provider)}:{share}")

    @_locked
    def seen(self, kind: str, key: str) -> bool:
        if not key:
            return False
        row = self._conn.execute(
            "SELECT 1 FROM dedup WHERE kind=? AND key=?", (kind, key)
        ).fetchone()
        return row is not None

    @staticmethod
    def episode_key(work: dict, season: int | None, ep: int) -> str:
        """内容级去重键（不含目标前缀）；work 见 core/works.py。"""
        return f"{works.key(work)}|S{season if season is not None else 1:02d}|E{ep:02d}"

    @_locked
    def stored_episode_owner_ranks(self, work: dict, cid: str, provider: str) -> dict[tuple[int, int], list[tuple[str, int]]]:
        """目标目录中这部作品各已入库 (季, 集) 对应的 (task_id, 已落库清晰度等级) 列表。"""
        prefix = f"{target_prefix(cid, provider)}:"
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        owners: dict[tuple[int, int], list[tuple[str, int]]] = {}
        rank_cache: dict[str, tuple[dict[tuple[int, int], int], int]] = {}
        for row in self._conn.execute(
            "SELECT d.key, d.task_id, t.snapshot FROM dedup d LEFT JOIN tasks t ON t.task_id=d.task_id "
            "WHERE d.kind=? AND d.key>=? AND d.key<?",
            (DEDUP_EPISODE, prefix, upper),
        ):
            found = split_episode_key(row["key"][len(prefix):])
            if found and works.same(found[0], work):
                season, ep = found[1], found[2]
                rank = _lookup_task_rank(rank_cache, row["task_id"], row["snapshot"], season, ep)
                owners.setdefault((season, ep), []).append((str(row["task_id"] or ""), rank))
        return owners

    @_locked
    def stored_episode_owners(self, work: dict, cid: str, provider: str) -> dict[tuple[int, int], set[str]]:
        """目标目录中这部作品各已入库 (季, 集) 对应的落库 task_id 集合（兼容多条同作品键）。"""
        return {
            pair: {tid for tid, _ in items}
            for pair, items in self.stored_episode_owner_ranks(work, cid, provider).items()
        }

    @_locked
    def stored_episode_task_ids(self, work: dict) -> list[str]:
        """这部作品在任意目标目录已有内容级去重记录的 task_id 列表（审批洗版时记录基线，不豁免批准后新入库的同集）。"""
        ids: set[str] = set()
        for row in self._conn.execute("SELECT key, task_id FROM dedup WHERE kind=?", (DEDUP_EPISODE,)):
            found = split_episode_key(strip_target_prefix(row["key"]))
            if found and works.same(found[0], work) and row["task_id"]:
                ids.add(str(row["task_id"]))
        return sorted(ids)

    @_locked
    def stored_series(self) -> list[dict]:
        """所有目标目录中已入库的集，按（作品, 季）汇总：[{work, name, season, episodes}]。

        name 是入库任务的片名（展示用）；查某部作品某一季已入库哪些集用 works.episodes。
        """
        return self._cached("stored_series", self._load_stored_series)  # 每条消息的决策都要用：库没变就复用，只读

    def _load_stored_series(self) -> list[dict]:
        series: dict[tuple[str, int], dict] = {}
        rank_cache: dict[str, tuple[dict[tuple[int, int], int], int]] = {}
        for row in self._conn.execute(
            "SELECT d.key, d.task_id, t.title, t.snapshot FROM dedup d LEFT JOIN tasks t ON t.task_id=d.task_id WHERE d.kind=?",
            (DEDUP_EPISODE,),
        ):
            found = split_episode_key(strip_target_prefix(row["key"]))
            if not found:
                continue
            work, season, ep = found
            entry = series.setdefault(
                (works.key(work), season),
                {"work": work, "name": row["title"] or work["title"], "season": season,
                 "episodes": set(), "internal_episode_ranks": {}},
            )
            entry["episodes"].add(ep)
            rank = _lookup_task_rank(rank_cache, row["task_id"], row["snapshot"], season, ep)
            if rank > 0:
                ranks = entry["internal_episode_ranks"]
                ranks[ep] = max(ranks.get(ep, 0), rank)
        return list(series.values())


# 资源级与内容级去重键都以「<存储名>:<目录 ID>:」开头（目录 ID 不含冒号，见 config.normalize_config）
_TARGET_PREFIX = re.compile(r"^[^:]+:[^:]+:")


def target_prefix(cid: str | None, provider: str) -> str:
    """去重键的目标前缀：同一存储的同一目录里才算重复。"""
    return f"{provider}:{cid}"


def strip_target_prefix(key: str) -> str:
    """去掉去重键的目标前缀，剩下「作品|Sxx|Exx」或分享码。"""
    return _TARGET_PREFIX.sub("", key, count=1)


def split_episode_key(body: str) -> tuple[dict, int, int] | None:
    """episode_key 的反向：（作品, 季, 集）；格式不对时为 None。"""
    head, _, tail = body.rpartition("|S")
    match = re.fullmatch(r"(\d+)\|E(\d+)", tail)
    if not head or not match:
        return None
    return works.parse_key(head), int(match.group(1)), int(match.group(2))
