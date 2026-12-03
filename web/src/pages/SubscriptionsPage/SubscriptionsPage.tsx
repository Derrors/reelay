import { Ban, BellPlus, BellRing, ChevronLeft, ChevronRight, CircleAlert, Flag, Lightbulb, Loader2, Search, Trash2, Undo2 } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router-dom';
import { toast } from 'sonner';
import { subscriptionApi, type IIgnoredWork, type IResolveResp, type IShowCandidate, type ISubscription } from '@/api/subscriptions';
import { SideBackdrop } from '@/components/app/Backdrop';
import { EpisodeProgress } from '@/components/app/EpisodeProgress';
import { ErrorState } from '@/components/app/ErrorState';
import { MediaCover } from '@/components/app/MediaCover';
import { Page } from '@/components/app/Page';
import { Panel } from '@/components/app/Panel';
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

function CandidateCard({ candidate, wanted, onSubscribe, busy }: {
  candidate: IShowCandidate; wanted: number | null; busy: boolean;
  onSubscribe: (season: number, total: number | null) => void;
}) {
  const seasons = candidate.seasons;
  const initial = seasons.some((s) => s.season === wanted) ? wanted : seasons.at(-1)?.season ?? wanted ?? 1;
  const [season, setSeason] = useState(String(initial));
  const picked = seasons.find((s) => String(s.season) === season);
  return (
    <div className="flex gap-3 rounded-lg border border-border bg-background/60 p-3">
      <MediaCover title={candidate.title} posterPath={candidate.poster_path} mediaType="tv" quality="w185" className="w-14 shrink-0" />
      <div className="flex min-w-0 flex-1 flex-col">
        <p className="truncate text-sm font-medium">
          {candidate.title}
          {candidate.year ? <span className="ml-1.5 text-xs font-normal text-muted-foreground">{candidate.year}</span> : null}
        </p>
        {candidate.original_title && candidate.original_title !== candidate.title ? (
          <p className="truncate text-xs text-muted-foreground">{candidate.original_title}</p>
        ) : null}
        {candidate.overview ? <p className="mt-1 line-clamp-2 text-xs leading-5 text-muted-foreground">{candidate.overview}</p> : null}
        <div className="mt-auto flex items-center gap-2 pt-2">
          {seasons.length ? (
            <Select value={season} onValueChange={setSeason} aria-label="选择季" className="w-36"
              options={seasons.map((s) => ({ value: String(s.season), label: `第 ${s.season} 季${s.episodes ? ` · ${s.episodes} 集` : ''}` }))} />
          ) : null}
          <Button size="sm" disabled={busy} className="ml-auto"
            onClick={() => onSubscribe(Number(season), picked?.episodes ?? null)}>
            <BellPlus />订阅
          </Button>
        </div>
      </div>
    </div>
  );
}

/** 后端分类「电视剧」与全站「剧集」术语统一。 */
const categoryLabel = (c: string) => (c === '电视剧' ? '剧集' : c);

