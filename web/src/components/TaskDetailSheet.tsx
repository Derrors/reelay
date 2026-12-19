import {
  AlertTriangle, Ban, BellPlus, Check, CircleAlert, FolderTree, Loader2, RefreshCw, RotateCcw, ShieldCheck, Trash2, X,
} from 'lucide-react';
import { useState } from 'react';
import { toast } from 'sonner';
import { inboxApi, type ISaveDirs } from '@/api/inbox';
import { subscriptionApi } from '@/api/subscriptions';
import { taskApi } from '@/api/tasks';
import { ErrorState } from '@/components/app/ErrorState';
import { Field } from '@/components/app/Field';
import { MediaCover } from '@/components/app/MediaCover';
import { Select } from '@/components/app/Select';
import { Sheet } from '@/components/app/Sheet';
import { StatusBadge, ToneBadge } from '@/components/app/StatusBadge';
import { ConflictDialog, OrganizeConflict } from '@/components/OrganizeConflict';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Textarea } from '@/components/ui/textarea';
import { useAsync } from '@/hooks/useAsync';
import { refreshDashboard } from '@/hooks/useDashboard';
import { confirmDialog } from '@/lib/confirm';
import { CONFLICT_DONE, confirmAbandon, type ConflictChoice } from '@/lib/conflict';
import { episodeLabel, fullTime, mediaTypeLabel, relativeTime } from '@/lib/format';
import { CONFIDENCE_CAP_LABELS, MEDIA_TYPE_LABELS } from '@/lib/status';
import { announceIgnoredWork, announceSubscription, confirmIgnoreWork } from '@/lib/subscriptions';
import {
  ACTION_DONE, ACTION_ENDPOINT, actionBody, allows, buildParsedPatch, isParsedDirty, type PostedAction,
} from '@/lib/taskActions';
import type { IOrganizeConflict, IParsedResource, ITaskDetail, ITransferPartial, TaskActionName } from '@/lib/types';
import { cn, errorMessage } from '@/lib/utils';

const MEDIA_TYPES = Object.entries(MEDIA_TYPE_LABELS).map(([value, label]) => ({ value, label }));

function Section({ title, badge, icon: Icon, children }: {
  title: string; badge?: React.ReactNode; icon?: typeof FolderTree; children: React.ReactNode;
}) {
  return (
    <section className="space-y-3 border-t border-border/75 pt-4 first:border-t-0 first:pt-0">
      <div className="flex items-center justify-between gap-2">
        <h3 className="flex items-center gap-1.5 text-[13px] font-semibold tracking-[0.01em] text-foreground">
          {Icon ? <Icon className="size-3.5 text-primary-ink" /> : null}
          {title}
        </h3>
        {badge}
      </div>
      {children}
    </section>
  );
}

interface TaskDetailSheetProps {
  taskId: string | null;
  onClose: () => void;
  /** 任务状态被修改后回调，用于刷新列表。 */
  onChanged?: () => void;
  /** 页面已经有的保存目录（收件箱接口顺带返回）；不传时打开需要选目录的任务再读取。 */
  saveDirs?: ISaveDirs;
}

interface TaskMeta {
  confidence?: { score?: number; caps?: string[] };
  organize?: { plan?: Array<{ target_dir: string; target_name: string }>; error?: string; pending_conflict?: IOrganizeConflict };
  storage?: { partial?: ITransferPartial };
  task?: { approval_round?: number };
  external_library?: {
    movie_in_library?: boolean;
    upgrade_basis?: string;
    actual_resolution?: string;
    actual_file?: string;
    existing_resolution?: string;
    unavailable?: boolean;
  };
}

