import { FolderTree, LayoutGrid, LibraryBig, List, Search } from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';
import { libraryApi, type ILibraryResp, type ITitleGroup, type LibrarySourceFilter } from '@/api/library';
import { EmptyState } from '@/components/app/EmptyState';
import { ErrorState } from '@/components/app/ErrorState';
import { MediaCover } from '@/components/app/MediaCover';
import { Page } from '@/components/app/Page';
import { PosterCard } from '@/components/app/PosterCard';
import { Segmented } from '@/components/app/Segmented';
import { Select } from '@/components/app/Select';
import { Sheet } from '@/components/app/Sheet';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { useAsync } from '@/hooks/useAsync';
import { useDebounced } from '@/hooks/useDebounced';
import { compactEpisodes, fullTime, mediaTypeLabel, relativeTime, seasonsLabel } from '@/lib/format';
import { appendLibraryPage, initLibraryPages, LIBRARY_PAGE_SIZE, type LibraryPageState } from '@/lib/libraryPaging';
import { MEDIA_TYPE_LABELS } from '@/lib/status';
import { cn, errorMessage } from '@/lib/utils';

type Sort = 'recent' | 'title' | 'size';
type View = 'grid' | 'list';
const VIEW_STORAGE_KEY = 'reelay-library-view';

/** 禁用站点存储/无痕模式下 localStorage 访问会抛错；读取失败或值非法时回退网格视图。 */
function readStoredView(): View {
  try {
    const value = localStorage.getItem(VIEW_STORAGE_KEY);
    return value === 'list' || value === 'grid' ? value : 'grid';
  } catch {
    return 'grid';
  }
}

function storeView(view: View) {
  try {
    localStorage.setItem(VIEW_STORAGE_KEY, view);
  } catch {
    // 存不了只影响本次打开的视图偏好
  }
}

const TYPES = [
  { value: '', label: '全部' },
  ...['tv', 'movie', 'anime'].map((value) => ({ value, label: MEDIA_TYPE_LABELS[value] })),
];
const SORTS: Array<{ value: Sort; label: string }> = [
  { value: 'recent', label: '最近入库' },
  { value: 'title', label: '按片名' },
  { value: 'size', label: '按体积' },
];
const VIEWS = [
  { value: 'grid' as const, title: '海报墙', label: <><LayoutGrid className="size-4" /><span className="sr-only">海报墙</span></> },
  { value: 'list' as const, title: '列表', label: <><List className="size-4" /><span className="sr-only">列表</span></> },
];

const SOURCES: Array<{ value: LibrarySourceFilter; label: string }> = [
  { value: 'all', label: '全部来源' },
  { value: 'reelay', label: 'Reelay' },
  { value: 'local', label: '本地库' },
];
const SOURCE_LABELS: Record<NonNullable<ITitleGroup['source']>, string> = {
  reelay: 'Reelay 入库',
  local: '本地影视库',
  both: 'Reelay + 本地库',
};

/** 同名作品（如翻拍）与同 ID 的动画电影/剧集按 TMDB 身份空间与编号或年份区分。 */
const groupKey = (group: ITitleGroup) =>
  `${group.tmdb_kind ?? group.media_type ?? ''}:${group.tmdbid ?? `${group.title}:${group.year ?? ''}`}`;

function gbText(bytes: number): string {
  const gb = bytes / 1024 ** 3;
  return gb >= 100 ? `${gb.toFixed(0)} GB` : `${gb.toFixed(1)} GB`;
}

/** 体积或 STRM 标签：纯 STRM 不显示 0.0 GB，以免误导。 */
function sizeLabel(group: ITitleGroup): string {
  if (group.bytes <= 0 && group.storage_kind === 'strm') return 'STRM';
  return gbText(group.bytes);
}

/** 已收录集数：跨多季时按（季, 集）计，否则各季的同号集会被当成一集。 */
function episodeCount(group: ITitleGroup): number {
  return group.episode_pairs?.length ?? group.episodes.length;
}

/** 按季归并已收录的集；单季作品只有一组（季为 null）。 */
function seasonGroups(group: ITitleGroup): Array<[number | null, number[]]> {
  if (!group.episode_pairs) return [[null, group.episodes]];
  const bySeason = new Map<number, number[]>();
  for (const [season, ep] of group.episode_pairs) bySeason.set(season, [...(bySeason.get(season) ?? []), ep]);
  return [...bySeason].sort((a, b) => a[0] - b[0]).map(([season, eps]) => [season, eps.sort((a, b) => a - b)]);
}

