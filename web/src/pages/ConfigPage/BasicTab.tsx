import { useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { CircleAlert, Folder, FolderPlus, FolderSearch, Plus, Send, ShieldCheck, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import DirectoryPicker from '@/components/DirectoryPicker';
import { Field } from '@/components/app/Field';
import { Panel } from '@/components/app/Panel';
import { Select } from '@/components/app/Select';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { approvalLabels } from '@/lib/status';
import { cn } from '@/lib/utils';
import { obj, rows, text, type Obj } from '@/lib/values';
import { RadioCards, SwitchRow } from './fields';
import { RuleComposer } from './RuleComposer';
import { APPROVAL_HINTS, APPROVAL_OPTIONS, INCLUDE_SUBTITLES_HINT, providerLabel, SUBSCRIPTIONS_ONLY_HINT, type Catalog } from './shared';

const FORWARD_TOKENS: Array<[string, string]> = [
  ['{title}', '片名'], ['{year}', '年份'], ['{resolution}', '清晰度'], ['{size}', '大小'], ['{link}', '链接'],
];

interface BasicTabProps {
  config: Obj;
  catalog: Catalog | null;
  update: (key: string, value: unknown) => void;
  setField: (key: string, name: string, value: unknown) => void;
  /** 目录编号 → 网盘路径；没有的是后台还没记录过的目录。 */
  dirNames: Record<string, string>;
  rememberDir: (id: string, name: string) => void;
  /** 页面上是否有未保存的修改。 */
  dirty: boolean;
  /** 直接保存 AI 起草、用户确认过的配置块；成功返回 true。 */
  applySections: (sections: Record<string, unknown>, revision: string) => Promise<boolean>;
}

function Tag({ children, muted }: { children: React.ReactNode; muted?: boolean }) {
  return (
    <span className={cn(
      'rounded-full px-1.5 text-[11px] font-medium leading-[18px] ring-1 ring-inset',
      muted ? 'bg-muted text-muted-foreground ring-line-strong' : 'bg-primary/10 text-primary-ink ring-primary/20',
    )}>{children}</span>
  );
}

export function BasicTab({ config, catalog, update, setField, dirNames, rememberDir, dirty, applySections }: BasicTabProps) {
  const dirs = obj(config.save_dirs);
  const defaults = obj(config.defaults);
  const forward = obj(config.forward);
  const sources = rows(config.sources);
  const aliases = Object.keys(dirs);
  const [newAlias, setNewAlias] = useState('');
  const [newDir, setNewDir] = useState<{ id: string; name: string } | null>(null);
  const [addError, setAddError] = useState('');
  const [picker, setPicker] = useState<{ alias?: string; cid: string; name: string } | null>(null);
  const templateRef = useRef<HTMLTextAreaElement>(null);

  const dirLabel = (cid: string): string | undefined => (cid === '0' ? '根目录' : dirNames[cid]);
  const usage = (alias: string) => ({
    isDefault: text(defaults.save_to) === alias,
    sources: sources.filter(s => s.save_to === alias).length,
  });

  const addDir = () => {
    const alias = newAlias.trim();
    if (!alias) { setAddError('请给目录取个名字'); return; }
    if (Object.hasOwn(dirs, alias)) { setAddError(`已经有名为「${alias}」的目录`); return; }
    if (!newDir) { setAddError('请从 115 网盘中选择对应的目录'); return; }
    update('save_dirs', { ...dirs, [alias]: newDir.id });
    setNewAlias(''); setNewDir(null); setAddError('');
  };
  const removeDir = (alias: string) => {
    const u = usage(alias);
    const users = [u.isDefault && '默认规则', u.sources && `${u.sources} 个监听来源`].filter(Boolean);
    if (users.length) { toast.error(`「${alias}」正被${users.join('、')}使用，请先改用其他目录再删除`); return; }
    const next = { ...dirs };
    delete next[alias];
    update('save_dirs', next);
  };
  const insertToken = (token: string) => {
    const el = templateRef.current;
    const current = text(forward.template);
    const start = el?.selectionStart ?? current.length;
    const end = el?.selectionEnd ?? current.length;
    setField('forward', 'template', current.slice(0, start) + token + current.slice(end));
    requestAnimationFrame(() => { el?.focus(); el?.setSelectionRange(start + token.length, start + token.length); });
  };
  // 默认偏好给放行方式为「AI 按偏好判断」、没写自己偏好的来源用
  const preferencesActive = sources.some(s => text(s.decision || defaults.decision) === 'llm');

  return (
    <div className="space-y-5">
      <Panel
        icon={FolderPlus}
        title="保存目录"
        description="给 115 网盘里的常用目录取个好记的名字，之后选择保存位置时直接选名字即可。"
        bodyClassName="p-4 sm:p-5"
      >
        <div className="grid gap-2.5 md:grid-cols-2">
          {Object.entries(dirs).map(([alias, cid]) => {
            const u = usage(alias);
            const inUse = u.isDefault || u.sources > 0;
            const name = dirLabel(text(cid));
            return (
              <div key={alias} className="flex items-center gap-3 rounded-lg bg-muted/55 p-3 transition-colors hover:bg-muted/80">
                <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-primary/10 text-primary-ink">
                  <Folder className="size-4" />
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="truncate text-sm font-medium">{alias}</span>
                    {u.isDefault ? <Tag>{alias === '默认' ? '默认位置' : '默认'}</Tag> : null}
                    {u.sources ? <Tag muted>{u.sources} 个来源</Tag> : null}
                  </div>
                  <p className="mt-0.5 flex items-center gap-1 text-xs leading-5 text-muted-foreground" title={`115 目录编号 ${text(cid)}`}>
                    <span className="truncate">{name === undefined ? `目录编号 ${text(cid)}` : `115 / ${name}`}</span>
                  </p>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  <Button
                    variant="ghost" size="sm" className="px-2 text-muted-foreground hover:text-primary-ink"
                    aria-label={`更换「${alias}」对应的目录`} title="更换目录"
                    onClick={() => setPicker({ alias, cid: text(cid), name: name?.split(' / ').at(-1) || alias })}
                  >
                    <FolderSearch /><span>更换</span>
                  </Button>
                  <Button
                    variant="ghost" size="icon"
                    disabled={inUse}
                    className={cn(
                      'size-9 sm:size-8',
                      inUse ? 'text-muted-foreground' : 'text-destructive-ink/80 hover:bg-destructive/10 hover:text-destructive-ink',
                    )}
                    aria-label={`删除目录「${alias}」`}
                    title={inUse ? '正在被默认规则或监听来源使用，先改用其他目录再删除' : '删除'}
                    onClick={() => removeDir(alias)}
                  >
                    <Trash2 />
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
        {Object.values(dirs).some(cid => dirLabel(text(cid)) === undefined) ? (
          <p className="mt-3 flex items-start gap-1.5 text-xs leading-5 text-muted-foreground">
            <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
            <span>只显示编号的目录还没有转存过，后台第一次存入时会记下它在网盘里的路径；也可以点「更换」重新选一次。</span>
          </p>
        ) : null}

        <div className="mt-4 rounded-lg border border-dashed border-border p-3 sm:p-4">
          <p className="mb-2.5 text-[13px] font-medium">添加目录</p>
          <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1.3fr)_auto]">
            <Input
              aria-label="新目录名称" placeholder="名字，如：纪录片" className="bg-card"
              value={newAlias} onChange={e => { setNewAlias(e.target.value); setAddError(''); }}
              onKeyDown={e => { if (e.key === 'Enter' && newAlias.trim() && newDir) addDir(); }}
            />
            <Button
              type="button" variant="outline" className="min-w-0 justify-start bg-card font-normal"
              onClick={() => setPicker({ cid: newDir?.id ?? '0', name: newDir?.name ?? '根目录' })}
            >
              <FolderSearch className="text-primary" />
              <span className={cn('truncate', !newDir && 'text-muted-foreground')}>{newDir ? `115 / ${newDir.name}` : '选择 115 目录'}</span>
            </Button>
            <Button type="button" disabled={!newAlias.trim() || !newDir} onClick={addDir}><Plus />添加</Button>
          </div>
          {addError ? <p className="mt-2 text-xs text-destructive-ink">{addError}</p> : null}
        </div>
      </Panel>

      <RuleComposer config={config} dirty={dirty} onApply={applySections} />

      <div className="grid gap-5 xl:grid-cols-2 xl:items-start">
        <Panel icon={ShieldCheck} title="默认处理方式" description="监听来源没有单独设置时，按这里的规则处理新资源。" bodyClassName="p-4 sm:p-5">
          <div className="space-y-5">
            <div className="space-y-1.5">
              <p className="text-[13px] font-medium leading-5">新资源如何处理</p>
              <RadioCards
                label="默认确认方式"
                value={text(defaults.approval_mode)}
                onChange={v => setField('defaults', 'approval_mode', v)}
                options={APPROVAL_OPTIONS.map(v => ({ value: v, label: approvalLabels[v], hint: APPROVAL_HINTS[v] }))}
              />
              <p className="text-xs leading-5 text-muted-foreground">即使选了 AI 处理，AI 没把握时仍会转给你确认。</p>
            </div>
            <SwitchRow
              title="仅处理订阅"
              description={SUBSCRIPTIONS_ONLY_HINT}
              checked={defaults.subscriptions_only === true}
              onCheckedChange={v => setField('defaults', 'subscriptions_only', v)}
            />
            <SwitchRow
              title="Bot 通知"
              description={defaults.bot_notify === false
                ? '不推送审批卡片与入库通知，在管理台「待审批」处理；转存或整理出问题时仍会提醒'
                : '通过控制 Bot 推送审批卡片（可直接在 Telegram 确认）与入库通知'}
              checked={defaults.bot_notify !== false}
              onCheckedChange={v => setField('defaults', 'bot_notify', v)}
            />
            <SwitchRow
              title="伴随外挂字幕"
              description={defaults.include_subtitles === false
                ? '仅转存与整理正片视频，忽略分享或电驴链接里的外挂字幕'
                : INCLUDE_SUBTITLES_HINT}
              checked={defaults.include_subtitles !== false}
              onCheckedChange={v => setField('defaults', 'include_subtitles', v)}
            />
            <Field label="默认保存到">
              <Select
                value={text(defaults.save_to)}
                onValueChange={v => setField('defaults', 'save_to', v)}
                options={aliases.map(a => ({ value: a, label: a }))}
              />
            </Field>
            <Field
              label="收藏偏好"
              hint={preferencesActive
                ? '用大白话告诉 AI 你想要什么，它会据此辅助判断是否转存。'
                : <>只对放行方式为「{providerLabel('decision', 'llm', catalog)}」的来源生效，目前没有这样的来源；可在 <Link to="/config?tab=sources" className="text-primary-ink hover:underline">监听来源</Link> 的来源卡片上切换。</>}
            >
              <Textarea
                className="min-h-20 bg-card"
                value={text(defaults.preferences)}
                onChange={e => setField('defaults', 'preferences', e.target.value)}
                placeholder="如：只收藏 4K 电影；综艺和广告一律不要；剧集优先内封中字版本"
              />
            </Field>
          </div>
        </Panel>

        <Panel icon={Send} title="识别后转发" description="识别出资源后，把整理好的消息另外转发到指定 Bot 或频道；与是否转存成功无关。" bodyClassName="p-4 sm:p-5">
          <div className="space-y-5">
            <SwitchRow
              title="开启转发"
              description={forward.enabled ? '识别出资源后自动转发一条消息' : '关闭时只转存，不发送转发消息'}
              checked={Boolean(forward.enabled)}
              onCheckedChange={v => setField('forward', 'enabled', v)}
            />
            <Field label="转发到（Bot 或频道）">
              <Input className="bg-card" value={text(forward.target)} onChange={e => setField('forward', 'target', e.target.value)} placeholder="@我的归档频道" />
            </Field>
            <div className="space-y-1.5">
              <Field label="消息样式">
                <Textarea
                  ref={templateRef}
                  className="min-h-28 bg-card font-mono text-base leading-6 md:text-xs"
                  value={text(forward.template)}
                  onChange={e => setField('forward', 'template', e.target.value)}
                  placeholder={'{title} ({year}) {resolution}\n{size}\n{link}'}
                />
              </Field>
              <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                <span>点击插入：</span>
                {FORWARD_TOKENS.map(([token, label]) => (
                  <button
                    key={token} type="button" onClick={() => insertToken(token)}
                    className="min-h-9 rounded-md border border-border bg-muted/60 px-2 py-1.5 transition-colors hover:border-primary/40 hover:text-primary-ink sm:min-h-0 sm:px-1.5 sm:py-0.5"
                  >
                    {label} <code className="font-mono text-[11px]">{token}</code>
                  </button>
                ))}
              </div>
            </div>
          </div>
        </Panel>
      </div>

      {picker ? (
        <DirectoryPicker
          open
          initialCid={picker.cid}
          initialName={picker.name}
          onOpenChange={open => { if (!open) setPicker(null); }}
          onSelect={dir => {
            rememberDir(dir.id, dir.path);
            if (picker.alias) setField('save_dirs', picker.alias, dir.id);
            else { setNewDir({ id: dir.id, name: dir.path }); setAddError(''); }
          }}
        />
      ) : null}
    </div>
  );
}
