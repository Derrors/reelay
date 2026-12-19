import { AlertTriangle, CheckCircle2, FolderSearch, Plus, RefreshCw, RotateCcw, Trash2, XCircle } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { configApi } from '@/api/config';
import { Select } from '@/components/app/Select';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { useAsync } from '@/hooks/useAsync';
import { fullTime, relativeTime } from '@/lib/format';
import { cn, errorMessage } from '@/lib/utils';
import { numberOrBlank, text } from '@/lib/values';
import { EditorHeading } from '../EditorHeading';
import type { PluginEditorProps } from '../types';
import {
  boolVal, MOVIE_POLICIES, parseRoots, resolveScanRequestOutcome, ROOT_TYPE_OPTIONS, scanConfigKey,
  type MoviePolicy, type RootItem, type RootType, type ScanRequestOutcome,
} from './config';

interface RootCheckResp {
  path: string;
  ok: boolean;
  status: string;
  message: string;
  warning: string | null;
}

interface RootCheckEntry {
  path: string;
  resp: RootCheckResp;
}

interface ScanStats {
  works: number;
  tv_shows: number;
  movies: number;
  seasons: number;
  episodes: number;
  files_matched: number;
  dirs_scanned: number;
  dirs_cached: number;
  duration_ms: number;
  warnings: string[];
}

interface StatusResp {
  scanned_at: number | null;
  version: string | null;
  stats: ScanStats | null;
  error: string;
  scan_pending: boolean;
  pending_seq?: number | null;
  handled_seq?: number;
  handled_request_id?: string | null;
  request_state?: 'pending' | 'done' | 'error' | 'superseded' | 'expired' | 'unknown' | null;
  request_result?: ScanRequestOutcome | null;
  recent_results?: Record<string, ScanRequestOutcome> | null;
  saved_roots?: RootItem[];
  saved_config_fp?: string;
}

interface ScanResp {
  queued?: boolean;
  request_id?: string | null;
  request_seq?: number | null;
  force?: boolean;
  message?: string;
  scanned_at?: number;
  stats?: ScanStats;
  roots?: RootCheckResp[];
}

