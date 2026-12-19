export type TaskState =
  | 'received'
  | 'parsed'
  | 'pending_approval'
  | 'queued'
  | 'rejected'
  | 'skipped'
  | 'saving'
  | 'stored'
  | 'organizing'
  | 'need_manual'
  | 'done'
  | 'failed';

export interface IConnection {
  configured: boolean;
  label: string;
  status: string;
  observed_at?: number;
  error?: string;
}

interface IRuntimeHealth {
  status: string;
  updated_at: number;
  stale: boolean;
  config_revision?: string;
  config_error?: string | null;
  inflight?: number;
  /** 执行超时后迟迟停不下来的任务 ID（同步的网盘调用卡住）；健康检查据此判为不健康 */
  stalled?: string | null;
  /** 后台监控循环（探活/目录路径/复查）长时间未推进；健康检查据此判为不健康 */
  monitor_stalled?: boolean;
}

export interface IDelivery {
  id: number;
  task_id: string;
  kind: 'event' | 'notify';
  event: string;
  target: string;
  status: string;
  attempts: number;
  error: string | null;
}

export interface IDashboard {
  counts: Partial<Record<TaskState, number>>;
  pending: number;
  active: number;
  failed: number;
  done: number;
  mode: 'live' | 'not_configured' | 'not_running';
  /** 后端版本号，反馈问题时需要。 */
  version: string;
  /** 最近入库作品的 TMDB 剧照（毛玻璃背景）；没有时为 null。 */
  backdrop?: string | null;
  connections: Record<string, IConnection>;
  runtime: Record<string, IRuntimeHealth>;
  deliveries: Record<string, number>;
  /** 进行中的系统告警（如 115 凭证失效暂停转存、消息源断开）。 */
  alerts?: IAlert[];
  /** 最近 24 小时：新收消息数与入库数。 */
  recent?: { received_24h: number; done_24h: number };
  config_revision: string;
}

export type UpgradeStep = 'fetch' | 'checkout' | 'pip' | 'npm' | 'restart';

/** 源码部署一键升级的进度（见后端 core/upgrade.py）。 */
interface IUpgradeState {
  /** restarting：代码与依赖已更新，主进程与管理服务正在重启；done：重启后版本核对无误。 */
  status: 'running' | 'restarting' | 'failed' | 'done';
  target: string;
  from: string;
  step: UpgradeStep;
  started_at: number;
  finished_at: number | null;
  error: string | null;
  /** 失败时升级日志的末尾。 */
  log?: string;
}

interface IUpgradeInfo {
  /** 源码部署且满足条件，可以一键升级；Docker 部署恒为 false。 */
  supported: boolean;
  /** 不能一键升级的原因。 */
  reason: string | null;
  state: IUpgradeState | null;
}

/** 检查更新：当前版本与 GitHub 上的最新正式版（见后端 plugins/update_check/releases.py）。 */
export interface IUpdateStatus {
  /** 插件「版本更新检查」开着；关掉时不联网，available 恒为 false。 */
  enabled: boolean;
  current: string;
  latest: string | null;
  available: boolean;
  /** 这个版本的 GitHub Release 页面。 */
  url: string;
  /** 更新说明（Markdown 原文）。 */
  notes: string;
  published_at: string | null;
  checked_at: number | null;
  error: string | null;
  /** .env 里固定的 REELAY_VERSION；拉取 latest 不会升级。 */
  pinned: string | null;
  docker: boolean;
  upgrade: IUpgradeInfo;
}

/** 服务端给出的、任务此刻允许的操作（任务详情与收件箱条目都带）。
 *  correct 是修正识别结果，resolve_conflict 是整理冲突时选择删除转存文件或覆盖保存，
 *  dismiss 是忽略失败或待人工的任务，subscribe 是订阅这部剧这一季，ignore_work 是不再接收整部作品。 */
export type TaskActionName =
  | 'approve' | 'reject' | 'retry' | 'reparse' | 'correct' | 'reorganize' | 'resolve_conflict'
  | 'reconcile' | 'accept_partial' | 'abandon' | 'dismiss' | 'subscribe' | 'ignore_work';

interface IAlert {
  key: string;
  text: string;
  since: number;
  updated_at: number;
}