/** 海报角标：剧集显示已收录集数，电影（含动画电影）不显示。 */
function summary(group: ITitleGroup): string {
  if (group.media_type === 'movie' || group.tmdb_kind === 'movie') return group.year ? String(group.year) : '电影';
  const eps = episodeCount(group);
  return [group.year, eps ? `${eps} 集` : ''].filter(Boolean).join(' · ');
}

function GroupSheet({ group, onClose }: { group: ITitleGroup | null; onClose: () => void }) {
  return (
    <Sheet
      open={group !== null}
      onOpenChange={(open) => { if (!open) onClose(); }}
      title={group?.title ?? ''}
      description={group ? `${mediaTypeLabel(group.media_type)}${group.year ? ` · ${group.year}` : ''}` : undefined}
      backdrop={group?.backdrop_path}
    >
      {group ? (
        <div className="space-y-6">
          <div className={cn('flex gap-4', group.backdrop_path && 'pt-24')}>
            <MediaCover title={group.title} posterPath={group.poster_path} mediaType={group.media_type} className="relative w-28 shrink-0 shadow-raised" />
            <dl className="relative grid content-end gap-x-4 gap-y-2 text-sm [grid-template-columns:auto_1fr]">
              {group.rating ? (
                <>
                  <dt className="text-muted-foreground">{group.rating_source === 'nfo' ? '评分' : 'TMDB 评分'}</dt>
                  <dd className="tabular-nums">{group.rating.toFixed(1)}</dd>
                </>
              ) : null}
              {group.source ? <><dt className="text-muted-foreground">来源</dt><dd>{SOURCE_LABELS[group.source]}</dd></> : null}
              <dt className="text-muted-foreground">{group.source === 'local' ? '目录分类' : '保存目录'}</dt><dd>{group.save_dir_alias ?? '—'}</dd>
              {group.resolution ? <><dt className="text-muted-foreground">清晰度</dt><dd>{group.resolution}</dd></> : null}
              <dt className="text-muted-foreground">{group.bytes <= 0 && group.storage_kind === 'strm' ? '文件形式' : '估算体积'}</dt>
              <dd className="tabular-nums">{sizeLabel(group)}</dd>
              {group.tasks > 0 ? <><dt className="text-muted-foreground">转存次数</dt><dd className="tabular-nums">{group.tasks}</dd></> : null}
              <dt className="text-muted-foreground">最近更新</dt>
              <dd title={fullTime(group.updated_at)}>{relativeTime(group.updated_at)}</dd>
            </dl>
          </div>
          {group.overview ? <p className="text-[13px] leading-6 text-muted-foreground">{group.overview}</p> : null}
          {group.release.length ? (
            <div className="flex flex-wrap gap-1">
              {group.release.map((tag) => (
                <span key={tag} className="rounded bg-muted px-1.5 text-[11px] leading-[18px] text-muted-foreground">{tag}</span>
              ))}
            </div>
          ) : null}
          {group.media_type !== 'movie' && group.episodes.length ? (
            <section className="space-y-2">
              <h3 className="text-[13px] font-semibold">已收录 {episodeCount(group)} 集</h3>
              {seasonGroups(group).map(([season, eps]) => (
                <div key={season ?? 'all'} className="flex items-start gap-2">
                  {season !== null ? (
                    <span className="w-9 shrink-0 pt-0.5 text-xs font-medium tabular-nums text-muted-foreground">S{String(season).padStart(2, '0')}</span>
                  ) : null}
                  <div className="flex flex-wrap gap-1.5">
                    {eps.map((ep) => (
                      <span key={ep} className="min-w-9 rounded-md bg-primary/10 px-1.5 py-0.5 text-center text-xs font-medium tabular-nums text-primary-ink">
                        {String(ep).padStart(2, '0')}
                      </span>
                    ))}
                  </div>
                </div>
              ))}
            </section>
          ) : null}
          <section className="space-y-2">
            <h3 className="flex items-center gap-1.5 text-[13px] font-semibold"><FolderTree className="size-3.5 text-muted-foreground" />文件</h3>
            {group.files.length ? (
              <ul className="space-y-1 rounded-lg border bg-muted/40 p-3 font-mono text-xs leading-5">
                {group.files.map((path) => {
                  const cut = path.lastIndexOf('/');
                  return (
                    <li key={path} className="break-all">
                      {cut > 0 ? <span className="text-muted-foreground">{path.slice(0, cut + 1)}</span> : null}
                      {path.slice(cut + 1)}
                    </li>
                  );
                })}
              </ul>
            ) : <p className="text-xs text-muted-foreground">没有整理记录。</p>}
          </section>
        </div>
      ) : null}
    </Sheet>
  );
}

