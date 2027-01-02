import { ArrowLeft, CheckCheck, Inbox, Plus, ScanSearch, Search, Sparkles, Wand2, X } from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { useLiveReload } from '@/hooks/useLiveReload';
import { toast } from 'sonner';
import { inboxApi } from '@/api/inbox';
import { subscriptionApi } from '@/api/subscriptions';
import { taskApi } from '@/api/tasks';
import { EmptyState } from '@/components/app/EmptyState';
import { ErrorState, RefreshError } from '@/components/app/ErrorState';
import { Page } from '@/components/app/Page';
import { Segmented, SegmentCount } from '@/components/app/Segmented';
import { Select } from '@/components/app/Select';
import { TaskDetailSheet } from '@/components/TaskDetailSheet';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { useAsync } from '@/hooks/useAsync';
import { refreshDashboard } from '@/hooks/useDashboard';
import { CONFLICT_DONE } from '@/lib/conflict';
import { openManualSubmit } from '@/lib/manualSubmit';
import type { ChangeScope } from '@/lib/realtime';
import { announceIgnoredWork, announceSubscription, confirmIgnoreWork } from '@/lib/subscriptions';
import { ACTION_DONE, ACTION_ENDPOINT, actionBody, allows, type ActionOptions, type PostedAction } from '@/lib/taskActions';
import type { IInboxItem } from '@/lib/types';
import { cn, errorMessage } from '@/lib/utils';
import {
  adviceBatches, adviceKey, advicePending, batchableIds, batchDoneMessage, markSubscribed, visibleItems, withoutTasks,
  type InboxBatchAction, type InboxData, type InboxSort, type InboxTab,
} from './inbox';
import { InboxCard } from './InboxCard';

const SORTS: Array<{ value: InboxSort; label: string }> = [
  { value: 'newest', label: '最新在前' },
  { value: 'oldest', label: '最早在前' },
  { value: 'confidence', label: '置信度低的在前' },
];

const fetchInbox = (): Promise<InboxData> => Promise.all([inboxApi.list('pending_approval'), inboxApi.list('need_manual')])
  .then(([pending_approval, need_manual]) => ({ pending_approval, need_manual }));

const LIVE_SCOPES: ChangeScope[] = ['counts', 'tasks'];

interface InboxBatchBarProps {
  allSelected: boolean;
  chosenCount: number;
  totalCount: number;
  working: boolean;
  dirs: string[];
  batchDir: string;
  canReparse: boolean;
  reparseCount: number;
  hasAdvice: boolean;
  onToggleAll: () => void;
  onBatchDirChange: (dir: string) => void;
  onReparse: () => void;
  onFollowAdvice: () => void;
  onReject: () => void;
  onApprove: () => void;
}

