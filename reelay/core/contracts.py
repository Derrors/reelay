"""内核契约层：整套系统的骨架，新功能往三类扩展点上填，不改内核。

- ``TaskState``        任务状态机（接收 → 识别 → 审批 → 转存 → 整理，以及待人工、失败）
- ``ApprovalMode``     两种确认方式：人工确认、AI 处理
- ``PipelineContext``  贯穿全程的上下文，各阶段/插件读写它
- ``SourceProvider`` / ``ParserProvider`` / ``DecisionProvider``
  ``StorageProvider`` / ``NotifyProvider``   —— A 类：能力槽（可替换）
- ``Hook``             —— B 类：钩子（前后插入、可改数据、可拦截）
- ``EventListener``    —— C 类：事件（旁路响应，失败不影响主流程）
- 异常：``TransferUncertain`` / ``TransferRejected`` / ``NeedsManual`` / ``ShareUnavailable`` /
  ``AlreadyStored`` / ``StorageBusy`` / ``StorageBrowseError``，Provider 用它们告诉内核该怎么处理
"""

from __future__ import annotations

import enum
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


# --------------------------------------------------------------------------- #
# 状态机 & 枚举
# --------------------------------------------------------------------------- #
class TaskState(str, enum.Enum):
    """任务状态机。任何时刻任务状态都落在库里 —— 可查(可观测) / 可恢复(重启) / 可干预(人工)。

    流转（详见 docs/architecture.md 的状态机图）::

        received → parsed → ┬ pending_approval ─(批准)→ queued
                            │                  └(忽略)→ skipped
                            ├ queued (auto：AI 处理，直接入队)
                            ├ rejected（广告）
                            └ skipped（非影视、不收、去重命中、不再接收的作品）
        queued → saving → stored → organizing → done
                   └ need_manual    └ need_manual
                 (结果未知)          (整理失败)
        准备或解析失败 → failed（按记录的阶段重试）
    """

    RECEIVED = "received"                    # 已落库，尚未解析
    PARSED = "parsed"                        # AI 解析完成
    PENDING_APPROVAL = "pending_approval"    # 待人工确认（manual 模式；可跨重启）
    QUEUED = "queued"                        # 待转存
    REJECTED = "rejected"                    # 判为广告
    SKIPPED = "skipped"                      # 你忽略 / 不收 / 去重命中
    SAVING = "saving"                        # 转存准备、发送与核验
    STORED = "stored"                        # 转存回执已落库，尚未完成整理
    ORGANIZING = "organizing"                # 整理计划已落库，执行或恢复整理
    NEED_MANUAL = "need_manual"              # 转存结果待核验或整理需人工处理
    DONE = "done"                            # 已转存并读回验证
    FAILED = "failed"                        # 失败（可重试 / 告警）


class ApprovalMode(str, enum.Enum):
    MANUAL = "manual"  # 人工确认：每条符合要求的资源都等你确认后才转存
    AUTO = "auto"      # AI 处理：识别与规则都通过就直接转存，拿不准的仍交给你

    @classmethod
    def parse(cls, value: str | None) -> "ApprovalMode":
        try:
            return cls(str(value))
        except ValueError:
            return cls.MANUAL  # 拿不准时默认最保守


class Decision(str, enum.Enum):
    """决策层输出：这条要怎么走。"""
    SAVE = "save"      # 直接转存
    ASK = "ask"        # 需人工确认
    SKIP = "skip"      # 忽略（含广告 / 去重命中）


# 临时错误的自动退避重试次数；用尽后任务停在 failed，等人工处理
MAX_AUTO_RETRIES = 3


class StorageBusy(RuntimeError):
    """存储服务暂时不处理请求（如 115 触发风控后的冷却期，或上一个操作还没执行完），这次请求没有执行；until 之后再试。

    不消耗自动重试次数：任务回到原阶段，到点后继续。
    """

    def __init__(self, reason: str, until: float) -> None:
        super().__init__(reason)
        self.until = until


