import {
  AlertTriangle, Ban, BellPlus, Check, FolderTree, ShieldCheck, SlidersHorizontal, Star, Trash2, X,
} from 'lucide-react';
import { useState } from 'react';
import { MediaCover } from '@/components/app/MediaCover';
import { Select } from '@/components/app/Select';
import { ToneBadge } from '@/components/app/StatusBadge';
import { ConflictButtons } from '@/components/OrganizeConflict';
import { Button } from '@/components/ui/button';
import { toneWash, usePosterTone } from '@/hooks/usePosterTone';
import { confirmAbandon } from '@/lib/conflict';
import { episodeLabel, fullTime, mediaTypeLabel, relativeTime } from '@/lib/format';
import { ADVICE_TONE, CONFIDENCE_CAP_LABELS, TONE_CLASS } from '@/lib/status';
import { allows, type ActionOptions, type PostedAction } from '@/lib/taskActions';
import type { IAdvice, IInboxItem, IShareProbe, TaskActionName } from '@/lib/types';
import { cn } from '@/lib/utils';
import { shareBadge } from './inbox';

/** 35mm 检片风格建议判定块：左侧 3px 状态色条，兼顾规则建议与低信度识别说明。 */
function AdviceVerdict({ advice, reason }: { advice?: IAdvice | null; reason?: string | null }) {
  if (!advice && !reason) return null;
  const toneKey = advice ? ADVICE_TONE[advice.action] : 'primary';
  const tone = TONE_CLASS[toneKey];
  const borderClass = toneKey === 'success'
    ? 'border-success bg-success/10'
    : toneKey === 'neutral'
      ? 'border-border bg-muted/65'
      : 'border-primary bg-primary/10';
  const showDistinctReason = Boolean(advice?.text && reason && reason.trim() !== advice.text.trim());

  return (
    <div className={cn('mt-2.5 rounded-md border-l-[3px] px-3 py-2 text-xs leading-5', borderClass)}>
      {advice ? (
        <div>
          <span className={cn('font-semibold', tone.text)}>{advice.label}</span>
          {advice.source === 'ai' ? <span className="ml-1.5 font-mono text-[11px] text-faint">AI</span> : null}
          <span className="text-foreground/90">：{advice.text}</span>
        </div>
      ) : (
        <div className="text-foreground/85">{reason}</div>
      )}
      {showDistinctReason ? (
        <div className="mt-1 border-t border-border/60 pt-1 text-[11.5px] text-muted-foreground">
          <span className="font-medium text-foreground/80">识别说明：</span>{reason}
        </div>
      ) : null}
    </div>
  );
}

function ShareBadge({ share }: { share: IShareProbe | null }) {
  const badge = shareBadge(share);
  return badge ? <span title={badge.title}><ToneBadge tone={badge.tone}>{badge.label}</ToneBadge></span> : null;
}

function ConfidenceMeter({ value }: { value: number }) {
  const pct = Math.round(value * 100);
  const barTone = value >= 0.8 ? 'bg-success' : value >= 0.5 ? 'bg-primary' : 'bg-destructive';
  return (
    <span className="inline-flex items-center gap-1.5 font-mono text-[11.5px] text-muted-foreground tabular-nums" title="由标题、类型、年份与 TMDB 匹配等信号计算">
      <span className="h-[3px] w-10 overflow-hidden rounded-full bg-muted">
        <span className={cn('block h-full', barTone)} style={{ width: `${Math.max(pct, 6)}%` }} />
      </span>
      <span className="text-foreground/90">{pct}%</span>
    </span>
  );
}

interface InboxCardProps {
  item: IInboxItem;
  dirs: string[];
  /** 目录别名 → 网盘真实路径，用于在选项里注明位置。 */
  dirPaths: Record<string, string>;
  selected: boolean;
  busy: boolean;
  onToggle: () => void;
  onOpen: () => void;
  onAct: (action: PostedAction, options?: ActionOptions) => void;
  onSubscribe: () => void;
  onIgnoreWork: () => void;
}

