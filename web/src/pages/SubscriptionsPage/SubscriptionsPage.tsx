import {
  Ban, BellPlus, BellRing, ChevronDown, ChevronLeft, ChevronRight, CircleAlert, Flag, Lightbulb, Loader2, Search, Trash2, Undo2, X,
} from 'lucide-react';
import { useId, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { toast } from 'sonner';
import { subscriptionApi, type IIgnoredWork, type IResolveResp, type IShowCandidate, type ISubscription } from '@/api/subscriptions';
import { SideBackdrop } from '@/components/app/Backdrop';
import { EpisodeProgress } from '@/components/app/EpisodeProgress';
import { ErrorState } from '@/components/app/ErrorState';
import { MediaCover } from '@/components/app/MediaCover';
import { Page } from '@/components/app/Page';
import { Segmented } from '@/components/app/Segmented';
import { Select } from '@/components/app/Select';
import { ToneBadge } from '@/components/app/StatusBadge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { useAsync } from '@/hooks/useAsync';
import { toneWash, usePosterTone } from '@/hooks/usePosterTone';
import { compactEpisodes } from '@/lib/format';
import { MEDIA_TYPE_LABELS } from '@/lib/status';
import { announceSubscription } from '@/lib/subscriptions';
import { cn, errorMessage } from '@/lib/utils';

/** 后端分类「电视剧」与全站「剧集」术语统一。 */
const categoryLabel = (c: string) => (c === '电视剧' ? '剧集' : c);

/** TMDB 查找候选行：融入添加栏下方细线列表，避免面板套卡片的双重边框。 */
function CandidateRow({ candidate, wanted, onSubscribe, busy }: {
  candidate: IShowCandidate; wanted: number | null; busy: boolean;
  onSubscribe: (season: number, total: number | null) => void;
}) {
  const seasons = candidate.seasons;
  const initial = seasons.some((s) => s.season === wanted) ? wanted : seasons.at(-1)?.season ?? wanted ?? 1;
  const [season, setSeason] = useState(String(initial));
  const picked = seasons.find((s) => String(s.season) === season);

  return (
    <div className="flex flex-col gap-3 py-3.5 first:pt-2 last:pb-0 sm:flex-row sm:items-center">
      <div className="flex min-w-0 flex-1 gap-3.5">
        <MediaCover title={candidate.title} posterPath={candidate.poster_path} mediaType="tv" quality="w185" className="w-12 shrink-0 rounded-sm shadow-sm" />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span className="truncate font-serif text-[15px] font-bold text-foreground">{candidate.title}</span>
            {candidate.year ? <span className="font-mono text-xs text-faint">{candidate.year}</span> : null}
            <span className="font-mono text-[11px] text-faint">TMDB #{candidate.tmdbid}</span>
          </div>
          {candidate.original_title && candidate.original_title !== candidate.title ? (
            <p className="truncate text-xs text-faint">{candidate.original_title}</p>
          ) : null}
          {candidate.overview ? (
            <p className="mt-1 line-clamp-2 text-xs leading-5 text-muted-foreground">{candidate.overview}</p>
          ) : null}
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-2 sm:pl-2">
        {seasons.length ? (
          <Select
            value={season}
            onValueChange={setSeason}
            aria-label="选择季"
            className="flex-1 font-mono text-xs sm:w-36 sm:flex-none"
            options={seasons.map((s) => ({ value: String(s.season), label: `第 ${s.season} 季${s.episodes ? ` · ${s.episodes} 集` : ''}` }))}
          />
        ) : null}
        <Button size="sm" disabled={busy} onClick={() => onSubscribe(Number(season), picked?.episodes ?? null)}>
          <BellPlus />订阅
        </Button>
      </div>
    </div>
  );
}

/** 单部追剧胶片目录行：左侧 3px 状态条 + 52px 海报 + 衬线片名与 35mm 季集收录连续轨。 */
function SubscriptionRow({ item, busy, onRemove, onReopen }: {
  item: ISubscription; busy: boolean; onRemove: () => void; onReopen: () => void;
}) {
  const finished = item.finished;
  const tone = usePosterTone(item.poster_path);
  const total = item.total ?? item.aired;
  const hasMissing = !finished && item.missing.length > 0;
  const railColor = finished
    ? 'before:bg-muted-foreground/30'
    : hasMissing
      ? 'before:bg-destructive'
      : 'before:bg-success';

  return (
    <div
      className={cn(
        'relative isolate flex items-start gap-3.5 overflow-hidden px-4 py-4 transition-colors before:absolute before:bottom-3 before:left-0 before:top-3 before:w-[3px] before:rounded-r-sm sm:gap-4 sm:px-5',
        railColor,
        finished ? 'bg-card/60' : 'hover:bg-accent/35',
      )}
      style={toneWash(tone, 0.1)}
    >
      <SideBackdrop path={item.backdrop_path} className="-z-10" />
      <MediaCover
        title={item.title}
        posterPath={item.poster_path}
        mediaType="tv"
        quality="w185"
        className={cn('w-12 shrink-0 rounded-sm shadow-card sm:w-[52px]', finished && 'opacity-60 grayscale')}
      />
      <div className="min-w-0 flex-1">
        <div className="flex items-start justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
            <h3 className="truncate font-serif text-[16px] font-bold leading-snug text-foreground">
              {item.title}
            </h3>
            <span className="shrink-0 font-mono text-xs font-semibold text-primary-ink">
              S{String(item.season).padStart(2, '0')}
            </span>
            <span className="rounded-sm bg-muted px-1.5 py-px font-mono text-[11px] leading-5 text-muted-foreground">
              {categoryLabel(item.category)}
            </span>
            {finished ? (
              <ToneBadge tone="neutral" dot={false}><Flag className="size-3" />已完结</ToneBadge>
            ) : item.auto ? (
              <ToneBadge tone="success">新集自动转存</ToneBadge>
            ) : (
              <ToneBadge tone="neutral">只提醒缺集</ToneBadge>
            )}
            {!item.tmdbid ? <ToneBadge tone="warning" className="max-sm:hidden">按片名匹配</ToneBadge> : null}
          </div>

          <div className="-mr-1.5 -mt-1 flex shrink-0 items-center gap-1">
            {finished ? (
              <Button variant="outline" size="sm" disabled={busy} onClick={onReopen} title="恢复自动转存与缺集巡检（如出了特别篇）">
                <Undo2 /><span className="max-sm:hidden">继续订阅</span>
              </Button>
            ) : null}
            <Button
              variant="ghost"
              size="icon"
              disabled={busy}
              onClick={onRemove}
              aria-label={`删除订阅《${item.title}》`}
              title={finished ? '删除订阅' : '取消订阅'}
              className="size-9 shrink-0 text-destructive-ink/80 not-disabled:hover:bg-destructive/12 not-disabled:hover:text-destructive-ink sm:size-8"
            >
              <Trash2 />
            </Button>
          </div>
        </div>

        {finished ? (
          <p className="mt-1.5 font-mono text-xs text-muted-foreground">
            {finished.episodes} 集全部入库 · {finished.date} 自动结束订阅
          </p>
        ) : (
          <>
            <EpisodeProgress
              have={item.have}
              missing={item.missing}
              total={item.total}
              aired={item.aired}
              className="mt-2.5 max-w-xl"
            />
            <div className="mt-2 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 font-mono text-xs text-muted-foreground tabular-nums">
              <span>
                <b className="font-semibold text-foreground">{String(item.have.length).padStart(2, '0')}</b>
                {total ? ` / ${String(total).padStart(2, '0')}` : ''} 集已入库
              </span>
              {item.missing.length ? (
                <>
                  <span className="text-faint">/</span>
                  <span className="font-semibold text-destructive-ink">缺 {compactEpisodes(item.missing)}</span>
                </>
              ) : null}
              {item.aired ? (
                <>
                  <span className="text-faint">/</span>
                  <span className="text-faint">TMDB 已播 {item.aired} 集</span>
                </>
              ) : null}
            </div>
          </>
        )}
      </div>
    </div>
  );
}

/** 已完结归档折叠区：默认收起，避免历史完结剧目拉长主列表。 */
export function FinishedArchiveSection({ count, defaultOpen = false, children }: {
  count: number;
  defaultOpen?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const contentId = useId();

  return (
    <section className="overflow-hidden rounded-lg bg-card/85 shadow-card">
      <h2>
        <button
          type="button"
          aria-expanded={open}
          aria-controls={contentId}
          onClick={() => setOpen((v) => !v)}
          className="group flex min-h-11 w-full cursor-pointer items-center justify-between gap-3 px-4 py-3 text-left transition-colors hover:bg-accent/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/50 sm:px-5"
        >
          <span className="flex min-w-0 items-center gap-2">
            <Flag className="size-3.5 shrink-0 text-muted-foreground transition-colors group-hover:text-foreground" />
            <span className="text-[13px] font-semibold text-muted-foreground transition-colors group-hover:text-foreground">已完结归档</span>
            <span className="font-mono text-[11.5px] font-normal text-faint tabular-nums">{count} 部</span>
          </span>
          <span className="flex shrink-0 items-center gap-2.5 text-xs font-normal text-faint">
            <span className="hidden font-mono text-[11.5px] sm:inline">播完且全部入库后自动结束</span>
            <ChevronDown
              className={cn(
                'size-4 shrink-0 text-muted-foreground transition-transform duration-200 group-hover:text-foreground',
                open && 'rotate-180',
              )}
            />
          </span>
        </button>
      </h2>
      {open ? (
        <div
          id={contentId}
          className="divide-y divide-border/70 border-t border-border/75"
        >
          {children}
        </div>
      ) : null}
    </section>
  );
}

const IGNORED_PAGE = 8;

export default function SubscriptionsPage() {
  const subs = useAsync(() => subscriptionApi.list(), [], '读取订阅失败');
  const ignoredWorks = useAsync(() => subscriptionApi.ignoredWorks(), [], '读取不再接收的作品失败');
  const data = subs.data;
  const ignored = ignoredWorks.data?.items;
  const [query, setQuery] = useState('');
  const [resolved, setResolved] = useState<IResolveResp | null>(null);
  const [searching, setSearching] = useState(false);
  // 按动作对象加锁：只禁用正在操作的那一行，不锁整页所有订阅/建议。
  const [busyKeys, setBusyKeys] = useState<Set<string>>(new Set());
  const [category, setCategory] = useState('');
  const [page, setPage] = useState(0);
  const ignoredPages = Math.max(1, Math.ceil((ignored?.length ?? 0) / IGNORED_PAGE));
  const ignoredPage = Math.min(page, ignoredPages - 1);

  const subKey = (x: { title: string; season: number; tmdbid?: number | null }) =>
    `sub:${x.tmdbid ?? x.title}:${x.season}`;
  const ignoredKey = (x: { title: string; tmdbid?: number | null; kind?: string | null }) =>
    `ign:${x.kind ?? ''}:${x.tmdbid ?? x.title}`;
  const candidateKey = (c: { tmdbid?: number | null; title: string }) => `cand:${c.tmdbid ?? c.title}`;
  const isBusy = (key: string) => busyKeys.has(key);

  const load = () => { subs.reload(); ignoredWorks.reload(); };
  const run = async (key: string, fn: () => Promise<unknown>, done: string, failed: string) => {
    setBusyKeys((prev) => new Set(prev).add(key));
    try {
      await fn();
      toast.success(done);
      load();
    } catch (e) {
      toast.error(errorMessage(e, failed));
    } finally {
      setBusyKeys((prev) => { const next = new Set(prev); next.delete(key); return next; });
    }
  };

  const search = async () => {
    if (!query.trim()) return;
    setSearching(true);
    try {
      setResolved(await subscriptionApi.resolve(query.trim()));
    } catch (e) {
      toast.error(errorMessage(e, '查找失败'));
    } finally {
      setSearching(false);
    }
  };

  const subscribe = async (item: { title: string; season: number; tmdbid?: number | null; total?: number | null }, key: string) => {
    setBusyKeys((prev) => new Set(prev).add(key));
    try {
      const r = await subscriptionApi.add(item);
      announceSubscription(r.subscription, r.pending);
      setResolved(null);
      setQuery('');
      load();
    } catch (e) {
      toast.error(errorMessage(e, '订阅失败'));
    } finally {
      setBusyKeys((prev) => { const next = new Set(prev); next.delete(key); return next; });
    }
  };

  const dismiss = (item: { title: string; season: number; tmdbid: number | null }) => run(
    subKey(item),
    () => subscriptionApi.dismissSuggestion(item), `不再建议订阅《${item.title}》第 ${item.season} 季`, '操作失败',
  );
  const remove = (item: ISubscription) => run(
    subKey(item),
    () => subscriptionApi.remove({ title: item.title, season: item.season, tmdbid: item.tmdbid }),
    `已取消订阅《${item.title}》第 ${item.season} 季`, '取消订阅失败',
  );
  const reopen = (item: ISubscription) => run(
    subKey(item),
    () => subscriptionApi.reopen({ title: item.title, season: item.season, tmdbid: item.tmdbid }),
    `已继续订阅《${item.title}》第 ${item.season} 季`, '操作失败',
  );
  const restore = (item: IIgnoredWork) => run(
    ignoredKey(item), () => subscriptionApi.unignoreWork(item), `已恢复接收《${item.title}》`, '恢复失败',
  );

  const allItems = data?.items ?? [];
  const categories = [...new Set(allItems.map((i) => i.category))];
  const shown = allItems.filter((i) => !category || i.category === category);
  const active = shown.filter((i) => !i.finished);
  const finished = shown.filter((i) => i.finished);
  const totalActive = allItems.filter((i) => !i.finished).length;
  const totalMissing = allItems.reduce((sum, i) => sum + (i.finished ? 0 : i.missing.length), 0);
  const totalFinished = allItems.filter((i) => i.finished).length;

  const renderRow = (item: ISubscription) => (
    <SubscriptionRow
      key={`${item.tmdbid ?? item.title}-${item.season}`}
      item={item}
      busy={isBusy(subKey(item))}
      onRemove={() => void remove(item)}
      onReopen={() => void reopen(item)}
    />
  );

  return (
    <Page
      title="追剧订阅"
      description="订阅剧集的新集将自动接力转存，并按季追踪缺集连续轨。"
      actions={data ? (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-xs text-muted-foreground tabular-nums">
          <span>在追 <b className="font-semibold text-foreground">{totalActive}</b> 部</span>
          {totalMissing > 0 ? (
            <>
              <span className="text-faint">/</span>
              <span className="text-destructive-ink">缺 <b className="font-semibold">{totalMissing}</b> 集</span>
            </>
          ) : null}
          {totalFinished > 0 ? (
            <>
              <span className="text-faint">/</span>
              <span>已完结 <b className="font-semibold text-foreground">{totalFinished}</b> 部</span>
            </>
          ) : null}
        </div>
      ) : null}
    >
      {subs.error && !data ? (
        <ErrorState title="订阅读取失败" error={subs.error} onRetry={subs.reload} retrying={subs.loading} className="mb-5" />
      ) : null}

      {data?.inactive.length ? (
        <div role="alert" className="mb-5 flex items-start gap-3 rounded-lg border-l-[3px] border-warning bg-warning/10 px-4 py-3 text-sm">
          <CircleAlert className="mt-0.5 size-4 shrink-0 text-warning-ink" />
          <p className="min-w-0 leading-6">
            「{data.inactive.join('」「')}」的放行方式是「规则判断」，订阅的新集仍会等你确认。
            可在 <Link to="/config?tab=sources" className="font-medium text-primary-ink hover:underline">设置 → 监听来源</Link> 改为「规则 + 订阅放行」。
          </p>
        </div>
      ) : null}

      {/* 顶部快速解析添加条：无双层卡片嵌套 */}
      <section className="mb-6 rounded-lg bg-card px-4 py-4 shadow-card sm:px-5">
        <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <span className="text-[13px] font-semibold text-foreground">添加订阅</span>
            <span className="hidden font-mono text-[11.5px] text-faint sm:inline">AI 解析片名与季数 · 自动匹配 TMDB</span>
          </div>
          {resolved ? (
            <button
              type="button"
              onClick={() => setResolved(null)}
              className="inline-flex items-center gap-1 text-xs text-faint hover:text-foreground"
            >
              <X className="size-3.5" />收起结果
            </button>
          ) : null}
        </div>
        <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); void search(); }}>
          <div className="relative flex-1">
            <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="输入片名或一句话，如：我在追《人生切割术》第二季"
              className="pl-9"
              aria-label="在追的剧"
            />
          </div>
          <Button type="submit" disabled={searching || !query.trim()} className="px-4">
            {searching ? <Loader2 className="animate-spin" /> : <BellPlus />}
            <span>查找剧集</span>
          </Button>
        </form>

        {resolved ? (
          <div className="mt-3.5 border-t border-border/80 pt-2">
            {resolved.candidates.length ? (
              <div className="divide-y divide-border/70">
                {resolved.candidates.map((c) => (
                  <CandidateRow
                    key={c.tmdbid}
                    candidate={c}
                    wanted={resolved.query.season}
                    busy={isBusy(candidateKey(c))}
                    onSubscribe={(season, total) =>
                      void subscribe({ title: c.title, season, tmdbid: c.tmdbid, total }, candidateKey(c))}
                  />
                ))}
              </div>
            ) : (
              <div className="flex flex-col gap-2.5 py-2.5 text-sm sm:flex-row sm:items-center sm:justify-between">
                <p className="text-xs leading-5 text-muted-foreground">
                  {resolved.tmdb ? 'TMDB 未找到匹配剧集；仍可按规范片名订阅，识别片名一致时自动放行。' : '未配置 TMDB，无法检索候选；可先按片名订阅。'}
                </p>
                {resolved.query.title ? (
                  <Button
                    size="sm"
                    variant="outline"
                    className="shrink-0 self-start sm:self-auto"
                    disabled={isBusy('title-subscribe')}
                    onClick={() => void subscribe(
                      { title: resolved.query.title, season: resolved.query.season ?? 1 }, 'title-subscribe')}
                  >
                    <BellPlus />按片名订阅《{resolved.query.title}》S{String(resolved.query.season ?? 1).padStart(2, '0')}
                  </Button>
                ) : null}
              </div>
            )}
          </div>
        ) : null}
      </section>

      {/* 主工作区：左侧 35mm 追剧连续轨目录 + 右侧建议与屏蔽轨 */}
      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_340px] lg:items-start">
        <div className="min-w-0 space-y-5">
          {/* 列表标头与图例 */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-3">
              <h2 className="inline-flex items-center gap-2 text-sm font-semibold text-foreground">
                <BellRing className="size-4 text-primary-ink" />
                在追目录
              </h2>
              {categories.length > 1 ? (
                <Segmented
                  label="类型"
                  size="sm"
                  value={category}
                  onChange={setCategory}
                  options={['', ...categories].map((c) => ({
                    value: c,
                    label: (
                      <>
                        {c ? categoryLabel(c) : '全部'}
                        <span className="font-mono text-[11px] tabular-nums text-faint">
                          {allItems.filter((i) => !c || i.category === c).length}
                        </span>
                      </>
                    ),
                  }))}
                />
              ) : null}
            </div>
            <div className="flex items-center gap-3 text-[11.5px] text-faint">
              <span className="inline-flex items-center gap-1.5">
                <i className="inline-block size-2 rounded-[1px] bg-success/80" />已入库
              </span>
              <span className="inline-flex items-center gap-1.5">
                <i className="inline-block size-2 rounded-[1px] bg-destructive/80" />缺集
              </span>
              <span className="inline-flex items-center gap-1.5">
                <i className="inline-block size-2 rounded-[1px] bg-muted-foreground/30" />未播
              </span>
            </div>
          </div>

          {!data ? (
            subs.error ? (
              <p className="text-sm text-muted-foreground">读取失败，请点击上方重试。</p>
            ) : (
              <div className="space-y-3">
                {[0, 1, 2].map((i) => <Skeleton key={i} className="h-24 rounded-lg" />)}
              </div>
            )
          ) : active.length ? (
            <div className="divide-y divide-border/75 overflow-hidden rounded-lg bg-card shadow-card">
              {active.map(renderRow)}
            </div>
          ) : allItems.length ? (
            <div className="rounded-lg bg-card px-5 py-8 text-center text-sm text-muted-foreground shadow-card">
              这个类型目前没有在追的剧集。
            </div>
          ) : (
            <div className="rounded-lg bg-card px-5 py-10 text-center text-sm text-muted-foreground shadow-card">
              还没有订阅。在检片台点「追这部剧」，或在上方输入剧名快速添加。
            </div>
          )}

          {finished.length ? (
            <FinishedArchiveSection count={finished.length}>
              {finished.map(renderRow)}
            </FinishedArchiveSection>
          ) : null}
        </div>

        {/* 右侧辅助轨：订阅建议 + 不再接收 */}
        <aside className="min-w-0 space-y-5">
          <section className="overflow-hidden rounded-lg bg-card shadow-card">
            <div className="flex items-center justify-between border-b border-border/80 px-4 py-3">
              <h2 className="inline-flex items-center gap-2 text-[13px] font-semibold text-foreground">
                <Lightbulb className="size-4 text-primary-ink" />订阅建议
              </h2>
              <span className="font-mono text-[11px] text-faint">满 3 集自动提示</span>
            </div>
            <div className="px-4 py-3">
              {!data ? (
                subs.error ? null : <Skeleton className="h-16" />
              ) : data.suggestions.length ? (
                <div className="divide-y divide-border/70">
                  {data.suggestions.map((s) => (
                    <div key={`${s.tmdbid ?? s.title}-${s.season}`} className="py-3 first:pt-0 last:pb-0">
                      <p className="text-[13px] leading-5 text-foreground/95">{s.text}</p>
                      <div className="mt-2.5 flex flex-wrap items-center gap-2">
                        <Button
                          size="sm"
                          disabled={isBusy(subKey(s))}
                          onClick={() => void subscribe({ title: s.title, season: s.season, tmdbid: s.tmdbid }, subKey(s))}
                        >
                          <BellPlus />订阅 S{String(s.season).padStart(2, '0')}
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          className="text-muted-foreground"
                          disabled={isBusy(subKey(s))}
                          onClick={() => void dismiss({ title: s.title, season: s.season, tmdbid: s.tmdbid })}
                        >
                          不用了
                        </Button>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="py-1 text-xs leading-5 text-muted-foreground">暂时没有新建议，连续批准同一部剧多集后会出现。</p>
              )}
            </div>
          </section>

          <section className="overflow-hidden rounded-lg bg-card shadow-card">
            <div className="flex items-center justify-between border-b border-border/80 px-4 py-3">
              <h2 className="inline-flex items-center gap-2 text-[13px] font-semibold text-foreground">
                <Ban className="size-4 text-muted-foreground" />不再接收
              </h2>
              {ignored?.length ? (
                <span className="font-mono text-[11px] text-faint tabular-nums">{ignored.length} 部</span>
              ) : null}
            </div>
            <div className="px-4 py-3">
              {!ignored ? (
                ignoredWorks.error ? (
                  <ErrorState title="读取失败" error={ignoredWorks.error} onRetry={ignoredWorks.reload} retrying={ignoredWorks.loading} className="border-none py-4" />
                ) : (
                  <Skeleton className="h-12" />
                )
              ) : ignored.length ? (
                <>
                  <div className="divide-y divide-border/70">
                    {ignored.slice(ignoredPage * IGNORED_PAGE, (ignoredPage + 1) * IGNORED_PAGE).map((item) => (
                      <div key={`${item.kind ?? ''}-${item.tmdbid ?? item.title}`} className="flex items-center gap-3 py-2.5 first:pt-0 last:pb-0">
                        <div className="min-w-0 flex-1">
                          <p className="truncate text-[13px] font-medium text-foreground">{item.title}</p>
                          <p className="font-mono text-[11px] text-faint">
                            {item.kind ? MEDIA_TYPE_LABELS[item.kind] : '按片名'}
                            {item.tmdbid ? ` · TMDB #${item.tmdbid}` : ''}
                          </p>
                        </div>
                        <Button size="sm" variant="outline" disabled={isBusy(ignoredKey(item))} onClick={() => void restore(item)}>
                          <Undo2 />恢复
                        </Button>
                      </div>
                    ))}
                  </div>
                  {ignoredPages > 1 ? (
                    <div className="mt-3 flex items-center justify-between border-t border-border/70 pt-2.5 text-xs text-muted-foreground">
                      <span className="font-mono tabular-nums">第 {ignoredPage + 1} / {ignoredPages} 页</span>
                      <div className="flex items-center gap-1">
                        <Button
                          size="icon"
                          variant="ghost"
                          className="size-8"
                          aria-label="上一页"
                          disabled={ignoredPage === 0}
                          onClick={() => setPage(ignoredPage - 1)}
                        >
                          <ChevronLeft />
                        </Button>
                        <Button
                          size="icon"
                          variant="ghost"
                          className="size-8"
                          aria-label="下一页"
                          disabled={ignoredPage >= ignoredPages - 1}
                          onClick={() => setPage(ignoredPage + 1)}
                        >
                          <ChevronRight />
                        </Button>
                      </div>
                    </div>
                  ) : null}
                </>
              ) : (
                <p className="py-1 text-xs leading-5 text-muted-foreground">暂无屏蔽作品。在检片台、任务详情或 Telegram 审批卡片点「不再接收」后会记录在这里。</p>
              )}
            </div>
          </section>
        </aside>
      </div>
    </Page>
  );
}
