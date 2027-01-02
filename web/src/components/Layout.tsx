import {
  Activity, ArrowUpCircle, BellRing, ChartColumn, ChevronDown, FolderTree, Inbox, LayoutDashboard, LibraryBig,
  ListChecks, Loader2, LogOut, Menu, Puzzle, RefreshCw, ScrollText, Search, Send, Settings2, Sparkles,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { Suspense, useCallback, useEffect, useId, useRef, useState, type RefObject } from 'react';
import { ErrorBoundary } from 'react-error-boundary';
import { NavLink, Outlet, useLocation, useOutletContext } from 'react-router-dom';
import { toast } from 'sonner';
import { authApi } from '@/api/auth';
import { dashboardApi } from '@/api/dashboard';
import { isUpgrading } from '@/api/update';
import { AppBackdrop } from '@/components/app/AppBackdrop';
import { BrandMark } from '@/components/app/BrandMark';
import { ConfirmHost } from '@/components/app/ConfirmHost';
import { Sheet } from '@/components/app/Sheet';
import { ToneBadge } from '@/components/app/StatusBadge';
import { ThemeToggle } from '@/components/app/ThemeToggle';
import { CommandMenu } from '@/components/CommandMenu';
import { ErrorFallback } from '@/components/ErrorFallback';
import { ManualSubmitHost } from '@/components/ManualSubmitDialog';
import { Button } from '@/components/ui/button';
import { Toaster } from '@/components/ui/sonner';
import { isMac, useCommandShortcut } from '@/hooks/useCommandShortcut';
import { refreshDashboard, useDashboard } from '@/hooks/useDashboard';
import { useMediaQuery } from '@/hooks/useMediaQuery';
import { usePullToRefresh } from '@/hooks/usePullToRefresh';
import { UPDATE_PATH, useUpdateStatus } from '@/hooks/useUpdateStatus';
import { fullTime } from '@/lib/format';
import { openManualSubmit } from '@/lib/manualSubmit';
import { connectionMeta, REALTIME_LABELS, workerStatus as workerStatusOf } from '@/lib/status';
import type { IDashboard, IUpdateStatus } from '@/lib/types';
import { cn, errorMessage } from '@/lib/utils';

type BadgeKey = 'pending' | 'failed';

interface NavEntry {
  path: string;
  label: string;
  icon: LucideIcon;
  badge?: BadgeKey;
  keywords?: string;
}

const TOP_NAV: NavEntry[] = [
  { path: '/dashboard', label: '检片台', icon: LayoutDashboard, badge: 'pending', keywords: 'dashboard home 总览 检片台' },
  { path: '/tasks', label: '任务', icon: ListChecks, badge: 'failed', keywords: 'tasks 任务 流水 失败' },
  { path: '/library', label: '媒体库', icon: LibraryBig, keywords: 'library 入库 媒体库' },
  { path: '/subscriptions', label: '追剧订阅', icon: BellRing, keywords: 'subscriptions 订阅 追剧 不再接收' },
  { path: '/storage', label: '115 目录', icon: FolderTree, keywords: 'storage 网盘 目录 115' },
  { path: '/config', label: '设置', icon: Settings2, keywords: 'settings config 设置 代理 telegram 115 tmdb' },
];

const MORE_NAV: NavEntry[] = [
  { path: '/inbox', label: '批量待审批', icon: Inbox, badge: 'pending', keywords: 'inbox approve 审批 确认 批量' },
  { path: '/stats', label: '数据统计', icon: ChartColumn, keywords: 'stats 统计 AI 调用' },
  { path: '/extensions', label: '扩展插件', icon: Puzzle, keywords: 'plugins extensions 插件 扩展' },
  { path: '/logs', label: '运行日志', icon: ScrollText, keywords: 'logs 日志' },
  { path: UPDATE_PATH, label: '版本更新', icon: Sparkles, keywords: 'update upgrade 升级 新版本' },
];

const COMMAND_PAGES: NavEntry[] = [...TOP_NAV, ...MORE_NAV];

const MOBILE_TABS: NavEntry[] = [
  { path: '/dashboard', label: '检片台', icon: LayoutDashboard, badge: 'pending' },
  { path: '/tasks', label: '任务', icon: ListChecks, badge: 'failed' },
  { path: '/library', label: '媒体库', icon: LibraryBig },
  { path: '/subscriptions', label: '追剧', icon: BellRing },
];

function useShellStatus() {
  const { dashboard, mode } = useDashboard();
  const counts = dashboard?.counts ?? {};
  const worker = dashboard?.runtime.worker;
  const badges: Record<BadgeKey, number> = {
    pending: (counts.pending_approval ?? 0) + (counts.need_manual ?? 0),
    failed: counts.failed ?? 0,
  };
  return {
    dashboard,
    mode,
    badges,
    workerOnline: Boolean(worker && worker.status === 'running' && !worker.stale),
    // 执行超时后仍停不下来的任务（见 core/worker.py 的 stalled）：进程在，但处理可能被拖住
    stalled: worker && !worker.stale ? worker.stalled ?? null : null,
    // 监控循环本身卡死（探活/目录读取挂死）：与任务卡住区分文案
    monitorStalled: Boolean(worker && !worker.stale && worker.monitor_stalled),
    // 配置文件改坏了、后台仍按上一份有效配置运行（心跳过期时这条也是旧的，不显示）
    configError: worker && !worker.stale ? worker.config_error ?? null : null,
    loaded: dashboard !== null,
    version: dashboard?.version ?? '',
    backdrop: dashboard?.backdrop ?? null,
    received24h: dashboard?.recent?.received_24h ?? 0,
    done24h: dashboard?.recent?.done_24h ?? 0,
  };
}

function CountPill({ count, tone }: { count: number; tone: BadgeKey }) {
  if (!count) return null;
  return (
    <span className={cn(
      'min-w-[18px] rounded-sm px-1.5 text-center font-mono text-[11px] font-semibold leading-[18px] tabular-nums',
      tone === 'failed'
        ? 'bg-destructive/18 text-destructive-ink'
        : 'bg-primary/18 text-primary-ink',
    )}>
      {count > 99 ? '99+' : count}
    </span>
  );
}

/** 点击外部或按 Esc 自动收起的轻浮层容器，用于顶栏「系统脉搏」与「更多」菜单。
 *  传入 triggerRef 时，Esc 关闭后把焦点归还触发按钮（键盘/读屏可预期）。 */
function useDismissable(open: boolean, onClose: () => void, triggerRef?: RefObject<HTMLElement | null>) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose();
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        onClose();
        triggerRef?.current?.focus();
      }
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open, onClose, triggerRef]);
  return ref;
}

