import { describe, expect, it } from 'vitest';
import type { ILibraryResp, ITitleGroup } from '@/api/library';
import { appendLibraryPage, initLibraryPages, mergeUnique } from '@/lib/libraryPaging';

const key = (item: { id: string }) => item.id;
const groupKey = (group: ITitleGroup) => `${group.media_type ?? ''}:${group.tmdbid ?? group.title}`;

function group(title: string): ITitleGroup {
  return {
    title,
    media_type: 'tv',
    year: 2026,
    tmdbid: null,
    episodes: [1],
    episode_pairs: null,
    tasks: 1,
    bytes: 1024,
    poster_path: null,
    backdrop_path: null,
    rating: null,
    overview: null,
    save_dir_alias: null,
    files: [],
    updated_at: 1,
    resolution: null,
    release: [],
    origin_country: [],
    genre_ids: [],
  };
}

function page(titles: string[], totalGroups: number, estimatedGb = 10): ILibraryResp {
  return {
    groups: titles.map(group),
    total_groups: totalGroups,
    total_done: totalGroups,
    estimated_gb: estimatedGb,
  };
}

describe('mergeUnique', () => {
  it('keeps order and appends the next page', () => {
    expect(mergeUnique([{ id: 'a' }, { id: 'b' }], [{ id: 'c' }], key).map(key)).toEqual(['a', 'b', 'c']);
  });

  it('drops items that overlap because the library changed between pages', () => {
    const merged = mergeUnique([{ id: 'a' }, { id: 'b' }], [{ id: 'b' }, { id: 'c' }], key);
    expect(merged.map(key)).toEqual(['a', 'b', 'c']);
  });

  it('keeps the first occurrence rather than the later one', () => {
    const merged = mergeUnique([{ id: 'a', v: 1 }], [{ id: 'a', v: 2 }], key);
    expect(merged).toEqual([{ id: 'a', v: 1 }]);
  });

  it('handles empty pages', () => {
    expect(mergeUnique([], [], key)).toEqual([]);
    expect(mergeUnique([{ id: 'a' }], [], key)).toEqual([{ id: 'a' }]);
  });
});

describe('library pagination state', () => {
  it('updates total_groups and hides load-more when the library shrinks mid-pagination', () => {
    const first = initLibraryPages(page(['A', 'B'], 5), true, 2);
    expect(first.hasMore).toBe(true);
    expect(first.cursor).toBe(2);
    // 翻页前作品合并或减少到 3 部：第 2 页只回来 1 部且 total_groups=3
    const next = appendLibraryPage(first, page(['C'], 3, 8), groupKey, 2);
    expect(next.groups.map((g) => g.title)).toEqual(['A', 'B', 'C']);
    expect(next.total).toBe(3);
    expect(next.estimatedGb).toBe(8);
    expect(next.cursor).toBe(3);
    expect(next.hasMore).toBe(false);
  });

  it('advances server cursor even when a full page overlaps due to new arrivals', () => {
    const first = initLibraryPages(page(['A', 'B'], 5), true, 2);
    // 翻页前顶部新增 2 部：offset=2 拉回与首屏完全重叠的 ['A', 'B']
    const second = appendLibraryPage(first, page(['A', 'B'], 7), groupKey, 2);
    expect(second.groups.map((g) => g.title)).toEqual(['A', 'B']);
    expect(second.cursor).toBe(4); // 游标前进到 4，不会停在 loaded.length=2 死循环
    expect(second.total).toBe(7);
    expect(second.hasMore).toBe(true);
    // 再拉一页拿到剩余条目并结束
    const third = appendLibraryPage(second, page(['C'], 5), groupKey, 2);
    expect(third.groups.map((g) => g.title)).toEqual(['A', 'B', 'C']);
    expect(third.cursor).toBe(5);
    expect(third.hasMore).toBe(false);
  });

  it('marks hasMore false when unpaged or when the first page already has all items', () => {
    expect(initLibraryPages(page(['A', 'B'], 2), true, 2).hasMore).toBe(false);
    expect(initLibraryPages(page(['A', 'B'], 5), false, 2).hasMore).toBe(false);
  });
});
