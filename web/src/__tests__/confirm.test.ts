import { afterEach, describe, expect, it } from 'vitest';
import { confirmDialog, subscribeConfirm, type ConfirmRequest } from '@/lib/confirm';

/** 订阅并记录每次推送；测试结束统一退订并关掉残留的弹窗，避免模块级状态串到下一个用例。 */
const stops: Array<() => void> = [];
function watch() {
  const seen: Array<ConfirmRequest | null> = [];
  stops.push(subscribeConfirm((request) => seen.push(request)));
  return seen;
}

afterEach(() => {
  let open: ConfirmRequest | null = null;
  const stop = subscribeConfirm((request) => { open = request; });
  (open as ConfirmRequest | null)?.resolve(false);
  stop();
  stops.splice(0).forEach((s) => s());
});

describe('confirmDialog', () => {
  it('resolves with the choice and closes', async () => {
    const seen = watch();
    const answer = confirmDialog({ title: '清空日志？', destructive: true });
    expect(seen.at(-1)?.title).toBe('清空日志？');
    expect(seen.at(-1)?.destructive).toBe(true);
    seen.at(-1)?.resolve(true);
    await expect(answer).resolves.toBe(true);
    expect(seen.at(-1)).toBeNull();
  });

  it('新订阅者立即收到当前状态（没有弹窗时为 null）', () => {
    expect(watch()).toEqual([null]);
    void confirmDialog({ title: '一', details: [{ label: '文件', value: 'a.mkv' }] });
    const late = watch();
    expect(late).toHaveLength(1);
    expect(late[0]?.details).toEqual([{ label: '文件', value: 'a.mkv' }]);
  });

  it('treats a newer request as cancelling the open one', async () => {
    const first = confirmDialog({ title: '一' });
    const second = confirmDialog({ title: '二' });
    await expect(first).resolves.toBe(false);
    const seen = watch();
    expect(seen.at(-1)?.title).toBe('二');
    seen.at(-1)?.resolve(false);
    await expect(second).resolves.toBe(false);
  });

  it('被取代的旧请求晚到的回调不会关掉新弹窗', async () => {
    const seen = watch();
    const first = confirmDialog({ title: '一' });
    const stale = seen.at(-1)!;
    const second = confirmDialog({ title: '二' });
    stale.resolve(true); // 例如旧弹窗的关闭动画结束时又触发了一次
    await expect(first).resolves.toBe(false);
    expect(seen.at(-1)?.title).toBe('二');
    seen.at(-1)?.resolve(true);
    await expect(second).resolves.toBe(true);
    expect(seen.at(-1)).toBeNull();
  });

  it('重复点击只以第一次为准，且只关闭一次', async () => {
    const seen = watch();
    const answer = confirmDialog({ title: '删除？' });
    const request = seen.at(-1)!;
    request.resolve(true);
    request.resolve(false);
    await expect(answer).resolves.toBe(true);
    expect(seen.filter((r) => r === null)).toHaveLength(2); // 订阅时一次 + 关闭一次
  });

  it('退订后不再收到推送', () => {
    const seen = watch();
    stops.pop()!();
    void confirmDialog({ title: '一' });
    expect(seen).toEqual([null]);
  });
});