class StorageBrowseError(RuntimeError):
    """浏览目录失败：code 给管理台区分原因，status 是 HTTP 状态码。不把错误伪装成空目录。"""

    def __init__(self, code: str, message: str, status: int = 503) -> None:
        super().__init__(message)
        self.code, self.status = code, status


class TransferUncertain(RuntimeError):
    """网盘写请求的结果不能确认；只允许核验，不能自动再次发送。

    response 是网盘对这次写请求的回应（存储 Provider 拿得到时填写），内核写进任务轨迹供排查。
    """

    response: str | None = None


class NeedsManual(RuntimeError):
    """确定性校验不通过（如分享内集号无法识别），重试不会改变结果，需人工修正。"""


class AlreadyStored(RuntimeError):
    """分享清单中的内容已全部入库；按去重命中处理。"""


class UpgradeReview(RuntimeError):
    """正式准备清单时发现已入库集存在更高画质文件，须在创建暂存目录前转人工确认洗版。"""

    def __init__(
        self,
        reason: str,
        *,
        upgrade_pairs: list[tuple[int, int]],
        file_ranks: dict[str, int],
        share_pairs: list[list[int]],
        share_pair_ranks: dict[str, int],
        missing_pairs: list[tuple[int, int]] = (),
    ) -> None:
        super().__init__(reason)
        self.upgrade_pairs = list(upgrade_pairs)
        self.file_ranks = dict(file_ranks)
        self.share_pairs = [list(p) for p in share_pairs]
        self.share_pair_ranks = dict(share_pair_ranks)
        self.missing_pairs = list(missing_pairs)


class ShareUnavailable(NeedsManual):
    """分享已不可用（过期、取消、违规），无法转存；消息是 115 给出的原因。"""


class TransferRejected(RuntimeError):
    """115 明确拒绝了转存请求，且暂存目录为空：确定没有发生转存，可以安全地重新发送。

    permanent 表示分享本身已不可用，重试也不会成功；busy 表示是风控这类暂时拒绝（冷却已经结束）：
    与 StorageBusy 一样不算失败、不消耗重试次数，回到发送前直接重发；restage 表示暂存目录已不在了（还什么都
    没发出）：内核丢掉清单，下次重试从准备开始、建新的暂存目录。

    抛出它的存储要保证：清单里不留下这次拒绝的记录。内核会回到发送前，下一次发送前写入数据库的检查点里若还带着
    旧的拒绝，发送途中重启后核验读到空目录就会据它再发一次，造成重复转存。
    """

    def __init__(self, reason: str, *, permanent: bool = False, busy: bool = False, restage: bool = False) -> None:
        super().__init__(reason)
        self.permanent, self.busy, self.restage = permanent, busy, restage


# 网盘凭证探活间隔（秒）：Worker 按它探活（凭证失效、暂停转存期间改为 AUTH_PAUSED_CHECK_SEC），探活心跳据此
# 判断是否过期（见 store.health_status）；管理服务手动探活写心跳时沿用同一个周期
AUTH_CHECK_SEC = 300
AUTH_PAUSED_CHECK_SEC = 30