/** 顶栏右侧「系统脉搏」弹窗：集中展示 Worker / 连接健康与 Bot 通知队列，不占用检片台主屏。 */
function SystemPulsePopover({ dashboard, mode, workerOnline, loaded, received24h, done24h }: {
  dashboard: IDashboard | null;
  mode: 'live' | 'polling' | 'offline';
  workerOnline: boolean;
  loaded: boolean;
  received24h: number;
  done24h: number;
}) {
  const [open, setOpen] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const close = useCallback(() => setOpen(false), []);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelId = useId();
  const boxRef = useDismissable(open, close, triggerRef);

  const worker = dashboard?.runtime.worker;
  const stalled = worker && !worker.stale ? worker.stalled ?? null : null;
  const monitorStalled = Boolean(worker && !worker.stale && worker.monitor_stalled);
  const configError = worker && !worker.stale ? worker.config_error ?? null : null;
  const workerStatus = workerStatusOf(worker);
  const failedDeliveries = dashboard?.deliveries.failed ?? 0;
  const hasIssue = loaded && (!workerOnline || Boolean(stalled) || monitorStalled || Boolean(configError)
    || failedDeliveries > 0 || (dashboard?.alerts?.length ?? 0) > 0);

  const retryDeliveries = async () => {
    setRetrying(true);
    try {
      const { items } = await dashboardApi.failedDeliveries();
      let accepted = 0;
      for (const item of items) {
        try { await dashboardApi.retryDelivery(item.id); accepted += 1; } catch { /* 已被其他管理端重试 */ }
      }
      toast.success(`已重新发送 ${accepted} 条通知`);
      void refreshDashboard();
    } catch (err) {
      toast.error(errorMessage(err, '重试失败'));
    } finally {
      setRetrying(false);
    }
  };

  return (
    <div ref={boxRef} className="relative">
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="dialog"
        aria-controls={panelId}
        aria-label="查看系统运行状态与通知队列"
        className={cn(
          'press inline-flex h-8 items-center gap-2.5 rounded-md px-2.5 text-xs text-muted-foreground hover:bg-accent hover:text-foreground',
          open && 'bg-accent text-foreground',
        )}
      >
        <span className="inline-flex items-center gap-1.5">
          <span className={cn(
            'size-2 shrink-0 rounded-full',
            !loaded
              ? 'bg-faint'
              : hasIssue
                ? 'bg-warning shadow-[0_0_8px_color-mix(in_srgb,var(--warning)_65%,transparent)]'
                : 'bg-success shadow-[0_0_8px_color-mix(in_srgb,var(--success)_65%,transparent)]',
          )} />
          <span className="font-medium text-foreground/90">
            {!loaded ? '连接中' : !workerOnline ? '后台未运行' : stalled ? '任务卡住' : monitorStalled ? '监控卡住' : '服务在线'}
          </span>
        </span>
        {loaded ? (
          <span className="hidden border-l border-border pl-2.5 font-mono text-[11.5px] text-faint tabular-nums xl:inline">
            24h 收 {received24h} / 入 {done24h}
          </span>
        ) : null}
      </button>

      {open ? (
        <div
          id={panelId}
          role="dialog"
          aria-label="系统运行状态与通知队列"
          className="animate-popover-in origin-top-right absolute right-0 top-[calc(100%+8px)] z-50 w-80 rounded-lg bg-popover p-4 ring-1 ring-line-strong shadow-overlay"
        >
          <div className="mb-3 flex items-center justify-between">
            <div className="flex items-center gap-2 text-[13px] font-semibold text-foreground">
              <Activity className={cn('size-3.5', hasIssue ? 'text-warning-ink' : 'text-success-ink')} />
              运行状态与连接
            </div>
            <div className="flex items-center gap-1.5">
              <ToneBadge
                tone={mode === 'live' && workerOnline ? 'success' : 'neutral'}
                pulse={mode === 'live' && workerOnline}
              >
                {mode === 'live' ? '页面实时' : REALTIME_LABELS[mode]}
              </ToneBadge>
              <button
                type="button"
                onClick={() => void refreshDashboard()}
                aria-label="刷新状态"
                title="刷新状态"
                className="press grid size-6 place-items-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
              >
                <RefreshCw className="size-3.5" />
              </button>
            </div>
          </div>

          {dashboard ? (
            <>
              <div className="divide-y divide-border/70">
                <div className="flex items-center justify-between gap-2 py-2 text-xs first:pt-0">
                  <span className="text-foreground/90">后台 Worker</span>
                  <span title={worker?.updated_at ? `最近心跳 ${fullTime(worker.updated_at)}` : undefined}>
                    <ToneBadge tone={connectionMeta(workerStatus).tone}>{connectionMeta(workerStatus).label}</ToneBadge>
                  </span>
                </div>
                {Object.entries(dashboard.connections).map(([key, conn]) => {
                  const meta = connectionMeta(conn.status);
                  return (
                    <div key={key} className="flex items-center justify-between gap-2 py-2 text-xs last:pb-0">
                      <span className="min-w-0 truncate text-foreground/90">{conn.label}</span>
                      <span title={conn.error ? `最近错误：${conn.error}` : conn.observed_at ? `更新于 ${fullTime(conn.observed_at)}` : undefined}>
                        <ToneBadge tone={meta.tone}>{meta.label}</ToneBadge>
                      </span>
                    </div>
                  );
                })}
              </div>

              {stalled ? (
                <p className="mt-2.5 rounded-md bg-destructive/12 px-2.5 py-1.5 text-xs text-destructive-ink">
                  任务 {stalled} 执行超时后仍未结束，请重启主进程（转存已发出的任务重启后只核验、不重发）。
                </p>
              ) : null}
              {!stalled && monitorStalled ? (
                <p className="mt-2.5 rounded-md bg-destructive/12 px-2.5 py-1.5 text-xs text-destructive-ink">
                  后台监控循环长时间未响应，自动复查与冷却同步可能已暂停，请重启主进程。
                </p>
              ) : null}
              {configError ? (
                <p className="mt-2.5 rounded-md bg-destructive/12 px-2.5 py-1.5 text-xs text-destructive-ink">{configError}</p>
              ) : worker && worker.config_revision !== dashboard.config_revision && !worker.stale ? (
                <p className="mt-2.5 rounded-md bg-info/12 px-2.5 py-1.5 text-xs text-info-ink">配置已保存，等待后台采用新版本…</p>
              ) : null}

              <div className="mt-3.5 border-t border-border/80 pt-3">
                <div className="mb-2 flex items-center justify-between text-xs">
                  <span className="inline-flex items-center gap-1.5 font-medium text-foreground">
                    <Send className="size-3 text-muted-foreground" />通知投递
                  </span>
                  {failedDeliveries > 0 ? (
                    <Button size="sm" variant="outline" disabled={retrying} onClick={() => void retryDeliveries()}>重发失败</Button>
                  ) : null}
                </div>
                <div className="grid grid-cols-3 gap-2 text-center">
                  {[
                    { label: '待发送', value: (dashboard.deliveries.pending ?? 0) + (dashboard.deliveries.delivering ?? 0), danger: false },
                    { label: '已发送', value: dashboard.deliveries.done ?? 0, danger: false },
                    { label: '失败', value: failedDeliveries, danger: true },
                  ].map((x) => (
                    <div key={x.label} className="rounded-md bg-muted/80 px-2 py-2">
                      <div className={cn('font-mono text-base font-semibold tabular-nums', x.danger && x.value > 0 && 'text-destructive-ink')}>
                        {x.value}
                      </div>
                      <div className="text-[11px] text-muted-foreground">{x.label}</div>
                    </div>
                  ))}
                </div>
              </div>

              {(!workerOnline || Object.values(dashboard.connections).some((c) => !c.configured || c.status === 'error' || c.status === 'failed' || c.status === 'expired')) ? (
                <div className="mt-3 border-t border-border/80 pt-2.5 text-right">
                  <NavLink to="/config" onClick={close} className="text-xs font-semibold text-primary-ink hover:underline">
                    前往设置排查或补全连接 →
                  </NavLink>
                </div>
              ) : null}
            </>
          ) : (
            <p className="py-2 text-xs text-muted-foreground">正在读取后台运行状态…</p>
          )}
        </div>
      ) : null}
    </div>
  );
}

