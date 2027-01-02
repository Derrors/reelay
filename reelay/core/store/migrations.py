"""数据库结构迁移：按 ``PRAGMA user_version`` 顺序执行（见 ``Database._migrate``）。

迁移是历史数据的一次性转换，**不能依赖会继续演化的业务代码**：以后改了作品身份或片名规范化的写法，
旧库升级的结果也不能跟着变。所以迁移需要的规则在这里各自冻结一份，只在迁移里使用。
新表与索引由 ``base._SCHEMA`` 的 ``IF NOT EXISTS`` 创建，不需要写迁移。
"""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any

from .. import jsonlib


# --------------------------------------------------------------------------- #
# v2 冻结的规则（与 1.1 时的 core/tmdb.normalize、core/works.identity / key 一致）
# --------------------------------------------------------------------------- #
def _v2_normalize(title: str | None) -> str:
    text = unicodedata.normalize("NFKC", title or "").lower()
    return re.sub(r"[\W_]+", "", text)


def _v2_work_key(title: str | None, year: Any, tmdbid: Any, kind: str) -> str:
    year = int(year) if isinstance(year, int) or (isinstance(year, str) and year.isdigit()) else None
    tmdbid = int(tmdbid) if isinstance(tmdbid, int) or (isinstance(tmdbid, str) and tmdbid.isdigit()) else None
    tmdb = f"{kind if kind in ('tv', 'movie') else 'tv'}:{tmdbid}" if tmdbid else ""
    return f"{_v2_normalize(title)}|{year or ''}|{tmdb}"


def _baseline(conn: sqlite3.Connection) -> None:
    """v1：初始结构，由 _SCHEMA 创建；占住版本号 1，旧库（user_version=1）从 v2 开始迁移。"""


def _episode_work_keys(conn: sqlite3.Connection) -> None:
    """v2：内容级去重键加上作品身份（年份与 TMDB ID，取自入库任务的快照），同名的不同作品不再互相当成已入库；
    转存中的资源占位改用规范片名。"""
    target = re.compile(r"^(?:[A-Za-z0-9_.-]+:)?\d+:")
    rows = conn.execute("SELECT d.key, d.task_id, d.created_at, t.snapshot FROM dedup d "
                        "LEFT JOIN tasks t ON t.task_id=d.task_id WHERE d.kind='episode'").fetchall()
    for key, task_id, created, snapshot in rows:
        prefix = target.match(key)
        head, _, tail = key[prefix.end():].rpartition("|S") if prefix else ("", "", "")
        if not head:
            continue
        snap = jsonlib.loads(snapshot) if snapshot else {}
        parsed, matched = snap.get("parsed") or {}, (snap.get("meta") or {}).get("tmdb") or {}
        fields = parsed.get("raw_fields") or {}
        kind = matched.get("kind") or ("movie" if parsed.get("media_type") == "movie" and not parsed.get("episodes")
                                       else "tv")
        work = _v2_work_key(head, parsed.get("year"), fields.get("tmdbid") or matched.get("tmdbid"), kind)
        new = f"{prefix.group(0)}{work}|S{tail}"
        if new != key:
            conn.execute("DELETE FROM dedup WHERE kind='episode' AND key=?", (key,))
            conn.execute("INSERT OR IGNORE INTO dedup VALUES ('episode', ?, ?, ?)", (new, task_id, created))
    for key, task_id, created in conn.execute("SELECT resource_key, task_id, created_at FROM resource_claims "
                                              "WHERE resource_key LIKE '%:episode:%'").fetchall():
        scope, _, body = key.partition(":episode:")
        head, _, tail = body.rpartition("|S")
        new = f"{scope}:episode:{_v2_normalize(head)}|S{tail}" if head else key
        if new != key:
            conn.execute("DELETE FROM resource_claims WHERE resource_key=?", (key,))
            conn.execute("INSERT OR IGNORE INTO resource_claims VALUES (?,?,?)", (new, task_id, created))


_LEGACY_115_TARGET = re.compile(r"^\d+:")


def _provider_prefixed_targets(conn: sqlite3.Connection) -> None:
    """v3：资源级与内容级去重键统一为「<存储名>:<目录 ID>:…」。

    早期只有 115 一种存储，它的键只写了数字 CID（「123:…」）；其他存储一直带存储名。统一之后内核不再
    特殊对待 115，读键时也只有一种格式。
    """
    rows = conn.execute("SELECT kind, key FROM dedup WHERE kind IN ('share','episode')").fetchall()
    for kind, key in rows:
        if _LEGACY_115_TARGET.match(key):
            conn.execute("UPDATE OR IGNORE dedup SET key=? WHERE kind=? AND key=?", (f"p115:{key}", kind, key))
            conn.execute("DELETE FROM dedup WHERE kind=? AND key=?", (kind, key))  # 新键已存在时丢掉重复的旧键


