import {
  Activity, AlertTriangle, ArrowRight, Check, CheckCircle2, Clock3, Inbox, LibraryBig, Loader, RefreshCw, Send, X, XCircle,
} from 'lucide-react';
import { useState } from 'react';
import { useLiveReload } from '@/hooks/useLiveReload';
import { Link } from 'react-router-dom';
import { toast } from 'sonner';
import { dashboardApi } from '@/api/dashboard';
import { inboxApi, type IInboxResp } from '@/api/inbox';
import { taskApi } from '@/api/tasks';
import { RefreshError } from '@/components/app/ErrorState';
import { MediaCover } from '@/components/app/MediaCover';
import { MediaMeta } from '@/components/app/MediaMeta';
import { Page } from '@/components/app/Page';
import { Panel } from '@/components/app/Panel';
import { PosterCard } from '@/components/app/PosterCard';
import { StatCard } from '@/components/app/StatCard';
import { ToneBadge } from '@/components/app/StatusBadge';
import { TaskDetailSheet } from '@/components/TaskDetailSheet';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { useAsync } from '@/hooks/useAsync';
import { refreshDashboard, useDashboard } from '@/hooks/useDashboard';
import { episodeLabel, fullTime, relativeTime } from '@/lib/format';
import type { ChangeScope } from '@/lib/realtime';
import { connectionMeta, modeLabels, REALTIME_LABELS, TONE_CLASS } from '@/lib/status';
import { allows } from '@/lib/taskActions';
import type { IInboxItem, ITaskSummary } from '@/lib/types';
import { cn, errorMessage } from '@/lib/utils';
import { AiSuggestions } from './AiSuggestions';

/** 首页只显示几条待确认与最近入库；计数来自共用的运行状态。 */
const PENDING_ROWS = 4;

interface Lists {
  pending: IInboxResp;
  recent: ITaskSummary[];
}

const fetchLists = (): Promise<Lists> => Promise.all([
  inboxApi.list('pending_approval', PENDING_ROWS), taskApi.list({ state: 'done', limit: 5 }),
]).then(([pending, done]) => ({ pending, recent: done.items }));

function HealthRow({ label, status, detail }: { label: string; status: string; detail?: string }) {
  const meta = connectionMeta(status);
  return (
    <div className="flex items-center justify-between gap-3 py-2.5 text-sm first:pt-0 last:pb-0">
      <span className="min-w-0 truncate text-foreground/90">{label}</span>
      {/* 状态长短不一：用徽标右对齐，比裸露的圆点更整齐 */}
      <span title={detail} className="shrink-0">
        <ToneBadge tone={meta.tone}>{meta.label}</ToneBadge>
      </span>
    </div>
  );
}

function PendingRow({ item, busy, onOpen, onAct }: {
  item: IInboxItem; busy: boolean; onOpen: () => void; onAct: (action: 'approve' | 'reject') => void;
}) {
  return (
    <div className="flex items-center gap-3 py-3 first:pt-0 last:pb-0">
      <button type="button" onClick={onOpen} className="w-10 shrink-0" aria-label={`查看 ${item.title ?? '任务'}`}>
        <MediaCover title={item.title} posterPath={item.poster_path} mediaType={item.media_type} quality="w185" className="rounded-md" />
      </button>
      <button type="button" onClick={onOpen} className="min-w-0 flex-1 text-left">
        <div className="flex items-baseline gap-1.5">
          <span className="truncate text-sm font-medium hover:text-primary-ink">{item.title || '尚未识别片名'}</span>
          {item.year ? <span className="shrink-0 text-xs font-normal text-muted-foreground">{item.year}</span> : null}
        </div>
        <MediaMeta mediaType={item.media_type} season={item.season} episodes={item.episodes} pairs={item.episode_pairs} resolution={item.resolution}
          size={item.size} className="mt-0.5" />
        <div className="mt-0.5 truncate text-xs text-muted-foreground">{item.source} · {relativeTime(item.created_at)}</div>
      </button>
      <div className="flex shrink-0 items-center gap-2 sm:gap-1.5">
        {allows(item.actions, 'reject') ? (
          <Button size="icon" variant="outline" disabled={busy} onClick={() => onAct('reject')} aria-label="忽略" title="忽略"
            className="size-9 text-destructive-ink/85 not-disabled:hover:bg-destructive/10 not-disabled:hover:text-destructive-ink sm:size-8 sm:border-transparent sm:bg-transparent sm:shadow-none"><X /></Button>
        ) : null}
        {allows(item.actions, 'approve') ? (
          <Button size="sm" disabled={busy} onClick={() => onAct('approve')} aria-label="转存"><Check /><span className="max-sm:hidden">转存</span></Button>
        ) : null}
      </div>
    </div>
  );
}

