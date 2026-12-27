import { useEffect, useRef, useState } from 'react';
import {
  Bot, CircleAlert, KeyRound, Loader2, LogOut, QrCode, RefreshCw, Send, Smartphone, X,
} from 'lucide-react';
import { toast } from 'sonner';
import {
  formatTelegramAccount, telegramApi, type ITelegramAccount, type ITelegramAuthFlow, type ITelegramAuthStatus,
} from '@/api/telegram';
import { Panel } from '@/components/app/Panel';
import { ToneBadge } from '@/components/app/StatusBadge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { useAsync } from '@/hooks/useAsync';
import { refreshDashboard } from '@/hooks/useDashboard';
import { useLiveReload } from '@/hooks/useLiveReload';
import { confirmDialog } from '@/lib/confirm';
import { fullTime, relativeTime } from '@/lib/format';
import type { ChangeScope } from '@/lib/realtime';
import { connectionMeta } from '@/lib/status';
import { errorMessage } from '@/lib/utils';

const RUNTIME_SCOPES: ChangeScope[] = ['runtime'];

interface TelegramAuthSummaryProps {
  status: ITelegramAuthStatus;
  busy: boolean;
  activeMode: 'qr' | 'phone' | null;
  onStartQr: () => void;
  onOpenPhone: () => void;
  onLogout: () => void;
}

/** 个人监听账号与控制 Bot 的双列实时状态卡（无副作用，便于单测直接断言）。 */
export function TelegramAuthSummary({
  status, busy, activeMode, onStartQr, onOpenPhone, onLogout,
}: TelegramAuthSummaryProps) {
  const listenerMeta = connectionMeta(status.listener.status);
  const botMeta = connectionMeta(status.control_bot.status);
  const accountLabel = formatTelegramAccount(status.account);
  const canLogin = status.api_configured && !busy && activeMode === null;
  const loggedIn = status.session_exists && status.listener.status !== 'not_logged_in';

  return (
    <div className="grid gap-4 md:grid-cols-2">
      <section className="flex min-w-0 flex-col rounded-lg border border-border bg-background/60 p-4">
        <div className="flex items-start gap-3">
          <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-primary/10 text-primary">
            <Send className="size-4" />
          </span>
          <div className="min-w-0 flex-1">
            <p className="text-xs text-muted-foreground">第 1 步 · 监听来源必备</p>
            <h3 className="text-sm font-semibold leading-6">个人 Telegram 账号</h3>
          </div>
          <ToneBadge tone={listenerMeta.tone}>{listenerMeta.label}</ToneBadge>
        </div>
        <p className="mt-3 text-[13px] leading-6 text-foreground/85">
          {accountLabel
            ? <>当前会话：<span className="font-mono text-xs text-foreground">{accountLabel}</span></>
            : status.api_configured
              ? '可直接网页扫码或用手机号验证码登录，无需进入终端；登录成功后主进程会自动接上。'
              : '请先在下方填写并保存 API ID 与 API Hash，然后即可在此扫码或验证码登录。'}
        </p>
        {status.listener.error ? (
          <p className="mt-2 flex items-start gap-1.5 text-xs leading-5 text-destructive-ink">
            <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
            <span className="min-w-0 break-words">{status.listener.error}</span>
          </p>
        ) : (
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            {status.listener.observed_at
              ? <span title={fullTime(status.listener.observed_at)}>状态更新于 {relativeTime(status.listener.observed_at)}</span>
              : status.session_exists ? '已存在本地会话文件，等待主进程连接。' : '尚未建立个人账号会话。'}
          </p>
        )}
        <div className="mt-auto flex flex-wrap items-center gap-2 pt-4">
          <Button
            size="sm"
            variant={status.listener.status === 'connected' ? 'outline' : 'default'}
            disabled={!canLogin}
            onClick={onStartQr}
            title={status.api_configured ? '用手机 Telegram 扫码登录个人账号' : '请先在下方填写并保存 API ID 与 API Hash'}
          >
            {busy && activeMode === 'qr' ? <Loader2 className="animate-spin" /> : <QrCode />}
            {loggedIn ? '重新扫码登录' : '扫码登录'}
          </Button>
          <Button
            size="sm"
            variant="outline"
            disabled={!canLogin}
            onClick={onOpenPhone}
            title={status.api_configured ? '输入手机号与验证码登录个人账号' : '请先在下方填写并保存 API ID 与 API Hash'}
          >
            <Smartphone />手机号登录
          </Button>
          {status.session_exists ? (
            <Button
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={onLogout}
              className="text-destructive-ink not-disabled:hover:bg-destructive/10 not-disabled:hover:text-destructive-ink"
            >
              <LogOut />清除会话
            </Button>
          ) : null}
        </div>
      </section>

      <section className="flex min-w-0 flex-col rounded-lg border border-border bg-background/60 p-4">
        <div className="flex items-start gap-3">
          <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-muted text-muted-foreground">
            <Bot className="size-4" />
          </span>
          <div className="min-w-0 flex-1">
            <p className="text-xs text-muted-foreground">第 2 步 · 审批卡片与通知（可选）</p>
            <h3 className="text-sm font-semibold leading-6">控制 Bot</h3>
          </div>
          <ToneBadge tone={botMeta.tone}>{botMeta.label}</ToneBadge>
        </div>
        <p className="mt-3 text-[13px] leading-6 text-foreground/85">
          向你推送待审批卡片、处理结果通知，并支持在 Telegram 里直接审批或对话查询。
        </p>
        {status.control_bot.error ? (
          <p className="mt-2 flex items-start gap-1.5 text-xs leading-5 text-destructive-ink">
            <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
            <span className="min-w-0 break-words">{status.control_bot.error}</span>
          </p>
        ) : (
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            {status.control_bot.observed_at
              ? <span title={fullTime(status.control_bot.observed_at)}>状态更新于 {relativeTime(status.control_bot.observed_at)}</span>
              : status.control_bot.configured
                ? '已填写 Bot Token 与机主 ID，等待主进程连接。'
                : '在下方填写控制 Bot Token（登录个人号后会自动回填机主 ID），保存后自动上线。'}
          </p>
        )}
      </section>
    </div>
  );
}