/** 本地影视库索引（local_library）专用配置编辑器。 */
export function LocalLibraryEditor({ section, setSection, savedSection }: PluginEditorProps) {
  const roots = parseRoots(section);
  const enabled = boolVal(section.enabled, false);
  const hasRoots = roots.some((r) => r.path.trim().length > 0);
  const savedEnabled = savedSection !== undefined ? boolVal(savedSection.enabled, false) : enabled;
  const savedHasRoots = savedSection !== undefined
    ? parseRoots(savedSection).some((r) => r.path.trim().length > 0)
    : hasRoots;
  const draftScanKey = scanConfigKey(section);
  const savedScanKey = savedSection !== undefined ? scanConfigKey(savedSection) : draftScanKey;
  const scanDirty = savedSection !== undefined && draftScanKey !== savedScanKey;
  const policyRaw = text(section.movie_policy);
  const moviePolicy: MoviePolicy =
    policyRaw === 'ask' || policyRaw === 'skip_all' || policyRaw === 'off' ? policyRaw : 'skip_same_or_lower';
  const interval = section.scan_interval_minutes ?? 15;

  const statusQuery = useAsync(
    () => configApi.extensionAction<StatusResp>('local_library', 'status', {}),
    [savedScanKey],
    '读取索引状态失败',
  );
  const [polledStatus, setPolledStatus] = useState<{ key: string; data: StatusResp } | null>(null);
  const status = (polledStatus?.key === savedScanKey ? polledStatus.data : null) ?? statusQuery.data ?? null;
  const [scanning, setScanning] = useState<'incremental' | 'force' | null>(null);
  const [pendingReq, setPendingReq] = useState<{ key: string; seq: number } | null>(null);
  // 切换并保存新扫描配置后，立即解除对旧配置扫描请求的等待状态，不再阻塞新配置操作
  const pendingReqSeq = pendingReq?.key === savedScanKey ? pendingReq.seq : null;

  // 为每条目录维护稳定行 ID 与请求序号，避免编辑或删除行后在途检测结果串到其他路径
  const [rowIds, setRowIds] = useState<string[]>(() => parseRoots(section).map((_, i) => `root-${i + 1}`));
  const nextRowIdRef = useRef(parseRoots(section).length + 1);
  const rowIdAt = (idx: number) => rowIds[idx] ?? `fallback-${idx}`;
  const rowPathsRef = useRef<Record<string, string>>({});
  const checkSeqRef = useRef<Record<string, number>>({});
  const [checks, setChecks] = useState<Record<string, RootCheckEntry>>({});
  const [checkingIds, setCheckingIds] = useState<Record<string, number>>({});

  useEffect(() => {
    const map: Record<string, string> = {};
    roots.forEach((r, i) => {
      map[rowIds[i] ?? `fallback-${i}`] = r.path.trim();
    });
    rowPathsRef.current = map;
  }, [roots, rowIds]);

  const isPending = Boolean(status?.scan_pending || pendingReqSeq !== null);

  // Worker 正在后台执行扫描时自动轮询状态直到该请求序号达到独立终态
  useEffect(() => {
    if (!isPending) return;
    let cancelled = false;
    let failures = 0;
    const poll = async () => {
      try {
        const reqPayload = pendingReqSeq !== null && pendingReqSeq > 0 ? { request_seq: pendingReqSeq } : {};
        const next = await configApi.extensionAction<StatusResp>('local_library', 'status', reqPayload);
        if (cancelled) return;
        failures = 0;
        setPolledStatus({ key: savedScanKey, data: next });
        if (pendingReqSeq !== null) {
          const outcome = resolveScanRequestOutcome(pendingReqSeq, next);
          if (outcome.done) {
            setPendingReq(null);
            if (outcome.status === 'error') {
              toast.error(`后台扫描失败：${outcome.error || '未知错误'}`);
            } else if (outcome.status === 'superseded' || outcome.status === 'expired') {
              toast.warning(outcome.error || '扫描请求已取消或过期，请查看最新索引状态');
            } else if (outcome.stats) {
              toast.success(
                `扫描完成：共 ${outcome.stats.works} 部作品（剧集 ${outcome.stats.tv_shows} / 电影 ${outcome.stats.movies}），耗时 ${outcome.stats.duration_ms} ms`,
              );
            }
          }
        }
      } catch {
        if (cancelled) return;
        failures += 1;
        if (failures >= 5) {
          setPendingReq(null);
          toast.error('轮询扫描进度失败，请稍后手动刷新状态');
        }
      }
    };
    const timer = window.setInterval(() => { void poll(); }, 1500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [isPending, pendingReqSeq, savedScanKey]);

  const setRoots = (updater: (list: RootItem[]) => RootItem[]) => {
    setSection((s) => ({ ...s, roots: updater(parseRoots(s)) }));
  };

  const handleTestRoot = async (rowId: string, path: string) => {
    const trimmed = path.trim();
    if (!trimmed) {
      toast.error('请先填写目录路径');
      return;
    }
    const seq = (checkSeqRef.current[rowId] ?? 0) + 1;
    checkSeqRef.current[rowId] = seq;
    setCheckingIds((prev) => ({ ...prev, [rowId]: seq }));
    try {
      const resp = await configApi.extensionAction<RootCheckResp>('local_library', 'test_root', { path: trimmed });
      if (checkSeqRef.current[rowId] !== seq || rowPathsRef.current[rowId] !== trimmed) return;
      setChecks((prev) => ({ ...prev, [rowId]: { path: trimmed, resp } }));
      if (!resp.ok) toast.error(resp.message);
      else if (resp.warning) toast.warning(resp.warning);
      else toast.success('目录可达且可读');
    } catch (e) {
      if (checkSeqRef.current[rowId] !== seq || rowPathsRef.current[rowId] !== trimmed) return;
      toast.error(errorMessage(e, '检测目录失败'));
    } finally {
      setCheckingIds((prev) => {
        if (prev[rowId] !== seq) return prev;
        const next = { ...prev };
        delete next[rowId];
        return next;
      });
    }
  };

  const handleScan = async (force: boolean) => {
    if (scanDirty) {
      toast.error('扫描目录或选项有未保存修改，请先点击底部「保存并生效」后再执行扫描');
      return;
    }
    if (!savedEnabled) {
      toast.error('请先启用插件并保存配置，再执行扫描');
      return;
    }
    if (!savedHasRoots) {
      toast.error('请先添加目录并保存配置，再执行扫描');
      return;
    }
    setScanning(force ? 'force' : 'incremental');
    try {
      const resp = await configApi.extensionAction<ScanResp>('local_library', 'scan', { force }, 120_000);
      const seq = typeof resp.request_seq === 'number' ? resp.request_seq : 0;
      const latest = await configApi.extensionAction<StatusResp>(
        'local_library', 'status', seq > 0 ? { request_seq: seq } : {},
      );
      setPolledStatus({ key: savedScanKey, data: latest });
      if (resp.queued) {
        const outcome = resolveScanRequestOutcome(seq, latest);
        if (outcome.done) {
          setPendingReq(null);
          if (outcome.status === 'error') {
            toast.error(`后台扫描失败：${outcome.error || '未知错误'}`);
          } else if (outcome.stats) {
            toast.success(
              `扫描完成：共 ${outcome.stats.works} 部作品（剧集 ${outcome.stats.tv_shows} / 电影 ${outcome.stats.movies}），耗时 ${outcome.stats.duration_ms} ms`,
            );
          }
        } else {
          setPendingReq({ key: savedScanKey, seq });
          toast.info(resp.message || '已提交给主进程执行扫描，界面会自动刷新进度');
        }
      } else if (resp.stats) {
        toast.success(`扫描完成：共 ${resp.stats.works} 部作品（剧集 ${resp.stats.tv_shows} / 电影 ${resp.stats.movies}），耗时 ${resp.stats.duration_ms} ms`);
      }
    } catch (e) {
      toast.error(errorMessage(e, '扫描失败'));
    } finally {
      setScanning(null);
    }
  };

  const stats = status?.stats ?? null;
  const scanDisabled = scanning !== null || isPending || !savedEnabled || !savedHasRoots || scanDirty;
  const scanDisabledReason = scanDirty
    ? '扫描目录或扫描选项有未保存修改，请先点击底部「保存并生效」后再扫描'
    : !savedEnabled
      ? '请先启用插件并保存配置'
      : !savedHasRoots
        ? '请先添加目录并保存配置'
        : isPending
          ? '后台扫描正在执行，请稍候'
          : undefined;

  return (
    <div className="space-y-6">
      {/* 1) 索引状态与立即扫描 */}
      <div className="rounded-lg border border-border/70 bg-background/60 p-3.5">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2 text-[13px] font-medium">
              <span>当前索引状态</span>
              {isPending ? (
                <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] text-amber-600 dark:text-amber-400">
                  后台扫描排队中
                </span>
              ) : null}
            </div>
            {!status && statusQuery.loading ? (
              <p className="text-xs leading-5 text-muted-foreground">正在读取索引状态…</p>
            ) : !status && statusQuery.error ? (
              <div className="flex flex-wrap items-center gap-2 text-xs leading-5 text-destructive">
                <span>读取索引状态失败：{statusQuery.error}</span>
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-6 px-2 text-xs"
                  onClick={() => {
                    setPolledStatus(null);
                    statusQuery.reload();
                  }}
                >
                  重试
                </Button>
              </div>
            ) : stats ? (
              <p className="text-xs leading-5 text-muted-foreground">
                共 <b className="font-semibold tabular-nums text-foreground">{stats.works}</b> 部作品（剧集{' '}
                <span className="tabular-nums">{stats.tv_shows}</span> · 电影{' '}
                <span className="tabular-nums">{stats.movies}</span> · 共{' '}
                <span className="tabular-nums">{stats.episodes}</span> 集），
                耗时 <span className="tabular-nums">{stats.duration_ms} ms</span>
                {status?.scanned_at ? (
                  <>
                    ，上次扫描{' '}
                    <span title={fullTime(status.scanned_at)}>{relativeTime(status.scanned_at)}</span>
                  </>
                ) : null}
              </p>
            ) : (
              <p className="text-xs leading-5 text-muted-foreground">
                尚未生成索引；配置目录并保存后，点击右侧「立即扫描」或等待后台自动增量扫描。
              </p>
            )}
            {scanDirty ? (
              <p className="text-xs leading-5 text-amber-600 dark:text-amber-400">
                扫描目录或选项已修改且尚未保存，请先点击底部「保存并生效」后再扫描；下方「检测」按钮仍可验证草稿目录。
              </p>
            ) : null}
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            <Button size="sm" variant="outline" className="bg-card" disabled={scanDisabled}
              title={scanDisabledReason}
              onClick={() => void handleScan(false)}>
              <RefreshCw className={cn('size-3.5', (scanning === 'incremental' || isPending) && 'animate-spin')} />
              立即扫描
            </Button>
            <Button size="sm" variant="outline" className="bg-card" disabled={scanDisabled}
              title={scanDisabledReason ?? '忽略目录缓存，重新全量解析所有目录'}
              onClick={() => void handleScan(true)}>
              <RotateCcw className={cn('size-3.5', scanning === 'force' && 'animate-spin')} />
              全量重建
            </Button>
          </div>
        </div>
        {status?.error ? (
          <p className="mt-2.5 flex items-start gap-1.5 rounded-md bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive">
            <XCircle className="mt-0.5 size-3.5 shrink-0" />
            <span>上次后台扫描出错：{status.error}</span>
          </p>
        ) : null}
        {stats?.warnings?.length ? (
          <ul className="mt-2.5 space-y-1 rounded-md bg-amber-500/10 px-2.5 py-2 text-xs text-amber-700 dark:text-amber-300">
            {stats.warnings.map((w, i) => (
              <li key={i} className="flex items-start gap-1.5">
                <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
                <span>{w}</span>
              </li>
            ))}
          </ul>
        ) : null}
      </div>

      {/* 2) 扫描目录列表 */}
      <div className="space-y-3">
        <EditorHeading
          title="本地影视库目录"
          description="支持 MoviePilot / Emby / Kodi 规范目录（视频文件、.strm 与 NFO）。Docker 部署请将宿主机目录以只读（:ro）挂载进容器，切勿指向网盘 FUSE 挂载点。"
          action={
            <Button size="sm" variant="outline" className="bg-card"
              onClick={() => {
                const newId = `root-${nextRowIdRef.current++}`;
                setRowIds((ids) => [...ids.slice(0, roots.length), newId]);
                setRoots((list) => [...list, { path: '', type: 'auto' }]);
              }}>
              <Plus className="size-3.5" />添加目录
            </Button>
          }
        />
        {roots.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border/80 px-4 py-5 text-center text-xs text-muted-foreground">
            还没有添加目录。点击「添加目录」填入容器内的只读路径（如 <code className="font-mono text-foreground">/media</code>）。
          </div>
        ) : (
          <div className="space-y-2.5">
            {roots.map((item, idx) => {
              const rowId = rowIdAt(idx);
              const entry = checks[rowId];
              const check = entry && entry.path === item.path.trim() ? entry.resp : undefined;
              const isChecking = rowId in checkingIds;
              return (
                <div key={rowId} className="space-y-1.5 rounded-lg border border-border/70 bg-card/60 p-2.5">
                  <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                    <Input
                      value={item.path}
                      placeholder="/media"
                      aria-label={`目录路径 ${idx + 1}`}
                      className="flex-1 font-mono text-xs"
                      onChange={(e) => {
                        const val = e.target.value;
                        checkSeqRef.current[rowId] = (checkSeqRef.current[rowId] ?? 0) + 1;
                        setRoots((list) => list.map((r, i) => (i === idx ? { ...r, path: val } : r)));
                        setChecks((prev) => {
                          if (!(rowId in prev)) return prev;
                          const next = { ...prev };
                          delete next[rowId];
                          return next;
                        });
                        setCheckingIds((prev) => {
                          if (!(rowId in prev)) return prev;
                          const next = { ...prev };
                          delete next[rowId];
                          return next;
                        });
                      }}
                    />
                    <div className="flex items-center gap-2">
                      <Select
                        value={item.type}
                        onValueChange={(val) =>
                          setRoots((list) => list.map((r, i) => (i === idx ? { ...r, type: val as RootType } : r)))
                        }
                        options={ROOT_TYPE_OPTIONS}
                        aria-label={`目录类型 ${idx + 1}`}
                        className="w-28 shrink-0"
                      />
                      <Button size="sm" variant="outline" className="shrink-0 bg-card"
                        disabled={isChecking}
                        onClick={() => void handleTestRoot(rowId, item.path)}>
                        <FolderSearch className="size-3.5" />检测
                      </Button>
                      <Button size="icon" variant="ghost" className="size-8 shrink-0 text-muted-foreground hover:text-destructive"
                        aria-label="删除目录"
                        onClick={() => {
                          checkSeqRef.current[rowId] = (checkSeqRef.current[rowId] ?? 0) + 1;
                          setRowIds((ids) => ids.filter((_, i) => i !== idx));
                          setRoots((list) => list.filter((_, i) => i !== idx));
                          setChecks((prev) => {
                            if (!(rowId in prev)) return prev;
                            const next = { ...prev };
                            delete next[rowId];
                            return next;
                          });
                          setCheckingIds((prev) => {
                            if (!(rowId in prev)) return prev;
                            const next = { ...prev };
                            delete next[rowId];
                            return next;
                          });
                        }}>
                        <Trash2 className="size-4" />
                      </Button>
                    </div>
                  </div>
                  {check ? (
                    <p className={cn(
                      'flex items-start gap-1.5 text-xs leading-5',
                      !check.ok ? 'text-destructive' : check.warning ? 'text-amber-600 dark:text-amber-400' : 'text-emerald-600 dark:text-emerald-400',
                    )}>
                      {!check.ok ? <XCircle className="mt-0.5 size-3.5 shrink-0" />
                        : check.warning ? <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
                          : <CheckCircle2 className="mt-0.5 size-3.5 shrink-0" />}
                      <span>{check.warning ? `${check.message}；${check.warning}` : check.message}</span>
                    </p>
                  ) : null}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* 3) 电影去重与洗版策略 */}
      <div className="space-y-3 border-t border-border/70 pt-5">
        <EditorHeading
          title="电影去重策略"
          description="当 Telegram 消息识别出的电影已存在于本地影视库时如何处理。"
        />
        <div role="radiogroup" aria-label="电影去重策略" className="grid gap-2 sm:grid-cols-2">
          {MOVIE_POLICIES.map((option) => {
            const active = moviePolicy === option.value;
            return (
              <button
                key={option.value} type="button" role="radio" aria-checked={active}
                onClick={() => setSection((s) => ({ ...s, movie_policy: option.value }))}
                className={cn(
                  'min-w-0 rounded-lg border bg-card p-3 text-left transition-colors focus-visible:outline-2 focus-visible:outline-ring',
                  active ? 'border-primary/60 ring-2 ring-primary/15' : 'border-border hover:border-primary/40',
                )}
              >
                <span className="flex items-center gap-2 text-[13px] font-medium">
                  <span className={cn('grid size-3.5 shrink-0 place-items-center rounded-full border', active ? 'border-primary' : 'border-muted-foreground/40')}>
                    {active ? <span className="size-1.5 rounded-full bg-primary" /> : null}
                  </span>
                  {option.label}
                </span>
                <span className="mt-1 block text-xs leading-5 text-muted-foreground">{option.description}</span>
              </button>
            );
          })}
        </div>
      </div>

      {/* 4) 剧集、展示与扫描选项 */}
      <div className="space-y-4 border-t border-border/70 pt-5">
        <EditorHeading
          title="扫描与联动选项"
          description="控制本地库参与剧集去重、订阅进度、媒体库展示与后台增量扫描频率。"
        />
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-card/60 px-3.5 py-2.5">
            <span className="min-w-0">
              <span className="block text-[13px] font-medium">剧集去重与订阅进度联动</span>
              <span className="block text-xs text-muted-foreground">已有集跳过、合集只转存缺失集、同步追剧进度</span>
            </span>
            <Switch
              checked={boolVal(section.dedup_episodes, true)}
              onCheckedChange={(v) => setSection((s) => ({ ...s, dedup_episodes: v }))}
            />
          </label>
          <label className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-card/60 px-3.5 py-2.5">
            <span className="min-w-0">
              <span className="block text-[13px] font-medium">剧集更高画质转人工洗版</span>
              <span className="block text-xs text-muted-foreground">本地仅有 1080p 而新消息为 2160p 时送收件箱确认</span>
            </span>
            <Switch
              checked={boolVal(section.upgrade_better_quality, false)}
              onCheckedChange={(v) => setSection((s) => ({ ...s, upgrade_better_quality: v }))}
            />
          </label>
          <label className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-card/60 px-3.5 py-2.5">
            <span className="min-w-0">
              <span className="block text-[13px] font-medium">合并展示到媒体库与 AI / MCP 问答</span>
              <span className="block text-xs text-muted-foreground">在「媒体库」页显示完整库存并支持来源筛选</span>
            </span>
            <Switch
              checked={boolVal(section.merge_into_library, true)}
              onCheckedChange={(v) => setSection((s) => ({ ...s, merge_into_library: v }))}
            />
          </label>
          <div className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-card/60 px-3.5 py-2.5">
            <span className="min-w-0">
              <span className="block text-[13px] font-medium">后台增量扫描间隔（分钟）</span>
              <span className="block text-xs text-muted-foreground">默认 15 分钟；填 0 表示仅手动与每日巡检前扫描</span>
            </span>
            <Input
              type="number" min={0} max={1440}
              value={interval === '' ? '' : String(interval)}
              aria-label="后台增量扫描间隔（分钟）"
              className="w-24 shrink-0 text-right tabular-nums"
              onChange={(e) => setSection((s) => ({ ...s, scan_interval_minutes: numberOrBlank(e.target.value) }))}
            />
          </div>
          <label className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-card/60 px-3.5 py-2.5">
            <span className="min-w-0">
              <span className="block text-[13px] font-medium">识别 .strm 文件</span>
              <span className="block text-xs text-muted-foreground">推荐开启，兼容 MoviePilot 等工具生成的 STRM 库</span>
            </span>
            <Switch
              checked={boolVal(section.include_strm, true)}
              onCheckedChange={(v) => setSection((s) => ({ ...s, include_strm: v }))}
            />
          </label>
          <label className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-card/60 px-3.5 py-2.5">
            <span className="min-w-0">
              <span className="block text-[13px] font-medium">识别实体视频文件与原盘</span>
              <span className="block text-xs text-muted-foreground">包含 mkv / mp4 / iso 与 BDMV 蓝光原盘目录</span>
            </span>
            <Switch
              checked={boolVal(section.include_video, true)}
              onCheckedChange={(v) => setSection((s) => ({ ...s, include_video: v }))}
            />
          </label>
        </div>
      </div>
    </div>
  );
}
