import {
  AlertTriangle, ArrowRight, Ban, BellPlus, Check, CheckCircle2, FolderTree, Loader2, ShieldCheck, SlidersHorizontal, Star, Trash2, X,
} from 'lucide-react';
import { Link } from 'react-router-dom';
import type { ISubscription } from '@/api/subscriptions';
import { MediaCover } from '@/components/app/MediaCover';
import { Select } from '@/components/app/Select';
import { ToneBadge } from '@/components/app/StatusBadge';
import { ConflictButtons } from '@/components/OrganizeConflict';
import { Button } from '@/components/ui/button';
import { confirmAbandon, type ConflictChoice } from '@/lib/conflict';
import { compactEpisodes, episodeLabel, fullTime, mediaTypeLabel, relativeTime } from '@/lib/format';
import { CONFIDENCE_CAP_LABELS, connectionMeta, modeLabels, workerStatus as workerStatusOf } from '@/lib/status';
import { allows, type PostedAction } from '@/lib/taskActions';
import type { IDashboard, IInboxItem, TaskActionName } from '@/lib/types';
import { cn } from '@/lib/utils';
import { shareBadge } from '@/pages/InboxPage/inbox';
import { AiSuggestions } from './AiSuggestions';

export type FrameMotion = 'idle' | 'next' | 'prev' | 'approve';

const FRAME_MOTION_CLASS: Record<FrameMotion, string> = {
  idle: 'animate-rise',
  next: 'animate-frame-next',
  prev: 'animate-frame-prev',
  approve: 'animate-frame-approve',
};

interface ScreeningStageProps {
  item: IInboxItem;
  index: number;
  total: number;
  dirs: string[];
  dirPaths: Record<string, string>;
  /** 手选保存目录（受控，状态提升到 DashboardPage，供键盘 Enter 与按钮共用）。 */
  dir: string;
  onDirChange: (dir: string) => void;
  subscription: ISubscription | null;
  busy: boolean;
  motion?: FrameMotion;
  onOpenDetail: () => void;
  onAct: (action: PostedAction, options?: { dir?: string; conflict?: ConflictChoice }) => void;
  onSubscribe: () => void;
  onIgnoreWork: () => void;
}

/** 35mm 胶片帧风格的季集连续轨：已有集数亮青色，缺集标安全灯红，本次待审集数亮琥珀金。 */
function SeasonFilmStrip({ item, subscription }: { item: IInboxItem; subscription: ISubscription }) {
  const incoming = new Set(item.episodes ?? []);
  const have = new Set(subscription.have);
  const missing = new Set(subscription.missing);
  const count = Math.max(subscription.total ?? 0, subscription.aired ?? 0, ...subscription.have, ...(item.episodes ?? []));
  if (!count) return null;
  const incomingLabel = compactEpisodes(item.episodes ?? []);

  return (
    <div className="mt-4">
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>
          第 {subscription.season} 季收录连续轨（已入库 <b className="font-mono font-semibold text-foreground">{subscription.have.length}</b>
          {subscription.total ? ` / ${subscription.total}` : ''} 集）
        </span>
        <span className="inline-flex flex-wrap items-center gap-2.5 text-[11.5px]">
          <span className="inline-flex items-center gap-1 text-faint">
            <i className="inline-block size-2 rounded-[1px] bg-success/75" />已入库
          </span>
          {missing.size > 0 ? (
            <span className="inline-flex items-center gap-1 text-faint">
              <i className="inline-block size-2 rounded-[1px] bg-destructive/80" />缺集
            </span>
          ) : null}
          {incomingLabel ? (
            <span className="font-mono font-semibold text-primary-ink">本次补齐 {incomingLabel}</span>
          ) : null}
        </span>
      </div>
      {count <= 24 ? (
        <div
          className="grid gap-1"
          style={{ gridTemplateColumns: `repeat(${Math.min(count, 12)}, minmax(0, 1fr))` }}
          role="img"
          aria-label={`第 ${subscription.season} 季共 ${count} 集，已入库 ${subscription.have.length} 集`}
        >
          {Array.from({ length: count }, (_, idx) => idx + 1).map((ep) => {
            const isNow = incoming.has(ep);
            const isHave = have.has(ep);
            const isMiss = missing.has(ep);
            return (
              <span
                key={ep}
                title={`第 ${ep} 集 · ${isNow ? '本次待审' : isHave ? '已入库' : isMiss ? '缺集' : '未播/未收'}`}
                className={cn(
                  'grid h-[22px] place-items-center rounded-sm font-mono text-[11px] tabular-nums transition-colors',
                  isNow
                    ? 'bg-primary font-bold text-primary-foreground shadow-[0_0_12px_color-mix(in_srgb,var(--primary)_45%,transparent)]'
                    : isHave
                      ? 'bg-success/22 font-medium text-success-ink'
                      : isMiss
                        ? 'bg-destructive/26 font-medium text-destructive-ink'
                        : 'bg-muted/80 text-faint',
                )}
              >
                {String(ep).padStart(2, '0')}
              </span>
            );
          })}
        </div>
      ) : (
        <div className="flex h-2 overflow-hidden rounded-sm bg-muted">
          <span className="bg-success" style={{ width: `${Math.min(100, (subscription.have.length / count) * 100)}%` }} />
          <span className="bg-primary" style={{ width: `${Math.min(100, (incoming.size / count) * 100)}%` }} />
        </div>
      )}
    </div>
  );
}

