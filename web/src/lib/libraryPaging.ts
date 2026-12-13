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