export interface IParsedResource {
  is_media?: boolean;
  is_ad?: boolean;
  confidence?: number;
  media_type?: string | null;
  title?: string | null;
  year?: number | null;
  season?: number | null;
  episodes?: number[];
  genres?: string[];
  genre_ids?: number[];
  origin_country?: string[];
  resolution?: string | null;
  size?: string | null;
  share_code?: string | null;
  receive_code?: string | null;
  /** 从消息中提取的电驴文件；同时有 115 分享时优先使用分享。 */
  ed2k?: Array<{ name: string; size: number; hash: string; url: string }>;
  reason?: string | null;
  raw_fields?: Record<string, unknown>;
}

export interface ITaskSummary {
  task_id: string;
  state: TaskState;
  source: string | null;
  msg_id: string | null;
  title: string | null;
  error: string | null;
  retries: number;
  created_at: number;
  updated_at: number;
  media_type?: string | null;
  year?: number | null;
  season?: number | null;
  episodes?: number[];
  /** 跨多季合集的（季, 集）；单季为 null。 */
  episode_pairs?: number[][] | null;
  resolution?: string | null;
  size?: string | null;
  poster_path?: string | null;
  backdrop_path?: string | null;
  rating?: number | null;
  save_dir_alias?: string | null;
}

/** 收件箱卡片：/api/inbox 一次返回展示所需字段（不含分享链接）。 */
export interface IShareProbe {
  /** ok 已确定季与集；available 分享有效（消息写了集数，不需要读取季集）；issue 转存时需人工；unavailable 分享失效；
   *  incomplete 内容过多未读完；error 读取出错待重试。 */
  status: 'ok' | 'available' | 'issue' | 'unavailable' | 'incomplete' | 'error' | null;
  note: string | null;
  videos: number | null;
  from_share: boolean;
  /** ed2k：消息里只有电驴链接，由 115 云下载（季集、大小按链接里的文件名得出，不访问 115）。 */
  kind?: 'ed2k' | null;
}

export interface IInboxItem {
  task_id: string;
  state: TaskState;
  source: string | null;
  created_at: number;
  updated_at: number;
  error: string | null;
  title: string | null;
  year: number | null;
  media_type: string | null;
  season: number | null;
  episodes: number[];
  resolution: string | null;
  size: string | null;
  reason: string | null;
  confidence: number;
  confidence_caps: string[];
  fallback: boolean;
  tmdb_matched: boolean | null;
  poster_path: string | null;
  backdrop_path?: string | null;
  rating?: number | null;
  save_dir_alias: string | null;
  /** 待审批任务不手动改目录时将存入的位置，如「剧集/国产剧集」（目录别名/分类）。 */
  auto_dir: string | null;
  /** 同一位置在网盘中的真实路径，如「/测试/剧集/国产剧集」；尚未读取到时为 null。 */
  auto_path: string | null;
  /** 跨多季合集的（季, 集）；单季为 null。 */
  episode_pairs: number[][] | null;
  /** 消息没写集数的剧集读取分享的结果；from_share 表示 season/episodes/size 来自分享。 */
  share: IShareProbe | null;
  preview: string;
  storage_phase: string | null;
  has_landed: boolean;
  organize_error: string | null;
  /** 整理时库里已有同一集 / 同一部的文件，等人选择删除转存文件或覆盖保存。 */
  organize_conflict: IOrganizeConflict | null;
  /** 转存只到了一部分（到的都对得上清单）：已到几个、缺哪些文件。 */
  transfer_partial: ITransferPartial | null;
  /** 以下只在待确认（pending_approval）里返回。 */
  release?: IRelease;
  /** 版本信息的中文标签，如 ["简体中字", "内封字幕", "杜比视界"]。 */
  release_tags?: string[];
  /** 同一集（或同一部电影）有多个待确认版本时的择优结果；只有一个版本时为 null。 */
  version?: IVersionPick | null;
  /** 是否属于已订阅的剧。 */
  subscribed?: boolean;
  /** 审批建议；关闭建议（ai.advice=false）时为 null。 */
  advice?: IAdvice | null;
  /** 实测画质未高于本地影视库版本或正片变更时的独立二次确认信息。 */
  mismatch_reconfirm?: {
    actual_resolution: string;
    actual_file: string;
    existing_resolution: string;
    approval_round: number;
    changed?: boolean;
  } | null;
  /** 本地影视库索引不可用时忽略核对仍要转存的独立确认信息。 */
  unavailable_reconfirm?: {
    approval_round: number;
  } | null;
  approval_round?: number;
  /** 待人工任务的失败解释（失败解释扩展写入）。 */
  explanation?: IExplanation | null;
  actions: TaskActionName[];
}

