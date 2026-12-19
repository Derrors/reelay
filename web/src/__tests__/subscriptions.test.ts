import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { batchMock, refreshDashboardMock, toastSuccess, toastError } = vi.hoisted(() => ({
  batchMock: vi.fn(),
  refreshDashboardMock: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock('sonner', () => ({
  toast: {
    success: toastSuccess,
    error: toastError,
  },
}));

vi.mock('@/api/tasks', () => ({
  taskApi: {
    batch: batchMock,
  },
}));

vi.mock('@/hooks/useDashboard', () => ({
  refreshDashboard: refreshDashboardMock,
}));

import { announceIgnoredWork, announceSubscription } from '@/lib/subscriptions';

describe('announceSubscription', () => {
  beforeEach(() => {
    batchMock.mockReset();
    refreshDashboardMock.mockReset();
    toastSuccess.mockReset();
    toastError.mockReset();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('无同剧待审批时不附带批量转存按钮', () => {
    announceSubscription({ title: '广州风云', season: 1 }, []);
    expect(toastSuccess).toHaveBeenCalledWith(
      '已订阅《广州风云》第 1 季，之后的新集会自动转存',
      undefined,
    );
  });

  it('点击「一并转存」发起单飞请求，防连点重复触发，并回调刷新', async () => {
    let resolveBatch!: (value: { done: number; failed: Array<{ task_id: string; error: string }> }) => void;
    batchMock.mockImplementation(() => new Promise((resolve) => { resolveBatch = resolve; }));

    const onApproved = vi.fn();
    announceSubscription({ title: '广州风云', season: 1 }, ['t1', 't2', 't3'], onApproved);

    const options = toastSuccess.mock.calls[0][1] as {
      description: string;
      action: { label: string; onClick: () => void };
      duration: number;
    };
    expect(options.description).toBe('待审批里还有 3 条属于这部剧');
    expect(options.action.label).toBe('一并转存 3 条');

    // 连续点击两次只应发送一次 batch 请求
    options.action.onClick();
    options.action.onClick();
    expect(batchMock).toHaveBeenCalledTimes(1);
    expect(batchMock).toHaveBeenCalledWith(['t1', 't2', 't3'], 'approve');

    resolveBatch({ done: 2, failed: [{ task_id: 't2', error: '已被处理' }] });
    await vi.waitFor(() => {
      expect(onApproved).toHaveBeenCalledWith(['t1', 't3']);
    });
    expect(refreshDashboardMock).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith('2 条已转存，1 条失败：已被处理');
  });

  it('批量转存请求失败时解锁单飞锁，允许重新点击', async () => {
    batchMock
      .mockRejectedValueOnce(new Error('网络波动'))
      .mockResolvedValueOnce({ done: 1, failed: [] });

    const onApproved = vi.fn();
    announceSubscription({ title: '广州风云', season: 1 }, ['t1'], onApproved);
    const { action } = toastSuccess.mock.calls[0][1] as { action: { onClick: () => void } };

    action.onClick();
    await vi.waitFor(() => {
      expect(toastError).toHaveBeenCalledWith('网络波动');
    });

    action.onClick();
    await vi.waitFor(() => {
      expect(onApproved).toHaveBeenCalledWith(['t1']);
    });
    expect(batchMock).toHaveBeenCalledTimes(2);
    expect(toastSuccess).toHaveBeenLastCalledWith('已批准 1 条，开始转存');
  });
});

describe('announceIgnoredWork', () => {
  beforeEach(() => {
    toastSuccess.mockReset();
  });

  it('统计除当前任务外一并忽略的同作品待审批数量', () => {
    announceIgnoredWork({ title: '测试剧' }, ['t1', 't2', 't3'], 't1');
    expect(toastSuccess).toHaveBeenCalledWith('已不再接收《测试剧》，后续消息将直接过滤', {
      description: '待审批里另有 2 条同一作品已一并忽略；可在「追剧订阅 → 不再接收」恢复',
    });

    announceIgnoredWork({ title: '测试电影' }, ['m1'], 'm1');
    expect(toastSuccess).toHaveBeenLastCalledWith('已不再接收《测试电影》，后续消息将直接过滤', {
      description: '随时可在「追剧订阅 → 不再接收」恢复',
    });
  });
});
