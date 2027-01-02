import { useState } from 'react';
import { ChevronDown, Plus, Radio, Regex, ScanSearch, SlidersHorizontal, Sparkles, Trash2, TrendingUp } from 'lucide-react';
import { sourceApi, type ISourceInsight } from '@/api/sources';
import { EmptyState } from '@/components/app/EmptyState';
import { Field } from '@/components/app/Field';
import { Notice } from '@/components/app/Notice';
import { Panel } from '@/components/app/Panel';
import { Select } from '@/components/app/Select';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { useAsync } from '@/hooks/useAsync';
import { percent } from '@/lib/format';
import { approvalLabels, PARSE_RULE_FIELDS, PARSE_RULE_LABELS, SLOT_LABELS } from '@/lib/status';
import { cn } from '@/lib/utils';
import { obj, prune, rows, strings, text, type Obj } from '@/lib/values';
import { LinesField, ListInput } from './fields';
import { ParseRulesDialog } from './ParseRulesDialog';
import { ParseTestDialog } from './ParseTestDialog';
import { SourceWizard } from './SourceWizard';
import { ToneBadge } from '@/components/app/StatusBadge';
import { APPROVAL_OPTIONS, BOOLEAN_OPTIONS, booleanValue, botValue, providerLabel, sourceBots, SUBSCRIPTIONS_ONLY_SHORT, type Catalog } from './shared';

const SHORT_SLOT_HINTS: Record<string, Record<string, string>> = {
  parser: {
    llm: '大模型识别片名、季集与规格，准确率高。',
    regex: '按规则提取字段，不调用 AI，适合规整来源。',
  },
  decision: {
    default: '按过滤规则与确认方式判断，不调用 AI。',
    subscription: '过滤规则外，订阅剧集的新集直接放行转存。',
    llm: '规则与订阅放行外，再由 AI 按收藏偏好筛选。',
  },
};

/** 识别方式与放行方式只在来源上设置（defaults 里的值只是没写时的兜底）；网盘有多个可选时才出现在高级设置里。 */
const MAIN_SLOTS = ['parser', 'decision'];
const ADVANCED_SLOTS = ['storage'];
const multiple = (catalog: Catalog | null, slot: string) => (catalog?.providers[slot]?.length ?? 0) > 1;

// 来源卡片的本地稳定 key 计数器（不入库；后端严格校验未知键，不能把 id 写进配置）。
let sourceCardSeq = 0;
const nextSourceCardId = () => `source-card-${++sourceCardSeq}`;

interface SourceCardProps {
  index: number;
  source: Obj;
  defaults: Obj;
  aliases: string[];
  catalog: Catalog | null;
  collapsible: boolean;
  expanded: boolean;
  open: boolean;
  /** 人工裁决统计与「改为 AI 处理」建议。 */
  insight?: ISourceInsight;
  onExpandToggle: () => void;
  onToggle: () => void;
  onChange: (patch: Obj) => void;
  onRemove: () => void;
}

