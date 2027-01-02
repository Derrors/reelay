import { AlertTriangle, ArrowRight, Inbox, Plus, Sparkles } from 'lucide-react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { toast } from 'sonner';
import { inboxApi, type IInboxResp } from '@/api/inbox';
import { sourceApi, type ISourceInsight } from '@/api/sources';
import { subscriptionApi, type ISubscription } from '@/api/subscriptions';
import { taskApi } from '@/api/tasks';
import { RefreshError } from '@/components/app/ErrorState';
import { MediaCover } from '@/components/app/MediaCover';
import { TaskDetailSheet } from '@/components/TaskDetailSheet';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { useAsync } from '@/hooks/useAsync';
import { refreshDashboard, useDashboard } from '@/hooks/useDashboard';
import { useLiveReload } from '@/hooks/useLiveReload';
import { CONFLICT_DONE, type ConflictChoice } from '@/lib/conflict';
import { episodeLabel, fullTime, mediaTypeLabel, relativeTime } from '@/lib/format';
import { openManualSubmit } from '@/lib/manualSubmit';
import type { ChangeScope } from '@/lib/realtime';
import { ACTIVE_STATES } from '@/lib/status';
import { announceIgnoredWork, announceSubscription, confirmIgnoreWork } from '@/lib/subscriptions';
import { ACTION_DONE, ACTION_ENDPOINT, actionBody, allows, type PostedAction } from '@/lib/taskActions';
import { describeDeskTarget, focusSelectedQueueItem, resolveDeskShortcut } from '@/lib/shortcuts';
import type { IInboxItem, ITaskSummary } from '@/lib/types';
import { cn, errorMessage } from '@/lib/utils';
import { adviceKey, advicePending, markSubscribed, withoutTasks, type InboxData, type InboxTab } from '@/pages/InboxPage/inbox';
import { ReelBar } from './ReelBar';
import { EmptyScreeningStage, ScreeningStage, type FrameMotion } from './ScreeningStage';

interface DeskSnapshot extends InboxData {
  active: ITaskSummary[];
  recent: ITaskSummary[];
  subscriptions: ISubscription[];
  autoSources: ISourceInsight[];
}

// 检片台每类最多取多少条；超出时提示去批量审批页处理剩余。
const DESK_QUEUE_LIMIT = 50;

const fetchDesk = (): Promise<DeskSnapshot> => Promise.all([
  inboxApi.list('pending_approval', DESK_QUEUE_LIMIT),
  inboxApi.list('need_manual', DESK_QUEUE_LIMIT),
  taskApi.list({ state: ACTIVE_STATES.join(','), limit: 4 }).catch(() => ({ items: [] as ITaskSummary[] })),
  taskApi.list({ state: 'done', limit: 5 }).catch(() => ({ items: [] as ITaskSummary[] })),
  subscriptionApi.list().catch(() => null),
  sourceApi.insights().catch(() => null),
]).then(([pending_approval, need_manual, active, done, subs, insights]) => ({
  pending_approval,
  need_manual,
  active: active.items,
  recent: done.items,
  subscriptions: subs?.items ?? [],
  autoSources: insights?.sources.filter((s) => s.suggest_auto) ?? [],
}));

const LIVE_SCOPES: ChangeScope[] = ['counts', 'tasks'];

function matchSubscription(item: IInboxItem | null, subs: ISubscription[]): ISubscription | null {
  if (!item || !item.title || item.media_type === 'movie') return null;
  const key = item.title.trim().toLowerCase();
  return subs.find((s) => !s.finished && s.title.trim().toLowerCase() === key && (item.season == null || s.season === item.season)) ?? null;
}

