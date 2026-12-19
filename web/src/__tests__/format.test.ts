import { describe, expect, it } from 'vitest';
import {
  compactEpisodes, episodeLabel, hueOf, mediaTypeLabel, percent, posterUrl, relativeTime, seasonsLabel, sizeText, splitTrail,
} from '@/lib/format';

describe('季集标签', () => {
  it('跨多季的合集显示季范围与总集数', () => {
    const pairs = [[1, 1], [1, 2], [2, 1], [2, 2], [3, 1]];
    expect(seasonsLabel(pairs)).toBe('S01–S03 · 5 集');
    expect(seasonsLabel([[1, 1], [3, 1]])).toBe('S01、S03 · 2 集');
    expect(episodeLabel(null, [1, 2], pairs)).toBe('S01–S03 · 5 集');
  });

  it('跨季合集的总集数按（季, 集）去重', () => {
    expect(seasonsLabel([[2, 1], [1, 1], [1, 1], [2, 1]])).toBe('S01–S02 · 2 集');
  });

  it('单季沿用季与集', () => {
    expect(episodeLabel(1, [5, 6], [[1, 5], [1, 6]])).toBe('S01 · E05–E06');
    expect(episodeLabel(1, [5, 6], null)).toBe('S01 · E05–E06');
    expect(episodeLabel(null, [])).toBe('');
  });

  it('只有季或只有集时各自显示，季号补齐两位', () => {
    expect(episodeLabel(12, [])).toBe('S12');
    expect(episodeLabel(0, null)).toBe('S00');
    expect(episodeLabel(null, [3])).toBe('E03');
    expect(episodeLabel(1, [100])).toBe('S01 · E100');
  });
});

describe('compactEpisodes', () => {
  it('乱序、重复的集号排序去重后合并连续区间', () => {
    expect(compactEpisodes([3, 1, 2, 2, 5])).toBe('E01–E03, E05');
  });

  it('超过 maxParts 段时截断并加「等」', () => {
    expect(compactEpisodes([1, 3, 5, 7])).toBe('E01, E03, E05 等');
    expect(compactEpisodes([1, 3, 5, 7], 4)).toBe('E01, E03, E05, E07');
  });

  it('空列表与缺省参数返回空串', () => {
    expect(compactEpisodes([])).toBe('');
    expect(compactEpisodes()).toBe('');
  });
});

describe('relativeTime', () => {
  const now = 1_700_000_000;

  it('45 秒内显示「刚刚」，过去与将来都一样', () => {
    expect(relativeTime(now - 44, now)).toBe('刚刚');
    expect(relativeTime(now + 30, now)).toBe('刚刚');
  });

  it('按分钟、小时、天递进，区分过去与将来', () => {
    expect(relativeTime(now - 45, now)).toBe('1分钟前');
    expect(relativeTime(now - 120, now)).toBe('2分钟前');
    expect(relativeTime(now + 120, now)).toBe('2分钟后');
    expect(relativeTime(now - 7200, now)).toBe('2小时前');
    expect(relativeTime(now - 86400, now)).toBe('昨天');
    expect(relativeTime(now - 86400 * 3, now)).toBe('3天前');
  });

  it('超过 30 天显示本地日期', () => {
    const noon = new Date(2023, 9, 6, 12).getTime() / 1000;
    expect(relativeTime(noon, noon + 86400 * 40)).toBe('2023/10/06');
  });
});

describe('sizeText', () => {
  it('未知大小为空串，0 字节不是未知', () => {
    expect(sizeText(null)).toBe('');
    expect(sizeText(undefined)).toBe('');
    expect(sizeText(0)).toBe('1 MB');
  });

  it('小于 1 GB 显示整数 MB，小文件至少 1 MB', () => {
    expect(sizeText(1000)).toBe('1 MB');
    expect(sizeText(500 * 1024 ** 2)).toBe('500 MB');
  });

  it('达到 1 GB（含四舍五入后到 1024 MB）显示两位小数的 GB', () => {
    expect(sizeText(1024 ** 3 - 1)).toBe('1.00 GB');
    expect(sizeText(1024 ** 3 * 2.5)).toBe('2.50 GB');
  });
});

describe('其他展示值', () => {
  it('percent：比例四舍五入，空值显示破折号，0 不是空值', () => {
    expect(percent(0.954)).toBe('95%');
    expect(percent(0)).toBe('0%');
    expect(percent(null)).toBe('—');
    expect(percent(undefined)).toBe('—');
  });

  it('mediaTypeLabel：未知或缺失的类型统一显示「未知类型」', () => {
    expect(mediaTypeLabel('movie')).toBe('电影');
    expect(mediaTypeLabel('documentary')).toBe('未知类型');
    expect(mediaTypeLabel(null)).toBe('未知类型');
  });

  it('posterUrl：没有路径返回 null，默认 w342，支持站内 /api/ 本地代理路径', () => {
    expect(posterUrl('/a.jpg')).toBe('https://image.tmdb.org/t/p/w342/a.jpg');
    expect(posterUrl('/a.jpg', 'w185')).toBe('https://image.tmdb.org/t/p/w185/a.jpg');
    expect(posterUrl('/api/library/artwork/abc123')).toBe('/api/library/artwork/abc123');
    expect(posterUrl('')).toBeNull();
    expect(posterUrl(null)).toBeNull();
  });

  it('hueOf：同一字符串得到同一色相，范围在 0–359', () => {
    const titles = ['', '三体', 'Breaking Bad', '🎬 emoji'];
    for (const t of titles) {
      expect(hueOf(t)).toBe(hueOf(t));
      expect(hueOf(t)).toBeGreaterThanOrEqual(0);
      expect(hueOf(t)).toBeLessThan(360);
    }
    expect(hueOf('三体')).not.toBe(hueOf('三体2'));
  });
});

describe('处理记录', () => {
  it('拆出行首的时间：新格式带日期，旧记录只有时刻', () => {
    expect(splitTrail('12-15 09:03:07 解析完成')).toEqual({ time: '12-15 09:03:07', text: '解析完成' });
    expect(splitTrail('9:03:07 解析完成')).toEqual({ time: '9:03:07', text: '解析完成' });
  });

  it('没有时间前缀时整行作为正文', () => {
    expect(splitTrail('管理端批准转存')).toEqual({ time: null, text: '管理端批准转存' });
    expect(splitTrail('12-15 解析完成')).toEqual({ time: null, text: '12-15 解析完成' });
  });
});