/** 批量待审批吸顶操作条：全选、统一目录、批量重新识别、按建议处理、批量忽略与批量转存。 */
export function InboxBatchBar({
  allSelected, chosenCount, totalCount, working, dirs, batchDir, canReparse, reparseCount, hasAdvice,
  onToggleAll, onBatchDirChange, onReparse, onFollowAdvice, onReject, onApprove,
}: InboxBatchBarProps) {
  return (
    <div className={cn(
      'sticky top-[calc(3.5rem+env(safe-area-inset-top))] z-20 mb-4 flex flex-wrap items-center gap-2 rounded-lg bg-popover px-3.5 py-2.5 ring-1 shadow-raised lg:top-[4.25rem]',
      chosenCount > 0 ? 'ring-primary/50' : 'ring-line-strong',
    )}>
      <label className="flex min-h-9 cursor-pointer items-center gap-2 px-1 text-sm sm:min-h-0">
        <input type="checkbox" checked={allSelected} className="size-4 rounded-sm accent-primary"
          onChange={onToggleAll} />
        {chosenCount ? (
          <span className="font-mono text-xs text-foreground">
            已选 <b className="font-semibold text-primary-ink tabular-nums">{chosenCount}</b>
            <span className="max-sm:hidden"> / {totalCount} 条</span>
          </span>
        ) : (
          <span className="text-xs text-muted-foreground">
            全选<span className="max-sm:hidden">本页（{totalCount} 条）</span>
          </span>
        )}
      </label>
      <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
        {dirs.length > 1 ? (
          <Select value={batchDir} onValueChange={onBatchDirChange} disabled={!chosenCount || working}
            placeholder="各自按分类存放" aria-label="批量保存目录"
            options={dirs.map((d) => ({ value: d, label: `改存到「${d}」` }))} className="hidden w-40 font-mono text-xs md:block" />
        ) : null}
        {canReparse ? (
          <Button size="sm" variant="outline" disabled={!reparseCount || working} onClick={onReparse}
            title="清空所选条目的识别结果并重新解析原始消息">
            <ScanSearch /><span>重新识别</span>
          </Button>
        ) : null}
        {hasAdvice ? (
          <Button size="sm" variant="outline" disabled={!chosenCount || working} onClick={onFollowAdvice}
            title="所选条目按各自的建议批准或忽略；需要你看一下的保留">
            <Wand2 /><span>按建议<span className="max-sm:hidden">处理</span></span>
          </Button>
        ) : null}
        <Button size="sm" variant="outline" disabled={!chosenCount || working} onClick={onReject}
          className="text-destructive-ink not-disabled:hover:bg-destructive/12 not-disabled:hover:text-destructive-ink">
          <X /><span>忽略<span className="max-sm:hidden">所选</span></span>
        </Button>
        <Button size="sm" disabled={!chosenCount || working} onClick={onApprove}>
          <CheckCheck /><span>转存<span className="max-sm:hidden">所选</span></span>
        </Button>
      </div>
    </div>
  );
}