function SubscriptionRow({ item, busy, onRemove, onReopen }: {
  item: ISubscription; busy: boolean; onRemove: () => void; onReopen: () => void;
}) {
  const finished = item.finished;
  const tone = usePosterTone(item.poster_path);
  const total = item.total ?? item.aired;
  return (
    <div className="relative isolate flex items-center gap-3 overflow-hidden rounded-lg bg-card p-3 shadow-[inset_0_0_0_1px_var(--line)]"
      style={toneWash(tone, 0.12)}>
      <SideBackdrop path={item.backdrop_path} className="-z-10" />
      <MediaCover title={item.title} posterPath={item.poster_path} mediaType="tv" quality="w185"
        className={cn('w-11 shrink-0 rounded-md shadow-card', finished && 'opacity-60 grayscale')} />
      <div className="min-w-0 flex-1">
        <div className="flex min-w-0 items-baseline gap-1">
          <span className="truncate text-sm font-medium">《{item.title}》</span>
          <span className="shrink-0 text-sm font-medium">第 {item.season} 季</span>
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-1.5">
          <span className="rounded-sm bg-muted px-1.5 py-px text-xs font-medium leading-5 text-muted-foreground ring-1 ring-inset ring-line-strong">
            {categoryLabel(item.category)}
          </span>
          {finished ? <ToneBadge tone="neutral" dot={false}><Flag className="size-3" />已完结</ToneBadge>
            : item.auto ? <ToneBadge tone="success">新集自动转存</ToneBadge> : <ToneBadge tone="neutral">只提醒缺集</ToneBadge>}
          {!item.tmdbid ? <ToneBadge tone="warning" className="max-sm:hidden">按片名匹配</ToneBadge> : null}
        </div>
        {finished ? (
          <p className="mt-1 truncate text-xs text-muted-foreground">{finished.episodes} 集全部入库，{finished.date} 自动结束订阅</p>
        ) : (
          <>
            <EpisodeProgress have={item.have} missing={item.missing} total={item.total} aired={item.aired} className="mt-2 max-w-md" />
            <p className="mt-1.5 truncate text-xs text-muted-foreground">
              <span className="font-medium tabular-nums text-foreground">{item.have.length}</span>{total ? ` / ${total}` : ''} 集
              {item.missing.length ? <span className="text-warning-ink"> · 缺 {compactEpisodes(item.missing)}</span> : ''}
              {item.aired ? ` · TMDB 已播 ${item.aired} 集` : ''}
            </p>
          </>
        )}
      </div>
      {finished ? (
        <Button variant="outline" size="sm" disabled={busy} onClick={onReopen} title="恢复自动转存与缺集巡检（如出了特别篇）">
          <Undo2 />继续订阅
        </Button>
      ) : null}
      <Button variant="ghost" size="icon" disabled={busy} onClick={onRemove} aria-label={`删除订阅《${item.title}》`}
        title={finished ? '删除订阅' : '取消订阅'}
        className="size-9 shrink-0 text-destructive-ink/80 not-disabled:hover:bg-destructive/10 not-disabled:hover:text-destructive-ink sm:size-8">
        <Trash2 />
      </Button>
    </div>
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
  const [busy, setBusy] = useState(false);
  const [category, setCategory] = useState('');  // 空 = 全部类型
  const [page, setPage] = useState(0);  // 不再接收的页码
  const ignoredPages = Math.max(1, Math.ceil((ignored?.length ?? 0) / IGNORED_PAGE));
  const ignoredPage = Math.min(page, ignoredPages - 1);  // 恢复接收后条目变少，页码不越界

  /** 操作后两份列表都重新读取。 */
  const load = () => { subs.reload(); ignoredWorks.reload(); };
  /** 执行一个会改订阅的操作：成功提示后刷新，失败给出原因。 */
  const run = async (fn: () => Promise<unknown>, done: string, failed: string) => {
    setBusy(true);
    try {
      await fn();
      toast.success(done);
      load();
    } catch (e) {
      toast.error(errorMessage(e, failed));
    } finally {
      setBusy(false);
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

  const subscribe = async (item: { title: string; season: number; tmdbid?: number | null; total?: number | null }) => {
    setBusy(true);
    try {
      const r = await subscriptionApi.add(item);
      announceSubscription(r.subscription, r.pending);
      setResolved(null);
      setQuery('');
      load();
    } catch (e) {
      toast.error(errorMessage(e, '订阅失败'));
    } finally {
      setBusy(false);
    }
  };

  const dismiss = (item: { title: string; season: number; tmdbid: number | null }) => run(
    () => subscriptionApi.dismissSuggestion(item), `不再建议订阅《${item.title}》第 ${item.season} 季`, '操作失败');
  const remove = (item: ISubscription) => run(
    () => subscriptionApi.remove({ title: item.title, season: item.season, tmdbid: item.tmdbid }),
    `已取消订阅《${item.title}》第 ${item.season} 季`, '取消订阅失败');
  const reopen = (item: ISubscription) => run(
    () => subscriptionApi.reopen({ title: item.title, season: item.season, tmdbid: item.tmdbid }),
    `已继续订阅《${item.title}》第 ${item.season} 季`, '操作失败');
  const restore = (item: IIgnoredWork) => run(() => subscriptionApi.unignoreWork(item), `已恢复接收《${item.title}》`, '恢复失败');

  const categories = [...new Set((data?.items ?? []).map((i) => i.category))];
  const shown = (data?.items ?? []).filter((i) => !category || i.category === category);
  const active = shown.filter((i) => !i.finished);
  const finished = shown.filter((i) => i.finished);
  const row = (item: ISubscription) => (
    <SubscriptionRow key={`${item.tmdbid ?? item.title}-${item.season}`} item={item} busy={busy}
      onRemove={() => void remove(item)} onReopen={() => void reopen(item)} />
  );

  return (
    <Page
      title="追剧订阅"
      description="订阅剧集的新集将自动转存，原有过滤、校验与每日缺集巡检照常生效。"
    >
      {subs.error && !data ? (
        <ErrorState title="订阅读取失败" error={subs.error} onRetry={subs.reload} retrying={subs.loading} className="mb-5" />
      ) : null}

      {data?.inactive.length ? (
        <div role="alert" className="mb-5 flex items-start gap-3 rounded-xl border border-warning/35 bg-warning/8 px-4 py-3 text-sm">
          <CircleAlert className="mt-0.5 size-4 shrink-0 text-warning-ink" />
          <p className="min-w-0 leading-6">
            「{data.inactive.join('」「')}」的放行方式是「规则判断」，订阅的新集仍会等你确认。
            可以在 <Link to="/config?tab=sources" className="text-primary-ink hover:underline">设置 → 监听来源</Link> 把来源的放行方式改为「规则 + 订阅放行」。
          </p>
        </div>
      ) : null}

      {/* 两列两行：第一行「添加订阅」与「订阅建议」等高，第二行两张面板顶边对齐 */}
      <div className="grid gap-5 lg:grid-cols-5">
          <Panel icon={Search} title="添加订阅" className="min-w-0 lg:col-span-3 lg:row-start-1" description="用一句话描述在追的剧，AI 自动匹配 TMDB 条目与季数。">
            <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); void search(); }}>
              <Input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="如：我在追《一瓯春》第二季"
                className="bg-card" aria-label="在追的剧" />
              <Button type="submit" disabled={searching || !query.trim()}>
                {searching ? <Loader2 className="animate-spin" /> : <Search />}查找
              </Button>
            </form>
            {resolved ? (
              <div className="mt-4 space-y-3">
                {resolved.candidates.length ? resolved.candidates.map((c) => (
                  <CandidateCard key={c.tmdbid} candidate={c} wanted={resolved.query.season} busy={busy}
                    onSubscribe={(season, total) => void subscribe({ title: c.title, season, tmdbid: c.tmdbid, total })} />
                )) : (
                  <div className="rounded-lg border border-dashed border-border p-3 text-sm">
                    <p className="text-muted-foreground">
                      {resolved.tmdb ? '在 TMDB 上没有找到匹配的剧。' : '未配置 TMDB，无法查找条目。'}
                      可以按片名订阅，资源识别出的规范片名与它一致时才会自动转存。
                    </p>
                    {resolved.query.title ? (
                      <Button size="sm" variant="outline" className="mt-2.5" disabled={busy}
                        onClick={() => void subscribe({ title: resolved.query.title, season: resolved.query.season ?? 1 })}>
                        <BellPlus />按片名订阅《{resolved.query.title}》第 {resolved.query.season ?? 1} 季
                      </Button>
                    ) : null}
                  </div>
                )}
              </div>
            ) : null}
          </Panel>

          <Panel icon={BellRing} title="已订阅" className="min-w-0 lg:col-span-3 lg:row-start-2 lg:self-start"
            description={data ? `共 ${data.items.length} 部${data.items.some((i) => i.finished)
              ? `，其中 ${data.items.filter((i) => i.finished).length} 部已完结` : ''}` : undefined}>
            {!data ? (subs.error ? <p className="text-sm text-muted-foreground">读取失败，见页面上方。</p>
              : <div className="space-y-3">{[0, 1].map((i) => <Skeleton key={i} className="h-12" />)}</div>)
              : data.items.length ? (
                <div className="space-y-4">
                  {categories.length > 1 ? (
                    <Segmented label="类型" size="md" value={category} onChange={setCategory}
                      options={['', ...categories].map((c) => ({
                        value: c,
                        label: <>{c ? categoryLabel(c) : '全部'}<span className="text-xs tabular-nums text-muted-foreground">
                          {data.items.filter((i) => !c || i.category === c).length}</span></>,
                      }))} />
                  ) : null}
                  {active.length ? <div className="space-y-2">{active.map(row)}</div>
                    : <p className="text-sm text-muted-foreground">这个类型没有在追的剧。</p>}
                  {finished.length ? (
                    <div>
                      <p className="mb-1 text-xs font-medium text-muted-foreground">已完结 · 播完且全部入库后自动结束</p>
                      <div className="space-y-2">{finished.map(row)}</div>
                    </div>
                  ) : null}
                </div>
              ) : <p className="text-sm text-muted-foreground">还没有订阅。在待审批里点「追这部剧」，或在上面用一句话添加。</p>}
          </Panel>

          <Panel icon={Lightbulb} title="订阅建议" className="min-w-0 lg:col-span-2 lg:col-start-4 lg:row-start-1"
            description="同一部剧批准满 3 集时自动提示订阅，并同步到 Telegram。">
            {!data ? (subs.error ? null : <Skeleton className="h-20" />) : data.suggestions.length ? (
              <div className="space-y-3">
                {data.suggestions.map((s) => (
                  <div key={`${s.tmdbid ?? s.title}-${s.season}`} className="rounded-lg border border-border bg-background/60 p-3">
                    <p className="text-sm leading-6">{s.text}</p>
                    <div className="mt-2 flex flex-wrap gap-2">
                      <Button size="sm" disabled={busy}
                        onClick={() => void subscribe({ title: s.title, season: s.season, tmdbid: s.tmdbid })}>
                        <BellPlus />订阅第 {s.season} 季
                      </Button>
                      <Button size="sm" variant="ghost" className="text-muted-foreground" disabled={busy}
                        onClick={() => void dismiss({ title: s.title, season: s.season, tmdbid: s.tmdbid })}>
                        不用了
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
            ) : <p className="text-sm text-muted-foreground">暂时没有建议。</p>}
          </Panel>

          <Panel icon={Ban} title="不再接收" className="min-w-0 lg:col-span-2 lg:col-start-4 lg:row-start-2 lg:self-start"
            description="在 Telegram 审批卡片点「不再接收」的作品：之后的消息识别完直接忽略。">
            {!ignored ? (ignoredWorks.error
              ? <ErrorState title="读取失败" error={ignoredWorks.error} onRetry={ignoredWorks.reload} retrying={ignoredWorks.loading} className="border-none py-6" />
              : <Skeleton className="h-12" />) : ignored.length ? (
              <div>
              <div className="divide-y divide-border/70">
                {ignored.slice(ignoredPage * IGNORED_PAGE, (ignoredPage + 1) * IGNORED_PAGE).map((item) => (
                  <div key={`${item.kind ?? ''}-${item.tmdbid ?? item.title}`} className="flex items-center gap-3 py-2.5 first:pt-0 last:pb-0">
                    <div className="min-w-0 flex-1">
                      <p className="truncate text-sm font-medium">{item.title}</p>
                      <p className="text-xs text-muted-foreground">
                        {item.kind ? MEDIA_TYPE_LABELS[item.kind] : '按片名'}
                        {item.tmdbid ? ` · TMDB ${item.tmdbid}` : ''}
                      </p>
                    </div>
                    <Button size="sm" variant="outline" disabled={busy} onClick={() => void restore(item)}>
                      <Undo2 />恢复接收
                    </Button>
                  </div>
                ))}
              </div>
              {ignoredPages > 1 ? (
                <div className="mt-3 flex items-center justify-between border-t border-border/70 pt-3 text-xs text-muted-foreground">
                  <span className="tabular-nums">共 {ignored.length} 部</span>
                  <div className="flex items-center gap-1">
                    <Button size="icon" variant="ghost" className="size-8" aria-label="上一页"
                      disabled={ignoredPage === 0} onClick={() => setPage(ignoredPage - 1)}>
                      <ChevronLeft />
                    </Button>
                    <span className="min-w-12 text-center tabular-nums">{ignoredPage + 1} / {ignoredPages}</span>
                    <Button size="icon" variant="ghost" className="size-8" aria-label="下一页"
                      disabled={ignoredPage >= ignoredPages - 1} onClick={() => setPage(ignoredPage + 1)}>
                      <ChevronRight />
                    </Button>
                  </div>
                </div>
              ) : null}
              </div>
            ) : <p className="text-sm text-muted-foreground">没有。</p>}
          </Panel>
      </div>
    </Page>
  );
}