/** 移动端横向片条紧凑按钮：一屏内同时露出待审片条切换与下方主操作。 */
function MobileQueueChip({ item, selected, onSelect }: { item: IInboxItem; selected: boolean; onSelect: () => void }) {
  const manual = item.state === 'need_manual';
  const ep = episodeLabel(item.season, item.episodes, item.episode_pairs) || mediaTypeLabel(item.media_type);
  return (
    <button
      type="button"
      data-queue-item
      onClick={onSelect}
      aria-current={selected ? 'true' : undefined}
      className={cn(
        'press relative flex w-44 shrink-0 items-center gap-2.5 rounded-md px-2.5 py-2 text-left transition-colors',
        selected
          ? 'bg-accent shadow-[inset_0_0_0_1px_var(--primary)]'
          : 'bg-card/70 hover:bg-accent/60',
      )}
    >
      <MediaCover
        title={item.title}
        posterPath={item.poster_path}
        mediaType={item.media_type}
        quality="w185"
        className="w-8 shrink-0 rounded-sm"
      />
      <div className="min-w-0 flex-1">
        <div className="truncate text-[13px] font-semibold text-foreground">{item.title || '尚未识别'}</div>
        <div className="mt-0.5 flex items-center justify-between gap-1 font-mono text-[11px]">
          <span className={cn('truncate font-semibold', manual ? 'text-destructive-ink' : 'text-primary-ink')}>{ep}</span>
          <span className="shrink-0 text-faint">{manual ? '人工' : `${Math.round(item.confidence * 100)}%`}</span>
        </div>
      </div>
    </button>
  );
}

/** 左侧片条队列的单行条目（桌面端）。 */
function QueueItem({ item, selected, onSelect }: { item: IInboxItem; selected: boolean; onSelect: () => void }) {
  const manual = item.state === 'need_manual';
  const ep = episodeLabel(item.season, item.episodes, item.episode_pairs) || mediaTypeLabel(item.media_type);
  const pct = Math.round(item.confidence * 100);
  const summaryLine = manual
    ? (item.explanation?.label ? `待人工 · ${item.explanation.label}` : (item.organize_error || item.error || '待人工决策'))
    : item.advice
      ? `${item.advice.label} · ${item.advice.text}`
      : (item.reason || '核对目录后可直接转存');

  const adviceColor = manual
    ? 'text-destructive-ink'
    : item.advice?.action === 'approve'
      ? 'text-success-ink'
      : 'text-primary-ink';

  return (
    <button
      type="button"
      data-queue-item
      onClick={onSelect}
      aria-current={selected ? 'true' : undefined}
      className={cn(
        'press relative grid w-full grid-cols-[44px_minmax(0,1fr)_auto] items-center gap-3 rounded-md px-3 py-2.5 text-left transition-colors',
        selected ? 'bg-accent' : 'hover:bg-accent/55',
      )}
    >
      <MediaCover
        title={item.title}
        posterPath={item.poster_path}
        mediaType={item.media_type}
        quality="w185"
        className="w-11 shrink-0 rounded-sm shadow-sm"
      />
      <div className="min-w-0">
        <div className="flex items-baseline gap-2">
          <span className="truncate text-[14px] font-semibold text-foreground">{item.title || '尚未识别片名'}</span>
          <span className={cn('shrink-0 font-mono text-xs font-semibold', manual ? 'text-destructive-ink' : 'text-primary-ink')}>
            {ep}
          </span>
        </div>
        <div className="mt-0.5 truncate text-xs text-muted-foreground">
          {[item.resolution, item.size, item.source].filter(Boolean).join(' · ') || '等待识别信息'}
        </div>
        <div className={cn('mt-1 truncate text-xs', adviceColor)}>{summaryLine}</div>
      </div>
      <div className="flex shrink-0 flex-col items-end gap-1.5 text-right">
        {manual ? (
          <span className="font-mono text-xs font-semibold text-destructive-ink">人工</span>
        ) : (
          <>
            <span className="font-mono text-xs font-semibold tabular-nums text-foreground">{pct}%</span>
            <span className="block h-[3px] w-9 overflow-hidden rounded-full bg-muted">
              <span
                className={cn('block h-full', item.confidence >= 0.8 ? 'bg-success' : 'bg-primary')}
                style={{ width: `${Math.max(pct, 8)}%` }}
              />
            </span>
          </>
        )}
        <span className="text-[11.5px] text-faint">{relativeTime(item.created_at)}</span>
      </div>
    </button>
  );
}

