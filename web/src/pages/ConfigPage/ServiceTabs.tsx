/** 系统配置里的服务与运行参数：AI 与 TMDB、Telegram、115 请求限速、运行与安全。 */
import { useEffect, useEffectEvent, useRef, useState } from 'react';
import { Bot, CircleAlert, CircleCheck, Film, Gauge, Info, Loader2, PlugZap, RefreshCw, Send, ServerCog, ShieldCheck, Sparkles } from 'lucide-react';
import { toast } from 'sonner';
import { aiApi, type ILlmEfforts, type ILlmTest } from '@/api/ai';
import { appUrl } from '@/api/request';
import type { ITelegramAccount } from '@/api/telegram';
import TelegramAuthCard from '@/components/TelegramAuthCard';
import { Field } from '@/components/app/Field';
import { Notice } from '@/components/app/Notice';
import { Panel, PanelColumns } from '@/components/app/Panel';
import { Select } from '@/components/app/Select';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { CHOICE_LABELS, LOG_LEVELS, REASONING_EFFORTS } from '@/lib/status';
import type { ISecretStatus } from '@/lib/types';
import { errorMessage } from '@/lib/utils';
import { numberOrBlank, obj, text, type Obj } from '@/lib/values';
import { PasswordField, SecretField } from './SecretField';
import { formatModelError, normalizeUrl } from './shared';

type SetField = (key: string, name: string, value: unknown) => void;
type SecretProps = { secrets: ISecretStatus; onSecrets: (status: ISecretStatus) => void };

const RESTART_HINT = '修改后需要重启主进程（Docker：docker compose restart worker）才生效。';