# --------------------------------------------------------------------------- #
# 贯穿全程的上下文
# --------------------------------------------------------------------------- #
@dataclass
class RawMessage:
    """从任意消息源归一化后的原始消息。"""
    source: str                       # 来源标识，如 "@some_bot"
    msg_id: str                       # 该来源内的消息唯一 id（消息级去重键）
    text: str                         # 正文
    urls: list[str] = field(default_factory=list)  # 从 entity/正文抽到的超链接真实 URL
    received_at: float = field(default_factory=time.time)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedResource:
    """AI 感知层输出的结构化结果。字段尽量与媒体库规范对齐。"""
    is_media: bool = False            # 是不是影视资源
    is_ad: bool = False               # 是不是广告 / 噪声
    confidence: float = 0.0           # 置信度 [0,1]
    media_type: str | None = None     # movie | tv | anime | ...
    title: str | None = None
    year: int | None = None
    season: int | None = None
    episodes: list[int] = field(default_factory=list)  # 本条覆盖的集数（追更判断用）
    genres: list[str] = field(default_factory=list)
    genre_ids: list[int] = field(default_factory=list)          # TMDB 类型 ID，如 16=动画
    origin_country: list[str] = field(default_factory=list)     # 两位国家/地区代码
    resolution: str | None = None
    size: str | None = None
    # 发布版本信息：字幕、音轨、HDR、片源、编码、打包形式（见 core/release.py），同集多版本时据此择优
    release: dict[str, Any] = field(default_factory=dict)
    share_code: str | None = None     # 115 分享码（资源级去重键）
    receive_code: str | None = None   # 访问码
    # 电驴链接（没有 115 分享时由 115 云下载）：[{name, size, hash, url}]，见 parse_rules.parse_ed2k
    ed2k: list[dict[str, Any]] = field(default_factory=list)
    # 其他存储 Provider 提取的分享链接：{storage_name: {"code": ..., "url": ..., "password": ...}}
    links: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None         # AI 判定理由（便于回查）
    raw_fields: dict[str, Any] = field(default_factory=dict)

    def has_link(self) -> bool:
        """有可以转存的链接：115 分享、电驴链接，或任一存储 Provider 提取出的非空链接。"""
        has_custom = any(bool(v) and (not isinstance(v, dict) or any(v.values())) for v in self.links.values())
        return bool(self.share_code or self.ed2k or has_custom)

    def link_code(self) -> str | None:
        """资源级去重键：分享码、电驴哈希摘要，或第三方存储 Provider 链接键。"""
        if self.share_code:
            return self.share_code
        if self.ed2k:
            hashes = sorted(item["hash"] for item in self.ed2k)
            if len(hashes) == 1:
                return f"ed2k{hashes[0]}"
            import hashlib
            return "ed2k" + hashlib.sha1(",".join(hashes).encode()).hexdigest()[:32]
        for provider, info in self.links.items():
            if not info:
                continue
            if isinstance(info, dict):
                code = info.get("code") or info.get("share_code")
                if code:
                    return f"{provider}:{code}"
                url = info.get("url")
                if url:
                    import hashlib
                    return f"{provider}:{hashlib.sha1(str(url).encode()).hexdigest()[:24]}"
            elif isinstance(info, str):
                return f"{provider}:{info}"
        return None


@dataclass
class PipelineContext:
    """一条消息从进入到存完，携带这一个对象流经所有阶段和插件。

    约定：插件的私有数据写进 ``meta[<plugin_name>]``，做命名空间隔离，互不干扰。
    """

    raw: RawMessage
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    state: TaskState = TaskState.RECEIVED

    parsed: ParsedResource | None = None
    decision: Decision | None = None

    save_dir_alias: str | None = None   # 决策/路由选定的目录别名
    save_dir_cid: str | None = None      # 解析成 115 目录 cid
    result: dict[str, Any] | None = None  # 转存回执（含验证结果）

    # 来源在配置里对应的规则（审批模式 / 过滤 / 目标目录…）
    source_rule: dict[str, Any] = field(default_factory=dict)
    # 插件私有命名空间
    meta: dict[str, Any] = field(default_factory=dict)
    # 供追溯：一路走过的关键事件，每条是「MM-DD HH:MM:SS 内容」（1.6 及以前只有「HH:MM:SS」），取内容用 trail_message
    trail: list[str] = field(default_factory=list)
    # 库里这份快照的版本号（每次写入加一），乐观并发用：读出后被别处改过，按旧版本写回会被拒绝。不写进快照
    version: int = field(default=0, compare=False)

    def log(self, msg: str) -> None:
        self.trail.append(f"{time.strftime('%m-%d %H:%M:%S')} {msg}")

    def ns(self, plugin: str) -> dict[str, Any]:
        """取某插件的私有命名空间字典。"""
        return self.meta.setdefault(plugin, {})

    def episode_pairs(self) -> list[tuple[int, int]]:
        """本任务涉及的（季, 集）。有转存清单时以清单为准（可跨多季），否则按识别结果，未写季视为第 1 季。"""
        pairs = (self.meta.get("storage", {}).get("manifest") or {}).get("pairs")
        if pairs:
            return [(int(season), int(ep)) for season, ep in pairs]
        p = self.parsed
        return [(p.season if p.season is not None else 1, ep) for ep in p.episodes] if p else []


