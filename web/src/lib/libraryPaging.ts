import type { ILibraryResp, ITitleGroup } from '@/api/library';

/** 媒体库每页读取的作品数。 */
export const LIBRARY_PAGE_SIZE = 60;

/** 合并分页结果：按键去重、保留先出现的。翻页期间有新作品入库会让后面的页与前面重叠一两部。 */
export function mergeUnique<T>(first: readonly T[], more: readonly T[], key: (item: T) => string): T[] {
  const seen = new Set<string>();
  const out: T[] = [];
  for (const item of [...first, ...more]) {
    const id = key(item);
    if (seen.has(id)) continue;
    seen.add(id);
    out.push(item);
  }
  return out;
}

export interface LibraryPageState {
  base: ILibraryResp;
  groups: ITitleGroup[];
  /** 已向服务端读取过的原始偏移量（与去重后的 groups.length 分离，避免重叠页导致游标停滞）。 */
  cursor: number;
  total: number;
  estimatedGb: number;
  hasMore: boolean;
}

/** 用第一页响应初始化分页状态；不分页（按片名排序）或首页已不足一整页时直接标记无更多。 */
export function initLibraryPages(
  first: ILibraryResp,
  paged: boolean,
  pageSize: number = LIBRARY_PAGE_SIZE,
): LibraryPageState {
  const cursor = first.groups.length;
  return {
    base: first,
    groups: first.groups,
    cursor,
    total: first.total_groups,
    estimatedGb: first.estimated_gb,
    hasMore: paged && first.groups.length >= pageSize && cursor < first.total_groups,
  };
}

/** 追加下一页响应：同步更新 total / estimatedGb、推进原始游标；本页不足整页或已达总数时停止加载更多。 */
export function appendLibraryPage(
  state: LibraryPageState,
  next: ILibraryResp,
  key: (item: ITitleGroup) => string,
  pageSize: number = LIBRARY_PAGE_SIZE,
): LibraryPageState {
  const cursor = state.cursor + next.groups.length;
  const groups = mergeUnique(state.groups, next.groups, key);
  return {
    base: state.base,
    groups,
    cursor,
    total: next.total_groups,
    estimatedGb: next.estimated_gb,
    hasMore: next.groups.length >= pageSize && cursor < next.total_groups,
  };
}