export default function LibraryPage() {
  const [query, setQuery] = useState('');
  const submitted = useDebounced(query);
  const [type, setType] = useState('');
  const [source, setSource] = useState<LibrarySourceFilter>('all');
  const [sort, setSort] = useState<Sort>('recent');
  const [view, setView] = useState<View>(readStoredView);
  const [open, setOpen] = useState<ITitleGroup | null>(null);

  // 按片名排序要用浏览器的中文拼音排序，必须读全部；其余排序由后端排好、分页读取
  const paged = sort !== 'title';
  const params = { q: submitted || undefined, mediaType: type || undefined, source, sort: paged ? sort : undefined };
  const library = useAsync(
    () => libraryApi.list({ ...params, limit: paged ? LIBRARY_PAGE_SIZE : undefined }),
    [submitted, type, source, sort],
    '读取媒体库失败',
  );
  const result = library.stale ? undefined : library.data;

  // 「加载更多」读到的后续页；换了第一页的结果（筛选、排序、刷新）就作废并使在途旧请求失效
  const [pagedState, setPagedState] = useState<LibraryPageState | null>(null);
  const [loadingBase, setLoadingBase] = useState<ILibraryResp | null>(null);
  const loadSeqRef = useRef(0);
  useEffect(() => () => { loadSeqRef.current += 1; }, [result]);

  const page = useMemo(() => {
    if (!result) return null;
    return pagedState?.base === result ? pagedState : initLibraryPages(result, paged);
  }, [result, pagedState, paged]);
  const loaded = useMemo(() => page?.groups ?? [], [page]);
  const total = page?.total ?? 0;
  const estimatedGb = page?.estimatedGb ?? 0;
  const hasMore = page?.hasMore ?? false;
  const loadingMore = result !== undefined && loadingBase === result;

  const loadMore = async () => {
    if (!result || !page || !page.hasMore || loadingMore) return;
    const base = result;
    const seq = ++loadSeqRef.current;
    const offset = page.cursor;
    setLoadingBase(base);
    try {
      const next = await libraryApi.list({ ...params, limit: LIBRARY_PAGE_SIZE, offset });
      if (loadSeqRef.current !== seq) return;
      setPagedState((prev) => appendLibraryPage(
        prev?.base === base ? prev : initLibraryPages(base, paged),
        next,
        groupKey,
      ));
    } catch (e) {
      if (loadSeqRef.current !== seq) return;
      toast.error(errorMessage(e, '读取更多作品失败'));
    } finally {
      if (loadSeqRef.current === seq) setLoadingBase(null);
    }
  };

  const groups = useMemo(() => {
    const list = [...loaded];
    if (sort === 'title') list.sort((a, b) => a.title.localeCompare(b.title, 'zh-CN'));
    else if (sort === 'size') list.sort((a, b) => b.bytes - a.bytes);
    else list.sort((a, b) => b.updated_at - a.updated_at);
    return list;
  }, [loaded, sort]);

  const switchView = (next: View) => { setView(next); storeView(next); };

  return (
    <Page
      title="媒体库"
      description="已入库的影视作品，按片名汇总。"
      actions={result ? (
        <span className="text-sm text-muted-foreground">
          <b className="font-semibold tabular-nums text-foreground">{total}</b> 部
          {estimatedGb > 0 ? (
            <> · 约 <b className="font-semibold tabular-nums text-foreground">{estimatedGb}</b> GB</>
          ) : null}
        </span>
      ) : null}
    >
      <div className="mb-5 flex flex-col gap-3 md:flex-row md:flex-wrap md:items-center">
        <div className="flex flex-wrap items-center gap-2">
          <Segmented label="类型" size="md" value={type} onChange={setType} options={TYPES} className="shrink-0" />
          {result?.has_local || source !== 'all' ? (
            <Segmented label="来源" size="md" value={source} onChange={setSource} options={SOURCES} className="shrink-0" />
          ) : null}
        </div>
        <div className="flex flex-1 gap-2 md:justify-end">
          <div className="relative flex-1 md:max-w-sm">
            <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="搜索片名" className="pl-9" />
          </div>
          <Select value={sort} onValueChange={(v) => setSort(v as Sort)} options={SORTS} aria-label="排序" className="w-28 shrink-0" />
          <Segmented label="显示方式" size="md" value={view} onChange={switchView} options={VIEWS} className="shrink-0" />
        </div>
      </div>

      {!result ? (
        library.error ? (
          <ErrorState title="读取媒体库失败" error={library.error} onRetry={library.reload} retrying={library.loading} />
        ) : (
          <div className="grid grid-cols-2 gap-4 sm:grid-cols-4 md:grid-cols-5 lg:grid-cols-6">
            {Array.from({ length: 12 }, (_, i) => <Skeleton key={i} className="aspect-[2/3] rounded-lg" />)}
          </div>
        )
      ) : groups.length === 0 ? (
        <EmptyState
          icon={submitted || type || source !== 'all' ? Search : LibraryBig}
          title={submitted || type || source !== 'all' ? '没有匹配的作品' : '媒体库还是空的'}
          description={submitted || type || source !== 'all' ? '换个关键词、类型或来源试试。' : '资源转存并整理完成后，会按片名汇总到这里。'}
        />
      ) : view === 'grid' ? (
        <div className="grid grid-cols-2 gap-x-3 gap-y-5 sm:grid-cols-4 sm:gap-x-4 md:grid-cols-5 lg:grid-cols-6">
          {groups.map((g) => (
            <PosterCard key={groupKey(g)} title={g.title} subtitle={summary(g)} posterPath={g.poster_path} mediaType={g.media_type}
              rating={g.rating} overview={g.overview} onOpen={() => setOpen(g)}
              // 海报墙可能上千部：屏外卡片跳过布局/绘制，contain-intrinsic-size 给预估高度避免滚动条跳动
              className="[content-visibility:auto] [contain-intrinsic-size:auto_320px]"
              details={[g.resolution, g.media_type !== 'movie' && g.episodes.length
                ? (g.episode_pairs ? seasonsLabel(g.episode_pairs) : `${episodeCount(g)} 集`) : null,
                sizeLabel(g)].filter(Boolean).join(' · ')} />
          ))}
        </div>
      ) : (
        <div className="divide-y overflow-hidden rounded-xl glass-panel shadow-card">
          {groups.map((g) => (
            <button key={groupKey(g)} type="button" onClick={() => setOpen(g)}
              className="flex w-full items-center gap-3 px-4 py-3 text-left transition-colors hover:bg-muted/50">
              <MediaCover title={g.title} posterPath={g.poster_path} mediaType={g.media_type} quality="w185" className="w-9 shrink-0 rounded-md" />
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm font-medium">
                  {g.title}{g.year ? <span className="ml-1.5 text-xs font-normal text-muted-foreground">{g.year}</span> : null}
                </div>
                <div className="truncate text-xs text-muted-foreground">
                  {mediaTypeLabel(g.media_type)}{g.resolution ? ` · ${g.resolution}` : ''}
                  {g.media_type !== 'movie' && g.episodes.length
                    ? ` · ${g.episode_pairs ? seasonsLabel(g.episode_pairs) : `${g.episodes.length} 集：${compactEpisodes(g.episodes, 4)}`}` : ''}
                  {g.source === 'local' ? ' · 本地库' : g.source === 'both' ? ' · 双库' : ''}
                </div>
              </div>
              <span className="hidden w-24 shrink-0 truncate text-xs text-muted-foreground sm:block">{g.save_dir_alias ?? ''}</span>
              <span className="w-16 shrink-0 text-right text-xs tabular-nums text-muted-foreground">{sizeLabel(g)}</span>
            </button>
          ))}
        </div>
      )}

      {result && hasMore ? (
        <div className="mt-6 flex flex-col items-center gap-2">
          <span className="text-xs text-muted-foreground">已显示 {loaded.length} / {total} 部</span>
          <Button variant="outline" onClick={loadMore} disabled={loadingMore}>{loadingMore ? '读取中…' : '加载更多'}</Button>
        </div>
      ) : null}

      <GroupSheet group={open} onClose={() => setOpen(null)} />
    </Page>
  );
}
