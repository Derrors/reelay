import { describe, expect, it } from 'vitest';
import type { IStatsResp } from '@/api/stats';
import { buildView, GROUPS, longDay, shortDay, yTicks } from '@/pages/StatsPage/statsView';
import { STATE_META } from '@/lib/status';
import type { TaskState } from '@/lib/types';

describe('yTicks', () => {
  it('任务数是整数：步长至少为 1', () => {
    expect(yTicks(0)).toEqual([0, 1]);
    expect(yTicks(1)).toEqual([0, 1]);
    expect(yTicks(3)).toEqual([0, 1, 2, 3]);
  });

  it('步长取 1/2/5 × 10ⁿ，顶部不低于最大值', () => {
    expect(yTicks(19)).toEqual([0, 5, 10, 15, 20]);
    expect(yTicks(7)).toEqual([0, 2, 4, 6, 8]);
    expect(yTicks(100)).toEqual([0, 50, 100]);
    expect(yTicks(1234)).toEqual([0, 500, 1000, 1500]);
  });

  it('任意最大值：刻度等距、从 0 开始、顶部刚好覆盖最大值，格数不超过 5', () => {
    for (let max = 0; max <= 5000; max += 37) {
      const ticks = yTicks(max);
      const step = ticks[1];
      expect(ticks[0]).toBe(0);
      expect(ticks.every((t, i) => t === i * step)).toBe(true);
      expect(ticks.at(-1)!).toBeGreaterThanOrEqual(Math.max(max, 1));
      expect(ticks.at(-2)!).toBeLessThan(Math.max(max, 1));
      expect(ticks.length - 1).toBeLessThanOrEqual(5);
    }
  });
});

describe('日期标签', () => {
  it('去掉前导零', () => {
    expect(shortDay('2026-03-05')).toBe('3/5');
    expect(longDay('2026-12-15')).toBe('12 月 15 日');
  });
});

const stats = (daily: IStatsResp['daily'], counts: Record<string, number> = {}): IStatsResp => ({
  counts, daily, top_titles: [], estimated_done_gb: 0,
});
const today = new Date(2026, 11, 15, 9);

describe('分组', () => {
  it('每个任务状态恰好属于一个分组', () => {
    const all = Object.keys(STATE_META) as TaskState[];
    const grouped = GROUPS.flatMap((g) => g.states);
    expect([...grouped].sort()).toEqual([...all].sort());
  });
});

describe('buildView', () => {
  it('没有数据的日子补 0，按日期排序，范围截止到今天', () => {
    const view = buildView(stats([]), 7, today);
    expect(view.days).toEqual(['2026-12-09', '2026-12-10', '2026-12-11', '2026-12-12', '2026-12-13', '2026-12-14', '2026-12-15']);
    expect(view.series.done).toEqual([0, 0, 0, 0, 0, 0, 0]);
    expect(view.peak).toBe(0);
    expect(view.peakDay).toBe('');
    expect(view.avg).toBe(0);
  });

  it('跨月补齐日期', () => {
    const view = buildView(stats([]), 7, new Date(2026, 2, 2));
    expect(view.days[0]).toBe('2026-02-24');
    expect(view.days.at(-1)).toBe('2026-03-02');
  });

  it('各状态按分组累加到对应日期，未知状态忽略', () => {
    const view = buildView(stats([
      { d: '2026-12-14', state: 'done', n: 3 },
      { d: '2026-12-14', state: 'saving', n: 1 },
      { d: '2026-12-14', state: 'organizing', n: 2 },
      { d: '2026-12-15', state: 'need_manual', n: 1 },
      { d: '2026-12-15', state: 'pending_approval', n: 4 },
      { d: '2026-12-15', state: 'no_such_state', n: 99 },
    ]), 7, today);
    expect(view.series.done.slice(-2)).toEqual([3, 0]);
    expect(view.series.active.slice(-2)).toEqual([3, 0]);
    expect(view.series.waiting.slice(-2)).toEqual([0, 5]);
    expect(view.rangeTotals).toEqual({ done: 3, waiting: 5, active: 3, failed: 0, filtered: 0 });
    expect(view.peak).toBe(6);
    expect(view.peakDay).toBe('2026-12-14');
  });

  it('峰值相同取较早的一天', () => {
    const view = buildView(stats([
      { d: '2026-12-12', state: 'done', n: 2 },
      { d: '2026-12-14', state: 'failed', n: 2 },
    ]), 7, today);
    expect(view.peakDay).toBe('2026-12-12');
  });

  it('后端多给的范围外日期也保留，不丢数据', () => {
    const view = buildView(stats([{ d: '2026-11-01', state: 'done', n: 1 }]), 7, today);
    expect(view.days[0]).toBe('2026-11-01');
    expect(view.days).toHaveLength(8);
    expect(view.rangeTotals.done).toBe(1);
  });

  it('累计数按分组汇总状态计数，total 不含未知状态', () => {
    const view = buildView(stats([], { done: 10, rejected: 2, skipped: 3, failed: 1, queued: 4, mystery: 50 }), 7, today);
    expect(view.counts).toEqual({ done: 10, waiting: 0, active: 4, failed: 1, filtered: 5 });
    expect(view.total).toBe(20);
  });

  it('日均：不足 10 保留一位小数，达到 10 取整', () => {
    const small = buildView(stats([{ d: '2026-12-15', state: 'done', n: 10 }]), 7, today);
    expect(small.avg).toBe(1.4); // 10 / 7
    const large = buildView(stats([{ d: '2026-12-15', state: 'done', n: 75 }]), 7, today);
    expect(large.avg).toBe(11); // 75 / 7 ≈ 10.7
  });
});
