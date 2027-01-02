/** 手动投递弹窗：粘贴 115 分享链接、ed2k 链接或完整资源消息，可选指定保存目录与识别后直接转存。 */
import { AlertCircle, Link2, Loader2, Send } from 'lucide-react';
import { useEffect, useId, useRef, useState } from 'react';
import { toast } from 'sonner';
import { inboxApi } from '@/api/inbox';
import { submitManualTask, type IManualSubmitResp } from '@/api/tasks';
import { Select } from '@/components/app/Select';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Switch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';
import { refreshDashboard } from '@/hooks/useDashboard';
import {
  closeManualSubmit,
  runManualSubmit,
  subscribeManualSubmit,
  type ManualSubmitOptions,
} from '@/lib/manualSubmit';
import { requestRefresh } from '@/lib/refresh';

export interface ManualSubmitFormProps {
  text: string;
  saveDirAlias: string;
  autoApprove: boolean;
  dirs: string[];
  dirsLoading?: boolean;
  submitting: boolean;
  error: string;
  onTextChange: (value: string) => void;
  onSaveDirChange: (value: string) => void;
  onAutoApproveChange: (value: boolean) => void;
  onCancel: () => void;
  onSubmit: () => void;
}

/** 弹窗内部表单（拆出以便 SSR 静态渲染单测覆盖字段、开关、禁用与错误态）。 */
export function ManualSubmitForm({
  text,
  saveDirAlias,
  autoApprove,
  dirs,
  dirsLoading = false,
  submitting,
  error,
  onTextChange,
  onSaveDirChange,
  onAutoApproveChange,
  onCancel,
  onSubmit,
}: ManualSubmitFormProps) {
  const textId = useId();
  const dirId = useId();
  const autoId = useId();

  return (
    <form
      className="space-y-4"
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit();
      }}
    >
      <div className="space-y-1.5">
        <label htmlFor={textId} className="block text-[13px] font-medium text-foreground">
          资源链接或消息正文
        </label>
        <Textarea
          id={textId}
          value={text}
          disabled={submitting}
          rows={5}
          autoFocus
          aria-invalid={error ? 'true' : undefined}
          placeholder={'粘贴 115 分享链接、ed2k 链接或完整资源消息…\n例如：https://115cdn.com/s/xxxx?password=yyyy'}
          className="min-h-28 resize-y font-mono text-[13px] leading-relaxed"
          onChange={(e) => onTextChange(e.target.value)}
          onKeyDown={(e) => {
            if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
              e.preventDefault();
              onSubmit();
            }
          }}
        />
        <p className="text-xs text-muted-foreground">
          支持裸链接自动回填片名与 TMDB 元数据；按 <kbd className="rounded-sm bg-muted px-1 py-0.5 font-mono text-[11px]">Ctrl/⌘ + Enter</kbd> 快速提交。
        </p>
      </div>

      <div className="grid gap-3.5 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-end">
        <div className="space-y-1.5">
          <label htmlFor={dirId} className="block text-[13px] font-medium text-foreground">
            保存目录
          </label>
          <Select
            id={dirId}
            value={saveDirAlias}
            onValueChange={onSaveDirChange}
            disabled={submitting || dirsLoading}
            placeholder={dirsLoading ? '读取目录中…' : '自动匹配目录'}
            aria-label="保存目录"
            options={dirs.map((d) => ({ value: d, label: d }))}
          />
        </div>
      </div>

      <div className="flex items-start justify-between gap-3 rounded-lg border border-border bg-muted/40 px-3.5 py-2.5">
        <div className="min-w-0 space-y-0.5">
          <label htmlFor={autoId} className="block cursor-pointer text-[13px] font-medium text-foreground">
            识别后直接转存
          </label>
          <p className="text-xs leading-5 text-muted-foreground">
            命中重片、洗版确认、索引不可用或低置信度时仍停在待审批。
          </p>
        </div>
        <Switch
          id={autoId}
          checked={autoApprove}
          disabled={submitting}
          onCheckedChange={onAutoApproveChange}
          className="mt-0.5"
        />
      </div>

      {error ? (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs leading-5 text-destructive-ink"
        >
          <AlertCircle className="mt-0.5 size-3.5 shrink-0" />
          <span className="min-w-0 flex-1">{error}</span>
        </div>
      ) : null}

      <DialogFooter className="gap-2 pt-1">
        <Button type="button" variant="outline" disabled={submitting} onClick={onCancel}>
          取消
        </Button>
        <Button type="submit" disabled={submitting}>
          {submitting ? <Loader2 className="size-4 animate-spin" /> : <Send className="size-3.5" />}
          <span>{submitting ? '提交中…' : '投递资源'}</span>
        </Button>
      </DialogFooter>
    </form>
  );
}

