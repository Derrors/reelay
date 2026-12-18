import { describe, expect, it } from 'vitest';
import { resolveDeskShortcut, type DeskKeyInput, type DeskTargetInfo } from '@/lib/shortcuts';

const queueItem: DeskTargetInfo = { queueItem: true, editable: false, overlay: false, otherControl: false };
const plain: DeskTargetInfo = { queueItem: false, editable: false, overlay: false, otherControl: false };
const otherButton: DeskTargetInfo = { queueItem: false, editable: false, overlay: false, otherControl: true };
const editable: DeskTargetInfo = { queueItem: false, editable: true, overlay: false, otherControl: false };
const overlay: DeskTargetInfo = { queueItem: false, editable: false, overlay: true, otherControl: false };

function base(over: Partial<DeskKeyInput> = {}): DeskKeyInput {
  return {
    key: 'j',
    target: plain,
    hasDialogOpen: false,
    queueLength: 5,
    selectedIndex: 1,
    busy: false,
    canApprove: true,
    tab: 'pending_approval',
    ...over,
  };
}

describe('resolveDeskShortcut 导航', () => {
  it('j / J / ArrowDown 向下选，且不因焦点在队列按钮上被屏蔽', () => {
    expect(resolveDeskShortcut(base({ key: 'j', target: queueItem }))).toEqual({ type: 'select', index: 2 });
    expect(resolveDeskShortcut(base({ key: 'J' }))).toEqual({ type: 'select', index: 2 });
    expect(resolveDeskShortcut(base({ key: 'ArrowDown' }))).toEqual({ type: 'select', index: 2 });
  });

  it('k / K / ArrowUp 向上选', () => {
    expect(resolveDeskShortcut(base({ key: 'k' }))).toEqual({ type: 'select', index: 0 });
    expect(resolveDeskShortcut(base({ key: 'K' }))).toEqual({ type: 'select', index: 0 });
    expect(resolveDeskShortcut(base({ key: 'ArrowUp' }))).toEqual({ type: 'select', index: 0 });
  });

  it('到达边界时夹取在最后/最前，不越界', () => {
    expect(resolveDeskShortcut(base({ key: 'j', selectedIndex: 4 }))).toEqual({ type: 'select', index: 4 });
    expect(resolveDeskShortcut(base({ key: 'k', selectedIndex: 0 }))).toEqual({ type: 'select', index: 0 });
  });

  it('空队列不响应导航', () => {
    expect(resolveDeskShortcut(base({ queueLength: 0 }))).toEqual({ type: 'none' });
  });

  it('焦点在普通按钮/链接/tab 上时 j/k 仍可切换（Enter 才让给控件）', () => {
    for (const target of [otherButton, { ...plain, otherControl: true }]) {
      expect(resolveDeskShortcut(base({ key: 'j', target }))).toEqual({ type: 'select', index: 2 });
      expect(resolveDeskShortcut(base({ key: 'k', target }))).toEqual({ type: 'select', index: 0 });
    }
  });
});

describe('resolveDeskShortcut Enter 主动作', () => {
  it('待确认页签且允许 approve：Enter 批准（即使焦点在队列条目上）', () => {
    expect(resolveDeskShortcut(base({ key: 'Enter', target: queueItem }))).toEqual({ type: 'approve' });
    expect(resolveDeskShortcut(base({ key: 'Enter', target: null }))).toEqual({ type: 'approve' });
  });

  it('待人工页签：Enter 打开详情', () => {
    expect(resolveDeskShortcut(base({ key: 'Enter', tab: 'need_manual', canApprove: false })))
      .toEqual({ type: 'open_detail' });
  });

  it('待确认但当前条目不允许 approve：Enter 不动作', () => {
    expect(resolveDeskShortcut(base({ key: 'Enter', canApprove: false }))).toEqual({ type: 'none' });
  });

  it('busy 时 Enter 不触发，避免重复提交', () => {
    expect(resolveDeskShortcut(base({ key: 'Enter', busy: true }))).toEqual({ type: 'none' });
  });

  it('焦点在非队列交互控件（普通按钮/链接/tab/menuitem）时 Enter 放行给控件', () => {
    expect(resolveDeskShortcut(base({ key: 'Enter', target: otherButton }))).toEqual({ type: 'none' });
  });

  it('队列条目按钮上的 Enter 由检片台处理，不会被当成其它控件放行', () => {
    const t: DeskTargetInfo = { ...otherButton, queueItem: true };
    expect(resolveDeskShortcut(base({ key: 'Enter', target: t }))).toEqual({ type: 'approve' });
  });
});

describe('resolveDeskShortcut 守卫', () => {
  it('输入法组词中不触发', () => {
    expect(resolveDeskShortcut(base({ isComposing: true }))).toEqual({ type: 'none' });
  });

  it('带 Ctrl/Meta/Alt 修饰键时不接管（保留 ⌘K 等全局快捷键）', () => {
    expect(resolveDeskShortcut(base({ key: 'j', metaKey: true }))).toEqual({ type: 'none' });
    expect(resolveDeskShortcut(base({ key: 'j', ctrlKey: true }))).toEqual({ type: 'none' });
    expect(resolveDeskShortcut(base({ key: 'Enter', altKey: true }))).toEqual({ type: 'none' });
  });

  it('有弹窗/抽屉打开时不触发', () => {
    expect(resolveDeskShortcut(base({ hasDialogOpen: true }))).toEqual({ type: 'none' });
  });

  it('焦点在输入框/下拉/可编辑区时 j/k/Enter 都不接管', () => {
    expect(resolveDeskShortcut(base({ key: 'j', target: editable }))).toEqual({ type: 'none' });
    expect(resolveDeskShortcut(base({ key: 'Enter', target: editable }))).toEqual({ type: 'none' });
  });

  it('焦点在 dialog/menu/listbox 浮层内时不触发', () => {
    expect(resolveDeskShortcut(base({ key: 'j', target: overlay }))).toEqual({ type: 'none' });
    expect(resolveDeskShortcut(base({ key: 'Enter', target: overlay }))).toEqual({ type: 'none' });
  });

  it('无关按键返回 none', () => {
    expect(resolveDeskShortcut(base({ key: 'x' }))).toEqual({ type: 'none' });
    expect(resolveDeskShortcut(base({ key: ' ' }))).toEqual({ type: 'none' });
  });
});