function SourceCard({ index, source, defaults, aliases, catalog, collapsible, expanded, open, insight, onExpandToggle, onToggle, onChange, onRemove }: SourceCardProps) {
  const bots = sourceBots(source);
  const name = bots.join('、');
  const filters = obj(source.filters);
  const mode = text(source.approval_mode || defaults.approval_mode);
  const notify = (source.bot_notify ?? defaults.bot_notify) !== false;
  const subscriptionsOnly = (source.subscriptions_only ?? defaults.subscriptions_only) === true;
  const saveTo = text(source.save_to || defaults.save_to);
  const parser = text(source.parser || defaults.parser);
  const parseRules = obj(source.parse_rules);
  const ruleFields = PARSE_RULE_FIELDS.filter(f => text(parseRules[f]).trim());
  const [rulesOpen, setRulesOpen] = useState(false);
  const [testing, setTesting] = useState(false);
  const showAutoNotice = Boolean(insight?.suggest_auto && mode === 'manual');
  const advancedSlots = ADVANCED_SLOTS.filter(k => multiple(catalog, k) || source[k] !== undefined);
  const overrides = advancedSlots.filter(k => source[k] !== undefined).length
    + Number(source.include_subtitles !== undefined)
    + Number(strings(filters.must_have).length > 0) + Number(strings(filters.block_keywords).length > 0)
    + Number(Boolean(text(source.preferences)));
  const setFilter = (key: string, list: string[]) => {
    const next = prune({ ...filters, [key]: list.length ? list : undefined });
    onChange({ filters: Object.keys(next).length ? next : undefined });
  };
  // 当前值不在可选项里（扩展被卸载、目录被删）时，Select 会单独标出来，不会悄悄显示成别的值
  const providerOptions = (slot: string) =>
    (catalog?.providers[slot] ?? []).map(x => ({ value: x.name, label: providerLabel(slot, x.name, catalog) }));

  return (
    <Panel
      icon={Radio}
      title={(
        <span className="inline-flex flex-wrap items-center gap-2">
          <span>{name || <span className="text-muted-foreground">未命名来源</span>}</span>
          {!expanded && showAutoNotice ? <ToneBadge tone="success">可改为 AI 处理</ToneBadge> : null}
        </span>
      )}
      description={`${approvalLabels[mode] ?? '确认方式未设置'}${subscriptionsOnly ? ' · 仅处理订阅' : ''} · ${notify ? 'Bot 通知' : '不发 Bot 通知'} · 保存到「${saveTo || '未设置'}」`}
      actions={(
        <>
          {collapsible ? (
            <Button
              variant="ghost" size="sm" onClick={onExpandToggle} aria-expanded={expanded}
              className="text-muted-foreground hover:text-foreground"
            >
              <span>{expanded ? '收起' : '展开设置'}</span>
              <ChevronDown className={cn('size-4 transition-transform', expanded && 'rotate-180')} />
            </Button>
          ) : null}
          <Button
            variant="ghost" size="icon" className="size-9 text-destructive-ink/80 hover:bg-destructive/10 hover:text-destructive-ink sm:size-8"
            aria-label={`删除监听来源${name || index + 1}`} title="删除来源" onClick={onRemove}
          >
            <Trash2 />
          </Button>
        </>
      )}
      bodyClassName="p-4 sm:p-5"
    >
      {expanded ? (
        <>
          {showAutoNotice && insight ? (
            <Notice tone="success" icon={TrendingUp} title="可以考虑改为 AI 处理" className="mb-4"
              action={<Button size="sm" variant="outline" className="bg-card" onClick={() => onChange({ approval_mode: 'auto' })}>改为 AI 处理</Button>}>
              {insight.reason}{insight.advised ? `（按建议处理 ${insight.followed}/${insight.advised}）` : ''}。切换后仍会经过过滤、置信度、TMDB 与分享清单校验，拿不准的照样交给你。
            </Notice>
          ) : null}
          <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
            <Field label="Bot 或频道" className="md:col-span-2 xl:col-span-3" hint={bots.length > 1 ? `这 ${bots.length} 个来源共用这张卡片的设置。` : undefined}>
              <ListInput
                id={`source-${index}`} placeholder="@resource_bot；多个用逗号分开，共用这张卡片的设置"
                value={bots} onChange={list => onChange({ bot: botValue(list) })}
              />
            </Field>
            <Field label="确认方式">
              <Select
                value={text(source.approval_mode)}
                onValueChange={v => onChange({ approval_mode: v || undefined })}
                placeholder="未设置" fallback={{ value: text(defaults.approval_mode) }}
                options={APPROVAL_OPTIONS.map(v => ({ value: v, label: approvalLabels[v] }))}
              />
            </Field>
            {MAIN_SLOTS.map(slot => {
              const current = text(source[slot] || defaults[slot]);
              return (
                <Field key={slot} label={SLOT_LABELS[slot]} hint={SHORT_SLOT_HINTS[slot]?.[current]}>
                  <Select
                    value={current}
                    onValueChange={v => onChange({ [slot]: v || undefined })}
                    options={providerOptions(slot)}
                  />
                </Field>
              );
            })}
            <Field label="保存到">
              <Select
                value={text(source.save_to)}
                onValueChange={v => onChange({ save_to: v || undefined })}
                placeholder="未设置" fallback={{ value: text(defaults.save_to) }}
                options={aliases.map(a => ({ value: a, label: a }))}
              />
            </Field>
            <Field label="仅处理订阅" hint={SUBSCRIPTIONS_ONLY_SHORT}>
              <Select
                value={booleanValue(source.subscriptions_only)}
                onValueChange={v => onChange({ subscriptions_only: v ? v === 'on' : undefined })}
                placeholder="未设置" fallback={{ value: defaults.subscriptions_only === true ? 'on' : 'off' }}
                options={BOOLEAN_OPTIONS}
              />
            </Field>
            <Field label="Bot 通知">
              <Select
                value={booleanValue(source.bot_notify)}
                onValueChange={v => onChange({ bot_notify: v ? v === 'on' : undefined })}
                placeholder="未设置" fallback={{ value: defaults.bot_notify === false ? 'off' : 'on' }}
                options={BOOLEAN_OPTIONS}
              />
            </Field>
          </div>

          <div className="mt-4 flex flex-col gap-2 rounded-lg border border-border/70 bg-background/60 px-3.5 py-2.5 sm:flex-row sm:items-center">
            <Regex className="hidden size-4 shrink-0 text-primary-ink sm:block" />
            <div className="min-w-0 flex-1 text-[13px] leading-5">
              <span className="font-medium">识别规则</span>
              <span className="text-muted-foreground">
                {ruleFields.length
                  ? `：已为${ruleFields.map(f => PARSE_RULE_LABELS[f]).join('、')}单独写了规则`
                  : '：未设置，用通用规则'}
                {parser === 'regex' ? '' : '（AI 识别时作参考，AI 不可用时兜底）'}
              </span>
            </div>
            <div className="flex shrink-0 flex-wrap gap-2">
              <Button size="sm" variant="outline" className="bg-card" onClick={() => setRulesOpen(true)}>
                {ruleFields.length ? '查看与修改' : '设置识别规则'}
              </Button>
              <Button size="sm" variant="outline" className="bg-card" onClick={() => setTesting(true)}
                title="按这个来源当前的设置（含未保存的修改）完整识别一条消息">
                <ScanSearch />测试识别
              </Button>
            </div>
          </div>
          {testing ? <ParseTestDialog open onOpenChange={setTesting} source={source} bot={bots[0] ?? ''} /> : null}
          {rulesOpen ? (
            <ParseRulesDialog
              open onOpenChange={setRulesOpen} bots={bots} parser={parser} rules={parseRules}
              onSave={rules => onChange({ parse_rules: rules })}
            />
          ) : null}

          {insight?.decisions && !showAutoNotice ? (
            <p className="mt-3 text-xs text-muted-foreground">
              最近 {insight.decisions} 次确认：批准 {percent(insight.approve_rate)}，修正识别 {insight.corrected} 次
              {insight.advised ? `，按建议处理 ${insight.followed}/${insight.advised}` : ''}
            </p>
          ) : null}
          <div className="mt-4 border-t border-border/70 pt-3">
            <button
              type="button" onClick={onToggle} aria-expanded={open}
              className="flex min-h-9 w-full items-center gap-2 rounded-md text-left text-[13px] font-medium transition-colors hover:text-primary-ink"
            >
              <SlidersHorizontal className="size-4 shrink-0 text-primary-ink" />
              <span className="shrink-0">高级设置</span>
              <span className="min-w-0 truncate text-xs font-normal text-muted-foreground">
                {overrides ? `已单独设置 ${overrides} 项` : `${advancedSlots.length ? '网盘、' : ''}伴随外挂字幕、关键词过滤、收藏偏好`}
              </span>
              <ChevronDown className={cn('ml-auto size-4 shrink-0 text-muted-foreground transition-transform', open && 'rotate-180')} />
            </button>
            {open ? (
              <div className="mt-3 space-y-4">
                <div className="grid gap-4 md:grid-cols-3">
                  {advancedSlots.map(slot => (
                    <Field key={slot} label={SLOT_LABELS[slot]}>
                      <Select
                        value={text(source[slot])}
                        onValueChange={v => onChange({ [slot]: v || undefined })}
                        placeholder="未设置" fallback={{ value: text(defaults[slot]) }}
                        options={providerOptions(slot)}
                      />
                    </Field>
                  ))}
                  <Field label="伴随外挂字幕" hint="留空则沿用默认处理方式；开启后伴随转存配对外挂字幕。">
                    <Select
                      value={booleanValue(source.include_subtitles)}
                      onValueChange={v => onChange({ include_subtitles: v ? v === 'on' : undefined })}
                      placeholder="未设置" fallback={{ value: defaults.include_subtitles === false ? 'off' : 'on' }}
                      options={BOOLEAN_OPTIONS}
                    />
                  </Field>
                </div>
                <div className="grid gap-4 md:grid-cols-2">
                  <Field label="消息必须包含" hint="每行一个词；消息或链接里至少包含其中一个才会处理。">
                    <LinesField value={strings(filters.must_have)} onChange={list => setFilter('must_have', list)} placeholder="如：115" />
                  </Field>
                  <Field label="包含这些词直接忽略" hint="每行一个词；命中任意一个就跳过。">
                    <LinesField value={strings(filters.block_keywords)} onChange={list => setFilter('block_keywords', list)} placeholder="如：广告" />
                  </Field>
                </div>
                <Field label="收藏偏好" hint="留空则沿用默认偏好；只在放行方式为「AI 按偏好判断」时生效。">
                  <Textarea
                    className="min-h-20 bg-card"
                    value={text(source.preferences)}
                    onChange={e => onChange({ preferences: e.target.value || undefined })}
                    placeholder={text(defaults.preferences) || '如：只要 4K 或 1080p 的国产剧'}
                  />
                </Field>
              </div>
            ) : null}
          </div>
        </>
      ) : null}
    </Panel>
  );
}