_TRAIL_STAMP = re.compile(r"^(?:\d{2}-\d{2} )?\d{1,2}:\d{2}:\d{2} ")


def trail_message(line: str) -> str:
    """轨迹一行去掉开头的时间（「MM-DD HH:MM:SS」或旧格式「HH:MM:SS」）后的内容。"""
    return _TRAIL_STAMP.sub("", line, count=1)


# --------------------------------------------------------------------------- #
# A 类：能力槽 Provider（可替换）
# --------------------------------------------------------------------------- #
@runtime_checkable
class SourceProvider(Protocol):
    """消息源：监听并产出 RawMessage。"""
    name: str

    async def listen(self, emit) -> None:
        """开始监听；每收到一条消息就 ``await emit(raw_message)``。长驻协程。"""
        ...

    # 可选（主进程按 hasattr / getattr 使用，见 main._source_loop）：
    # - ``configure(targets)``：要监听的来源，配置变化时再次调用；``bind_watermark(lookup)``：补拉用的已接收水位；
    # - ``health() -> dict``：连接状态（status、error、down_for），写入心跳并驱动断线告警；
    # - ``backfilled``（已补拉条数）、``backfill_done``（启动补拉是否结束）：属性，用于补拉提醒与推迟日报；
    # - ``recent(bot, max_count)``：读取来源最近的消息（管理台「获取最近消息」）；``close()``：释放连接。


@runtime_checkable
class ParserProvider(Protocol):
    """解析器：把 RawMessage 理解成 ParsedResource（默认实现 = LLM）。"""
    name: str

    async def parse(self, ctx: PipelineContext) -> ParsedResource:
        ...


@runtime_checkable
class DecisionProvider(Protocol):
    """决策器：结合审批模式与偏好，判定 save / ask / skip。"""
    name: str

    async def decide(self, ctx: PipelineContext) -> Decision:
        ...


