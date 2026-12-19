import { rows, text, type Obj } from '@/lib/values';

export type RootType = 'auto' | 'movie' | 'tv';
export type MoviePolicy = 'skip_same_or_lower' | 'ask' | 'skip_all' | 'off';

export interface RootItem {
  path: string;
  type: RootType;
}

export const ROOT_TYPE_OPTIONS: Array<{ value: RootType; label: string }> = [
  { value: 'auto', label: '自动识别' },
  { value: 'movie', label: '电影目录' },
  { value: 'tv', label: '剧集目录' },
];

export const MOVIE_POLICIES: Array<{ value: MoviePolicy; label: string; description: string }> = [
  {
    value: 'skip_same_or_lower',
    label: '同画质跳过 · 高画质洗版',
    description: '本地库已有且清晰度不低于新资源时自动跳过；清晰度更高或未知时转人工确认。',
  },
  {
    value: 'ask',
    label: '全部转人工确认',
    description: '本地库已有时一律进收件箱并标注已有画质，由你决定是否保留或洗版。',
  },
  {
    value: 'skip_all',
    label: '已有即跳过',
    description: '只要本地库里已有这部电影（同一 TMDB ID），直接忽略不再推送。',
  },
  {
    value: 'off',
    label: '不拦截电影',
    description: '本地电影不参与过滤决策，仅用于媒体库合并展示与检索问答。',
  },
];

export function parseRoots(section: Obj): RootItem[] {
  return rows(section.roots).map((r) => {
    const rawType = text(r.type);
    const type: RootType = rawType === 'movie' || rawType === 'tv' ? rawType : 'auto';
    return { path: text(r.path), type };
  });
}

export function boolVal(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

/** 归一化影响实际扫描范围的配置键，用于判断草稿与已保存配置是否存在未保存差异。 */
export function scanConfigKey(s: Obj | undefined): string {
  const list = parseRoots(s ?? {}).map((r) => ({ path: r.path.trim(), type: r.type }));
  const excludeDirs = Array.isArray(s?.exclude_dirs)
    ? s.exclude_dirs.map((x) => String(x).trim()).filter(Boolean)
    : [];
  return JSON.stringify({
    enabled: boolVal(s?.enabled, false),
    roots: list,
    include_strm: boolVal(s?.include_strm, true),
    include_video: boolVal(s?.include_video, true),
    exclude_dirs: excludeDirs,
  });
}

export type ScanRequestStatus = 'done' | 'error' | 'superseded' | 'expired';

export interface ScanRequestOutcome {
  seq: number;
  config_fp?: string;
  status: ScanRequestStatus;
  error?: string;
  version?: string | null;
  stats?: {
    works: number;
    tv_shows: number;
    movies: number;
    duration_ms: number;
  } | null;
}

/** 按具体请求序号解析该请求的独立终态（新协议下绝不用其他配置或高水位代替缺失的请求终态）。 */
export function resolveScanRequestOutcome(
  pendingSeq: number,
  status: {
    scan_pending?: boolean;
    handled_seq?: number;
    error?: string;
    stats?: ScanRequestOutcome['stats'];
    request_state?: 'pending' | 'done' | 'error' | 'superseded' | 'expired' | 'unknown' | null;
    request_result?: ScanRequestOutcome | null;
    recent_results?: Record<string, ScanRequestOutcome> | null;
  } | null | undefined,
): { done: boolean; status?: ScanRequestStatus; error?: string; stats?: ScanRequestOutcome['stats'] } {
  if (!status) return { done: false };
  if (pendingSeq > 0) {
    const exact = status.request_result ?? status.recent_results?.[String(pendingSeq)] ?? null;
    if (exact && exact.seq === pendingSeq) {
      return { done: true, status: exact.status, error: exact.error || '', stats: exact.stats ?? null };
    }
    if (status.request_state === 'pending') {
      return { done: false };
    }
    if (status.request_state === 'expired') {
      return {
        done: true,
        status: 'expired',
        error: '该扫描请求的历史记录已过期，请刷新查看最新索引状态',
        stats: null,
      };
    }
    const hasPerSeqProtocol =
      status.request_result !== undefined
      || status.recent_results !== undefined
      || status.request_state !== undefined;
    if (hasPerSeqProtocol) {
      const seqs = Object.values(status.recent_results ?? {})
        .map((r) => r?.seq)
        .filter((n): n is number => typeof n === 'number' && n > 0);
      if (seqs.length >= 24 && pendingSeq < Math.min(...seqs) && !status.scan_pending) {
        return {
          done: true,
          status: 'expired',
          error: '该扫描请求的历史记录已过期，请刷新查看最新索引状态',
          stats: null,
        };
      }
      return { done: false };
    }
    // 仅纯旧版接口（不含 request_result/recent_results/request_state 字段）回退单调序号
    if ((status.handled_seq ?? 0) >= pendingSeq) {
      return {
        done: true,
        status: status.error ? 'error' : 'done',
        error: status.error || '',
        stats: status.stats ?? null,
      };
    }
    return { done: false };
  }
  if (!status.scan_pending) {
    return {
      done: true,
      status: status.error ? 'error' : 'done',
      error: status.error || '',
      stats: status.stats ?? null,
    };
  }
  return { done: false };
}

/** 按单调请求序号判断后台扫描请求是否已达终态（避免合并请求后先发页面永久轮询）。 */
export function isScanRequestComplete(
  pendingSeq: number,
  status: {
    scan_pending?: boolean;
    handled_seq?: number;
    request_state?: 'pending' | 'done' | 'error' | 'superseded' | 'expired' | 'unknown' | null;
    request_result?: ScanRequestOutcome | null;
    recent_results?: Record<string, ScanRequestOutcome> | null;
  } | null | undefined,
): boolean {
  return resolveScanRequestOutcome(pendingSeq, status).done;
}

/** 插件页运行概览中的一句话摘要。 */
export function localLibraryFlowNote(section: Obj): string | undefined {
  const roots = parseRoots(section).filter((r) => r.path.trim());
  if (!roots.length) return '尚未配置扫描目录';
  const interval = typeof section.scan_interval_minutes === 'number' ? section.scan_interval_minutes : 15;
  return `${roots.length} 个目录 · ${interval > 0 ? `每 ${interval} 分钟增量扫描` : '仅手动扫描'}`;
}