interface SourcesTabProps {
  config: Obj;
  catalog: Catalog | null;
  update: (key: string, value: unknown) => void;
}

export function SourcesTab({ config, catalog, update }: SourcesTabProps) {
  const sources = rows(config.sources);
  const defaults = obj(config.defaults);
  const aliases = Object.keys(obj(config.save_dirs));
  // 卡片稳定身份：来源配置没有可持久化的 id（后端严格校验未知键），这里用本地 id 数组按增删维护，
  // 编辑来源内容（含 bot 输入）不换 key，避免输入失焦；中间删除时同步移除，防止卡片实例按位置复用携带弹窗状态。
  const [cardIds, setCardIds] = useState<string[]>(() => Array.from({ length: sources.length }, nextSourceCardId));
  if (cardIds.length !== sources.length) {
    // 增长时补齐；因撤销修改/AI 重写而缩短时截断，避免残留尾部 id 被下次 add 静默复用。
    setCardIds((prev) => {
      if (prev.length === sources.length) return prev;
      if (prev.length < sources.length) {
        return [...prev, ...Array.from({ length: sources.length - prev.length }, nextSourceCardId)];
      }
      return prev.slice(0, sources.length);
    });
  }
  const [expanded, setExpanded] = useState<Set<number>>(() => new Set([0]));
  const [open, setOpen] = useState<Set<number>>(new Set());
  const [wizard, setWizard] = useState(false);
  // 人工裁决统计只影响提示，读取失败时不显示
  const loaded = useAsync(() => sourceApi.insights(), []);
  const insights: Record<string, ISourceInsight> = Object.fromEntries((loaded.data?.sources ?? []).map((x) => [x.source.toLowerCase(), x]));
  // 新来源直接写明识别方式与放行方式（取推荐值），卡片上看到的就是它实际用的
  const engines = { parser: text(defaults.parser) || 'llm', decision: text(defaults.decision) || 'subscription' };
  const addDraft = (draft: Obj) => {
    // 接入向导起草的来源单独成一张卡片：已在别的卡片上时从那张卡片里拿掉，卡片空了才删，同时重映射展开与高级设置下标
    const name = text(draft.bot).trim().toLowerCase();
    const kept: Obj[] = [];
    const keptIds: string[] = [];
    const indexMap = new Map<number, number>();
    sources.forEach((s, oldIndex) => {
      const bots = sourceBots(s);
      const rest = bots.filter((bot) => bot.toLowerCase() !== name);
      if (rest.length === bots.length) {
        indexMap.set(oldIndex, kept.length);
        kept.push(s);
        keptIds.push(cardIds[oldIndex] ?? nextSourceCardId());
      } else if (rest.length) {
        indexMap.set(oldIndex, kept.length);
        kept.push({ ...s, bot: botValue(rest) });
        keptIds.push(cardIds[oldIndex] ?? nextSourceCardId());
      }
    });
    const nextIndex = kept.length;
    const remap = (prev: Set<number>) => new Set([...prev].flatMap((n) => {
      const mapped = indexMap.get(n);
      return mapped === undefined ? [] : [mapped];
    }));
    setCardIds([...keptIds, nextSourceCardId()]);
    update('sources', [...kept, { ...engines, ...draft }]);
    setExpanded((prev) => new Set([...remap(prev), nextIndex]));
    setOpen(remap);
  };
  const wizardDialog = <SourceWizard open={wizard} onOpenChange={setWizard} onAdd={addDraft} />;

  const add = () => {
    const index = sources.length;
    update('sources', [...sources, { bot: '', save_to: defaults.save_to, approval_mode: 'manual', ...engines }]);
    setExpanded(prev => new Set([...prev, index]));
    requestAnimationFrame(() => {
      const input = document.getElementById(`source-${index}`);
      input?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      input?.focus({ preventScroll: true });
    });
  };
  const remove = (index: number) => {
    setCardIds((prev) => prev.filter((_, n) => n !== index));
    update('sources', sources.filter((_, n) => n !== index));
    setExpanded(prev => new Set([...prev].filter(n => n !== index).map(n => (n > index ? n - 1 : n))));
    setOpen(prev => new Set([...prev].filter(n => n !== index).map(n => (n > index ? n - 1 : n))));
  };
  const toggleExpanded = (index: number) => setExpanded(prev => {
    const next = new Set(prev);
    if (next.has(index)) next.delete(index); else next.add(index);
    return next;
  });
  const toggle = (index: number) => setOpen(prev => {
    const next = new Set(prev);
    if (next.has(index)) next.delete(index); else next.add(index);
    return next;
  });

  if (!sources.length) {
    return (
      <EmptyState
        icon={Radio}
        title="还没有监听来源"
        description="添加要盯的 Telegram 资源 Bot 或频道，Reelay 只会处理来自这些来源的消息。"
        action={(
          <div className="flex flex-wrap justify-center gap-2">
            <Button variant="outline" onClick={() => setWizard(true)}><Sparkles />用样例消息接入</Button>
            <Button onClick={add}><Plus />添加来源</Button>
            {wizardDialog}
          </div>
        )}
        className="bg-card"
      />
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <p className="text-[13px] leading-6 text-muted-foreground">
          共 <b className="font-semibold tabular-nums text-foreground">{sources.reduce((n, s) => n + Math.max(sourceBots(s).length, 1), 0)}</b> 个来源。每张卡片可以单独设置确认方式与保存位置，一张卡片可以填多个来源、共用它的设置；未设置的项沿用「基础」中的默认规则。
        </p>
        <div className="flex shrink-0 gap-2 self-start sm:self-auto">
          <Button variant="outline" onClick={() => setWizard(true)} title="贴几条样例消息，AI 起草这个来源的规则并试跑">
            <Sparkles />用样例消息接入
          </Button>
          <Button onClick={add}><Plus />添加来源</Button>
        </div>
      </div>
      {wizardDialog}
      {sources.map((source, i) => (
        <SourceCard
          key={cardIds[i] ?? i}
          index={i}
          source={source}
          defaults={defaults}
          aliases={aliases}
          catalog={catalog}
          collapsible={sources.length > 1}
          expanded={sources.length === 1 || expanded.has(i)}
          open={open.has(i)}
          insight={insights[(sourceBots(source)[0] ?? '').toLowerCase()]}
          onExpandToggle={() => toggleExpanded(i)}
          onToggle={() => toggle(i)}
          onChange={patch => update('sources', sources.map((s, n) => (n === i ? prune({ ...s, ...patch }) : s)))}
          onRemove={() => remove(i)}
        />
      ))}
    </div>
  );
}