export default function InboxPage() {
  const [params, setParams] = useSearchParams();
  const tab: InboxTab = params.get('tab') === 'need_manual' ? 'need_manual' : 'pending_approval';
  const setTab = (next: InboxTab) => setParams(next === 'pending_approval' ? {} : { tab: next }, { replace: true });
  const inbox = useAsync(fetchInbox, [], '读取待审批列表失败');
  const { reload, mutate } = inbox;
  const [query, setQuery] = useState('');
  const [sort, setSort] = useState<InboxSort>('newest');
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [batchDir, setBatchDir] = useState('');
  const [openId, setOpenId] = useState<string | null>(null);

  useLiveReload(LIVE_SCOPES, reload);

  const data = inbox.data;
  const pending = useMemo(() => data?.pending_approval.items ?? [], [data]);
  // 从「更多」菜单、检片台或统计页进入 /inbox 时若未指定 tab、待确认为空而待人工有任务，自动落到待人工页签
  const autoChecked = useRef(false);
  useEffect(() => {
    if (!data || autoChecked.current) return;
    autoChecked.current = true;
    if (!params.get('tab') && data.pending_approval.items.length === 0 && data.need_manual.items.length > 0) {
      setParams({ tab: 'need_manual' }, { replace: true });
    }
  }, [data, params, setParams]);

  // 规则理由先显示，再请求 AI 按同样的事实措辞（服务端按事实缓存；事实变化时理由也会变，再请求一次）。
  const phrased = useRef(new Set<string>());
  useEffect(() => {
    const ask = advicePending(pending, phrased.current);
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
    }).catch(() => undefined);  // 只影响措辞，规则理由照常显示
  }, [pending, mutate]);

  const items = useMemo(() => visibleItems(data?.[tab].items ?? [], query, sort), [data, tab, query, sort]);
  // 已不在列表里的选择不算数
  const chosen = useMemo(() => new Set(pending.filter((i) => selected.has(i.task_id)).map((i) => i.task_id)), [pending, selected]);
  const dirs = data?.pending_approval.save_dirs ?? [];
  const dirPaths = data?.pending_approval.save_dir_paths ?? {};

  const markBusy = (ids: string[], on: boolean) => setBusy((prev) => {
    const next = new Set(prev);
    for (const id of ids) if (on) next.add(id); else next.delete(id);
    return next;
  });
  const remove = (ids: string[]) => {
    mutate((prev) => prev && withoutTasks(prev, ids));
    setSelected((prev) => new Set([...prev].filter((id) => !ids.includes(id))));
  };

  const act = async (item: IInboxItem, action: PostedAction, options: ActionOptions = {}) => {
    markBusy([item.task_id], true);
    try {
      await taskApi.act(item.task_id, ACTION_ENDPOINT[action], actionBody(action, options));
      remove([item.task_id]);
      void refreshDashboard();
      toast.success(options.conflict ? CONFLICT_DONE[options.conflict]
        : action === 'approve' ? `已加入转存队列「${item.title ?? '资源'}」` : ACTION_DONE[action]);
    } catch (err) {
      toast.error(errorMessage(err, '操作失败'));
    } finally {
      markBusy([item.task_id], false);
    }
  };

  /** dir 只对批准生效：统一改存到该目录，空值各自按分类存放。 */
  const batch = async (action: InboxBatchAction, ids: string[], dir?: string) => {
    if (!ids.length) return;
    markBusy(ids, true);
    try {
      const result = await taskApi.batch(ids, action, action === 'approve' ? dir : undefined);
      const failedIds = new Set(result.failed.map((f) => f.task_id));
      remove(ids.filter((id) => !failedIds.has(id)));
      void refreshDashboard();
      if (result.failed.length) toast.error(`${result.done} 条成功，${result.failed.length} 条失败：${result.failed[0].error}`);
      else toast.success(batchDoneMessage(action, result.done));
    } catch (err) {
      toast.error(errorMessage(err, '批量操作失败'));
    } finally {
      markBusy(ids, false);
    }
  };

  const followAdvice = async () => {
    const { approve, reject } = adviceBatches(pending, chosen);
    if (!approve.length && !reject.length) { toast.info('所选条目都需要你看一下，没有可直接处理的'); return; }
    if (approve.length) await batch('approve', approve, batchDir);
    if (reject.length) await batch('reject', reject);
  };

  const subscribe = async (item: IInboxItem) => {
    markBusy([item.task_id], true);
    try {
      const { subscription, pending: same } = await subscriptionApi.addFromTask(item.task_id);
      mutate((prev) => prev && markSubscribed(prev, same));
      void refreshDashboard();
      announceSubscription(subscription, same, remove);
    } catch (err) {
      toast.error(errorMessage(err, '订阅失败'));
    } finally {
      markBusy([item.task_id], false);
    }
  };

  const ignoreWork = async (item: IInboxItem) => {
    if (!(await confirmIgnoreWork(item.title))) return;
    markBusy([item.task_id], true);
    try {
      const { work, rejected } = await subscriptionApi.ignoreWorkFromTask(item.task_id);
      remove(rejected.length ? rejected : [item.task_id]);
      void refreshDashboard();
      reload();
      announceIgnoredWork(work, rejected, item.task_id);
    } catch (err) {
      toast.error(errorMessage(err, '操作失败'));
    } finally {
      markBusy([item.task_id], false);
    }
  };

  const allSelected = items.length > 0 && items.every((i) => chosen.has(i.task_id));
  const counts = { pending_approval: pending.length, need_manual: data?.need_manual.items.length ?? 0 };
  const working = busy.size > 0;
  const canReparse = pending.some((i) => allows(i.actions, 'reparse'));
  const reparseIds = useMemo(() => batchableIds(pending, chosen, 'reparse'), [pending, chosen]);

  return (
    <Page
      title="批量待审批"
      description="多选批量转存、重新识别、统一改目录或按建议一键处理；逐条精审可返回检片台。"
      actions={(
        <>
          <Button size="sm" onClick={() => openManualSubmit({ dirs, onSubmitted: reload })}>
            <Plus className="size-3.5" />手动投递
          </Button>
          <Button asChild variant="outline" size="sm">
            <Link to="/dashboard"><ArrowLeft className="size-3.5" />返回检片台</Link>
          </Button>
        </>
      )}
    >
      <div className="mb-4 flex flex-col gap-3 lg:flex-row lg:items-center">
        <Segmented<InboxTab>
          label="列表" size="md" value={tab} className="shrink-0 self-start"
          onChange={(key) => { setTab(key); setSelected(new Set()); }}
          options={([['pending_approval', '待确认', 'warning'], ['need_manual', '待人工', 'danger']] as const).map(([value, label, tone]) => ({
            value, label: <>{label}<SegmentCount count={counts[value]} tone={tone} /></>,
          }))}
        />
        <div className="flex flex-1 gap-2 lg:justify-end">
          <div className="relative flex-1 lg:max-w-sm">
            <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="按片名或来源筛选" className="pl-9" />
          </div>
          <Select value={sort} onValueChange={(v) => setSort(v as InboxSort)} options={SORTS} className="w-36 shrink-0" aria-label="排序" />
        </div>
      </div>

      {data && inbox.error ? <RefreshError error={`刷新失败：${inbox.error}`} onRetry={reload} /> : null}

      {tab === 'pending_approval' && items.length > 0 ? (
        <InboxBatchBar
          allSelected={allSelected}
          chosenCount={chosen.size}
          totalCount={items.length}
          working={working}
          dirs={dirs}
          batchDir={batchDir}
          canReparse={canReparse}
          reparseCount={reparseIds.length}
          hasAdvice={pending.some((i) => i.advice)}
          onToggleAll={() => setSelected(allSelected ? new Set() : new Set(items.map((i) => i.task_id)))}
          onBatchDirChange={setBatchDir}
          onReparse={() => void batch('reparse', reparseIds)}
          onFollowAdvice={() => void followAdvice()}
          onReject={() => void batch('reject', [...chosen])}
          onApprove={() => void batch('approve', [...chosen], batchDir)}
        />
      ) : null}

      {!data ? (
        inbox.error ? (
          <ErrorState title="读取待审批列表失败" error={inbox.error} onRetry={reload} retrying={inbox.loading} />
        ) : (
          <div className="grid gap-4 xl:grid-cols-2">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-40 rounded-xl" />)}</div>
        )
      ) : items.length === 0 ? (
        query ? (
          <EmptyState icon={Search} title="没有匹配的资源" description="换个关键词试试。" />
        ) : tab === 'pending_approval' ? (
          <EmptyState icon={Sparkles} title="没有待确认的资源" description="新识别出的资源需要你确认时会出现在这里；信任的来源可以在设置里改为 AI 处理。" />
        ) : (
          <EmptyState icon={Inbox} title="没有需要人工处理的任务" description="转存结果不明或整理失败时，任务会出现在这里等待核验。" />
        )
      ) : (
        <div className="grid gap-4 xl:grid-cols-2">
          {items.map((item) => (
            <InboxCard
              key={item.task_id}
              item={item}
              dirs={dirs}
              dirPaths={dirPaths}
              selected={chosen.has(item.task_id)}
              busy={busy.has(item.task_id)}
              onToggle={() => setSelected((prev) => {
                const next = new Set(prev);
                if (next.has(item.task_id)) next.delete(item.task_id); else next.add(item.task_id);
                return next;
              })}
              onOpen={() => setOpenId(item.task_id)}
              onAct={(action, options) => void act(item, action, options)}
              onSubscribe={() => void subscribe(item)}
              onIgnoreWork={() => void ignoreWork(item)}
            />
          ))}
        </div>
      )}

      <TaskDetailSheet taskId={openId} onClose={() => setOpenId(null)} onChanged={reload}
        saveDirs={data ? { dirs, paths: dirPaths } : undefined} />
    </Page>
  );
}