interface IRelease {
  subtitles: string[];
  subtitle_formats: string[];
  audio: string[];
  hdr: string[];
  source: string | null;
  codec: string | null;
  packaging: string | null;
  group: string | null;
}

interface IVersionPick {
  count: number;
  best: boolean;
  best_task_id: string;
}

export type AdviceAction = 'approve' | 'reject' | 'review';

export interface IAdvice {
  action: AdviceAction;
  /** 「建议批准」「建议忽略」「需要你看一下」。 */
  label: string;
  text: string;
  /** rule：规则写的理由；ai：AI 按同样的事实措辞。 */
  source: 'rule' | 'ai';
}

interface IExplanation {
  action: string;
  /** 建议的操作，如「核验转存」「修正片名或季集后重新整理」。 */
  label: string;
  text: string;
  source: 'rule' | 'ai';
  state: TaskState;
  at: number;
}

interface ITaskContext {
  task_id: string;
  state: TaskState;
  raw: {
    source: string;
    msg_id: string;
    text: string;
    urls: string[];
    received_at: number;
    extra: Record<string, unknown>;
  };
  parsed: IParsedResource | null;
  decision: 'save' | 'ask' | 'skip' | null;
  save_dir_alias: string | null;
  save_dir_cid: string | null;
  result: Record<string, unknown> | null;
  source_rule: Record<string, unknown>;
  meta: Record<string, Record<string, unknown>>;
  trail: string[];
}

export interface ITaskDetail extends ITaskSummary {
  context: ITaskContext;
  auto_dir?: string | null;
  auto_path?: string | null;
  /** 失败或待人工任务的原因与建议操作。 */
  explanation?: IExplanation | null;
  actions: TaskActionName[];
}

export interface IExtensionField {
  path: string; label: string; type: 'string' | 'number' | 'boolean';
  choices?: string[]; min?: number; max?: number; required?: boolean;
  /** 未配置时后端实际使用的值（扩展可选声明）。 */
  default?: unknown;
}
export interface IExtension {
  name: string; kind: 'provider' | 'hook' | 'event'; slot: string; label: string;
  description: string; enabled: boolean; order: number | null;
  fields: IExtensionField[];
  /** 扩展设置在配置里的位置，如 plugins.organizer。 */
  config_section: string; config_type?: string | null;
  /** 不能配合使用的存储（缺少这个扩展要求的网盘接口）。 */
  unsupported_storage: string[];
  /** 插件声明的动作（POST /api/extensions/<name>/actions/<action>） */
  actions?: string[];
}
export interface IExtensionCatalog {
  providers: Record<string, IExtension[]>; hooks: IExtension[]; events: IExtension[];
  /** 外部扩展导入或实例化失败的记录。 */
  load_errors?: Array<{ source: string; error: string }>;
}
/** 密钥名称 → 显示名与是否已设置（原值不会返回）。 */
export type ISecretStatus = Record<string, { label: string; set: boolean }>;
export interface IConfigResponse {
  revision: string;
  secrets: ISecretStatus;
  extensions: IExtensionCatalog;
  config: Record<string, unknown>;
  /** 保存目录别名 → 网盘里的真实路径（后台转存时记录，还没记录的别名没有这一项）。 */
  save_dir_paths: Record<string, string>;
  connections: Record<string, IConnection>;
  config_error: string | null;
}

/** 规则改动的一项：section 如「默认规则」「剧集分类」「版本偏好」。 */
export interface IRuleChange {
  section: string;
  kind: 'add' | 'remove' | 'change';
  text: string;
}

export interface IConflictFile {
  id: string;
  name: string | null;
  size: number | null;
}

/** 整理冲突：库里已有的文件与本次转存的文件。 */
export interface IOrganizeConflict {
  target_dir: string;
  target_name: string;
  existing: IConflictFile;
  incoming: IConflictFile;
}

export interface ITransferPartial {
  landed: number;
  expected: number;
  missing: string[];
}