interface TelegramAuthCardProps {
  /** API ID / Hash / Bot Token 是否已设置的指纹，变动时自动刷新登录状态与按钮可用态。 */
  secretKey: string;
  onStatusLoaded?: (status: ITelegramAuthStatus) => void;
  onLoggedIn?: (account: ITelegramAccount | null, ownerIdFilled: boolean) => void;
}

export default function TelegramAuthCard({ secretKey, onStatusLoaded, onLoggedIn }: TelegramAuthCardProps) {
  const loaded = useAsync(() => telegramApi.status(), [secretKey], '读取 Telegram 连接状态失败');
  const { reload: loadStatus, data: status, error: statusError } = loaded;
  useLiveReload(RUNTIME_SCOPES, loadStatus);

  const [flow, setFlow] = useState<ITelegramAuthFlow | null>(null);
  const [phoneStep, setPhoneStep] = useState(false);
  const [phone, setPhone] = useState('');
  const [code, setCode] = useState('');
  const [password, setPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState('');
  const [busyMode, setBusyMode] = useState<'qr' | 'phone' | null>(null);

  const flowIdRef = useRef<string | null>(null);
  const onStatusLoadedRef = useRef(onStatusLoaded);
  const onLoggedInRef = useRef(onLoggedIn);
  useEffect(() => {
    onStatusLoadedRef.current = onStatusLoaded;
    onLoggedInRef.current = onLoggedIn;
  }, [onStatusLoaded, onLoggedIn]);

  useEffect(() => {
    if (status) onStatusLoadedRef.current?.(status);
  }, [status]);

  useEffect(() => {
    flowIdRef.current = flow && flow.status !== 'done' && flow.status !== 'expired' && flow.status !== 'error'
      ? flow.flow_id
      : null;
  }, [flow]);

  // 离开设置页时主动取消未完成的登录会话，避免后台残留临时客户端
  useEffect(() => () => {
    if (flowIdRef.current) void telegramApi.cancelFlow(flowIdRef.current).catch(() => undefined);
  }, []);

  const handleSuccess = (next: ITelegramAuthFlow) => {
    const label = formatTelegramAccount(next.account);
    const suffix = next.owner_id_filled ? '，已自动填入机主 Telegram ID' : '';
    toast.success(`Telegram 个人号登录成功${label ? `（${label}）` : ''}${suffix}`);
    setFlow(null);
    setPhoneStep(false);
    setPhone('');
    setCode('');
    setPassword('');
    setFormError('');
    setBusyMode(null);
    loadStatus();
    void refreshDashboard();
    onLoggedInRef.current?.(next.account ?? null, Boolean(next.owner_id_filled));
  };

  const cancelActive = async () => {
    const id = flow?.flow_id;
    setFlow(null);
    setPhoneStep(false);
    setCode('');
    setPassword('');
    setFormError('');
    setBusyMode(null);
    if (id) {
      await telegramApi.cancelFlow(id).catch(() => undefined);
    }
  };

  const startQr = async () => {
    setBusyMode('qr');
    setPhoneStep(false);
    setFormError('');
    setPassword('');
    try {
      const next = await telegramApi.startQr();
      setFlow(next);
    } catch (err) {
      toast.error(errorMessage(err, '生成 Telegram 登录二维码失败'));
    } finally {
      setBusyMode(null);
    }
  };

  const openPhone = () => {
    setFlow(null);
    setFormError('');
    setCode('');
    setPassword('');
    setPhoneStep(true);
  };

  const sendCode = async () => {
    if (!phone.trim()) { setFormError('请填写带国家区号的手机号（例如 +8613800138000）'); return; }
    setSubmitting(true);
    setFormError('');
    try {
      const next = await telegramApi.startPhone(phone.trim());
      setFlow(next);
      setCode('');
    } catch (err) {
      setFormError(errorMessage(err, '发送验证码失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const verifyCode = async () => {
    if (!flow) return;
    if (!code.trim()) { setFormError('请输入收到的验证码'); return; }
    setSubmitting(true);
    setFormError('');
    try {
      const next = await telegramApi.submitCode(flow.flow_id, code.trim());
      if (next.status === 'done') {
        handleSuccess(next);
      } else {
        setFlow(next);
        setCode('');
      }
    } catch (err) {
      setFormError(errorMessage(err, '验证失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const verifyPassword = async () => {
    if (!flow) return;
    if (!password) { setFormError('请输入两步验证密码'); return; }
    setSubmitting(true);
    setFormError('');
    try {
      const next = await telegramApi.submitPassword(flow.flow_id, password);
      if (next.status === 'done') {
        handleSuccess(next);
      } else {
        setFlow(next);
      }
    } catch (err) {
      setFormError(errorMessage(err, '两步验证失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const logout = async () => {
    if (!(await confirmDialog({
      title: '清除 Telegram 监听会话？',
      description: '清除后会删除本地个人号会话文件，监听将暂停，直到重新扫码或验证码登录。',
      confirmText: '清除会话',
      cancelText: '保留',
      destructive: true,
    }))) return;
    setSubmitting(true);
    try {
      await cancelActive();
      await telegramApi.logout();
      toast.success('已清除个人号会话，可重新登录');
      loadStatus();
      void refreshDashboard();
    } catch (err) {
      toast.error(errorMessage(err, '清除会话失败'));
    } finally {
      setSubmitting(false);
    }
  };

  // 扫码等待期间定时轮询：后端会自动刷新过期二维码（qr_version 递增），或切到 need_password / done
  const waitingQrId = flow?.mode === 'qr' && flow.status === 'waiting' ? flow.flow_id : null;
  useEffect(() => {
    if (!waitingQrId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const next = await telegramApi.flowStatus(waitingQrId);
        if (cancelled) return;
        if (next.status === 'done') {
          handleSuccess(next);
          return;
        }
        setFlow(next);
        if (next.status === 'waiting') {
          timer = setTimeout(() => void poll(), 1800);
        } else if (next.status === 'error' || next.status === 'expired') {
          setFormError(next.error || next.message);
        }
      } catch (err) {
        if (cancelled) return;
        setFormError(errorMessage(err, '查询扫码状态失败'));
        setFlow(null);
      }
    };
    timer = setTimeout(() => void poll(), 1500);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [waitingQrId]); // eslint-disable-line react-hooks/exhaustive-deps

  const activeMode: 'qr' | 'phone' | null = flow ? flow.mode : (phoneStep ? 'phone' : busyMode);
  const overallTone = status?.listener.status === 'connected' ? 'success'
    : status?.listener.status === 'error' ? 'danger'
      : status?.api_configured ? 'warning' : 'neutral';
  const overallLabel = status ? connectionMeta(status.listener.status).label : '';

  return (
    <Panel
      icon={Send}
      title="Telegram 连接与账号登录"
      description="填好 API ID / API Hash 后直接在网页扫码或验证码登录个人账号，登录完成后自动接上监听与机主 ID。"
      actions={status ? <ToneBadge tone={overallTone}>{overallLabel}</ToneBadge> : undefined}
      bodyClassName="space-y-4 p-4 sm:p-5"
    >
      {statusError ? (
        <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/10 px-3.5 py-2.5 text-sm text-destructive-ink">
          <CircleAlert className="size-4 shrink-0" />
          <span className="min-w-0 flex-1">{statusError}</span>
          <Button size="sm" variant="outline" className="bg-card" onClick={loadStatus}>重新加载</Button>
        </div>
      ) : null}

      {status ? (
        <TelegramAuthSummary
          status={status}
          busy={submitting || busyMode !== null}
          activeMode={activeMode}
          onStartQr={() => void startQr()}
          onOpenPhone={openPhone}
          onLogout={() => void logout()}
        />
      ) : null}

      {/* 扫码登录面板 */}
      {flow?.mode === 'qr' && flow.status === 'waiting' ? (
        <div className="flex flex-col items-center gap-4 rounded-lg border border-primary/25 bg-primary/[0.04] p-4 sm:flex-row sm:items-start sm:gap-5">
          {/* 二维码需高对比白底以便手机扫描 */}
          <img
            src={telegramApi.qrImageUrl(flow.flow_id, flow.qr_version)}
            alt="Telegram 登录二维码"
            className="size-44 shrink-0 rounded-lg bg-white p-2 shadow-md ring-1 ring-black/5"
          />
          <div className="min-w-0 flex-1 text-center sm:text-left">
            <p className="text-xs font-medium text-primary-ink">用手机 Telegram 扫码登录</p>
            <h4 className="mt-1 text-base font-semibold">设置 → 设备 → 关联桌面设备</h4>
            <p className="mt-2 flex items-center justify-center gap-2 text-sm text-foreground/85 sm:justify-start">
              <Loader2 className="size-3.5 shrink-0 animate-spin text-primary" />{flow.message}
            </p>
            <p className="mt-3 text-xs leading-5 text-muted-foreground">
              二维码每约 25 秒自动刷新，无需手动重试。若账号开启了两步验证（2FA），扫码后页面会提示输入云端密码。
            </p>
            <Button size="sm" variant="ghost" className="mt-3" onClick={() => void cancelActive()}>
              <X />取消
            </Button>
          </div>
        </div>
      ) : null}

      {/* 手机号输入 */}
      {phoneStep && !flow ? (
        <form
          onSubmit={(e) => { e.preventDefault(); void sendCode(); }}
          className="space-y-3 rounded-lg border border-primary/25 bg-primary/[0.04] p-4"
        >
          <div className="flex items-center justify-between gap-2">
            <div>
              <p className="text-xs font-medium text-primary-ink">手机号验证码登录</p>
              <p className="mt-0.5 text-xs text-muted-foreground">输入带国家区号的手机号（如 +8613800138000），验证码会优先发到已登录的 Telegram 客户端。</p>
            </div>
            <Button type="button" size="sm" variant="ghost" onClick={() => void cancelActive()}><X />取消</Button>
          </div>
          <div className="flex flex-wrap gap-2">
            <Input
              type="tel"
              autoComplete="tel"
              placeholder="+8613800138000"
              value={phone}
              onChange={(e) => setPhone(e.target.value)}
              disabled={submitting}
              className="max-w-xs bg-card font-mono"
            />
            <Button type="submit" size="sm" disabled={submitting || !phone.trim()}>
              {submitting ? <Loader2 className="animate-spin" /> : <Smartphone />}发送验证码
            </Button>
          </div>
          {formError ? (
            <p role="alert" className="flex items-start gap-1.5 text-xs text-destructive-ink">
              <CircleAlert className="mt-0.5 size-3.5 shrink-0" />{formError}
            </p>
          ) : null}
        </form>
      ) : null}

      {/* 验证码输入 */}
      {flow?.status === 'need_code' ? (
        <form
          onSubmit={(e) => { e.preventDefault(); void verifyCode(); }}
          className="space-y-3 rounded-lg border border-primary/25 bg-primary/[0.04] p-4"
        >
          <div className="flex items-center justify-between gap-2">
            <div>
              <p className="text-xs font-medium text-primary-ink">输入 Telegram 验证码</p>
              <p className="mt-0.5 text-xs text-muted-foreground">{flow.message}</p>
            </div>
            <Button type="button" size="sm" variant="ghost" onClick={() => void cancelActive()}><X />取消</Button>
          </div>
          <div className="flex flex-wrap gap-2">
            <Input
              inputMode="numeric"
              autoComplete="one-time-code"
              placeholder="5 位数字验证码"
              value={code}
              onChange={(e) => setCode(e.target.value)}
              disabled={submitting}
              className="max-w-48 bg-card font-mono tracking-widest"
            />
            <Button type="submit" size="sm" disabled={submitting || !code.trim()}>
              {submitting ? <Loader2 className="animate-spin" /> : <KeyRound />}验证登录
            </Button>
          </div>
          {formError ? (
            <p role="alert" className="flex items-start gap-1.5 text-xs text-destructive-ink">
              <CircleAlert className="mt-0.5 size-3.5 shrink-0" />{formError}
            </p>
          ) : null}
        </form>
      ) : null}

      {/* 两步验证（2FA）密码输入：扫码与手机号共用 */}
      {flow?.status === 'need_password' ? (
        <form
          onSubmit={(e) => { e.preventDefault(); void verifyPassword(); }}
          className="space-y-3 rounded-lg border border-primary/25 bg-primary/[0.04] p-4"
        >
          <div className="flex items-center justify-between gap-2">
            <div>
              <p className="text-xs font-medium text-primary-ink">两步验证（2FA）</p>
              <p className="mt-0.5 text-xs text-muted-foreground">{flow.message}（密码仅用于本次验证，不会保存在本地）。</p>
            </div>
            <Button type="button" size="sm" variant="ghost" onClick={() => void cancelActive()}><X />取消</Button>
          </div>
          <div className="flex flex-wrap gap-2">
            <Input
              type="password"
              autoComplete="current-password"
              placeholder="输入两步验证云端密码"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={submitting}
              className="max-w-xs bg-card"
            />
            <Button type="submit" size="sm" disabled={submitting || !password}>
              {submitting ? <Loader2 className="animate-spin" /> : <KeyRound />}确认登录
            </Button>
          </div>
          {formError ? (
            <p role="alert" className="flex items-start gap-1.5 text-xs text-destructive-ink">
              <CircleAlert className="mt-0.5 size-3.5 shrink-0" />{formError}
            </p>
          ) : null}
        </form>
      ) : null}

      {/* 扫码过期或报错时的提示 */}
      {flow && (flow.status === 'expired' || flow.status === 'error') ? (
        <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/10 px-3.5 py-2.5 text-xs leading-5 text-destructive-ink">
          <CircleAlert className="size-4 shrink-0" />
          <span className="min-w-0 flex-1 break-words">{formError || flow.error || flow.message}</span>
          <Button size="sm" variant="outline" className="bg-card" onClick={() => void startQr()}>重新扫码</Button>
          <Button size="sm" variant="ghost" onClick={() => void cancelActive()}><X />关闭</Button>
        </div>
      ) : null}

      <div className="flex flex-wrap items-center gap-2 border-t border-border/70 pt-3.5">
        <Button size="sm" variant="outline" onClick={loadStatus}>
          <RefreshCw />刷新状态
        </Button>
        <span className="text-xs text-muted-foreground sm:ml-auto">
          使用透明代理或代理节点时，请为 Telegram 固定单个稳定出口节点，避免多 IP 切换导致会话失效
        </span>
      </div>
    </Panel>
  );
}