function NumberField({ label, hint, unit, value, onChange, min, max, step }: {
  label: string; hint?: string; unit?: string; value: unknown; onChange: (value: unknown) => void;
  min?: number; max?: number; step?: number;
}) {
  return (
    <Field label={label} hint={hint}>
      <div className="relative">
        <Input type="number" min={min} max={max} step={step} className="bg-card pr-12 tabular-nums"
          value={text(value)} onChange={e => onChange(numberOrBlank(e.target.value))} />
        {unit ? <span className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-xs text-muted-foreground">{unit}</span> : null}
      </div>
    </Field>
  );
}

const errorText = (e: unknown) => errorMessage(e, '请求失败');

/** 模型：只能从接口返回的列表里选。打开页面时用已保存的地址与密钥自动获取一次；改了接口地址后点「刷新列表」。
 * 测试用表单里当前的地址、模型与推理强度（不必先保存）。地址和已保存的不同时，密钥属于原来的地址，
 * 要用 apiKey（「这个地址的密钥」）调用；没填就不能获取与测试。 */
function ModelFields({ llm, savedUrl, setField, keySet, apiKey, moved }: {
  llm: Obj; savedUrl: string; setField: SetField; keySet: boolean; apiKey: string; moved: boolean;
}) {
  // url：这份列表是用哪个接口地址取的；地址改了就提示刷新
  const [list, setList] = useState<{ url: string; models: string[]; error?: string } | null>(null);
  const [loading, setLoading] = useState<'models' | 'test' | null>(null);
  const [result, setResult] = useState<ILlmTest | null>(null);
  const form = { base_url: text(llm.base_url).trim(), model: text(llm.model).trim(), reasoning_effort: text(llm.reasoning_effort), api_key: apiKey };
  const current = form.model;
  const usable = moved ? Boolean(apiKey.trim()) : keySet;
  const unusable = moved ? '先填写这个地址的密钥' : '请先保存 AI 接口密钥';

  // 请求都是异步的：卸载后不再写状态；模型列表只认最后一次请求，慢的旧结果不会盖掉新的
  const alive = useRef(false);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const listSeq = useRef(0);
  const load = (url: string, key = '') => {
    const seq = ++listSeq.current;
    const apply = (next: { url: string; models: string[]; error?: string }) => {
      if (alive.current && seq === listSeq.current) setList(next);
    };
    return aiApi.models({ base_url: url, api_key: key })
      .then(r => apply({ url, models: r.models }))
      .catch((e: unknown) => apply({ url, models: [], error: errorText(e) }));
  };

  // 已保存的地址与密钥：打开页面、保存了新地址的密钥后各取一次
  const loadSaved = useEffectEvent(() => { if (keySet) void load(savedUrl); });
  useEffect(() => { loadSaved(); }, [keySet, savedUrl]);

  const refresh = async () => {
    setLoading('models');
    await load(form.base_url, form.api_key);
    if (alive.current) setLoading(null);
  };
  // 推理强度：每个模型检测一次（结果由后端记住），不支持的选项不能选
  // 查询与检测同样只认最后一次：换了模型或重新检测后，还在路上的旧结果不能盖掉新的。
  // 结果记下是哪个地址、哪个模型的：只对表单里当前的地址与模型生效
  const [efforts, setEfforts] = useState<(ILlmEfforts & { url: string; probing?: boolean }) | null>(null);
  const effortSeq = useRef(0);
  const probe = (model: string, url: string, key = '') => {
    const seq = ++effortSeq.current;
    const apply = (next: ILlmEfforts) => {
      if (alive.current && seq === effortSeq.current) setEfforts({ ...next, model, url });
    };
    setEfforts({ model, url, efforts: null, probing: true });
    return aiApi.probeEfforts({ base_url: url, model, api_key: key })
      .then(apply)
      .catch((e: unknown) => apply({ model, efforts: null, note: errorText(e) }));
  };
  const probeSaved = useEffectEvent((model: string) => probe(model, savedUrl));
  useEffect(() => {
    // 先作废还在路上的请求：之后即使不再自动查询（地址改了、没有密钥），旧结果也不会回来
    const seq = ++effortSeq.current;
    let active = true;
    // 地址改了时已保存的密钥不属于它，不自动查询；填好这个地址的密钥后点「重新检测」
    if (keySet && current && !moved) {
      aiApi.efforts({ base_url: savedUrl, model: current })
        .then(r => {
          if (!active || seq !== effortSeq.current) return;
          if (r.efforts) setEfforts({ ...r, model: current, url: savedUrl }); else void probeSaved(current);
        })
        .catch(() => undefined);
    }
    return () => {
      active = false;
      // 被作废的检测不会再回来：不能让「检测中」一直留着（切走再切回同一个模型时按钮会一直转圈）
      setEfforts(prev => (prev?.probing ? null : prev));
    };
  }, [keySet, current, savedUrl, moved]);
  const mine = efforts?.model === current && normalizeUrl(efforts.url) === normalizeUrl(form.base_url) ? efforts : null;
  const probing = Boolean(mine?.probing);
  const known = mine?.efforts ?? null;
  const effort = text(llm.reasoning_effort);
  const effortOptions = REASONING_EFFORTS.map(o => {
    const state = o.value ? known?.[o.value] : 'supported';
    return { ...o, disabled: state === 'unsupported' && o.value !== effort,
             label: state === 'unsupported' ? `${o.label} · 此模型不支持` : state === 'unknown' ? `${o.label} · 未能确认` : o.label };
  });
  const effortHint = probing ? '正在检测这个模型支持哪些推理强度…'
    : mine?.note && !known ? `没能检测出支持哪些推理强度：${mine.note}`
    : known?.[effort] === 'unsupported' ? `这个模型不支持「${effort}」：请求时会自动不传这个参数，请改选其他强度后保存。`
    : known ? '只列出这个模型能用的强度；强度越高越慢、输出 token 越多。'
    : '对支持推理的模型生效：强度越高越慢、输出 token 越多。';

  const test = async () => {
    setLoading('test'); setResult(null);
    try {
      const r = await aiApi.test(form);
      if (alive.current) setResult(r);
    } catch (e) { if (alive.current) toast.error(errorText(e)); } finally { if (alive.current) setLoading(null); }
  };

  const models = list?.models ?? [];
  const options = [
    // 已保存的模型不在列表里（或列表还没取到）时也要显示出来，但只能从列表里换成别的
    ...(current && !models.includes(current)
      ? [{ value: current, label: list?.models.length ? `${current}（接口列表里没有）` : current }] : []),
    ...models.map(m => ({ value: m, label: m })),
  ];
  const stale = list !== null && list.url !== form.base_url;
  const modelError = list?.error ? formatModelError(list.error) : null;
  const hint = moved && !usable ? '接口地址改了：填写这个地址的密钥后，才能获取它的模型列表与测试。'
    : !keySet && !moved ? '先保存 AI 接口密钥，再从接口获取可用的模型。'
    : list === null ? (moved ? '点「刷新列表」获取这个地址的模型。' : '正在获取模型列表…')
    : modelError ? undefined
    : stale ? '接口地址改了，点「刷新列表」获取这个地址的模型。'
    : models.length ? `接口提供 ${models.length} 个模型，从中选择。` : '接口没有返回任何模型。';

  return (
    <>
      <Field label="模型" hint={hint}>
        <div className="flex gap-2">
          <Select
            className={current && !models.length
              ? 'min-w-0 flex-1 [&_[data-slot=native-select-wrapper]:has(select:disabled)]:opacity-90'
              : 'min-w-0 flex-1'}
            value={current} options={options} disabled={!models.length}
            placeholder={current ? undefined : '请选择模型'}
            onValueChange={v => { setField('llm', 'model', v); setResult(null); }}
          />
          <Button variant="outline" disabled={!usable || loading !== null} onClick={() => void refresh()}
            title={usable ? undefined : unusable}>
            {loading === 'models' ? <Loader2 className="animate-spin" /> : <RefreshCw />}刷新列表
          </Button>
        </div>
        {modelError ? (
          <div role="alert" className="mt-2 flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/8 px-3 py-2 text-xs leading-5 text-destructive-ink">
            <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
            <div className="min-w-0">
              <p>{modelError.summary}</p>
              {modelError.detail ? <p className="mt-0.5 break-all font-mono text-[11px] text-muted-foreground">{modelError.detail}</p> : null}
            </div>
          </div>
        ) : null}
      </Field>
      <Field label="推理强度" hint={<span className={known?.[effort] === 'unsupported' ? 'text-destructive-ink' : undefined}>{effortHint}</span>}>
        <div className="flex gap-2">
          <Select className="min-w-0 flex-1" value={effort} options={effortOptions}
            onValueChange={v => { setField('llm', 'reasoning_effort', v); setResult(null); }} />
          <Button variant="outline" disabled={!usable || !current || probing}
            title={usable ? undefined : unusable}
            onClick={() => void probe(current, form.base_url, form.api_key)}>
            {probing ? <Loader2 className="animate-spin" /> : <RefreshCw />}重新检测
          </Button>
        </div>
      </Field>
      <div className="space-y-2">
        <Button variant="outline" size="sm" disabled={!usable || !form.model || loading !== null} onClick={() => void test()}
          title={usable ? undefined : unusable}>
          {loading === 'test' ? <Loader2 className="animate-spin" /> : <PlugZap />}测试连通性
        </Button>
        {result ? (
          result.ok ? (
            <p className="flex items-start gap-1.5 text-xs leading-5 text-success-ink">
              <CircleCheck className="mt-0.5 size-3.5 shrink-0" />
              <span>可以使用：{result.model} 回复「{result.reply || '（空）'}」，用时 {result.seconds} 秒
                {typeof result.completion_tokens === 'number' ? `，输出 ${result.completion_tokens} token` : ''}。</span>
            </p>
          ) : (
            <p className="flex items-start gap-1.5 text-xs leading-5 text-destructive-ink">
              <CircleAlert className="mt-0.5 size-3.5 shrink-0" /><span className="break-all">{result.error}</span>
            </p>
          )
        ) : <p className="text-xs leading-5 text-muted-foreground">用当前填写的地址、模型与推理强度发一条很短的消息，不必先保存。</p>}
      </div>
    </>
  );
}

export function ServicesTab({ config, saved, setField, secrets, onSecrets, pendingSecrets, setPendingSecret }: {
  config: Obj; saved: Obj; setField: SetField;
  /** 改了接口地址时填的新密钥，保存设置后写入（见 useConfigDraft）。 */
  pendingSecrets: Record<string, string>; setPendingSecret: (name: string, value: string) => void;
} & SecretProps) {
  const llm = obj(config.llm);
  const tmdb = obj(config.tmdb);
  const savedLlmUrl = text(obj(saved.llm).base_url);
  const llmMoved = normalizeUrl(llm.base_url) !== normalizeUrl(savedLlmUrl);
  const tmdbMoved = normalizeUrl(tmdb.base_url) !== normalizeUrl(obj(saved.tmdb).base_url);
  const llmKeySet = Boolean(secrets.llm_api_key?.set);
  const newKey = pendingSecrets.llm_api_key ?? '';
  return (
    <div className="grid gap-5 xl:grid-cols-2 xl:items-start">
      <Panel icon={Sparkles} title="AI 服务" description="OpenAI 兼容接口，用于识别消息、转人工前的方案、审批建议与对话式控制 Bot。" bodyClassName="p-4 sm:p-5">
        <div className="space-y-4">
          <SecretField name="llm_api_key" secrets={secrets} onSaved={onSecrets} placeholder="sk-…"
            hint="未设置时识别改用规则，并且每条都转给你确认。" />
          <Field label="接口地址" hint="留空使用 OpenAI 官方地址；第三方或自建网关填到 /v1 为止。">
            <Input className="bg-card" placeholder="https://api.openai.com/v1" value={text(llm.base_url)}
              onChange={e => setField('llm', 'base_url', e.target.value)} />
          </Field>
          {llmMoved ? (
            <Field label="这个地址的密钥"
              hint={llmKeySet
                ? '已保存的密钥属于原来的地址，保存设置时会被清除；在这里填新地址的密钥，保存设置后一并写入（选填）。'
                : '保存设置后一并写入（选填）；也用于下面获取模型与测试。'}>
              <Input type="password" autoComplete="new-password" className="bg-card" placeholder="sk-…"
                value={newKey} onChange={e => setPendingSecret('llm_api_key', e.target.value)} />
            </Field>
          ) : null}
          <ModelFields llm={llm} savedUrl={savedLlmUrl} setField={setField} keySet={llmKeySet}
            moved={llmMoved} apiKey={llmMoved ? newKey : ''} />
        </div>
      </Panel>

      <Panel icon={Film} title="TMDB" description="识别后补全规范片名、类型与海报；追剧订阅找剧与缺集追更也会用到。" bodyClassName="p-4 sm:p-5">
        <div className="space-y-4">
          <SecretField name="tmdb_api_key" secrets={secrets} onSaved={onSecrets}
            hint="v3 API Key 或 v4 Read Access Token（eyJ 开头）均可；未设置时沿用 AI 识别的片名。" />
          <Field label="接口地址"
            hint={tmdbMoved && secrets.tmdb_api_key?.set
              ? <span className="text-warning-ink">地址改了：已保存的 TMDB 密钥属于原来的地址，保存设置时会被清除，之后需要重新填写。</span>
              : '留空使用官方地址；国内网络连不上时可在「网络代理」里设置代理，或改用 https://api.tmdb.org/3、自己的反向代理。'}>
            <Input className="bg-card" placeholder="https://api.themoviedb.org/3" value={text(tmdb.base_url)}
              onChange={e => setField('tmdb', 'base_url', e.target.value)} />
          </Field>
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="匹配语言">
              <Select value={text(tmdb.language)} onValueChange={v => setField('tmdb', 'language', v)}
                options={['zh-CN', 'zh-TW', 'en-US'].map(value => ({ value, label: CHOICE_LABELS[value] ?? value }))} />
            </Field>
            <NumberField label="请求超时" unit="秒" min={1} max={60} value={tmdb.timeout}
              onChange={v => setField('tmdb', 'timeout', v)} />
          </div>
        </div>
      </Panel>
    </div>
  );
}

export function TelegramTab({ config, setField, secrets, onSecrets, onOwnerFilled }: {
  config: Obj; setField: SetField; onOwnerFilled?: () => void;
} & SecretProps) {
  const telegram = obj(config.telegram);
  const [account, setAccount] = useState<ITelegramAccount | null>(null);
  const secretKey = `${Number(Boolean(secrets.telegram_api_id?.set))}-${Number(Boolean(secrets.telegram_api_hash?.set))}-${Number(Boolean(secrets.control_bot_token?.set))}`;
  const ownerId = text(telegram.owner_id).trim();
  const canFillOwner = Boolean(account?.id && ownerId !== account.id);

  return (
    <div className="space-y-5">
      <TelegramAuthCard
        secretKey={secretKey}
        onStatusLoaded={(s) => setAccount(s.account)}
        onLoggedIn={(nextAccount, ownerFilled) => {
          setAccount(nextAccount);
          if (ownerFilled) onOwnerFilled?.();
        }}
      />
      <Notice tone="info" icon={Info}>
        Telegram API ID / Hash、控制 Bot Token 保存后立即生效并自动重连，无需重启主进程；国内网络连不上 Telegram 时，请先在「网络代理」中开启代理。
      </Notice>
      <div className="grid gap-5 xl:grid-cols-2 xl:items-start">
        <Panel icon={Send} title="个人账号凭证与补拉" description="在 my.telegram.org 申请 API ID 与 API Hash，保存后即可在上方扫码或验证码登录。" bodyClassName="p-4 sm:p-5">
          <div className="space-y-4">
            <SecretField name="telegram_api_id" secrets={secrets} onSaved={onSecrets} placeholder="123456" />
            <SecretField name="telegram_api_hash" secrets={secrets} onSaved={onSecrets} />
            <div className="grid gap-4 sm:grid-cols-2">
              <NumberField label="重连后最多补拉" unit="条" min={0} max={5000} value={telegram.backfill_limit}
                hint="每个来源；0 表示不补拉停机期间的消息。" onChange={v => setField('telegram', 'backfill_limit', v)} />
              <NumberField label="只补拉最近" unit="天" min={0} max={365} value={telegram.backfill_max_days}
                onChange={v => setField('telegram', 'backfill_max_days', v)} />
              <NumberField label="断开多久告警" unit="秒" min={10} max={86400} value={telegram.alert_after_sec}
                onChange={v => setField('telegram', 'alert_after_sec', v)} />
            </div>
          </div>
        </Panel>
        <Panel icon={Bot} title="控制 Bot 配置" description="推送确认卡片与通知，并用一句话查询与操作；只服务机主本人。" bodyClassName="p-4 sm:p-5">
          <div className="space-y-4">
            <SecretField name="control_bot_token" secrets={secrets} onSaved={onSecrets} placeholder="123456:ABC…"
              hint="向 @BotFather 创建 Bot 后获得。" />
            <Field label="机主 Telegram ID" hint="登录上方个人账号后留空时会自动回填；也可手动填写数字 ID，留空不启用控制 Bot。">
              <div className="flex gap-2">
                <Input className="min-w-0 flex-1 bg-card tabular-nums" inputMode="numeric" value={text(telegram.owner_id)}
                  onChange={e => setField('telegram', 'owner_id', e.target.value.trim())} />
                {canFillOwner ? (
                  <Button type="button" variant="outline" size="sm" className="shrink-0"
                    onClick={() => setField('telegram', 'owner_id', account!.id)}>
                    填入当前账号 ID
                  </Button>
                ) : null}
              </div>
            </Field>
          </div>
        </Panel>
      </div>
    </div>
  );
}

/** 115 请求限速：放在「115 网盘」页的扫码登录下面。 */
export function P115LimitsPanel({ config, setField }: { config: Obj; setField: SetField }) {
  const p115 = obj(config.p115);
  return (
    <Panel icon={Gauge} title="请求限速" description="各类接口每秒最多发几次请求，任务之间至少隔几秒；触发 115 风控（访问上限、操作频繁）后所有接口暂停一段时间。保存后立即生效。" bodyClassName="p-4 sm:p-5">
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
        <NumberField label="开放平台接口" unit="次/秒" min={0.1} max={20} step={0.5} value={p115.open_qps}
          onChange={v => setField('p115', 'open_qps', v)} />
        <NumberField label="网页接口" unit="次/秒" min={0.1} max={20} step={0.5} value={p115.cookie_qps}
          onChange={v => setField('p115', 'cookie_qps', v)} />
        <NumberField label="分享与转存" unit="次/秒" min={0.1} max={20} step={0.5} value={p115.share_qps}
          onChange={v => setField('p115', 'share_qps', v)} />
        <NumberField label="风控后暂停" unit="秒" min={60} max={86400} value={p115.risk_cooldown_sec}
          onChange={v => setField('p115', 'risk_cooldown_sec', v)} />
        <NumberField label="任务间隔" unit="秒" min={0} max={3600} value={p115.task_interval_sec}
          hint="相邻两个任务开始转存至少隔几秒，避免一批任务连续入库时请求扎堆；0 不限制。"
          onChange={v => setField('p115', 'task_interval_sec', v)} />
      </div>
    </Panel>
  );
}

const CODE = 'rounded bg-muted px-1 py-0.5 font-mono text-[11px] break-all';

export function SystemTab({ config, setField, secrets, onSecrets }: { config: Obj; setField: SetField } & SecretProps) {
  const runtime = obj(config.runtime);
  return (
    <PanelColumns
      left={<>
        <Panel icon={ShieldCheck} title="访问安全" description="设置或修改管理台登录密码，保存后立即生效。" bodyClassName="p-4 sm:p-5">
          <PasswordField secrets={secrets} onSaved={onSecrets} />
        </Panel>

        <Panel icon={ServerCog} title="运行参数" description={RESTART_HINT} bodyClassName="p-4 sm:p-5">
          <div className="grid gap-4 sm:grid-cols-2">
            <NumberField label="同时转存的任务数" min={1} max={20} value={runtime.concurrency}
              hint="调大可加快积压处理，但也更容易触发 115 风控。" onChange={v => setField('runtime', 'concurrency', v)} />
            <Field label="日志级别" hint="排查问题时改为调试，平时用一般即可。">
              <Select value={text(runtime.log_level)} onValueChange={v => setField('runtime', 'log_level', v)} options={LOG_LEVELS} />
            </Field>
            <NumberField label="已忽略、已拒绝任务保留天数" min={0} max={3650} value={runtime.task_retention_days}
              hint="默认 180 天；填 0 一直保留，否则 30–3650 天。到期删除后查不到轨迹，也不再计入来源统计；已入库、失败和待人工处理的任务不受影响。" onChange={v => setField('runtime', 'task_retention_days', v)} />
          </div>
          <p className="mt-4 text-xs leading-5 text-muted-foreground">
            数据库、配置、密钥、会话、115 凭证与日志都固定放在 data/ 目录（Docker 为数据卷 /app/data），备份时整体复制即可。
          </p>
        </Panel>
      </>}
      right={<>
        <Panel icon={Bot} title="Agent 接入（MCP）" description="外部 Agent（如 Claude Code）凭访问令牌经管理台的 /mcp 查询和操作 Reelay。"
          bodyClassName="p-4 sm:p-5">
          <div className="space-y-4">
            <SecretField name="mcp_token" secrets={secrets} onSaved={onSecrets} generate placeholder="至少 24 个字符"
              hint="可以查询，也可以批准、忽略、重试与订阅；批准和重试会发起真实的 115 转存。" />
            <SecretField name="mcp_readonly_token" secrets={secrets} onSaved={onSecrets} generate placeholder="至少 24 个字符"
              hint="只能查询，看不到写操作工具。" />
            <p className="text-xs leading-5 text-muted-foreground">
              地址 <code className={CODE}>{window.location.origin}{appUrl('mcp')}</code>，请求头 <code className={CODE}>Authorization: Bearer 令牌</code>。令牌保存后读不回原值，生成后先复制再保存；两个都没设置时
              /mcp 不可用。与 Reelay 同机时也可以用 stdio 方式（reelay-mcp），见 README。
            </p>
          </div>
        </Panel>
      </>}
    />
  );
}