/** 顶栏「更多」菜单：收纳次级页面（批量审批、统计、插件、日志、更新）、主题切换与退出登录。 */
function MoreMenu({ badges, version, update, authRequired, onLogout }: {
  badges: Record<BadgeKey, number>;
  version: string;
  update?: IUpdateStatus;
  authRequired: boolean;
  onLogout: () => void;
}) {
  const [open, setOpen] = useState(false);
  const { pathname } = useLocation();
  const close = useCallback(() => setOpen(false), []);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuId = useId();
  const boxRef = useDismissable(open, close, triggerRef);
  const insideMore = MORE_NAV.some((item) => pathname.startsWith(item.path));

  return (
    <div ref={boxRef} className="relative">
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="menu"
        aria-controls={menuId}
        className={cn(
          'press relative inline-flex h-8 items-center gap-1 rounded-md px-2.5 text-[13px] transition-colors',
          insideMore || open
            ? 'bg-accent font-semibold text-foreground'
            : 'text-muted-foreground hover:bg-accent/70 hover:text-foreground',
        )}
      >
        <span>更多</span>
        <ChevronDown className={cn('size-3.5 text-faint transition-transform duration-200', open && 'rotate-180')} />
        {update?.available ? <span className="size-1.5 rounded-full bg-primary" aria-label="有新版本" /> : null}
      </button>

      {open ? (
        <div
          id={menuId}
          role="menu"
          aria-label="更多功能"
          className="animate-popover-in origin-top-right absolute right-0 top-[calc(100%+8px)] z-50 w-60 rounded-lg bg-popover p-1.5 ring-1 ring-line-strong shadow-overlay"
        >
          <div className="space-y-0.5">
            {MORE_NAV.map((item) => {
              const Icon = item.icon;
              const count = item.badge ? badges[item.badge] : 0;
              return (
                <NavLink
                  key={item.path}
                  to={item.path}
                  role="menuitem"
                  onClick={close}
                  className={({ isActive }) => cn(
                    'flex items-center gap-2.5 rounded-md px-2.5 py-2 text-[13px] transition-colors',
                    isActive
                      ? 'bg-accent font-semibold text-foreground'
                      : 'text-muted-foreground hover:bg-accent/70 hover:text-foreground',
                  )}
                >
                  <Icon className="size-4 shrink-0" strokeWidth={1.8} />
                  <span className="flex-1 truncate">{item.label}</span>
                  {item.badge ? <CountPill count={count} tone={item.badge} /> : null}
                  {item.path === UPDATE_PATH && update?.available ? (
                    <span className="rounded-sm bg-primary/18 px-1.5 font-mono text-[11px] font-semibold text-primary-ink">
                      v{update.latest}
                    </span>
                  ) : null}
                </NavLink>
              );
            })}
          </div>

          <div className="mt-1.5 border-t border-border/80 px-2 pb-1 pt-2.5">
            <div className="mb-1.5 flex items-center justify-between text-[11px] text-faint">
              <span>界面主题</span>
              {version ? <span className="font-mono">v{version.replace(/^v/, '')}</span> : null}
            </div>
            <ThemeToggle fill />
            {authRequired ? (
              <button
                type="button"
                role="menuitem"
                onClick={() => { close(); onLogout(); }}
                className="press mt-2 flex w-full items-center justify-center gap-1.5 rounded-md py-1.5 text-xs text-muted-foreground hover:bg-destructive/12 hover:text-destructive-ink"
              >
                <LogOut className="size-3.5" />退出登录
              </button>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}

/** 移动端「更多」抽屉里的完整导航清单。 */
function MobileDrawerContent({ badges, workerOnline, stalled, monitorStalled, configError, loaded, version, update, authRequired, onLogout, onNavigate }: {
  badges: Record<BadgeKey, number>;
  workerOnline: boolean;
  stalled: string | null;
  monitorStalled: boolean;
  configError: string | null;
  loaded: boolean;
  version: string;
  update?: IUpdateStatus;
  authRequired: boolean;
  onLogout: () => void;
  onNavigate: () => void;
}) {
  const groups: Array<{ title: string; items: NavEntry[] }> = [
    { title: '工作台', items: [TOP_NAV[0], MORE_NAV[0], TOP_NAV[1]] },
    { title: '媒体与追剧', items: [TOP_NAV[2], TOP_NAV[3], MORE_NAV[1]] },
    { title: '存储与系统', items: [TOP_NAV[4], TOP_NAV[5], MORE_NAV[2], MORE_NAV[3], MORE_NAV[4]] },
  ];
  return (
    <div className="-mx-5 -my-5 flex h-[calc(100%+2.5rem)] flex-col">
      <nav aria-label="全部页面" className="flex-1 overflow-y-auto px-3 py-3">
        {groups.map((group) => (
          <div key={group.title} className="mb-3 last:mb-0">
            <div className="px-2.5 pb-1 text-[11px] font-medium text-faint">{group.title}</div>
            <div className="space-y-0.5">
              {group.items.map((item) => {
                const Icon = item.icon;
                const count = item.badge ? badges[item.badge] : 0;
                return (
                  <NavLink
                    key={item.path}
                    to={item.path}
                    onClick={onNavigate}
                    className={({ isActive }) => cn(
                      'press flex items-center gap-2.5 rounded-md px-2.5 py-2.5 text-sm',
                      isActive ? 'bg-accent font-semibold text-foreground' : 'text-foreground/85 hover:bg-accent/60',
                    )}
                  >
                    <Icon className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.8} />
                    <span className="flex-1 truncate">{item.label}</span>
                    {item.badge ? <CountPill count={count} tone={item.badge} /> : null}
                  </NavLink>
                );
              })}
            </div>
          </div>
        ))}
      </nav>
      <div className="space-y-2.5 border-t border-border px-4 py-3.5">
        {update?.available || isUpgrading(update) ? (
          <NavLink
            to={UPDATE_PATH}
            onClick={onNavigate}
            className="flex min-h-9 items-center gap-2 rounded-md bg-primary/15 px-3 py-1.5 text-xs font-semibold text-primary-ink"
          >
            {isUpgrading(update) ? <Loader2 className="size-3.5 animate-spin" /> : <ArrowUpCircle className="size-3.5" />}
            <span>{isUpgrading(update) ? `正在升级到 v${update?.upgrade.state?.target}…` : `新版本 v${update?.latest} 可升级`}</span>
          </NavLink>
        ) : null}
        <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-2">
            <span className={cn('size-2 rounded-full', !loaded ? 'bg-faint' : workerOnline && !stalled && !monitorStalled && !configError ? 'bg-success' : 'bg-warning')} />
            <span>{!loaded ? '连接中' : !workerOnline ? '后台未运行' : stalled ? '有任务卡住' : monitorStalled ? '监控循环卡住' : configError ? '配置文件有误' : '后台运行中'}</span>
          </span>
          {version ? <span className="font-mono text-[11px] text-faint">v{version.replace(/^v/, '')}</span> : null}
        </div>
        {stalled ? (
          <p className="rounded-md bg-destructive/12 px-2.5 py-1.5 text-xs text-destructive-ink">
            任务 {stalled} 执行超时后仍未结束，请重启主进程（转存已发出的任务重启后只核验、不重发）。
          </p>
        ) : null}
        {!stalled && monitorStalled ? (
          <p className="rounded-md bg-destructive/12 px-2.5 py-1.5 text-xs text-destructive-ink">
            后台监控循环长时间未响应，自动复查与冷却同步可能已暂停，请重启主进程。
          </p>
        ) : null}
        {configError ? (
          <p className="rounded-md bg-destructive/12 px-2.5 py-1.5 text-xs text-destructive-ink">{configError}</p>
        ) : null}
        <ThemeToggle fill />
        {authRequired ? (
          <button
            type="button"
            onClick={() => { onNavigate(); onLogout(); }}
            className="press flex min-h-9 w-full items-center justify-center gap-1.5 rounded-md border border-border text-xs text-muted-foreground hover:text-destructive-ink"
          >
            <LogOut className="size-3.5" />退出登录
          </button>
        ) : null}
      </div>
    </div>
  );
}

export const Layout = () => {
  const status = useShellStatus();
  const [drawer, setDrawer] = useState(false);
  const [command, setCommand] = useState(false);
  const openCommand = useCallback(() => { setDrawer(false); setCommand(true); }, []);
  useCommandShortcut(openCommand);
  const update = useUpdateStatus();
  // auth_required 由根路由 Root 请求一次后经 Outlet context 透传，避免 Layout 再发一次 /api/auth/status。
  const outlet = useOutletContext<{ authRequired?: boolean } | undefined>();
  const { pathname } = useLocation();
  const tabIndex = MOBILE_TABS.findIndex((t) => pathname.startsWith(t.path));
  const pullEnabled = useMediaQuery('(max-width: 1023px)');
  const { pull, refreshing, ready, threshold } = usePullToRefresh(pullEnabled);

  const logout = async () => {
    try {
      await authApi.logout();
      window.location.reload();
    } catch (e) {
      toast.error(errorMessage(e, '退出登录失败'));
    }
  };

  const authRequired = Boolean(outlet?.authRequired);
  const versionTag = status.version ? `v${status.version.replace(/^v/, '')}` : '';

  return (
    <div className="flex min-h-screen flex-col text-foreground">
      <AppBackdrop path={status.backdrop} />

      {/* 桌面顶部电影片头栏（取消常驻左侧边栏，把空间交给检片台与内容区） */}
      <header className="glass-page glass-blur sticky top-0 z-30 hidden h-14 items-center justify-between gap-4 border-b border-border px-6 lg:flex">
        <div className="flex shrink-0 items-center gap-2.5">
          <NavLink to="/dashboard" className="flex items-center gap-2.5 outline-none">
            <BrandMark className="size-[26px]" />
            <span className="font-serif text-[17px] font-bold tracking-[0.06em] text-foreground">REELAY</span>
          </NavLink>
          <span className="hidden border-l border-border pl-2.5 font-mono text-[11px] tracking-[0.06em] text-faint 2xl:inline">
            SCREENING DESK{versionTag ? ` · ${versionTag}` : ''}
          </span>
          {update.data?.available || isUpgrading(update.data) ? (
            <NavLink
              to={UPDATE_PATH}
              className="inline-flex items-center gap-1 rounded-sm bg-primary/18 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-primary-ink hover:bg-primary/25"
            >
              {isUpgrading(update.data) ? <Loader2 className="size-3 animate-spin" /> : <ArrowUpCircle className="size-3" />}
              {isUpgrading(update.data) ? '升级中' : `v${update.data?.latest}`}
            </NavLink>
          ) : null}
        </div>

        <nav aria-label="主导航" className="flex items-center gap-1">
          {TOP_NAV.map((item) => {
            const count = item.badge ? status.badges[item.badge] : 0;
            return (
              <NavLink
                key={item.path}
                to={item.path}
                className={({ isActive }) => cn(
                  'press relative inline-flex h-8 items-center gap-1.5 rounded-md px-3 text-[13.5px] transition-colors',
                  isActive
                    ? 'bg-accent font-semibold text-foreground after:absolute after:inset-x-3 after:-bottom-[13px] after:h-[2px] after:bg-primary'
                    : 'text-muted-foreground hover:bg-accent/65 hover:text-foreground',
                )}
              >
                <span>{item.label}</span>
                {item.badge ? <CountPill count={count} tone={item.badge} /> : null}
              </NavLink>
            );
          })}
          <MoreMenu
            badges={status.badges}
            version={status.version}
            update={update.data}
            authRequired={authRequired}
            onLogout={() => void logout()}
          />
        </nav>

        <div className="flex shrink-0 items-center gap-2.5">
          <SystemPulsePopover
            dashboard={status.dashboard}
            mode={status.mode}
            workerOnline={status.workerOnline}
            loaded={status.loaded}
            received24h={status.received24h}
            done24h={status.done24h}
          />
          <button
            type="button"
            onClick={openCommand}
            aria-label={`检索片库或任务（${isMac ? '⌘' : 'Ctrl+'}K）`}
            className="press inline-flex h-8 items-center gap-2.5 rounded-md bg-card px-2.5 text-xs text-muted-foreground shadow-btn hover:text-foreground"
          >
            <Search className="size-3.5 shrink-0" />
            <span className="hidden xl:inline">检索片库或任务</span>
            <kbd className="rounded-sm bg-muted px-1 py-0.5 font-mono text-[11px] leading-none text-faint">
              {isMac ? '⌘' : 'Ctrl'}K
            </kbd>
          </button>
        </div>
      </header>

      {/* 移动端顶栏 */}
      <header className="glass-page glass-blur sticky top-0 z-30 flex h-[calc(3.5rem+env(safe-area-inset-top))] items-center justify-between border-b border-border px-4 pt-[env(safe-area-inset-top)] lg:hidden">
        <NavLink to="/dashboard" className="flex items-center gap-2.5">
          <BrandMark className="size-7" />
          <span className="font-serif text-base font-bold tracking-[0.06em] text-foreground">REELAY</span>
        </NavLink>
        <div className="flex items-center gap-1.5">
          <span
            aria-label={!status.workerOnline ? '后台未运行' : status.stalled ? '有任务卡住' : status.monitorStalled ? '监控循环卡住' : status.configError ? '配置文件有误' : '后台运行中'}
            className={cn(
              'mr-1 size-2 rounded-full',
              !status.loaded ? 'bg-faint' : status.workerOnline && !status.stalled && !status.monitorStalled && !status.configError ? 'bg-success' : 'bg-warning',
            )}
          />
          <button
            type="button"
            onClick={openCommand}
            aria-label="搜索"
            className="press grid size-9 place-items-center rounded-md text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            <Search className="size-[18px]" />
          </button>
        </div>
      </header>

      <Sheet open={drawer} onOpenChange={setDrawer} title="全部页面" side="left" className="p-0">
        <MobileDrawerContent
          badges={status.badges}
          workerOnline={status.workerOnline}
          stalled={status.stalled}
          monitorStalled={status.monitorStalled}
          configError={status.configError}
          loaded={status.loaded}
          version={status.version}
          update={update.data}
          authRequired={authRequired}
          onLogout={() => void logout()}
          onNavigate={() => setDrawer(false)}
        />
      </Sheet>

      <main className="min-w-0 flex-1">
        <ErrorBoundary FallbackComponent={ErrorFallback} resetKeys={[pathname]}>
          <Suspense fallback={null}><Outlet context={update} /></Suspense>
        </ErrorBoundary>
      </main>

      {/* 下拉刷新指示器（手机） */}
      {pullEnabled ? (
        <div
          aria-hidden
          className="pointer-events-none fixed inset-x-0 top-[calc(3.5rem+env(safe-area-inset-top))] z-20 flex justify-center lg:hidden"
          style={{
            transform: `translateY(${refreshing ? 14 : pull * 0.6 - 26}px)`,
            opacity: refreshing ? 1 : Math.min(1, pull / threshold),
            transition: pull ? 'none' : 'transform 300ms var(--ease-out-strong), opacity 300ms',
          }}
        >
          <span className="grid size-9 place-items-center rounded-full bg-card shadow-raised">
            <RefreshCw
              className={cn('size-4', ready || refreshing ? 'text-primary' : 'text-muted-foreground', refreshing && 'animate-spin')}
              style={refreshing ? undefined : { transform: `rotate(${pull * 3}deg)` }}
            />
          </span>
        </div>
      ) : null}

      {/* 移动端底部浮动 Dock */}
      <nav aria-label="快捷导航" className="glass-overlay glass-blur fixed inset-x-3 bottom-[calc(0.5rem+env(safe-area-inset-bottom))] z-30 grid grid-cols-5 rounded-xl p-1.5 shadow-overlay lg:hidden">
        <span
          aria-hidden
          className="absolute inset-y-1.5 left-1.5 w-[calc((100%-0.75rem)/5)] rounded-lg bg-accent shadow-[inset_0_0_0_1px_var(--line)] transition-transform duration-300 ease-(--ease-out-strong)"
          style={{ transform: `translateX(${(tabIndex >= 0 ? tabIndex : 4) * 100}%)` }}
        />
        {MOBILE_TABS.map((item) => {
          const Icon = item.icon;
          const count = item.badge ? status.badges[item.badge] : 0;
          return (
            <NavLink
              key={item.path}
              to={item.path}
              className={({ isActive }) => cn(
                'press relative flex flex-col items-center gap-0.5 rounded-lg py-2 text-[11px] font-medium',
                isActive ? 'text-foreground' : 'text-muted-foreground',
              )}
            >
              {({ isActive }) => (
                <>
                  <Icon className={cn('size-5', isActive && 'text-primary-ink')} strokeWidth={isActive ? 2.1 : 1.8} />
                  {item.label}
                  {count ? (
                    <span className={cn(
                      'absolute left-1/2 top-1 ml-1.5 min-w-4 rounded-full px-1 text-center font-mono text-[11px] font-semibold leading-4',
                      item.badge === 'failed'
                        ? 'bg-destructive text-destructive-foreground'
                        : 'bg-primary text-primary-foreground',
                    )}>
                      {count > 99 ? '99+' : count}
                    </span>
                  ) : null}
                </>
              )}
            </NavLink>
          );
        })}
        <button
          type="button"
          onClick={() => setDrawer(true)}
          className={cn(
            'press relative flex flex-col items-center gap-0.5 rounded-lg py-1.5 text-[11px] font-medium',
            tabIndex < 0 ? 'text-foreground' : 'text-muted-foreground',
          )}
          aria-current={tabIndex < 0 ? 'page' : undefined}
          aria-label={update.data?.available ? '更多（有新版本）' : undefined}
        >
          <Menu className={cn('size-5', tabIndex < 0 && 'text-primary-ink')} strokeWidth={tabIndex < 0 ? 2.1 : 1.8} />
          更多
          {update.data?.available ? <span className="absolute left-1/2 top-1 ml-2 size-2 rounded-full bg-primary" /> : null}
        </button>
      </nav>

      <CommandMenu open={command} onOpenChange={setCommand} pages={COMMAND_PAGES} onManualSubmit={() => openManualSubmit()} />
      <Toaster
        position={pullEnabled ? 'bottom-center' : 'bottom-right'}
        offset={pullEnabled ? { bottom: 'calc(5.25rem + env(safe-area-inset-bottom))' } : { bottom: 20, right: 24 }}
        mobileOffset={{ bottom: 'calc(5.25rem + env(safe-area-inset-bottom))', left: 12, right: 12 }}
        closeButton
      />
      <ConfirmHost />
      <ManualSubmitHost />
    </div>
  );
};
