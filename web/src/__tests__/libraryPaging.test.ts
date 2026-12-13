import { describe, expect, it } from 'vitest';
import { mergeUnique } from '@/lib/libraryPaging';

const key = (item: { id: string }) => item.id;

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
