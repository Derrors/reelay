"""分享读取 —— after_parse Hook。

识别出的 115 分享都先只读查询分享状态：过期、取消或违规的分享在待审批标为「分享无法访问」，审批建议
改为忽略（这类分享仍能列出文件，转存时才会被 115 拒绝）。消息没写集数的剧集再只读列出分享，按文件名
得到实际的季、集与总大小，并提前标出多季合集、文件名无法识别等转存时会转人工的情况。结果只记在
``meta["share"]``，不改识别结果：转存时仍以那时的分享为准（追更的分享会原地增加新集）。

只有电驴链接的消息不访问 115：文件名与大小就写在链接里，按同样的规则得出季、集、大小与版本信息。

读取经存储 Provider 的 ``inspect_share``（115 或模拟存储）。请求频率由存储 Provider 把关（115 按 ``p115.share_qps``
限流、风控冷却期间不读，单个分享最多列出 ``DESCRIBE_MAX_DIRS`` 个目录）；这里只限制同时读取的分享数
（``PROBE_CONCURRENCY``），停机后补拉上百条消息时卡片不会因逐条排队而晚几十分钟才出来。
读取出错不影响识别；启动时为仍待审批、还没读过、上次出错或超过 ``CHECK_TTL`` 没有查过状态的条目补读
（已确认不可用的不再查）。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import ClassVar

from ...core import runtime
from ...core.contracts import PipelineContext, StorageBusy, TaskState
from ...core.media import format_episodes, is_episodic, pairs_label, size_text
from ...core.registry import register

log = logging.getLogger("reelay.plugin.share_probe")

PROBE_CONCURRENCY = 3  # 同时读取的分享数：一个分享列目录较慢时，其他分享不必干等；总频率仍由存储 Provider 限流
# 选集规则变化时加一，启动时重读按旧规则得出的结果（2：跨多季的合集按季转存，不再转人工；
# 3：所有分享都查询是否过期；4：记下根目录视频的大小、115 识别的清晰度与文件名里的片源；
# 5：记下读取依据的识别结果 basis，修正识别后据此重读）
PROBE_VERSION = 5
# 分享状态会随时间变化（过期）：待审批条目超过这么久没查过就在启动时重查
CHECK_TTL = 12 * 3600


@register(kind="hook", stage="after_parse", order=60)
class ShareProbe:
    name = "share_probe"
    ui_label = "分享读取"
    ui_description = ("识别后经任务的存储只读查询分享（如 115 分享）是否过期或失效；消息没写集数的剧集再列出分享，"
                      "补出实际的季、集与大小。")
    stage = "after_parse"
    order = 60
    provides: ClassVar[dict[str, str]] = {"share_describe": "describe"}

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(PROBE_CONCURRENCY)

    @staticmethod
    def _storage(ctx: PipelineContext):
        """任务的存储 Provider，能只读查询分享且凭证就绪时才返回。"""
        p = ctx.parsed
        if not (p and p.is_media and not p.is_ad and p.has_link()):
            return None
        try:
            storage = runtime.services().storage_for(ctx)
        except KeyError:
            return None
        if not hasattr(storage, "inspect_share") or not getattr(storage, "ready", lambda: True)():
            return None
        return storage

    @staticmethod
    def _wanted(ctx: PipelineContext) -> bool:
        """还要列出分享读取季集：消息没写集数的剧集（TMDB 已确认为 movie 的动画电影不列季集）。"""
        p = ctx.parsed
        return not p.episodes and is_episodic(p, ctx.meta.get("tmdb"))

    @classmethod
    def _basis(cls, ctx: PipelineContext) -> list:
        """读取结果依据的识别结果：链接、是否列出季集、媒体类型与季（分享里按它们选集）。修正识别改了它们就要重读，
        如电影改成剧集后要列出分享读季集，不能沿用只查了状态的结果。"""
        p = ctx.parsed
        return [p.link_code(), cls._wanted(ctx), p.media_type, p.season]

    def needs_refresh(self, ctx: PipelineContext) -> bool:
        """启动时与修正识别后补读：仍待审批、还没读过、上次出错、按旧规则读取、依据的识别结果已改或状态查询已过期的条目。"""
        share = ctx.meta.get("share", {})
        stale = (share.get("status") in (None, "error") or share.get("version") != PROBE_VERSION
                 or share.get("basis") != self._basis(ctx)
                 or (share.get("status") != "unavailable" and time.time() - share.get("probed_at", 0) > CHECK_TTL))
        return ctx.state == TaskState.PENDING_APPROVAL and stale and self._storage(ctx) is not None

    async def run(self, ctx: PipelineContext) -> bool:
        storage = self._storage(ctx)
        if storage is None:
            return True
        # 读哪种链接、要不要访问网络由存储 Provider 决定（电驴链接的文件名与大小写在链接里，115 不必联网）：
        # 这里不按字段猜链接种类，一律经 _read_share 在线程里执行，受并发上限与出错兜底约束
        result = await self._read_share(storage, ctx, describe=self._wanted(ctx))
        if result.get("size"):
            result["size_text"] = size_text(result["size"])
        result.update(probed_at=time.time(), version=PROBE_VERSION, basis=self._basis(ctx))
        ns = ctx.ns("share")
        ns.clear()
        ns.update(result)
        ctx.log(self._summary(result))
        return True

    async def describe(self, ctx: PipelineContext) -> dict | None:
        """受插件开关与并发上限约束的按需完整分享描述（供决策层在即将仅凭消息集数 SKIP 前核实完整季集）。"""
        storage = self._storage(ctx)
        if storage is None:
            return None
        result = await self._read_share(storage, ctx, describe=True)
        if result.get("size"):
            result["size_text"] = size_text(result["size"])
        result.update(probed_at=time.time(), version=PROBE_VERSION, basis=self._basis(ctx))
        ns = ctx.ns("share")
        ns.clear()
        ns.update(result)
        return result

    async def _read_share(self, storage, ctx: PipelineContext, *, describe: bool) -> dict:
        async with self._slots:
            try:
                params = inspect.signature(storage.inspect_share).parameters
                if "tmdb_ns" in params:
                    return await asyncio.to_thread(
                        storage.inspect_share, ctx.parsed, describe=describe, tmdb_ns=ctx.meta.get("tmdb"),
                    )
                return await asyncio.to_thread(storage.inspect_share, ctx.parsed, describe=describe)
            except StorageBusy as exc:
                return {"status": "error", "note": str(exc)}
            except Exception as exc:  # 读取失败只影响展示
                log.warning("读取分享失败：%s", exc)
                return {"status": "error", "note": type(exc).__name__}

    @staticmethod
    def _summary(result: dict) -> str:
        what = "电驴链接" if result.get("kind") == "ed2k" else "分享"
        if result["status"] == "ok":
            episodes = (pairs_label(result["pairs"]) if result["season"] is None
                        else f"S{result['season']:02d} {format_episodes(result['episodes'])}")
            summary = f"读取{what}：{result['videos']} 个视频 {result.get('size_text', '')}".rstrip()
            return f"{summary}，{episodes}" if episodes else summary
        if result["status"] == "error":
            return f"读取分享失败（{result['note']}），稍后重试"
        if result["status"] == "available":
            return "分享有效"
        return f"读取{what}：{result['note']}"