/** 方案 01 · 胶片检片台（Screening Desk）：桌面端一屏直审待确认与待人工资源，底部承接正在转存与最近入库。 */
export default function DashboardPage() {
  const { dashboard: d, error: dashError } = useDashboard();
  // 单飞：慢网络下 SSE/下拉刷新可能在一次 fetchDesk（内含 6 个请求）在途时再次触发；
  // 并发调用共享同一个 Promise，并在结算后若期间又被请求过则补一次，避免叠加请求波次或漏掉最新变化。
  const deskFlightRef = useRef<Promise<DeskSnapshot> | null>(null);
  const deskQueuedRef = useRef(false);
  const reloadDeskRef = useRef<() => void>(() => {});
  const loadDesk = useCallback(() => {
    if (deskFlightRef.current) {
      deskQueuedRef.current = true;
      return deskFlightRef.current;
    }
    const flight = fetchDesk().finally(() => {
      deskFlightRef.current = null;
      if (deskQueuedRef.current) {
        deskQueuedRef.current = false;
        reloadDeskRef.current();
      }
    });
    deskFlightRef.current = flight;
    return flight;
  }, []);
  const desk = useAsync(loadDesk, [], '读取检片台数据失败');
  const { reload, mutate } = desk;
  useEffect(() => { reloadDeskRef.current = reload; }, [reload]);
  const [pickedTab, setPickedTab] = useState<InboxTab | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [frameMotion, setFrameMotion] = useState<FrameMotion>('idle');
  const [recentlyQueuedId, setRecentlyQueuedId] = useState<string | null>(null);
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [enablingSource, setEnablingSource] = useState(false);
  const [openId, setOpenId] = useState<string | null>(null);
  // 检片台手选保存目录提升到父层：键盘 Enter 与舞台按钮必须用同一份选择，避免 Enter 静默落自动目录。
  const [deskDir, setDeskDir] = useState('');
  const [dirTaskId, setDirTaskId] = useState<string | null>(null);
  const queueListRef = useRef<HTMLDivElement>(null);
  const [rail, setRail] = useState<{ y: number; h: number } | null>(null);
  const [railAnimate, setRailAnimate] = useState(false);
  const dockTimerRef = useRef<number | null>(null);
  // SSE 在批量入库时约每 1.5s 广播一次 tasks 变化；把实时触发的整台取数做 trailing 合并，
  // 避免每次都并发 6 个请求。手动操作后的 refresh() 仍走立即 reload，不受此防抖影响。
  const deskReloadTimerRef = useRef<number | null>(null);

  useEffect(() => () => {
    if (dockTimerRef.current !== null) window.clearTimeout(dockTimerRef.current);
    if (deskReloadTimerRef.current !== null) window.clearTimeout(deskReloadTimerRef.current);
    deskQueuedRef.current = false;
    deskFlightRef.current = null;
  }, []);

  const refresh = useCallback(() => {
    // 手动刷新时取消尚未触发的防抖补刷，避免刷新后又被残留 timer 再取一次。
    if (deskReloadTimerRef.current !== null) {
      window.clearTimeout(deskReloadTimerRef.current);
      deskReloadTimerRef.current = null;
    }
    void refreshDashboard();
    reload();
  }, [reload]);
  const scheduleDeskReload = useCallback(() => {
    if (deskReloadTimerRef.current !== null) window.clearTimeout(deskReloadTimerRef.current);
    deskReloadTimerRef.current = window.setTimeout(() => {
      deskReloadTimerRef.current = null;
      reload();
    }, 350);
  }, [reload]);
  useLiveReload(LIVE_SCOPES, scheduleDeskReload);

  const data = desk.data;
  const pendingItems = useMemo(() => data?.pending_approval.items ?? [], [data]);
  const manualItems = useMemo(() => data?.need_manual.items ?? [], [data]);
  // 未手动切换页签且待确认为空、待人工有条目时，直接落到待人工队列
  const tab: InboxTab = pickedTab ?? (pendingItems.length === 0 && manualItems.length > 0 ? 'need_manual' : 'pending_approval');

  // 后台异步补全 AI 润色建议理由（不影响规则理由立即呈现）
  const phrased = useRef(new Set<string>());
  useEffect(() => {
    const ask = advicePending(pendingItems, phrased.current, 15);
    if (!ask.length) return;
    ask.forEach((i) => phrased.current.add(adviceKey(i)));
    inboxApi.advice(ask.map((i) => i.task_id)).then(({ items }) => {
      if (!Object.keys(items).length) return;
      mutate((prev) => prev && {
        ...prev,
        pending_approval: {
          ...prev.pending_approval,
          items: prev.pending_approval.items.map((i) => (items[i.task_id] ? { ...i, advice: items[i.task_id] } : i)),
        },
      });
    }).catch(() => undefined);
  }, [pendingItems, mutate]);

  const queueItems = tab === 'pending_approval' ? pendingItems : manualItems;
  // 检片台每类最多取 50 条；总数来自 dashboard counts，超出时提示去批量审批页处理剩余。
  const queueTotal = tab === 'pending_approval' ? d?.counts?.pending_approval : d?.counts?.need_manual;
  // 必须总数本身超过单页上限才提示：否则乐观移除让 queueItems 暂降、counts 滞后时会误闪黄条。
  const queueTruncated = typeof queueTotal === 'number'
    && queueTotal > DESK_QUEUE_LIMIT && queueTotal > queueItems.length;
  const selectedIndex = useMemo(() => {
    if (!queueItems.length) return -1;
    const found = selectedId ? queueItems.findIndex((i) => i.task_id === selectedId) : -1;
    return found >= 0 ? found : 0;
  }, [queueItems, selectedId]);
  const currentItem = selectedIndex >= 0 ? queueItems[selectedIndex] : null;
  const matchedSub = useMemo(() => matchSubscription(currentItem, data?.subscriptions ?? []), [currentItem, data]);

  // 切换条目时把上一条手选的目录清空：渲染期同步（React 推荐的“按 key 重置 state”写法），
  // 在提交前完成，避免新条目短暂沿用旧目录，也不需要额外 effect。
  const currentTaskId = currentItem?.task_id ?? null;
  if (dirTaskId !== currentTaskId) {
    setDirTaskId(currentTaskId);
    setDeskDir('');
  }

  // 桌面左侧队列的 35mm 片门滑块：跟踪当前选中条目的位置与高度，J/K 切换时平滑滑移并自动滚动可见
  useLayoutEffect(() => {
    const el = queueListRef.current;
    if (!el || selectedIndex < 0) { setRail(null); return undefined; }
    const place = () => {
      const btn = el.querySelector<HTMLElement>('[aria-current="true"]');
      if (!btn) { setRail(null); return; }
      setRail({ y: btn.offsetTop + 8, h: Math.max(16, btn.offsetHeight - 16) });
    };
    place();
    const activeBtn = el.querySelector<HTMLElement>('[aria-current="true"]');
    activeBtn?.scrollIntoView({ block: 'nearest' });
    const observer = new ResizeObserver(place);
    observer.observe(el);
    return () => observer.disconnect();
  }, [selectedIndex, tab, queueItems.length]);

  useLayoutEffect(() => {
    if (rail && !railAnimate) {
      const frame = requestAnimationFrame(() => setRailAnimate(true));
      return () => cancelAnimationFrame(frame);
    }
    return undefined;
  }, [rail, railAnimate]);

  const selectQueueIndex = useCallback((nextIndex: number) => {
    const target = queueItems[nextIndex];
    if (!target || nextIndex === selectedIndex) return;
    setFrameMotion(nextIndex > selectedIndex ? 'next' : 'prev');
    setSelectedId(target.task_id);
  }, [queueItems, selectedIndex]);

  const markBusy = useCallback((id: string, on: boolean) => setBusy((prev) => {
    const next = new Set(prev);
    if (on) next.add(id); else next.delete(id);
    return next;
  }), []);

  const act = useCallback(async (
    item: IInboxItem,
    action: PostedAction,
    options: { dir?: string; conflict?: ConflictChoice } = {},
  ) => {
    markBusy(item.task_id, true);
    try {
      await taskApi.act(item.task_id, ACTION_ENDPOINT[action], actionBody(action, options));
      // 顺延焦点到相邻下一条（若为最后一条则回退上一条），避免跳回已跳过的问题条目引发误操作
      const currentIdx = queueItems.findIndex((i) => i.task_id === item.task_id);
      const nextFocus = currentIdx >= 0 ? (queueItems[currentIdx + 1] ?? queueItems[currentIdx - 1] ?? null) : null;
      const entersRelay = action === 'approve' || action === 'reorganize' || action === 'accept_partial' || action === 'reconcile';
      setFrameMotion(entersRelay ? 'approve' : 'next');
      setSelectedId(nextFocus?.task_id ?? null);
      mutate((prev) => {
        if (!prev) return prev;
        const nextInbox = withoutTasks(prev, [item.task_id]);
        if (!entersRelay) return { ...prev, ...nextInbox };
        const optimisticActive: ITaskSummary = {
          task_id: item.task_id,
          state: action === 'reorganize' ? 'organizing' : 'queued',
          source: item.source,
          msg_id: null,
          title: item.title,
          error: null,
          retries: 0,
          created_at: item.created_at,
          updated_at: Date.now() / 1000,
          media_type: item.media_type,
          year: item.year,
          season: item.season,
          episodes: item.episodes,
          episode_pairs: item.episode_pairs,
          resolution: item.resolution,
          size: item.size,
          poster_path: item.poster_path,
          backdrop_path: item.backdrop_path,
          rating: item.rating,
          save_dir_alias: options.dir || item.save_dir_alias || item.auto_dir?.split('/')[0] || null,
        };
        const restActive = prev.active.filter((t) => t.task_id !== item.task_id);
        return { ...prev, ...nextInbox, active: [optimisticActive, ...restActive] };
      });
      if (entersRelay) {
        setRecentlyQueuedId(item.task_id);
        if (dockTimerRef.current !== null) window.clearTimeout(dockTimerRef.current);
        dockTimerRef.current = window.setTimeout(() => setRecentlyQueuedId(null), 1500);
      }
      void refreshDashboard();
      toast.success(
        options.conflict
          ? CONFLICT_DONE[options.conflict]
          : action === 'approve'
            ? `已加入转存队列「${item.title ?? '资源'}」`
            : ACTION_DONE[action],
      );
    } catch (err) {
      toast.error(errorMessage(err, '操作失败'));
    } finally {
      markBusy(item.task_id, false);
    }
  }, [markBusy, mutate, queueItems]);

  const subscribe = async (item: IInboxItem) => {
    markBusy(item.task_id, true);
    try {
      const { subscription, pending: same } = await subscriptionApi.addFromTask(item.task_id);
      mutate((prev) => prev && { ...prev, ...markSubscribed(prev, same) });
      void refreshDashboard();
      announceSubscription(subscription, same, (ids) => {
        mutate((prev) => prev && { ...prev, ...withoutTasks(prev, ids) });
        reload();
      });
    } catch (err) {
      toast.error(errorMessage(err, '订阅失败'));
    } finally {
      markBusy(item.task_id, false);
    }
  };

  const ignoreWork = async (item: IInboxItem) => {
    if (!(await confirmIgnoreWork(item.title))) return;
    markBusy(item.task_id, true);
    try {
      const { work, rejected } = await subscriptionApi.ignoreWorkFromTask(item.task_id);
      const removed = new Set(rejected.length ? rejected : [item.task_id]);
      const currentIdx = queueItems.findIndex((i) => i.task_id === item.task_id);
      const remaining = queueItems.filter((i) => !removed.has(i.task_id));
      const nextAfter = currentIdx >= 0
        ? queueItems.slice(currentIdx + 1).find((i) => !removed.has(i.task_id))
        : undefined;
      const nextFocus = nextAfter ?? remaining[remaining.length - 1] ?? null;
      setFrameMotion('next');
      setSelectedId(nextFocus?.task_id ?? null);
      mutate((prev) => prev && { ...prev, ...withoutTasks(prev, [...removed]) });
      void refreshDashboard();
      reload();
      announceIgnoredWork(work, rejected, item.task_id);
    } catch (err) {
      toast.error(errorMessage(err, '操作失败'));
    } finally {
      markBusy(item.task_id, false);
    }
  };

  const enableAutoSource = async (source: ISourceInsight) => {
    setEnablingSource(true);
    try {
      await sourceApi.enableAuto(source.source);
      toast.success(`「${source.source}」已开启 AI 自动放行；存疑条目仍会交给你确认`);
      reload();
    } catch (err) {
      toast.error(errorMessage(err, '保存失败'));
    } finally {
      setEnablingSource(false);
    }
  };

  // 键盘直审快捷键：J / ↓ 下一条、K / ↑ 上一条、Enter 直接转存当前待确认条目（携带手选目录）。
  // 判定逻辑抽到 lib/shortcuts.ts 纯函数并单测；这里只负责把 DOM 事件归一化并执行动作。
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (!currentItem) return;
      const targetInfo = describeDeskTarget(e.target);
      const hasDialogOpen = openId !== null
        || Boolean(document.querySelector('[role="dialog"], [role="alertdialog"]'));
      const action = resolveDeskShortcut({
        key: e.key,
        metaKey: e.metaKey,
        ctrlKey: e.ctrlKey,
        altKey: e.altKey,
        isComposing: e.isComposing,
        target: targetInfo,
        hasDialogOpen,
        queueLength: queueItems.length,
        selectedIndex,
        busy: busy.has(currentItem.task_id),
        canApprove: allows(currentItem.actions, 'approve'),
        tab,
      });
      if (action.type === 'none') return;
      e.preventDefault();
      if (action.type === 'select') {
        const focusWasQueue = targetInfo?.queueItem ?? false;
        selectQueueIndex(action.index);
        // 鼠标点选后焦点留在旧条目上：键盘切换后把焦点同步到新选中项，避免随后 Enter 触发旧按钮的原生点击。
        if (focusWasQueue) {
          requestAnimationFrame(() => focusSelectedQueueItem(document.activeElement));
        }
      } else if (action.type === 'approve') {
        void act(currentItem, 'approve', deskDir ? { dir: deskDir } : undefined);
      } else if (action.type === 'open_detail') {
        setOpenId(currentItem.task_id);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [queueItems, selectedIndex, currentItem, tab, busy, openId, act, selectQueueIndex, deskDir]);

  const error = dashError || desk.error;
  const saveDirs: IInboxResp | undefined = data?.pending_approval;
  const topAutoSource = data?.autoSources[0] ?? null;

  return (
    <div className="flex min-h-[calc(100vh-3.5rem)] flex-col pb-[calc(5.25rem+env(safe-area-inset-bottom))] lg:h-[calc(100vh-3.5rem)] lg:min-h-[680px] lg:overflow-hidden lg:pb-0">
      {/* 系统告警与刷新错误条（仅异常时出现） */}
      {error ? (
        <div className="border-b border-border px-5 py-2 lg:px-7">
          <RefreshError error={error} onRetry={refresh} className="rounded-md py-2" />
        </div>
      ) : null}
      {d?.alerts?.map((alert) => (
        <div key={alert.key} role="alert" className="flex items-center gap-3 border-b border-warning/30 bg-warning/10 px-5 py-2.5 text-xs lg:px-7">
          <AlertTriangle className="size-4 shrink-0 text-warning-ink" />
          <span className="min-w-0 flex-1 font-medium text-foreground">{alert.text}</span>
          <span className="shrink-0 font-mono text-faint" title={fullTime(alert.since)}>始于 {relativeTime(alert.since)}</span>
        </div>
      ))}

      {/* 中部主工作区：左片条队列（36%）+ 右大画幅检片舞台（64%） */}
      <div className="grid min-h-0 flex-1 grid-cols-1 lg:grid-cols-[minmax(360px,452px)_minmax(0,1fr)]">
        {/* 左栏：待审胶片队列 */}
        <aside className="flex min-h-0 min-w-0 flex-col border-b border-border bg-secondary/75 lg:border-b-0 lg:border-r">
          <div className="flex items-center justify-between gap-2 border-b border-border/75 px-5 py-3.5">
            <div role="tablist" aria-label="检片队列" className="flex items-baseline gap-5">
              <button
                type="button"
                role="tab"
                aria-selected={tab === 'pending_approval'}
                onClick={() => { setPickedTab('pending_approval'); setSelectedId(null); setFrameMotion('idle'); }}
                className={cn(
                  'inline-flex items-baseline gap-1.5 text-sm font-semibold transition-colors',
                  tab === 'pending_approval' ? 'text-foreground' : 'text-faint hover:text-foreground',
                )}
              >
                <span>待确认</span>
                <span className="font-mono text-xs text-primary-ink tabular-nums">
                  {String(pendingItems.length).padStart(2, '0')}
                </span>
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={tab === 'need_manual'}
                onClick={() => { setPickedTab('need_manual'); setSelectedId(null); setFrameMotion('idle'); }}
                className={cn(
                  'inline-flex items-baseline gap-1.5 text-sm font-semibold transition-colors',
                  tab === 'need_manual' ? 'text-foreground' : 'text-faint hover:text-foreground',
                )}
              >
                <span>待人工</span>
                <span className={cn(
                  'font-mono text-xs tabular-nums',
                  manualItems.length > 0 ? 'text-destructive-ink' : 'text-faint',
                )}>
                  {String(manualItems.length).padStart(2, '0')}
                </span>
              </button>
            </div>
            <div className="flex items-center gap-2">
              <span className="hidden font-mono text-[11.5px] text-faint 2xl:inline">
                {tab === 'need_manual' ? 'J / K 切换 · Enter 核验' : 'J / K 切换 · Enter 转存'}
              </span>
              <Button
                variant="outline"
                size="sm"
                className="h-7 px-2.5 text-xs"
                onClick={() => openManualSubmit({ dirs: saveDirs?.save_dirs, onSubmitted: reload })}
              >
                <Plus className="size-3.5" />手动投递
              </Button>
            </div>
          </div>

          <div className="flex-1 overflow-y-auto px-3 py-2.5">
            {!data ? (
              <div className="space-y-2 p-2">
                {[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-[82px] rounded-md" />)}
              </div>
            ) : queueItems.length > 0 ? (
              <>
                {queueTruncated ? (
                  <Link
                    to="/inbox"
                    className="mb-1.5 flex items-center justify-between gap-2 rounded-md bg-warning/10 px-2.5 py-1.5 text-[11.5px] text-warning-ink hover:bg-warning/15"
                  >
                    <span>检片台仅显示前 {queueItems.length} 条，共 {queueTotal} 条</span>
                    <span className="shrink-0 font-semibold">去批量审批 →</span>
                  </Link>
                ) : null}
                <div className="flex gap-2 overflow-x-auto pb-0.5 lg:hidden">
                  {queueItems.map((item, idx) => (
                    <MobileQueueChip
                      key={item.task_id}
                      item={item}
                      selected={currentItem?.task_id === item.task_id}
                      onSelect={() => selectQueueIndex(idx)}
                    />
                  ))}
                </div>
                <div ref={queueListRef} className="relative hidden space-y-1 lg:block">
                  {rail ? (
                    <span
                      aria-hidden
                      className={cn(
                        'pointer-events-none absolute left-0 top-0 z-10 w-[3px] rounded-r-sm',
                        tab === 'need_manual'
                          ? 'bg-destructive shadow-[0_0_10px_color-mix(in_srgb,var(--destructive)_55%,transparent)]'
                          : 'bg-primary shadow-[0_0_10px_color-mix(in_srgb,var(--primary)_55%,transparent)]',
                        railAnimate && 'transition-[transform,height,background-color] duration-220 ease-(--ease-out-strong)',
                      )}
                      style={{ transform: `translateY(${rail.y}px)`, height: rail.h }}
                    />
                  ) : null}
                  {queueItems.map((item, idx) => (
                    <QueueItem
                      key={item.task_id}
                      item={item}
                      selected={currentItem?.task_id === item.task_id}
                      onSelect={() => selectQueueIndex(idx)}
                    />
                  ))}
                </div>
              </>
            ) : (
              <div className="flex flex-col items-center justify-center px-6 py-10 text-center text-xs text-muted-foreground">
                <Inbox className="mb-2.5 size-6 text-faint" />
                <p className="font-medium text-foreground">
                  {tab === 'pending_approval' ? '没有待确认的资源' : '没有需要人工处理的任务'}
                </p>
                <p className="mt-1 leading-5 text-faint">
                  {tab === 'pending_approval'
                    ? (manualItems.length > 0 ? `有 ${manualItems.length} 条待人工任务，可切换到上方「待人工」处理。` : '新资源需要确认时会实时出现在这里。')
                    : '转存异常或整理冲突的任务会集中到这里。'}
                </p>
              </div>
            )}
          </div>

          {/* 队列底部：AI 来源自动放行建议或批量审批入口（桌面端常驻，移动端放入更紧凑的一行） */}
          <div className="hidden items-center justify-between gap-2 border-t border-border/75 bg-background/45 px-5 py-3 text-xs lg:flex">
            {topAutoSource ? (
              <>
                <span className="inline-flex min-w-0 items-center gap-1.5 truncate text-muted-foreground">
                  <Sparkles className="size-3.5 shrink-0 text-primary-ink" />
                  <span className="truncate">AI 建议：{(topAutoSource.bots ?? [topAutoSource.source]).join('、')} 可自动放行</span>
                </span>
                <button
                  type="button"
                  disabled={enablingSource}
                  onClick={() => void enableAutoSource(topAutoSource)}
                  className="shrink-0 font-semibold text-primary-ink hover:underline disabled:opacity-50"
                >
                  开启自动 →
                </button>
              </>
            ) : (
              <>
                <span className="truncate font-mono text-faint">共 {pendingItems.length + manualItems.length} 条待处理</span>
                <Link to="/inbox" className="inline-flex shrink-0 items-center gap-1 font-semibold text-primary-ink hover:underline">
                  批量审批<ArrowRight className="size-3" />
                </Link>
              </>
            )}
          </div>
        </aside>

        {/* 右栏：全幅检片舞台 */}
        {!data ? (
          <div className="space-y-4 p-8">
            <Skeleton className="h-6 w-72" />
            <div className="grid gap-6 sm:grid-cols-[184px_1fr]">
              <Skeleton className="aspect-[2/3] w-44 rounded-md" />
              <div className="space-y-3">
                <Skeleton className="h-9 w-64" />
                <Skeleton className="h-10 w-full" />
                <Skeleton className="h-24 w-full" />
              </div>
            </div>
          </div>
        ) : currentItem ? (
          <ScreeningStage
            key={currentItem.task_id}
            item={currentItem}
            index={selectedIndex}
            total={queueItems.length}
            dirs={saveDirs?.save_dirs ?? []}
            dirPaths={saveDirs?.save_dir_paths ?? {}}
            dir={deskDir}
            onDirChange={setDeskDir}
            subscription={matchedSub}
            busy={busy.has(currentItem.task_id)}
            motion={frameMotion}
            onOpenDetail={() => setOpenId(currentItem.task_id)}
            onAct={(action, opts) => void act(currentItem, action, opts)}
            onSubscribe={() => void subscribe(currentItem)}
            onIgnoreWork={() => void ignoreWork(currentItem)}
          />
        ) : (
          <EmptyScreeningStage dashboard={d} />
        )}
      </div>

      {/* 底部 35mm 胶片接力轨：正在转存 + 最近入库 */}
      <ReelBar
        dashboard={d}
        active={data?.active ?? []}
        recent={data?.recent ?? []}
        recentlyQueuedId={recentlyQueuedId}
        onOpenTask={(id) => setOpenId(id)}
      />

      <TaskDetailSheet
        taskId={openId}
        onClose={() => setOpenId(null)}
        onChanged={refresh}
        saveDirs={saveDirs ? { dirs: saveDirs.save_dirs, paths: saveDirs.save_dir_paths } : undefined}
      />
    </div>
  );
}