/** 批量待审批 / 待人工的单张 35mm 卡片：按钮严格按服务端返回的 actions 显示。 */
export function InboxCard({ item, dirs, dirPaths, selected, busy, onToggle, onOpen, onAct, onSubscribe, onIgnoreWork }: InboxCardProps) {
  const [dir, setDir] = useState('');
  const can = (action: TaskActionName) => allows(item.actions, action);
  const manual = item.state === 'need_manual';
  const epText = episodeLabel(item.season, item.episodes, item.episode_pairs);
  const autoTarget = item.auto_path ?? item.auto_dir ?? '按分类';
  const autoAlias = item.auto_dir?.split('/')[0] ?? '';
  const share = shareBadge(item.share);
  const suggested = item.advice?.action;
  const tone = usePosterTone(item.poster_path);
  const ghostDanger = 'px-2 text-destructive-ink not-disabled:hover:bg-destructive/12 not-disabled:hover:text-destructive-ink sm:px-2.5';

  const hasManualPrimary = manual && (
    can('accept_partial')
    || (can('resolve_conflict') && Boolean(item.organize_conflict))
    || can('reorganize')
    || can('reconcile')
  );
  const detailIsPrimary = manual && !hasManualPrimary;

  return (
    <article
      style={toneWash(tone, 0.1)}
      className={cn(
        'group relative flex min-w-0 flex-col gap-3.5 overflow-hidden rounded-lg bg-card p-4 shadow-card transition-[box-shadow,background-color] duration-200 hover:shadow-raised',
        selected && 'before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-primary shadow-[0_0_0_1px_var(--primary),var(--shadow-sm)]',
        manual && !selected && 'before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-destructive/80',
      )}
    >
      <div className="flex min-w-0 gap-3.5 sm:gap-4">
        <button
          type="button"
          onClick={onOpen}
          className="relative w-16 shrink-0 self-start sm:w-[82px]"
          aria-label={`查看 ${item.title ?? '任务'} 详情`}
        >
          <MediaCover title={item.title} posterPath={item.poster_path} mediaType={item.media_type} quality="w185" className="rounded-sm shadow-card" />
          {item.rating ? (
            <span className="pointer-events-none absolute right-1 top-1 inline-flex items-center gap-0.5 rounded-sm bg-black/82 px-1 py-px font-mono text-[11px] font-bold text-[#e5a93c]">
              <Star className="size-2.5 fill-current" />{item.rating.toFixed(1)}
            </span>
          ) : null}
        </button>

        <div className="flex min-w-0 flex-1 flex-col">
          <div className="flex items-start gap-2">
            <button type="button" onClick={onOpen} className="min-w-0 flex-1 text-left">
              <h3 className="flex items-baseline gap-2 leading-snug hover:text-primary-ink">
                <span className="truncate font-serif text-[17px] font-bold text-foreground">{item.title || '尚未识别片名'}</span>
                {item.year ? <span className="shrink-0 font-mono text-xs text-faint">{item.year}</span> : null}
              </h3>
            </button>
            {can('approve') || can('reject') ? (
              <label className="-m-2.5 grid size-9 shrink-0 cursor-pointer place-items-center sm:-m-1 sm:size-6">
                <input
                  type="checkbox"
                  checked={selected}
                  onChange={onToggle}
                  aria-label={`选择 ${item.title ?? '资源'}`}
                  className="size-4 cursor-pointer rounded-sm accent-primary"
                />
              </label>
            ) : null}
          </div>

          {/* 35mm 规格栏 */}
          <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-xs text-muted-foreground">
            <span className="font-semibold text-foreground/90">{mediaTypeLabel(item.media_type)}</span>
            {epText ? <><span className="text-faint">/</span><span className="font-semibold text-primary-ink">{epText}</span></> : null}
            {item.resolution ? <><span className="text-faint">/</span><span>{item.resolution}</span></> : null}
            {item.size ? <><span className="text-faint">/</span><span className="tabular-nums">{item.size}</span></> : null}
          </div>

          {/* 来源、时间与置信度条 */}
          <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-faint">
            <span className="min-w-0 truncate">
              {item.source} · <span title={fullTime(item.created_at)}>{relativeTime(item.created_at)}</span>
            </span>
            {!manual ? <ConfidenceMeter value={item.confidence} /> : null}
          </div>

          {/* 版本标签与状态徽标 */}
          {(item.release_tags?.length || (!manual && (item.fallback || item.confidence_caps.length || share || item.version || item.subscribed))) ? (
            <div className="mt-2 flex flex-wrap items-center gap-1.5">
              {item.release_tags?.map((tag) => (
                <span key={tag} className="rounded-sm bg-muted px-1.5 font-mono text-[11px] leading-[18px] text-muted-foreground">{tag}</span>
              ))}
              {!manual && item.version ? (
                <ToneBadge tone={item.version.best ? 'success' : 'neutral'}>
                  {item.version.best ? `推荐版本 · 共 ${item.version.count} 个` : `另有更优版本（共 ${item.version.count} 个）`}
                </ToneBadge>
              ) : null}
              {!manual && item.subscribed ? <ToneBadge tone="success">已订阅本季</ToneBadge> : null}
              {!manual ? <ShareBadge share={item.share} /> : null}
              {!manual && item.fallback ? <ToneBadge tone="warning">AI 识别降级</ToneBadge> : null}
              {!manual ? item.confidence_caps.filter((c) => c !== 'parse_fallback').map((cap) => (
                <ToneBadge key={cap} tone="warning">{CONFIDENCE_CAP_LABELS[cap] ?? cap}</ToneBadge>
              )) : null}
            </div>
          ) : null}

          {manual ? (
            <div className="mt-2.5 flex gap-2 rounded-md border-l-[3px] border-destructive bg-destructive/10 px-3 py-2 text-xs leading-5 text-foreground/95">
              <AlertTriangle className="mt-0.5 size-3.5 shrink-0 text-destructive-ink" />
              {item.explanation ? (
                <span className="min-w-0 break-words">
                  {item.explanation.text}
                  <span className="mt-0.5 block font-semibold text-destructive-ink">建议：{item.explanation.label}</span>
                </span>
              ) : (
                <span className="line-clamp-3 break-words">{item.organize_error || item.error || '需要人工确认处理结果'}</span>
              )}
            </div>
          ) : (
            <>
              <AdviceVerdict advice={item.advice} reason={item.reason} />
              {item.preview ? (
                <p className="mt-2 line-clamp-2 whitespace-pre-line break-words rounded-sm bg-muted/65 px-2.5 py-1.5 font-mono text-[11.5px] leading-5 text-muted-foreground">
                  {item.preview}
                </p>
              ) : null}
            </>
          )}
        </div>
      </div>

      {/* 底部决策栏 */}
      <div className="mt-auto flex flex-wrap items-center justify-end gap-2 border-t border-border/75 pt-3">
        {can('approve') && dirs.length > 1 ? (
          <Select
            value={dir}
            onValueChange={setDir}
            aria-label="保存目录"
            className="w-full min-w-0 font-mono text-xs sm:mr-auto sm:w-auto sm:max-w-56 sm:flex-1"
            title={dir && dir !== autoAlias ? `直接存入「${dirPaths[dir] ?? dir}」，不套用分类子目录` : `按分类存入「${autoTarget}」`}
            placeholder={`自动 · ${autoTarget}`}
            fallback={{ value: autoAlias, label: `${autoTarget} · 自动` }}
            options={dirs.map((d) => ({ value: d, label: dirPaths[d] ? `${d}（${dirPaths[d]}）` : d }))}
          />
        ) : (
          <span className="mr-auto hidden truncate font-mono text-[11.5px] text-faint sm:inline">
            路径：{autoTarget}
          </span>
        )}

        {!detailIsPrimary ? (
          <Button size="sm" variant="ghost" disabled={busy} onClick={onOpen} className="text-muted-foreground hover:text-foreground">
            <SlidersHorizontal className="size-3.5" />详情
          </Button>
        ) : null}
        {can('subscribe') ? (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy}
            onClick={onSubscribe}
            title="订阅这部剧这一季，之后的新集自动转存"
            aria-label="追这部剧"
            className="shrink-0 px-2 text-muted-foreground hover:text-primary-ink"
          >
            <BellPlus /><span className="max-lg:hidden">追这部剧</span>
          </Button>
        ) : null}
        {can('ignore_work') ? (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy}
            onClick={onIgnoreWork}
            title="忽略整部作品，之后收到该作品的消息直接过滤，且一并忽略待审批中的同作品条目"
            aria-label="不再接收"
            className={cn(ghostDanger, 'shrink-0')}
          >
            <Ban /><span className="max-lg:hidden">不再接收</span>
          </Button>
        ) : null}
        {can('abandon') ? (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy}
            className={ghostDanger}
            onClick={() => void confirmAbandon(item.title, item.transfer_partial).then((ok) => { if (ok) onAct('abandon'); })}
          >
            <Trash2 />放弃
          </Button>
        ) : null}
        {can('dismiss') ? (
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => onAct('dismiss')} className={ghostDanger}>
            <X />忽略
          </Button>
        ) : null}
        {can('reconcile') ? (
          <Button size="sm" variant={manual && !can('accept_partial') && !can('reorganize') ? 'default' : 'outline'} disabled={busy} onClick={() => onAct('reconcile')}>
            <ShieldCheck />核验转存
          </Button>
        ) : null}
        {can('accept_partial') ? (
          <Button size="sm" disabled={busy} onClick={() => onAct('accept_partial')}>
            <Check />按已到的{item.transfer_partial ? ` ${item.transfer_partial.landed} 个` : '文件'}继续
          </Button>
        ) : null}
        {can('resolve_conflict') && item.organize_conflict ? (
          <ConflictButtons
            conflict={item.organize_conflict}
            busy={busy}
            onChoose={(choice) => onAct('resolve_conflict', { conflict: choice })}
          />
        ) : can('reorganize') ? (
          <Button size="sm" variant={manual ? 'default' : 'outline'} disabled={busy} onClick={() => onAct('reorganize')}>
            <FolderTree />重新整理
          </Button>
        ) : null}
        {detailIsPrimary ? (
          <Button size="sm" disabled={busy} onClick={onOpen}>
            <SlidersHorizontal className="size-3.5" />核验并处理
          </Button>
        ) : null}
        {can('reject') ? (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy}
            onClick={() => onAct('reject')}
            aria-label="忽略"
            className={cn(ghostDanger, suggested === 'reject' && 'bg-muted text-foreground')}
          >
            <X /><span>忽略</span>
          </Button>
        ) : null}
        {can('approve') ? (
          <Button
            size="sm"
            disabled={busy}
            onClick={() => onAct('approve', {
              dir: dir || undefined,
              ...(item.mismatch_reconfirm
                ? { confirmMismatch: true, approvalRound: item.mismatch_reconfirm.approval_round }
                : item.unavailable_reconfirm
                  ? { confirmUnavailable: true, approvalRound: item.unavailable_reconfirm.approval_round }
                  : item.approval_round && item.approval_round > 0
                    ? { approvalRound: item.approval_round }
                    : {}),
            })}
            variant={(item.mismatch_reconfirm || item.unavailable_reconfirm) ? 'outline' : (suggested === 'reject' ? 'outline' : 'default')}
            className="shrink-0"
          >
            {(item.mismatch_reconfirm || item.unavailable_reconfirm) ? <AlertTriangle /> : <Check />}
            {item.mismatch_reconfirm ? '仍要转存' : item.unavailable_reconfirm ? '忽略核对仍转存' : '转存'}
          </Button>
        ) : null}
      </div>
    </article>
  );
}