@runtime_checkable
class StorageProvider(Protocol):
    """网盘执行器：确定性代码，负责真正转存 + 读回验证。"""
    name: str

    async def prepare(self, ctx: PipelineContext) -> dict[str, Any]:
        """建立本任务独占的暂存目录并返回文件清单；不执行转存。"""
        ...

    async def save(self, ctx: PipelineContext) -> dict[str, Any]:
        """按照已持久化的 storage.manifest 执行一次转存并核验完整清单。"""
        ...

    async def reconcile(self, ctx: PipelineContext) -> dict[str, Any]:
        """只读核验中断或结果未知的转存，绝不能再次发送转存请求。"""
        ...

    async def abandon(self, ctx: PipelineContext) -> None:
        """放弃结果不明的转存：删除暂存目录（连同已到的文件）并读回确认；可以重复执行。"""
        ...

    # 可选：
    # - ``display_name``（展示名，如 "115 网盘"）、``root_dir_id``（根目录 ID，默认 "0"）；
    # - ``validate_dir_id(cid) -> str``：校验目录 ID 格式（非法抛 ValueError）；
    # - ``extract_links(text, urls) -> dict | None``：从消息正文与超链接提取该网盘可转存的链接；
    # - ``discard(ctx)``：清理 prepare 建立、但因去重而未使用的空暂存目录；
    # - ``reconcile_partial(ctx)``：只读核验，按已经到了的文件出回执（人工选「按已到的文件继续」）；
    # - ``ready() -> bool``：凭证是否就绪；``dir_path(cid)``：目录在网盘里的路径（管理台显示真实去向）；
    # - ``library()``：整理用的网盘接口（iterdir / get_attr / mkdir / rename / move / delete，ID 可为 int 或 str；
    #   iterdir 遇到目录已不存在时抛 FileNotFoundError）；
    # - ``inspect_share(parsed, describe=...)``：只读查询分享是否可用、有哪些季集（share_probe 用）；
    # - ``browse(cid, offset, limit)``：列出子目录（管理台选目录用）；
    # - ``cooldown() -> (until, reason) | None`` / ``sync_cooldown(saved)``：风控冷却（saved 是库里记下的 {until, reason}，
    #   由 core/cooldown.py 在 Web 与 Worker 进程之间同步）；``cooldown_state_key``：冷却记录的扩展状态键；
    # - ``task_interval(cfg) -> float``：相邻两个任务开始转存/整理至少间隔的秒数（拉开集中发出的请求），没有时不限制；
    # - ``probe_auth()`` / ``is_auth_failure(error) -> bool``：凭证探活与鉴权失效判定（供 Worker 暂停/恢复）。
    #   两者必须覆盖同一组凭证：is_auth_failure 判为失效的错误，probe_auth 要能探出同样的失效，否则会反复暂停又恢复；
    #   ``auth_alert_key`` / ``cooldown_alert_key``：告警类别；
    # - ``connection_info(health) -> dict``：向管理台「运行状态与连接」回报连接/凭证状态；
    # - ``relogin_hint``：凭证失效时告诉用户去哪里重新登录（如「在管理台「设置 → 115 网盘」重新扫码登录」）；
    # - ``web_router(service) -> APIRouter | None``（实例方法）：这个存储自己的管理台接口（登录、扫码等），管理服务启动时
    #   挂载，路径必须以 /api/ 开头；Worker 不会调用它，所以 fastapi 在方法内部再导入。


@runtime_checkable
class NotifyProvider(Protocol):
    """通知 / 转发渠道。"""
    name: str

    async def notify(self, ctx: PipelineContext, event: str) -> None:
        ...


# --------------------------------------------------------------------------- #
# B 类：钩子 Hook（前后插入、可改数据、可拦截）
# --------------------------------------------------------------------------- #
@runtime_checkable
class Hook(Protocol):
    """在某个阶段前后插入的中间件。

    - ``stage``：挂载点，如 ``after_parse`` / ``before_save`` / ``after_save``
    - ``order``：同一挂载点内的执行顺序，小的先执行
    - ``run``：返回 ``False`` 可中止后续（拦截）；抛异常会被隔离（不拖垮主流程）
    """
    stage: str
    order: int

    async def run(self, ctx: PipelineContext) -> bool:
        ...


# --------------------------------------------------------------------------- #
# C 类：事件 EventListener（旁路，失败不影响主流程）
# --------------------------------------------------------------------------- #
@runtime_checkable
class EventListener(Protocol):
    """订阅某个事件，异步响应。慢或失败都不影响主链路。"""
    event: str

    async def handle(self, ctx: PipelineContext) -> None:
        ...


# 内核会触发的挂载点 / 事件；注册时据此校验，写错的扩展不会静默失效
HOOK_STAGES = (
    "before_parse",
    "after_parse",
    "before_save",
    "after_save",
)

EVENTS = (
    "on_message",       # 收到新消息
    "on_identified",    # 识别出资源
    "on_rejected",      # 判为广告 / 噪声
    "on_saved",         # 转存完成
    "on_failed",        # 失败
    "on_daily",         # 每日一次的系统事件（ctx.meta["system"] 带汇总数据），供日报/巡检类扩展订阅
)