/** 右侧全幅检片舞台：紧凑承接海报、技术规格、判定依据、消息原文与决策操作栏，不留大片空洞。 */
export function ScreeningStage({
  item, index, total, dirs, dirPaths, dir, onDirChange, subscription, busy, motion = 'idle', onOpenDetail, onAct, onSubscribe, onIgnoreWork,
}: ScreeningStageProps) {
  const can = (action: TaskActionName) => allows(item.actions, action);
  const manual = item.state === 'need_manual';
  const epText = episodeLabel(item.season, item.episodes, item.episode_pairs);
  const autoTarget = item.auto_path ?? item.auto_dir ?? '按分类自动存放';
  const autoAlias = item.auto_dir?.split('/')[0] ?? '';
  const share = shareBadge(item.share);
  const pct = Math.round(item.confidence * 100);

  // 判断当前待人工条目是否已有更具体的首选动作，没有时把「核验并处理」提升为主操作
  const hasManualPrimary = manual && (
    can('accept_partial')
    || (can('resolve_conflict') && Boolean(item.organize_conflict))
    || can('reorganize')
    || can('reconcile')
  );
  const detailIsPrimary = manual && !hasManualPrimary;

  const shareSummary = item.share?.kind === 'ed2k'
    ? `电驴云下载 · ${item.share.videos ?? 1} 个文件`
    : item.share?.status === 'unavailable'
      ? '115 分享已失效'
      : item.share?.status === 'issue'
        ? (item.share.note || '115 分享需人工确认')
        : item.share?.videos
          ? `115 分享已探查 ${item.share.videos} 个视频`
          : '115 分享核验正常';

  const verdictTone = manual
    ? 'border-destructive bg-destructive/10'
    : item.advice?.action === 'approve'
      ? 'border-success bg-success/10'
      : item.advice?.action === 'reject'
        ? 'border-border bg-muted/65'
        : 'border-primary bg-primary/10';

  const verdictTitleColor = manual
    ? 'text-destructive-ink'
    : item.advice?.action === 'approve'
      ? 'text-success-ink'
      : item.advice?.action === 'reject'
        ? 'text-muted-foreground'
        : 'text-primary-ink';

  const manualSummary = item.explanation?.text || item.organize_error || item.error || item.reason || '转存或整理阶段出现异常，请先点开核验详情查看具体阶段与日志。';

  return (
    <section className="screening-glow relative flex min-h-0 min-w-0 flex-col bg-background px-4 py-4 sm:px-8 sm:py-6 lg:overflow-y-auto">
      <div className={cn('mx-auto flex w-full max-w-[960px] flex-col lg:my-auto', FRAME_MOTION_CLASS[motion])}>
        {/* 顶部帧编号与来源元信息 */}
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2 font-mono text-xs text-faint sm:mb-4">
          <span className="truncate">
            FRAME {String(index + 1).padStart(2, '0')} / {String(total).padStart(2, '0')}
            {item.source ? ` · 来源 ${item.source}` : ''}
            {' · '}
            <span title={fullTime(item.created_at)}>收到于 {relativeTime(item.created_at)}</span>
          </span>
          <div className="flex flex-wrap items-center gap-2">
            {item.tmdb_matched ? <span className="text-success-ink">TMDB 已匹配</span> : null}
            {item.subscribed ? <span className="text-success-ink">· 已订阅本季</span> : null}
            {manual ? <ToneBadge tone="danger">待人工决策</ToneBadge> : null}
          </div>
        </div>

        {/* 主画幅：移动端左侧 80px 小海报与片名并排，桌面端 184px 大画幅海报 */}
        <div className="flex flex-col gap-4 sm:grid sm:grid-cols-[184px_minmax(0,1fr)] sm:items-start sm:gap-7">
          <div className="flex items-start gap-4 sm:block">
            <div className="relative w-20 shrink-0 sm:w-[184px]">
              <button
                type="button"
                onClick={onOpenDetail}
                aria-label={`查看 ${item.title ?? '任务'} 完整详情`}
                className="group block w-full text-left outline-none"
              >
                <MediaCover
                  title={item.title}
                  posterPath={item.poster_path}
                  mediaType={item.media_type}
                  quality="w342"
                  className="rounded-md shadow-xl ring-1 ring-border transition-transform duration-300 ease-(--ease-out-strong) group-hover:-translate-y-0.5"
                />
              </button>
              {item.rating ? (
                <span className="pointer-events-none absolute right-1.5 top-1.5 inline-flex items-center gap-0.5 rounded-sm bg-black/82 px-1.5 py-0.5 font-mono text-[11px] font-bold text-[#e5a93c] sm:right-2 sm:top-2 sm:gap-1 sm:text-xs">
                  <Star className="size-2.5 fill-current sm:size-3" />{item.rating.toFixed(1)}
                </span>
              ) : null}
            </div>

            <div className="min-w-0 flex-1 sm:hidden">
              <h1 className="font-serif text-xl font-bold leading-snug tracking-[0.01em] text-foreground">
                {item.title || '尚未识别片名'}
              </h1>
              <div className="mt-1 font-mono text-xs text-faint">
                {[item.year, mediaTypeLabel(item.media_type), epText].filter(Boolean).join(' · ')}
              </div>
              <div className="mt-1.5 font-mono text-xs text-muted-foreground">
                {[item.resolution, item.size].filter(Boolean).join(' · ')}
              </div>
              <div className={cn('mt-1 text-xs', item.share?.status === 'unavailable' ? 'text-destructive-ink' : 'text-faint')}>
                {shareSummary}
              </div>
            </div>
          </div>

          <div className="flex min-w-0 flex-col">
            <div className="hidden flex-wrap items-baseline gap-x-3 gap-y-1 sm:flex">
              <h1 className="font-serif text-2xl font-bold leading-tight tracking-[0.01em] text-foreground sm:text-[28px]">
                {item.title || '尚未识别片名'}
              </h1>
              {item.year ? <span className="font-mono text-sm text-faint">{item.year}</span> : null}
            </div>

            {/* 35mm 技术规格栏（桌面与平板） */}
            <div className="mt-3 hidden flex-wrap items-center gap-x-3 gap-y-1.5 border-y border-border py-2.5 font-mono text-xs text-muted-foreground sm:flex">
              <strong className="font-semibold text-foreground">{mediaTypeLabel(item.media_type)}</strong>
              {epText ? <><span className="text-faint">/</span><strong className="font-semibold text-primary-ink">{epText}</strong></> : null}
              {item.resolution ? <><span className="text-faint">/</span><strong className="font-semibold text-foreground">{item.resolution}</strong></> : null}
              {item.size ? <><span className="text-faint">/</span><strong className="font-semibold text-foreground">{item.size}</strong></> : null}
              <span className="text-faint">/</span>
              <span className={cn(item.share?.status === 'unavailable' && 'text-destructive-ink')}>{shareSummary}</span>
            </div>

            {/* 版本特征与告警徽标 */}
            {(item.release_tags?.length || item.fallback || item.confidence_caps.length || share || item.version) ? (
              <div className="mt-3 flex flex-wrap items-center gap-1.5">
                {item.version ? (
                  <ToneBadge tone={item.version.best ? 'success' : 'neutral'} dot={false}>
                    {item.version.best ? `推荐版本（共 ${item.version.count} 个）` : `已有更优版本（共 ${item.version.count} 个）`}
                  </ToneBadge>
                ) : null}
                {item.release_tags?.map((tag) => (
                  <span key={tag} className="rounded-sm bg-muted px-2 py-0.5 text-[11.5px] font-medium text-muted-foreground">
                    {tag}
                  </span>
                ))}
                {share ? <ToneBadge tone={share.tone}>{share.label}</ToneBadge> : null}
                {item.fallback ? <ToneBadge tone="warning">AI 识别降级</ToneBadge> : null}
                {item.confidence_caps.filter((c) => c !== 'parse_fallback').map((cap) => (
                  <ToneBadge key={cap} tone="warning">{CONFIDENCE_CAP_LABELS[cap] ?? cap}</ToneBadge>
                ))}
              </div>
            ) : null}

            {/* AI 判定或人工冲突说明块 */}
            <div className={cn('mt-3 rounded-md border-l-[3px] px-3.5 py-2.5 sm:mt-4 sm:px-4 sm:py-3', verdictTone)}>
              <div className="mb-1 flex flex-wrap items-center justify-between gap-2">
                <span className={cn('inline-flex items-center gap-1.5 text-[13px] font-semibold', verdictTitleColor)}>
                  {manual ? <AlertTriangle className="size-3.5 shrink-0" /> : null}
                  {manual
                    ? (item.explanation?.label ? `待人工处理 · 建议：${item.explanation.label}` : '异常拦截 · 需要人工核验')
                    : item.advice
                      ? `${item.advice.source === 'ai' ? 'AI 判定' : '规则判定'} · ${item.advice.label}`
                      : '识别置信评估'}
                </span>
                <span className="font-mono text-xs text-muted-foreground tabular-nums">匹配置信度 {pct}%</span>
              </div>
              <p className="text-[13.5px] leading-6 text-foreground/95">
                {manual
                  ? manualSummary
                  : (item.advice?.text || item.reason || '信息识别完整，核对下方目标路径无误后即可直接转存到 115。')}
              </p>
              {!manual && item.reason && item.advice?.text && item.reason.trim() !== item.advice.text.trim() ? (
                <p className="mt-1.5 border-t border-border/60 pt-1.5 text-xs leading-5 text-muted-foreground">
                  <span className="mr-1.5 font-medium text-foreground/85">识别说明：</span>
                  {item.reason}
                </p>
              ) : null}
            </div>

            {/* 追剧连续轨（仅匹配到现有订阅时展示） */}
            {subscription ? <SeasonFilmStrip item={item} subscription={subscription} /> : null}

            {/* Telegram 原始消息节选 */}
            {item.preview ? (
              <div className="mt-3.5 rounded-md bg-muted/75 px-3.5 py-2.5">
                <span className="mb-1 block text-[11.5px] text-faint">Telegram 原始消息节选</span>
                <p className="line-clamp-3 whitespace-pre-line break-words font-mono text-xs leading-relaxed text-muted-foreground">
                  {item.preview}
                </p>
              </div>
            ) : null}

            {/* 115 分享探查详情补充 */}
            {item.share?.note ? (
              <div className="mt-2.5 rounded-md bg-card/70 px-3.5 py-2 text-xs text-muted-foreground">
                <span className="mr-2 font-mono text-[11px] text-faint">分享探查</span>
                <span>{item.share.note}</span>
              </div>
            ) : null}
          </div>
        </div>

        {/* 决策动作台：紧承判定与原始消息下方，缩短视线与操作距离 */}
        <div className="mt-5 flex flex-col gap-3 border-t border-border pt-4 sm:mt-6 sm:flex-row sm:items-end sm:justify-between">
          <div className="min-w-0 sm:max-w-[300px] sm:flex-1">
            <span className="mb-1 block text-[11.5px] text-faint">
              {can('approve') && dirs.length > 1 ? '115 保存目录（留空按分类自动落盘）' : '115 目标落盘路径'}
            </span>
            {can('approve') && dirs.length > 1 ? (
              <Select
                value={dir}
                onValueChange={onDirChange}
                aria-label="115 保存目录"
                className="w-full font-mono text-xs"
                placeholder={`自动 · ${autoTarget}`}
                fallback={{ value: autoAlias, label: `${autoTarget} · 自动` }}
                options={dirs.map((d) => ({ value: d, label: dirPaths[d] ? `${d}（${dirPaths[d]}）` : d }))}
              />
            ) : (
              <div className="truncate rounded-md bg-muted/75 px-3 py-2 font-mono text-xs text-foreground">
                {autoTarget}
              </div>
            )}
          </div>

          <div className="flex flex-col-reverse gap-2 sm:flex-row sm:flex-wrap sm:items-center sm:justify-end">
            {/* 次级操作组：手机端两两自动换行齐平，桌面端紧凑同行 */}
            <div className="flex w-full flex-wrap gap-2 [&>*]:min-w-[calc(50%-0.25rem)] [&>*]:flex-1 sm:w-auto sm:[&>*]:min-w-0 sm:[&>*]:flex-none">
              {!detailIsPrimary ? (
                <Button size="default" variant="outline" disabled={busy} onClick={onOpenDetail}>
                  <SlidersHorizontal className="size-3.5" />
                  <span>{can('correct') ? '修正 / 详情' : '详情'}</span>
                </Button>
              ) : null}
              {can('subscribe') ? (
                <Button size="default" variant="outline" disabled={busy} onClick={onSubscribe} title="订阅这部剧这一季，之后的新集自动转存">
                  <BellPlus className="size-3.5" />
                  <span>追这部剧</span>
                </Button>
              ) : null}
              {can('ignore_work') ? (
                <Button
                  size="default"
                  variant="outline"
                  disabled={busy}
                  className="text-destructive-ink not-disabled:hover:bg-destructive/12"
                  onClick={onIgnoreWork}
                  title="忽略整部作品，之后收到该作品的消息直接过滤，且一并忽略待审批中的同作品条目"
                >
                  <Ban className="size-3.5" />
                  <span>不再接收</span>
                </Button>
              ) : null}
              {can('abandon') ? (
                <Button
                  size="default"
                  variant="outline"
                  disabled={busy}
                  className="text-destructive-ink not-disabled:hover:bg-destructive/12"
                  onClick={() => void confirmAbandon(item.title, item.transfer_partial).then((ok) => { if (ok) onAct('abandon'); })}
                >
                  <Trash2 className="size-3.5" />放弃
                </Button>
              ) : null}
              {can('dismiss') ? (
                <Button size="default" variant="outline" disabled={busy} className="text-destructive-ink not-disabled:hover:bg-destructive/12"
                  onClick={() => onAct('dismiss')}>
                  <X className="size-3.5" />忽略
                </Button>
              ) : null}
              {can('reject') ? (
                <Button size="default" variant="outline" disabled={busy} className="text-destructive-ink not-disabled:hover:bg-destructive/12"
                  onClick={() => onAct('reject')}>
                  <X className="size-3.5" />忽略
                </Button>
              ) : null}
            </div>

            {/* 主操作组：保证待确认与待人工态都有唯一醒目的主操作 */}
            {can('reconcile') ? (
              <Button size="lg" variant={manual && !can('accept_partial') && !can('reorganize') ? 'default' : 'outline'} disabled={busy}
                onClick={() => onAct('reconcile')} className="w-full sm:w-auto">
                <ShieldCheck className="size-4" />核验转存
              </Button>
            ) : null}
            {can('accept_partial') ? (
              <Button size="lg" disabled={busy} onClick={() => onAct('accept_partial')} className="w-full sm:w-auto">
                <Check className="size-4" />按已到的{item.transfer_partial ? ` ${item.transfer_partial.landed} 个` : '文件'}继续
              </Button>
            ) : null}
            {can('resolve_conflict') && item.organize_conflict ? (
              <ConflictButtons
                conflict={item.organize_conflict}
                busy={busy}
                onChoose={(choice) => onAct('resolve_conflict', { conflict: choice })}
              />
            ) : can('reorganize') ? (
              <Button size="lg" variant={manual ? 'default' : 'outline'} disabled={busy} onClick={() => onAct('reorganize')} className="w-full sm:w-auto">
                <FolderTree className="size-4" />重新整理
              </Button>
            ) : null}
            {detailIsPrimary ? (
              <Button size="lg" disabled={busy} onClick={onOpenDetail} className="w-full px-5 sm:w-auto">
                <SlidersHorizontal className="size-4" />
                <span>核验并处理</span>
              </Button>
            ) : null}
            {can('approve') ? (
              <Button size="lg" disabled={busy} onClick={() => onAct('approve', { dir })} className="w-full px-5 sm:w-auto">
                {busy ? <Loader2 className="size-4 animate-spin" /> : <Check className="size-4" strokeWidth={2.5} />}
                <span>{busy ? '正在加入队列…' : '确认转存至 115'}</span>
              </Button>
            ) : null}
          </div>
        </div>
      </div>
    </section>
  );
}