export function TaskDetailSheet({ taskId, onClose, onChanged, saveDirs }: TaskDetailSheetProps) {
  const loaded = useAsync(() => (taskId ? taskApi.get(taskId) : Promise.resolve(null)), [taskId], '读取任务详情失败');
  const detail = loaded.stale ? null : loaded.data ?? null;
  const [shown, setShown] = useState<ITaskDetail | null>(null);
  const [draft, setDraft] = useState<Partial<IParsedResource>>({});
  const [episodesText, setEpisodesText] = useState('');
  const [targetDir, setTargetDir] = useState('');
  const [busy, setBusy] = useState(false);
  const [choosing, setChoosing] = useState(false);
  const [actionError, setActionError] = useState('');

  // 换了任务或保存了修改：表单回到这份详情（渲染时同步，而不是在 effect 里再设一次）
  if (detail !== shown) {
    const switchedTask = detail?.task_id !== shown?.task_id;
    setShown(detail);
    setDraft(detail?.context.parsed ?? {});
    setEpisodesText((detail?.context.parsed?.episodes ?? []).join(', '));
    if (switchedTask) {
      setTargetDir('');
      setChoosing(false);
      setActionError('');
    }
  }

  const can = (action: TaskActionName) => allows(detail?.actions, action);
  const needDirs = can('approve') || can('reorganize');
  const fetchedDirs = useAsync(
    () => (needDirs && !saveDirs ? inboxApi.saveDirs() : Promise.resolve(null)),
    [taskId, needDirs, Boolean(saveDirs)],
  );
  const dirs = saveDirs ?? fetchedDirs.data ?? null;

  const parsed = detail?.context.parsed;
  const isMovie = draft.media_type === 'movie';
  const patchPayload = () => buildParsedPatch(draft, episodesText);
  const dirty = can('correct') && isParsedDirty(draft, episodesText, parsed);

  const updateDraft = (patch: Partial<IParsedResource>) => {
    setActionError('');
    setDraft((prev) => ({ ...prev, ...patch }));
  };

  const finish = (message: string) => {
    toast.success(message);
    void refreshDashboard();
    onChanged?.();
    onClose();
  };

  const requestClose = () => {
    if (busy) return;
    if (!dirty) { onClose(); return; }
    void confirmDialog({
      title: '放弃未保存的识别修改？',
      description: '你修改了识别结果但尚未保存，关闭后这些更改将丢失。',
      confirmText: '放弃并关闭',
      cancelText: '继续编辑',
      destructive: true,
    }).then((ok) => { if (ok) onClose(); });
  };

  const run = async (action: PostedAction, conflictChoice?: ConflictChoice) => {
    if (!detail) return;
    setBusy(true);
    setActionError('');
    let savedFirst = false;
    try {
      let current = detail;
      if (dirty && can('correct') && (action === 'approve' || action === 'reorganize' || action === 'resolve_conflict')) {
        const next = await taskApi.correct(detail.task_id, patchPayload());
        current = next;
        loaded.mutate(() => next);
        savedFirst = true;
        void refreshDashboard();
        onChanged?.();
      }
      const extMeta = (current.context.meta?.external_library ?? {}) as NonNullable<TaskMeta['external_library']>;
      const taskMeta = (current.context.meta?.task ?? {}) as NonNullable<TaskMeta['task']>;
      const isMismatchReconfirm = Boolean(extMeta.movie_in_library && extMeta.upgrade_basis === 'mismatch_reconfirm');
      const isUnavailableReconfirm = Boolean(extMeta.unavailable);
      await taskApi.act(
        detail.task_id,
        ACTION_ENDPOINT[action],
        actionBody(action, {
          dir: targetDir,
          conflict: conflictChoice,
          ...(action === 'approve' && isMismatchReconfirm
            ? { confirmMismatch: true, approvalRound: taskMeta.approval_round ?? 0 }
            : action === 'approve' && isUnavailableReconfirm
              ? { confirmUnavailable: true, approvalRound: taskMeta.approval_round ?? 0 }
              : action === 'approve' && (taskMeta.approval_round ?? 0) > 0
                ? { approvalRound: taskMeta.approval_round }
                : {}),
        }),
      );
      finish(
        conflictChoice
          ? CONFLICT_DONE[conflictChoice]
          : action === 'approve'
            ? `已加入转存队列「${parsed?.title ?? '资源'}」`
            : ACTION_DONE[action],
      );
    } catch (err) {
      const base = errorMessage(err, '操作失败');
      const msg = savedFirst ? `识别修改已保存，但操作失败：${base}` : base;
      setActionError(msg);
      toast.error(msg);
    } finally {
      setBusy(false);
    }
  };

  const subscribe = async () => {
    if (!detail) return;
    setBusy(true);
    setActionError('');
    try {
      const { subscription, pending } = await subscriptionApi.addFromTask(detail.task_id);
      announceSubscription(subscription, pending, () => {
        onChanged?.();
        loaded.reload();
      });
      void refreshDashboard();
      onChanged?.();
      loaded.reload();
    } catch (err) {
      const msg = errorMessage(err, '订阅失败');
      setActionError(msg);
      toast.error(msg);
    } finally {
      setBusy(false);
    }
  };

  const ignoreWork = async () => {
    if (!detail) return;
    if (!(await confirmIgnoreWork(parsed?.title))) return;
    setBusy(true);
    setActionError('');
    try {
      const { work, rejected } = await subscriptionApi.ignoreWorkFromTask(detail.task_id);
      announceIgnoredWork(work, rejected, detail.task_id);
      void refreshDashboard();
      onChanged?.();
      if (rejected.includes(detail.task_id)) onClose();
      else loaded.reload();
    } catch (err) {
      const msg = errorMessage(err, '设置不再接收失败');
      setActionError(msg);
      toast.error(msg);
    } finally {
      setBusy(false);
    }
  };

  const saveParsed = async () => {
    if (!detail) return;
    setBusy(true);
    setActionError('');
    try {
      const next = await taskApi.correct(detail.task_id, patchPayload());
      loaded.mutate(() => next);
      toast.success('识别信息已保存');
      void refreshDashboard();
      onChanged?.();
    } catch (err) {
      const msg = errorMessage(err, '保存失败');
      setActionError(msg);
      toast.error(msg);
    } finally {
      setBusy(false);
    }
  };

  const backdrop = parsed?.raw_fields?.backdrop_path as string | undefined;
  const tmdbid = parsed?.raw_fields?.tmdbid as number | undefined;
  const meta = (detail?.context.meta ?? {}) as TaskMeta;
  const plan = meta.organize?.plan ?? [];
  const organizeError = meta.organize?.error;
  const partial = meta.storage?.partial;
  const conflict = can('resolve_conflict') ? meta.organize?.pending_conflict : undefined;
  const reorganize = () => (conflict ? setChoosing(true) : void run('reorganize'));

  // 底部按钮明确主次：每个状态只突出一个主推荐操作
  const primaryAction = can('approve') ? 'approve'
    : (conflict || can('reorganize')) ? 'reorganize'
      : can('accept_partial') ? 'accept_partial'
        : can('reconcile') ? 'reconcile'
          : can('retry') ? 'retry'
            : dirty && can('correct') ? 'correct' : null;
  const dangerBtn = 'border-destructive/35 text-destructive-ink not-disabled:hover:bg-destructive/12 not-disabled:hover:text-destructive-ink';

  const epText = episodeLabel(parsed?.season, parsed?.episodes);
  const confScore = meta.confidence?.score;
  const confPct = confScore !== undefined ? Math.round(confScore * 100) : null;

  const footer = detail && detail.actions.length ? (
    <div className="space-y-2.5">
      {actionError ? (
        <div role="alert" className="flex items-start gap-2 rounded-md border-l-[3px] border-destructive bg-destructive/12 px-3 py-2 text-xs leading-5 text-destructive-ink">
          <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
          <span className="min-w-0 break-words">{actionError}</span>
        </div>
      ) : null}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap gap-2">
          {can('correct') ? (
            <Button variant={primaryAction === 'correct' ? 'default' : 'outline'} size="sm" disabled={busy || !dirty} onClick={() => void saveParsed()}>
              {busy && primaryAction === 'correct' ? <Loader2 className="animate-spin" /> : null}
              保存修改{dirty ? ' *' : ''}
            </Button>
          ) : null}
          {can('reparse') ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('reparse')} title="清空识别结果并重新解析原始消息">
              <RotateCcw />重新识别
            </Button>
          ) : null}
          {can('retry') ? (
            <Button variant={primaryAction === 'retry' ? 'default' : 'outline'} size="sm" disabled={busy} onClick={() => void run('retry')} title="从上次失败的步骤继续执行">
              <RefreshCw />重试
            </Button>
          ) : null}
          {can('reconcile') ? (
            <Button variant={primaryAction === 'reconcile' ? 'default' : 'outline'} size="sm" disabled={busy} onClick={() => void run('reconcile')}>
              <ShieldCheck />核验转存
            </Button>
          ) : null}
          {can('accept_partial') ? (
            <Button variant={primaryAction === 'accept_partial' ? 'default' : 'outline'} size="sm" disabled={busy} onClick={() => void run('accept_partial')}>
              <Check />按已到的{partial ? ` ${partial.landed} 个` : '文件'}继续
            </Button>
          ) : null}
          {can('abandon') ? (
            <Button
              variant="outline"
              size="sm"
              disabled={busy}
              className={dangerBtn}
              onClick={() => void confirmAbandon(parsed?.title, partial).then((ok) => { if (ok) void run('abandon'); })}
            >
              <Trash2 />放弃并删除
            </Button>
          ) : null}
          {can('reorganize') || conflict ? (
            <Button variant={primaryAction === 'reorganize' ? 'default' : 'outline'} size="sm" disabled={busy} onClick={reorganize}>
              <FolderTree />{conflict ? (dirty ? '保存并处理冲突' : '处理冲突') : dirty ? '保存并整理' : '重新整理'}
            </Button>
          ) : null}
          {can('subscribe') ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => void subscribe()}>
              <BellPlus />追这部剧
            </Button>
          ) : null}
          {can('ignore_work') ? (
            <Button
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={() => void ignoreWork()}
              className={dangerBtn}
              title="忽略整部作品，之后收到该作品的消息直接过滤，且一并忽略待审批中的同作品条目"
            >
              <Ban />不再接收
            </Button>
          ) : null}
        </div>
        <div className="flex gap-2">
          {can('dismiss') ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('dismiss')} className={dangerBtn}>
              <X />忽略
            </Button>
          ) : null}
          {can('reject') ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('reject')} className={dangerBtn}>
              <X />忽略
            </Button>
          ) : null}
          {can('approve') ? (
            <Button size="sm" disabled={busy} onClick={() => void run('approve')}>
              {busy ? <Loader2 className="animate-spin" /> : <Check />}
              {dirty
                ? '保存并转存'
                : meta.external_library?.upgrade_basis === 'mismatch_reconfirm'
                  ? '确认仍要转存'
                  : meta.external_library?.unavailable
                    ? '忽略核对仍转存'
                    : '确认转存'}
            </Button>
          ) : null}
        </div>
      </div>
    </div>
  ) : null;

  const autoAlias = detail?.state === 'pending_approval' ? detail.auto_dir?.split('/')[0] : detail?.context.save_dir_alias;

  return (
    <Sheet
      open={taskId !== null}
      onOpenChange={(open) => { if (!open) requestClose(); }}
      title={detail ? (parsed?.title || '尚未识别片名') : '任务详情'}
      description={detail ? `${detail.context.raw.source || '未知来源'} · ${relativeTime(detail.created_at)}` : undefined}
      footer={footer}
      backdrop={detail ? backdrop : null}
    >
      {!detail ? (
        loaded.error ? (
          <ErrorState title="读取任务详情失败" error={loaded.error} onRetry={loaded.reload} retrying={loaded.loading} className="border-none" />
        ) : (
          <div className="space-y-3"><Skeleton className="h-32 w-full rounded-md" /><Skeleton className="h-48 w-full rounded-md" /></div>
        )
      ) : (
        <div className="space-y-5">
          {/* 顶部 35mm 影片档案摘要 */}
          <div className={cn('flex gap-4', backdrop ? 'items-end pt-24' : 'items-start')}>
            <MediaCover
              title={parsed?.title}
              posterPath={parsed?.raw_fields?.poster_path as string | undefined}
              mediaType={parsed?.media_type}
              className="relative w-16 shrink-0 rounded-md shadow-xl ring-1 ring-border sm:w-[76px]"
              quality="w185"
            />
            <div className="relative min-w-0 flex-1 space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <StatusBadge state={detail.state} />
                {parsed?.year ? <span className="font-mono text-xs text-muted-foreground">{parsed.year}</span> : null}
                {tmdbid ? <span className="font-mono text-xs text-success-ink">TMDB #{tmdbid}</span> : null}
              </div>

              {/* 35mm 规格栏 */}
              <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-xs text-muted-foreground">
                <span className="font-semibold text-foreground">{mediaTypeLabel(parsed?.media_type)}</span>
                {epText ? <><span className="text-faint">/</span><span className="font-semibold text-primary-ink">{epText}</span></> : null}
                {parsed?.resolution ? <><span className="text-faint">/</span><span>{parsed.resolution}</span></> : null}
                {parsed?.size ? <><span className="text-faint">/</span><span className="tabular-nums">{parsed.size}</span></> : null}
              </div>

              {confPct !== null ? (
                <div className="flex flex-wrap items-center gap-2 font-mono text-xs text-muted-foreground">
                  <span className="inline-flex items-center gap-1.5">
                    <span>信度</span>
                    <span className="h-[3px] w-10 overflow-hidden rounded-full bg-muted">
                      <span
                        className={cn('block h-full', (confScore ?? 0) >= 0.8 ? 'bg-success' : (confScore ?? 0) >= 0.5 ? 'bg-primary' : 'bg-destructive')}
                        style={{ width: `${Math.max(confPct, 6)}%` }}
                      />
                    </span>
                    <span className="font-semibold tabular-nums text-foreground">{confPct}%</span>
                  </span>
                  {(meta.confidence?.caps ?? []).map((cap) => (
                    <ToneBadge key={cap} tone="warning">{CONFIDENCE_CAP_LABELS[cap] ?? cap}</ToneBadge>
                  ))}
                </div>
              ) : null}

              <div className="truncate font-mono text-[11.5px] text-faint">
                {detail.context.save_dir_alias ? <>目录「{detail.context.save_dir_alias}」 · </>
                  : detail.auto_dir ? <>自动落盘「{detail.auto_path ?? detail.auto_dir}」 · </> : null}
                <span title={fullTime(detail.updated_at)}>更新于 {relativeTime(detail.updated_at)}</span>
              </div>
            </div>
          </div>

          {/* 异常与待人工诊断块（统一安全灯红） */}
          {detail.error || organizeError || detail.explanation ? (
            <div className="flex gap-2.5 rounded-md border-l-[3px] border-destructive bg-destructive/10 px-3.5 py-3 text-sm">
              <AlertTriangle className="mt-0.5 size-4 shrink-0 text-destructive-ink" />
              <div className="min-w-0 space-y-1">
                <p className="break-words leading-6 text-foreground/95">{detail.explanation?.text ?? (organizeError || detail.error)}</p>
                {detail.explanation ? <p className="text-xs font-semibold text-destructive-ink">建议：{detail.explanation.label}</p> : null}
                {detail.explanation && (organizeError || detail.error) ? (
                  <p className="break-words font-mono text-xs text-muted-foreground">原始错误：{organizeError || detail.error}</p>
                ) : null}
              </div>
            </div>
          ) : null}

          {conflict ? (
            <Section title="库里已有同一份资源">
              <OrganizeConflict conflict={conflict} />
              <p className="text-xs leading-5 text-muted-foreground">点击下方「处理冲突」选择保留哪一份，被替换文件会移入 115 回收站。</p>
              <ConflictDialog
                conflict={conflict}
                open={choosing}
                onOpenChange={setChoosing}
                canReplan={can('reorganize')}
                onChoose={(choice) => void (choice ? run('resolve_conflict', choice) : run('reorganize'))}
              />
            </Section>
          ) : null}

          {needDirs && dirs?.dirs.length && !conflict ? (
            <Section title="115 保存目录">
              <Select
                value={targetDir}
                onValueChange={setTargetDir}
                className="font-mono text-xs"
                options={dirs.dirs.map((d) => ({ value: d, label: dirs.paths[d] ? `${d}（${dirs.paths[d]}）` : d }))}
                placeholder={detail.state === 'pending_approval' ? `自动 · ${detail.auto_path ?? detail.auto_dir ?? '按分类'}`
                  : `保持当前目录「${detail.context.save_dir_alias ?? '默认'}」`}
                fallback={detail.state === 'pending_approval'
                  ? { value: autoAlias ?? '', label: `${detail.auto_path ?? detail.auto_dir} · 自动` }
                  : { value: autoAlias ?? '', note: '当前' }}
              />
              {targetDir && targetDir !== autoAlias ? (
                <p className="mt-1.5 text-xs text-muted-foreground">直接存入「{dirs.paths[targetDir] ?? targetDir}」，不再套用分类子目录。</p>
              ) : null}
            </Section>
          ) : null}

          {can('correct') ? (
            <Section
              title="识别结果（可修改）"
              badge={dirty ? <ToneBadge tone="primary" dot={false}>有未保存修改</ToneBadge> : null}
            >
              <div className="grid grid-cols-2 gap-3">
                <Field label="片名" className="col-span-2">
                  <Input value={String(draft.title ?? '')} onChange={(e) => updateDraft({ title: e.target.value })} />
                </Field>
                <Field label="类型">
                  <Select
                    value={String(draft.media_type ?? '')}
                    onValueChange={(v) => updateDraft({ media_type: v || null })}
                    placeholder="未识别"
                    options={MEDIA_TYPES}
                  />
                </Field>
                <Field label="年份">
                  <Input
                    inputMode="numeric"
                    className="font-mono"
                    value={String(draft.year ?? '')}
                    onChange={(e) => updateDraft({ year: Number(e.target.value) || null })}
                  />
                </Field>
                {!isMovie ? (
                  <Field label="季">
                    <Input
                      inputMode="numeric"
                      className="font-mono"
                      value={String(draft.season ?? '')}
                      onChange={(e) => {
                        const value = e.target.value.trim();
                        if (value === '' || /^\d+$/.test(value)) updateDraft({ season: value === '' ? null : Number(value) });
                      }}
                    />
                  </Field>
                ) : null}
                <Field label="清晰度" className={isMovie ? 'col-span-2' : undefined}>
                  <Input className="font-mono" value={String(draft.resolution ?? '')} onChange={(e) => updateDraft({ resolution: e.target.value })} />
                </Field>
                {!isMovie ? (
                  <Field label="集号（逗号分隔）" className="col-span-2">
                    <Input className="font-mono" value={episodesText} onChange={(e) => { setActionError(''); setEpisodesText(e.target.value); }} />
                  </Field>
                ) : null}
                <Field label="判断理由" className="col-span-2">
                  <Textarea
                    value={String(draft.reason ?? '')}
                    onChange={(e) => updateDraft({ reason: e.target.value })}
                    placeholder="可选：补充说明或判断依据"
                    className="min-h-10 resize-y"
                  />
                </Field>
              </div>
            </Section>
          ) : parsed?.reason ? (
            <Section title="判断理由">
              <p className="text-sm leading-6 text-muted-foreground">{parsed.reason}</p>
            </Section>
          ) : null}

          {plan.length ? (
            <Section title="整理结果" icon={FolderTree}>
              <ul className="space-y-1 rounded-md bg-muted/75 p-3 font-mono text-xs leading-5">
                {plan.map((item) => (
                  <li key={`${item.target_dir}/${item.target_name}`} className="break-all">
                    <span className="text-faint">{item.target_dir}/</span>
                    <span className="text-foreground">{item.target_name}</span>
                  </li>
                ))}
              </ul>
            </Section>
          ) : null}

          <Section title="Telegram 原始消息">
            <div className="max-h-56 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-muted/75 p-3 font-mono text-xs leading-6 text-muted-foreground">
              {detail.context.raw.text || '（空消息）'}
            </div>
          </Section>

          <Section title="处理过程">
            <ol className="relative ml-1.5 border-l border-border pl-4">
              {detail.context.trail.length ? detail.context.trail.map((line, index) => (
                <li key={`${index}-${line}`} className="relative pb-2.5 font-mono text-xs leading-5 text-muted-foreground last:pb-0">
                  <span className={cn(
                    'absolute -left-[21px] top-1.5 size-2 rounded-full ring-2 ring-popover',
                    index === detail.context.trail.length - 1 ? 'bg-primary' : 'bg-success/75',
                  )} />
                  {line}
                </li>
              )) : <li className="text-xs text-muted-foreground">暂无处理记录</li>}
            </ol>
          </Section>
        </div>
      )}
    </Sheet>
  );
}
