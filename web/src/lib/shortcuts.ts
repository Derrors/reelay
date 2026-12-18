/**
 * 检片台键盘直审快捷键的纯判定，便于在无 DOM 的 vitest 里覆盖全部边界。
 *
 * 组件负责把键盘事件与事件目标归一化成 {@link DeskKeyInput}，这里只决定「该做什么」，
 * 不碰 DOM、不发请求。焦点在队列条目按钮上时 J/K 仍然切换（修复鼠标点选后快捷键被永久屏蔽）；
 * Enter 则把普通交互控件（非队列按钮、链接、tab 等）让给浏览器自身的点击，只有队列条目或
 * 空白/非交互区域才由检片台执行主动作，避免一次按键触发两次。
 */

export type DeskTab = 'pending_approval' | 'need_manual';

export type DeskShortcut =
  | { type: 'select'; index: number }
  | { type: 'approve' }
  | { type: 'open_detail' }
  | { type: 'none' };

/** 事件目标的归一化描述（由组件从 HTMLElement 计算）。 */
export interface DeskTargetInfo {
  /** 是否为队列条目按钮（带 data-queue-item）。 */
  queueItem: boolean;
  /** 是否在可编辑控件内（input/textarea/select/contenteditable）。 */
  editable: boolean;
  /** 是否在浮层内（dialog/alertdialog/menu/listbox）。 */
  overlay: boolean;
  /** 是否为应当自行处理 Enter 的其它交互控件（非队列 button、a、summary、role=button/tab/menuitem）。 */
  otherControl: boolean;
}

export interface DeskKeyInput {
  key: string;
  metaKey?: boolean;
  ctrlKey?: boolean;
  altKey?: boolean;
  /** 输入法组合中（中文组词），此时按键不应触发快捷键。 */
  isComposing?: boolean;
  target: DeskTargetInfo | null;
  /** 页面上是否已有打开的对话框/抽屉（含命令菜单等）。 */
  hasDialogOpen: boolean;
  queueLength: number;
  selectedIndex: number;
  /** 当前条目是否正在执行动作。 */
  busy: boolean;
  /** 待确认页签里当前条目是否允许 approve。 */
  canApprove: boolean;
  tab: DeskTab;
}

const NAV_NEXT_KEYS = new Set(['j', 'J', 'ArrowDown']);
const NAV_PREV_KEYS = new Set(['k', 'K', 'ArrowUp']);

function clampIndex(index: number, length: number): number {
  if (length <= 0) return -1;
  if (index < 0) return 0;
  return Math.min(index, length - 1);
}

/**
 * 判定一次 keydown 对应的检片台动作。调用方据返回值决定是否 preventDefault 与执行。
 */
export function resolveDeskShortcut(input: DeskKeyInput): DeskShortcut {
  const {
    key, metaKey, ctrlKey, altKey, isComposing, target, hasDialogOpen,
    queueLength, selectedIndex, busy, canApprove, tab,
  } = input;

  // 输入法组词、组合修饰键（如 ⌘K/Ctrl+F）、任何弹窗打开、焦点在输入/浮层内：一律不接管。
  if (isComposing || metaKey || ctrlKey || altKey || hasDialogOpen) return { type: 'none' };
  if (target?.editable || target?.overlay) return { type: 'none' };
  if (queueLength <= 0) return { type: 'none' };

  if (NAV_NEXT_KEYS.has(key)) {
    return { type: 'select', index: clampIndex(selectedIndex + 1, queueLength) };
  }
  if (NAV_PREV_KEYS.has(key)) {
    return { type: 'select', index: clampIndex(selectedIndex - 1, queueLength) };
  }

  if (key === 'Enter') {
    // 焦点在其它交互控件上时让控件自己响应 Enter（如「批量审批」链接、页签、普通按钮），
    // 否则会与原生 click 重复或抢动作。队列条目按钮由我们统一按当前选中项处理。
    if (target?.otherControl && !target.queueItem) return { type: 'none' };
    if (busy) return { type: 'none' };
    if (tab === 'pending_approval') {
      return canApprove ? { type: 'approve' } : { type: 'none' };
    }
    return { type: 'open_detail' };
  }

  return { type: 'none' };
}

/**
 * 计算事件目标的归一化描述。传入 null（如 target 不是元素）时按空白区域处理。
 */
export function describeDeskTarget(el: EventTarget | null): DeskTargetInfo | null {
  if (!(el instanceof HTMLElement)) return null;
  const closest = (selector: string) => Boolean(el.closest(selector));
  // isContentEditable 已覆盖自身或祖先带 contenteditable（含 bare="") 的情况。
  const editable = el.isContentEditable || closest('input, textarea, select');
  const overlay = closest('[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"]');
  const queueItem = closest('[data-queue-item]');
  const otherControl = closest(
    'button:not([data-queue-item]), a[href], summary, [role="button"], [role="tab"], [role="menuitem"]',
  );
  return { queueItem, editable, overlay, otherControl };
}

/**
 * 把键盘导航后的焦点同步到新选中的队列条目：仅当焦点原本就在某个队列条目上时才移动，
 * 避免鼠标/其他控件场景下抢夺焦点。优先选择当前可见的选中按钮（桌面与移动两套列表可能同时在 DOM）。
 */
export function focusSelectedQueueItem(active: Element | null): boolean {
  if (!(active instanceof HTMLElement) || !active.matches('[data-queue-item]')) return false;
  const candidates = Array.from(
    document.querySelectorAll<HTMLElement>('[data-queue-item][aria-current="true"]'),
  );
  const visible = candidates.find((node) => node.offsetParent !== null || node.getClientRects().length > 0)
    ?? candidates[0];
  visible?.focus({ preventScroll: true });
  return Boolean(visible);
}