def _task_versions(conn: sqlite3.Connection) -> None:
    """v4：任务表加版本号（乐观并发，见 PipelineContext.version）；来源统计的索引改成不区分大小写。

    新建的库由 _SCHEMA 直接带上 version 列，这里只给旧库补。已有任务从 1 起算：0 表示上下文没从库里读过、
    不做版本比较，旧任务若停在 0，两处同时读出后先后写回就比不出冲突。
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
    if "version" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
    conn.execute("UPDATE tasks SET version=1 WHERE version<1")
    conn.execute("DROP INDEX IF EXISTS idx_feedback_source")  # 已由 idx_feedback_source_ci 取代


def _kernel_upgrade_state(conn: sqlite3.Connection) -> None:
    """v5：1.6.0 之前把一键升级的记录与重启请求存在检查更新插件的命名空间（update_check）下，移到 kernel。

    升级重启后新版本先迁移再核对升级结果，所以旧版本留下的「重启中」记录仍能被认出。kernel 下已有同名记录时以它为准。
    """
    for key in ("upgrade", "restart"):
        conn.execute("UPDATE OR IGNORE plugin_state SET plugin='kernel' WHERE plugin='update_check' AND key=?", (key,))
        conn.execute("DELETE FROM plugin_state WHERE plugin='update_check' AND key=?", (key,))


def _organizer_task_state(conn: sqlite3.Connection) -> None:
    """v6：整理插件不再按文件记全局状态（file:<文件ID> 的版本记录、skipped:<文件ID> 的删除决定），删掉旧记录。

    删除决定改记在任务自己的快照里；中断在删除途中的旧任务恢复后重新整理，会按网盘里的实际文件重新判断。
    """
    conn.execute("DELETE FROM plugin_state WHERE plugin='organizer' AND (key LIKE 'file:%' OR key LIKE 'skipped:%')")


def _v7_release(value: Any) -> tuple[Any, bool]:
    """把 JSON 里每个发布版本信息（同时带 subtitles 与 subtitle_format 的对象）的单值字幕形式改成数组。"""
    changed = False
    if isinstance(value, dict):
        if "subtitles" in value and "subtitle_format" in value:
            single = value.pop("subtitle_format")
            value["subtitle_formats"] = [single] if isinstance(single, str) and single else []
            changed = True
        for key, item in value.items():
            value[key], sub = _v7_release(item)
            changed |= sub
    elif isinstance(value, list):
        for index, item in enumerate(value):
            value[index], sub = _v7_release(item)
            changed |= sub
    return value, changed


def _subtitle_formats(conn: sqlite3.Connection) -> None:
    """v7：发布版本信息的字幕形式从单值 subtitle_format 改成数组 subtitle_formats（内封和外挂常同时出现）。

    任务快照（识别结果、分享里的版本、模型原始输出）、待投递的快照与人工裁决样本里都有，逐行改写。
    """
    for table, key, column in (("tasks", "task_id", "snapshot"), ("outbox", "id", "snapshot"),
                               ("feedback", "id", "parsed"), ("feedback", "id", "label")):
        rows = conn.execute(
            f"SELECT {key}, {column} FROM {table} WHERE {column} LIKE '%\"subtitle_format\"%'").fetchall()
        for row_key, text in rows:
            try:
                value, changed = _v7_release(jsonlib.loads(text))
            except ValueError:
                continue  # 不是 JSON：原样保留
            if changed:
                conn.execute(f"UPDATE {table} SET {column}=? WHERE {key}=?",
                             (jsonlib.dumps(value), row_key))


MIGRATIONS = (_baseline, _episode_work_keys, _provider_prefixed_targets, _task_versions, _kernel_upgrade_state,
              _organizer_task_state, _subtitle_formats)
SCHEMA_VERSION = len(MIGRATIONS)


def migrate(conn: sqlite3.Connection) -> None:
    """把数据库升级到 SCHEMA_VERSION；版本高于程序时拒绝打开（不能用旧程序改新结构的库）。

    读版本、执行迁移与写回版本在同一个 ``BEGIN IMMEDIATE`` 写事务里：主进程与管理服务同时启动时只有一个进程
    执行迁移，另一个等它提交后读到新版本、什么也不做——同一步迁移不会执行两次（有的迁移不能重复执行）。
    任一步失败整体回滚，库保持原来的版本。
    """
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"数据库结构版本 {version} 高于当前程序支持的 {SCHEMA_VERSION}，请升级 Reelay 后再打开")
        for target, step in enumerate(MIGRATIONS, start=1):
            if version < target:
                step(conn)
        if version != SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
