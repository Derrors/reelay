/** 手动投递弹窗的事件总线、表单校验与提交流程（供页面按钮与全局 ⌘K 命令菜单共用）。 */
import type { IManualSubmitPayload, IManualSubmitResp } from '@/api/tasks';
import { errorMessage } from '@/lib/utils';

export const MANUAL_TEXT_LIMIT = 16_000;

export const MANUAL_SUBMIT_COMMAND = {
  id: 'manual-submit',
  label: '手动投递链接 / 资源',
  group: '操作',
  keywords: 'manual submit link share 115 ed2k 手动 投递 链接 资源 分享',
} as const;

export interface ManualSubmitOptions {
  /** 调用方手头已有保存目录列表时直接透传，避免重复请求。 */
  dirs?: string[];
  /** 投递成功后的额外回调（如当前页面立即刷新）。 */
  onSubmitted?: (resp: IManualSubmitResp) => void;
}

export interface ManualSubmitFormState {
  text: string;
  saveDirAlias: string;
  autoApprove: boolean;
}

export interface ManualSubmitDeps {
  isSubmitting: () => boolean;
  setSubmitting: (busy: boolean) => void;
  setError: (message: string) => void;
  submit: (payload: IManualSubmitPayload) => Promise<IManualSubmitResp>;
  toastSuccess: (message: string) => void;
  toastError: (message: string) => void;
  onSuccess: (resp: IManualSubmitResp) => void;
}

type Listener = (request: ManualSubmitOptions | null) => void;

let current: ManualSubmitOptions | null = null;
const listeners = new Set<Listener>();

function publish(request: ManualSubmitOptions | null) {
  current = request;
  listeners.forEach((listener) => listener(request));
}

export function openManualSubmit(options: ManualSubmitOptions = {}): void {
  publish({ ...options });
}

export function closeManualSubmit(): void {
  publish(null);
}

export function subscribeManualSubmit(listener: Listener): () => void {
  listeners.add(listener);
  listener(current);
  return () => { listeners.delete(listener); };
}

export function validateManualSubmitText(text: string): string | null {
  const cleaned = text.trim();
  if (!cleaned) return '请输入 115 分享链接、ed2k 链接或完整资源消息';
  if (cleaned.length > MANUAL_TEXT_LIMIT) {
    return `投递内容不能超过 ${MANUAL_TEXT_LIMIT} 个字符`;
  }
  return null;
}

export function buildManualSubmitPayload(state: ManualSubmitFormState): IManualSubmitPayload {
  const alias = state.saveDirAlias.trim();
  return {
    text: state.text.trim(),
    save_dir_alias: alias || null,
    auto_approve: Boolean(state.autoApprove),
  };
}

export async function runManualSubmit(
  state: ManualSubmitFormState,
  deps: ManualSubmitDeps,
): Promise<IManualSubmitResp | null> {
  if (deps.isSubmitting()) return null;
  const validationError = validateManualSubmitText(state.text);
  if (validationError) {
    deps.setError(validationError);
    return null;
  }
  deps.setError('');
  deps.setSubmitting(true);
  try {
    const payload = buildManualSubmitPayload(state);
    const resp = await deps.submit(payload);
    deps.toastSuccess(
      payload.auto_approve
        ? `已投递并开启自动转存（任务 ${resp.task_id}）`
        : `已投递至后台识别（任务 ${resp.task_id}）`,
    );
    deps.onSuccess(resp);
    return resp;
  } catch (err) {
    const msg = errorMessage(err, '投递失败，请检查链接后重试');
    deps.setError(msg);
    deps.toastError(msg);
    return null;
  } finally {
    deps.setSubmitting(false);
  }
}
