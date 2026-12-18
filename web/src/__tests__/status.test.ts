import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { connectionMeta, resourceLinkMeta, STAGE_LABELS, STATE_META, workerStatus } from '@/lib/status';
import { HOOK_STAGES } from '@/pages/ConfigPage/shared';

describe('识别测试的资源链接提示', () => {
  const ed2k = [{
    name: '示例.S01E31.2160p.mkv', size: 366323694, hash: '0123456789abcdef0123456789abcdef',
    url: 'ed2k://|file|示例.S01E31.2160p.mkv|366323694|0123456789abcdef0123456789abcdef|/',
  }];

  it('只有电驴链接时显示已提取，不误报缺少 115 链接', () => {
    expect(resourceLinkMeta({ share_code: null, ed2k })).toEqual({ label: '已提取电驴链接', tone: 'success' });
  });

  it('115 分享仍显示已提取 115 链接', () => {
    expect(resourceLinkMeta({ share_code: 'swabc123', ed2k: [] }))
      .toEqual({ label: '已提取 115 链接', tone: 'success' });
  });

  it('两种链接都有时，与后端一致优先使用 115 分享', () => {
    expect(resourceLinkMeta({ share_code: 'swabc123', ed2k }))
      .toEqual({ label: '已提取 115 链接', tone: 'success' });
  });

  it.each([undefined, null, {}, { share_code: null, ed2k: [] }])('没有提取到链接时使用通用提示：%j', (parsed) => {
    expect(resourceLinkMeta(parsed)).toEqual({ label: '没有找到资源链接', tone: 'warning' });
  });
});

describe('任务状态文案与后端状态机保持一致', () => {
  it('后端 TaskState 的每个取值都有界面文案', () => {
    // 直接读取后端契约，后端新增状态而前端遗漏时这里会失败。
    const contracts = readFileSync(resolve(import.meta.dirname, '../../../reelay/core/contracts.py'), 'utf8');
    const block = contracts.slice(contracts.indexOf('class TaskState'), contracts.indexOf('class ApprovalMode'));
    const backendStates = [...block.matchAll(/^\s+[A-Z_]+ = "([a-z_]+)"/gm)].map((match) => match[1]);
    expect(backendStates.length).toBeGreaterThan(10);
    expect(Object.keys(STATE_META).sort()).toEqual(backendStates.sort());
  });

  it('后端 HOOK_STAGES 与 EVENTS 的每个取值都有中文阶段名，且 HOOK_STAGES 顺序一致', () => {
    const contracts = readFileSync(resolve(import.meta.dirname, '../../../reelay/core/contracts.py'), 'utf8');
    const parseTuple = (name: string) => {
      const m = new RegExp(`${name} = \\(([\\s\\S]*?)\\)`).exec(contracts);
      return [...(m?.[1] ?? '').matchAll(/^\s+"([a-z_]+)"/gm)].map((x) => x[1]);
    };
    const backendHooks = parseTuple('HOOK_STAGES');
    const backendEvents = parseTuple('EVENTS');
    expect(backendHooks.length).toBeGreaterThanOrEqual(4);
    expect(backendEvents.length).toBeGreaterThanOrEqual(5);
    expect([...HOOK_STAGES]).toEqual(backendHooks);
    for (const stage of [...backendHooks, ...backendEvents]) {
      expect(STAGE_LABELS[stage]).toBeTruthy();
    }
  });
});

describe('Worker 状态', () => {
  it('卡住的任务优先于运行中显示，心跳过期时以过期为准', () => {
    expect(workerStatus(null)).toBe('stopped');
    expect(workerStatus({ status: 'running', stale: false })).toBe('running');
    expect(workerStatus({ status: 'running', stale: false, stalled: 't1' })).toBe('stalled');
    expect(workerStatus({ status: 'running', stale: true, stalled: 't1' })).toBe('stale');
    expect(connectionMeta('stalled')).toEqual({ label: '任务卡住', tone: 'danger' });
  });

  it('监控循环卡死同样判为 stalled，心跳过期仍以过期为准', () => {
    expect(workerStatus({ status: 'running', stale: false, monitor_stalled: true })).toBe('stalled');
    expect(workerStatus({ status: 'running', stale: true, monitor_stalled: true })).toBe('stale');
    expect(workerStatus({ status: 'running', stale: false, monitor_stalled: false })).toBe('running');
    // 任务卡住与监控卡死同时出现时仍是 stalled（文案在界面层区分）
    expect(workerStatus({ status: 'running', stale: false, stalled: 't1', monitor_stalled: true })).toBe('stalled');
  });
});