const LIVE_SCOPES: ChangeScope[] = ['counts', 'tasks'];

export default function DashboardPage() {
  const { dashboard: d, error: statusError, mode } = useDashboard();
  const lists = useAsync(fetchLists, [], '读取待确认与最近入库失败');
  const { reload, mutate } = lists;
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [retrying, setRetrying] = useState(false);
  const [openId, setOpenId] = useState<string | null>(null);

  // 运行状态由 useDashboard 统一刷新；这里只跟随任务变化刷新两个列表
  useLiveReload(LIVE_SCOPES, reload);
  const refresh = () => { void refreshDashboard(); reload(); };

  const act = async (item: IInboxItem, action: 'approve' | 'reject') => {
    setBusy((prev) => new Set(prev).add(item.task_id));
    try {
      await taskApi.act(item.task_id, action);
      mutate((prev) => prev && { ...prev, pending: { ...prev.pending, items: prev.pending.items.filter((i) => i.task_id !== item.task_id) } });
      void refreshDashboard();
      toast.success(action === 'approve' ? `已转存「${item.title ?? '资源'}」` : '已忽略');
    } catch (err) {
      toast.error(errorMessage(err, '操作失败'));
    } finally {
      setBusy((prev) => { const next = new Set(prev); next.delete(item.task_id); return next; });
    }
  };

  const retryDeliveries = async () => {
    setRetrying(true);
    try {
      const { items } = await dashboardApi.failedDeliveries();
      let accepted = 0;
      for (const item of items) {
        try { await dashboardApi.retryDelivery(item.id); accepted += 1; } catch { /* 已被其他管理端重试 */ }
      }
      toast.success(`已重新发送 ${accepted} 条通知`);
      void refreshDashboard();
    } catch (err) {
      toast.error(errorMessage(err, '重试失败'));
    } finally {
      setRetrying(false);
    }
  };

  const snapshot = lists.data;
  const error = statusError || lists.error;
  const counts = d?.counts ?? {};
  const pendingCount = counts.pending_approval ?? 0;
  const manualCount = counts.need_manual ?? 0;
  const worker = d?.runtime.worker;
  const workerStatus = !worker ? 'not_configured' : worker.stale ? 'stale' : worker.status;
  const failedDeliveries = d?.deliveries.failed ?? 0;

  return (
    <Page
      title="总览"
      description={d ? `${modeLabels[d.mode] ?? '状态未知'} · 最近 24 小时收到 ${d.recent?.received_24h ?? 0} 条消息` : '运行状态与待办一览'}
      actions={
        <>
          <span className={cn('inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium',
            mode === 'live' ? TONE_CLASS.success.badge : TONE_CLASS.neutral.badge)}>
            <span className={cn('size-1.5 rounded-full', mode === 'live' ? 'animate-pulse bg-success' : 'bg-muted-foreground/60')} />
            {REALTIME_LABELS[mode]}
          </span>
          <Button variant="outline" size="sm" onClick={refresh}><RefreshCw />刷新</Button>
        </>
      }
    >
      {error ? <RefreshError error={error} onRetry={refresh} className="mb-5 rounded-xl py-3" /> : null}
      {d?.alerts?.map((alert) => (
        <div key={alert.key} role="alert" className="mb-5 flex items-start gap-3 rounded-xl border border-warning/35 bg-warning/8 px-4 py-3">
          <AlertTriangle className="mt-0.5 size-4 shrink-0 text-warning" />
          <div className="min-w-0 text-sm">
            <p className="font-medium text-foreground">{alert.text}</p>
            <p className="mt-0.5 text-xs text-muted-foreground" title={fullTime(alert.since)}>开始于 {relativeTime(alert.since)}</p>
          </div>
        </div>
      ))}

      {!d ? (
        <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-[118px] rounded-xl" />)}</div>
      ) : (
        <div className="grid grid-cols-2 gap-3 sm:gap-4 lg:grid-cols-4">
          <StatCard label="待审批" value={pendingCount + manualCount} icon={Clock3} tone="warning"
            to={pendingCount ? '/inbox' : manualCount ? '/inbox?tab=need_manual' : '/inbox'}
            highlight={pendingCount + manualCount > 0}
            hint={manualCount ? `待确认 ${pendingCount} · 待人工 ${manualCount}` : pendingCount ? '点击去审批' : '没有需要处理的资源'} />
          <StatCard label="进行中" value={d.active} icon={Loader} tone="primary" to="/tasks?group=active" hint="识别、排队、转存或整理" />
          <StatCard label="24 小时入库" value={d.recent?.done_24h ?? 0} icon={CheckCircle2} tone="success" to="/library"
            hint={`累计已入库 ${d.done}`} />
          <StatCard label="失败" value={d.failed} icon={XCircle} tone={d.failed > 0 ? 'danger' : 'neutral'} to="/tasks?group=failed"
            highlight={d.failed > 0}
            hint={d.failed ? '可在任务中查看并重试' : '没有失败的任务'} />
        </div>
      )}

      {/* 按行排：第一行「等你确认」与「AI 建议」等高，第二行「最近入库」与「运行状态」顶边对齐。
          手机上按 等你确认 → 最近入库 → AI 建议 → 运行状态 → 通知发送 排列 */}
      <div className="mt-5 grid gap-5 lg:grid-cols-3">
          <Panel
            className="min-w-0 lg:col-span-2 lg:row-start-1"
            title="等你确认"
            icon={Inbox}
            actions={pendingCount > 0 ? (
              <Link to="/inbox" className="flex items-center gap-1 text-xs font-medium text-primary-ink hover:underline">
                全部 {pendingCount} 条<ArrowRight className="size-3.5" />
              </Link>
            ) : null}
          >
            {!snapshot ? (
              <div className="space-y-3">{[0, 1, 2].map((i) => <Skeleton key={i} className="h-16" />)}</div>
            ) : snapshot.pending.items.length ? (
              <div className="divide-y divide-border/70">
                {snapshot.pending.items.map((item) => (
                  <PendingRow key={item.task_id} item={item} busy={busy.has(item.task_id)}
                    onOpen={() => setOpenId(item.task_id)} onAct={(action) => void act(item, action)} />
                ))}
              </div>
            ) : (
              <div className="flex items-center gap-3 py-2 text-sm text-muted-foreground">
                <span className="grid size-9 place-items-center rounded-full bg-success/10 text-success-ink"><Check className="size-4" /></span>
                全部处理完了，新资源需要确认时会出现在这里。
              </div>
            )}
          </Panel>

          <Panel
            className="min-w-0 lg:col-span-2 lg:row-start-2 lg:self-start"
            title="最近入库"
            icon={LibraryBig}
            actions={<Link to="/library" className="-my-2 flex items-center gap-1 py-2 text-xs font-medium text-primary-ink hover:underline">媒体库<ArrowRight className="size-3.5" /></Link>}
          >
            {!snapshot ? (
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 xl:grid-cols-5">
                {[0, 1, 2, 3, 4].map((i) => <Skeleton key={i} className={cn('aspect-[2/3]', i >= 4 && 'hidden xl:block')} />)}
              </div>
            ) : snapshot.recent.length ? (
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 xl:grid-cols-5">
                {snapshot.recent.map((item, index) => (
                  <PosterCard key={item.task_id} title={item.title ?? ''} posterPath={item.poster_path} mediaType={item.media_type}
                    rating={item.rating} quality="w342" done onOpen={() => setOpenId(item.task_id)}
                    subtitle={episodeLabel(item.season, item.episodes) || item.year || ''}
                    details={[item.resolution, item.size, relativeTime(item.updated_at)].filter(Boolean).join(' · ')}
                    className={cn(index >= 4 && 'hidden xl:block')} />
                ))}
              </div>
            ) : (
              <p className="py-2 text-sm text-muted-foreground">还没有入库的资源。</p>
            )}
          </Panel>

        <AiSuggestions className="min-w-0 lg:col-start-3 lg:row-start-1" />

        <div className="min-w-0 space-y-5 lg:col-start-3 lg:row-start-2 lg:self-start">

          <Panel title="运行状态" icon={Activity}>
            {!d ? <Skeleton className="h-48" /> : (
              <>
                <div className="divide-y divide-border/60">
                  <HealthRow label="后台 Worker" status={workerStatus}
                    detail={worker?.updated_at ? `最近心跳 ${fullTime(worker.updated_at)}` : undefined} />
                  {Object.entries(d.connections).map(([key, conn]) => (
                    <HealthRow key={key} label={conn.label} status={conn.status}
                      detail={conn.error ? `最近错误：${conn.error}` : conn.observed_at ? `更新于 ${fullTime(conn.observed_at)}` : undefined} />
                  ))}
                </div>
                {worker?.config_error ? (
                  <p className="mt-3 rounded-lg bg-destructive/8 px-3 py-2 text-xs text-destructive-ink">{worker.config_error}</p>
                ) : worker && worker.config_revision !== d.config_revision && !worker.stale ? (
                  <p className="mt-3 rounded-lg bg-info/10 px-3 py-2 text-xs text-info-ink">配置已保存，等待后台采用新版本…</p>
                ) : null}
              </>
            )}
          </Panel>

          <Panel title="通知发送" icon={Send}
            actions={failedDeliveries > 0 ? (
              <Button size="sm" variant="outline" disabled={retrying} onClick={() => void retryDeliveries()}>重发失败</Button>
            ) : null}
          >
            {!d ? <Skeleton className="h-16" /> : (
              <div className="grid grid-cols-3 gap-2 text-center">
                {[
                  { label: '待发送', value: (d.deliveries.pending ?? 0) + (d.deliveries.delivering ?? 0) },
                  { label: '已发送', value: d.deliveries.done ?? 0 },
                  { label: '失败', value: failedDeliveries, danger: true },
                ].map((x) => (
                  <div key={x.label} className="rounded-lg bg-muted/60 px-2 py-2.5">
                    <div className={cn('text-lg font-semibold tabular-nums', x.danger && x.value > 0 && 'text-destructive-ink')}>{x.value}</div>
                    <div className="text-xs text-muted-foreground">{x.label}</div>
                  </div>
                ))}
              </div>
            )}
            {failedDeliveries > 0 ? <ToneBadge tone="danger" className="mt-3">有通知发送失败，可能是控制 Bot 不可用</ToneBadge> : null}
          </Panel>
        </div>
      </div>

      <TaskDetailSheet taskId={openId} onClose={() => setOpenId(null)} onChanged={refresh}
        saveDirs={snapshot ? { dirs: snapshot.pending.save_dirs, paths: snapshot.pending.save_dir_paths } : undefined} />
    </Page>
  );
}