/** 队列清空时的暗房静默态：展示当日吞吐、连接健康与 AI 建议，不留空白大洞。 */
export function EmptyScreeningStage({ dashboard }: { dashboard: IDashboard | null }) {
  const workerStatus = workerStatusOf(dashboard?.runtime.worker);
  return (
    <section className="screening-glow flex min-h-0 min-w-0 flex-col justify-between bg-background px-6 py-7 sm:px-10 sm:py-9 lg:overflow-y-auto">
      <div className="mx-auto w-full max-w-3xl lg:my-auto">
        <div className="inline-flex items-center gap-2 rounded-sm bg-success/14 px-2.5 py-1 font-mono text-xs font-medium text-success-ink">
          <CheckCircle2 className="size-3.5" />
          <span>QUEUE CLEAR · {dashboard ? (modeLabels[dashboard.mode] ?? dashboard.mode) : '同步中'}</span>
        </div>
        <h1 className="mt-4 font-serif text-2xl font-bold tracking-[0.01em] text-foreground sm:text-3xl">
          检片台已全部清空
        </h1>
        <p className="mt-2 max-w-xl text-sm leading-6 text-muted-foreground">
          所有需要确认或人工核验的资源都已处理完毕。Telegram 监听持续运行中，收到新资源后会实时推送到左侧片条队列。
        </p>

        {dashboard ? (
          <div className="mt-6 grid grid-cols-2 gap-4 border-y border-border py-5 sm:grid-cols-4">
            <div>
              <div className="text-xs text-faint">24 小时接收</div>
              <div className="mt-1 font-serif text-2xl font-bold tabular-nums text-foreground">{dashboard.recent?.received_24h ?? 0}</div>
            </div>
            <div>
              <div className="text-xs text-faint">24 小时入库</div>
              <div className="mt-1 font-serif text-2xl font-bold tabular-nums text-success-ink">{dashboard.recent?.done_24h ?? 0}</div>
            </div>
            <div>
              <div className="text-xs text-faint">累计已入库</div>
              <div className="mt-1 font-serif text-2xl font-bold tabular-nums text-foreground">{dashboard.done}</div>
            </div>
            <div>
              <div className="text-xs text-faint">失败待查</div>
              <div className={cn('mt-1 font-serif text-2xl font-bold tabular-nums', dashboard.failed > 0 ? 'text-destructive-ink' : 'text-foreground')}>
                {dashboard.failed}
              </div>
            </div>
          </div>
        ) : null}

        <div className="mt-6 grid gap-5 xl:grid-cols-2">
          <AiSuggestions />
          {dashboard ? (
            <div className="rounded-lg bg-card p-5 shadow-card">
              <div className="mb-3 flex items-center justify-between">
                <h2 className="text-sm font-semibold text-foreground">链路连接状态</h2>
                <Link to="/config" className="inline-flex items-center gap-1 text-xs font-medium text-primary-ink hover:underline">
                  配置<ArrowRight className="size-3" />
                </Link>
              </div>
              <div className="divide-y divide-border/70">
                <div className="flex items-center justify-between py-2 text-xs first:pt-0">
                  <span className="text-foreground/90">后台 Worker</span>
                  <ToneBadge tone={connectionMeta(workerStatus).tone}>{connectionMeta(workerStatus).label}</ToneBadge>
                </div>
                {Object.entries(dashboard.connections).map(([key, conn]) => {
                  const meta = connectionMeta(conn.status);
                  return (
                    <div key={key} className="flex items-center justify-between py-2 text-xs last:pb-0">
                      <span className="text-foreground/90">{conn.label}</span>
                      <ToneBadge tone={meta.tone}>{meta.label}</ToneBadge>
                    </div>
                  );
                })}
              </div>
            </div>
          ) : null}
        </div>

        <div className="mt-6 flex flex-wrap items-center gap-3 pt-2">
          <Button asChild variant="default">
            <Link to="/library">浏览媒体库<ArrowRight className="size-4" /></Link>
          </Button>
          <Button asChild variant="outline">
            <Link to="/tasks">查看任务</Link>
          </Button>
          <Button asChild variant="outline">
            <Link to="/subscriptions">管理追剧订阅</Link>
          </Button>
        </div>
      </div>
    </section>
  );
}