export interface ManualSubmitDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  dirs: string[];
  dirsLoading?: boolean;
  onSubmitted?: (resp: IManualSubmitResp) => void;
}

export function ManualSubmitDialog({
  open,
  onOpenChange,
  dirs,
  dirsLoading = false,
  onSubmitted,
}: ManualSubmitDialogProps) {
  const [text, setText] = useState('');
  const [saveDirAlias, setSaveDirAlias] = useState('');
  const [autoApprove, setAutoApprove] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const submittingRef = useRef(false);

  const reset = () => {
    setText('');
    setSaveDirAlias('');
    setAutoApprove(false);
    setError('');
  };

  const handleOpenChange = (next: boolean) => {
    if (!next && submittingRef.current) return;
    if (!next) setError('');
    onOpenChange(next);
  };

  const handleSubmit = () => {
    void runManualSubmit(
      { text, saveDirAlias, autoApprove },
      {
        isSubmitting: () => submittingRef.current,
        setSubmitting: (busy) => {
          submittingRef.current = busy;
          setSubmitting(busy);
        },
        setError,
        submit: submitManualTask,
        toastSuccess: (msg) => toast.success(msg),
        toastError: (msg) => toast.error(msg),
        onSuccess: (resp) => {
          reset();
          onOpenChange(false);
          void refreshDashboard();
          requestRefresh();
          onSubmitted?.(resp);
        },
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="gap-4 p-5 sm:max-w-lg">
        <DialogHeader className="gap-1.5 text-left">
          <DialogTitle className="flex items-center gap-2 font-serif text-lg">
            <Link2 className="size-4 text-primary-ink" />
            <span>手动投递</span>
          </DialogTitle>
          <DialogDescription className="text-[13px]">
            直接投递 115 分享链接、ed2k 链接或完整资源消息，进入后台识别与审批队列。
          </DialogDescription>
        </DialogHeader>
        <ManualSubmitForm
          text={text}
          saveDirAlias={saveDirAlias}
          autoApprove={autoApprove}
          dirs={dirs}
          dirsLoading={dirsLoading}
          submitting={submitting}
          error={error}
          onTextChange={(value) => {
            setText(value);
            if (error) setError('');
          }}
          onSaveDirChange={setSaveDirAlias}
          onAutoApproveChange={setAutoApprove}
          onCancel={() => handleOpenChange(false)}
          onSubmit={handleSubmit}
        />
      </DialogContent>
    </Dialog>
  );
}

/** 全局托管器：挂在 Layout 中，响应任意页面与命令菜单的 openManualSubmit() 调用。 */
export function ManualSubmitHost() {
  const [request, setRequest] = useState<ManualSubmitOptions | null>(null);
  const [dirs, setDirs] = useState<string[]>([]);
  const [loadedDirs, setLoadedDirs] = useState(false);

  useEffect(() => subscribeManualSubmit((next) => {
    setRequest(next);
    if (next?.dirs?.length) {
      setDirs(next.dirs);
      setLoadedDirs(true);
    }
  }), []);

  const open = request !== null;
  const providedDirs = request?.dirs;

  useEffect(() => {
    if (!open || providedDirs?.length) return;
    let active = true;
    inboxApi.saveDirs()
      .then((res) => {
        if (!active) return;
        setDirs(res.dirs);
        setLoadedDirs(true);
      })
      .catch(() => {
        if (active) setLoadedDirs(true);
      });
    return () => { active = false; };
  }, [open, providedDirs]);

  const effectiveDirs = providedDirs?.length ? providedDirs : dirs;
  return (
    <ManualSubmitDialog
      open={open}
      onOpenChange={(next) => { if (!next) closeManualSubmit(); }}
      dirs={effectiveDirs}
      dirsLoading={open && !providedDirs?.length && !loadedDirs}
      onSubmitted={request?.onSubmitted}
    />
  );
}
