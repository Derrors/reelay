/** 任务操作：服务端在 actions 里给出此刻允许的操作，界面只按这个列表显示按钮，不自己推断。 */
import type { TaskEndpoint } from '@/api/tasks';
import type { ConflictChoice } from '@/lib/conflict';
import type { IParsedResource, TaskActionName } from '@/lib/types';

/** 走 POST /api/tasks/<id>/<endpoint> 的操作；correct（修正识别）、subscribe（订阅）与 ignore_work（不再接收）各有自己的接口。 */
export type PostedAction = Exclude<TaskActionName, 'correct' | 'subscribe' | 'ignore_work'>;

export const ACTION_ENDPOINT: Record<PostedAction, TaskEndpoint> = {
  approve: 'approve', reject: 'reject', dismiss: 'reject', retry: 'retry', reparse: 'reparse',
  reorganize: 'reorganize', resolve_conflict: 'reorganize', reconcile: 'reconcile',
  accept_partial: 'accept-partial', abandon: 'abandon',
};

/** 操作成功后的提示。 */
export const ACTION_DONE: Record<PostedAction, string> = {
  approve: '已确认，开始转存', reject: '已忽略这条资源', dismiss: '已忽略这个任务', retry: '已重新排队',
  reparse: '已回到识别队列', reorganize: '已回到整理队列', resolve_conflict: '已回到整理队列',
  reconcile: '已排队核验转存', accept_partial: '已排队：按已到的文件继续整理', abandon: '已排队：放弃并删除暂存目录',
};

export interface ActionOptions {
  dir?: string;
  conflict?: ConflictChoice;
  confirmMismatch?: boolean;
  confirmUnavailable?: boolean;
  approvalRound?: number;
}

/** 操作的请求体：确认与重新整理可指定保存目录（空 = 自动分类 / 保持当前目录），处理冲突要带上选择。 */
export function actionBody(action: PostedAction, options: ActionOptions = {}): unknown {
  if (action === 'resolve_conflict') return { conflict: options.conflict };
  if (action === 'approve') {
    const body: Record<string, unknown> = { save_dir_alias: options.dir || null };
    if (options.confirmMismatch) body.confirm_mismatch = true;
    if (options.confirmUnavailable) body.confirm_unavailable = true;
    if (options.approvalRound !== undefined) body.approval_round = options.approvalRound;
    return body;
  }
  if (action === 'reorganize') return { save_dir_alias: options.dir || null };
  return undefined;
}

export const allows = (actions: readonly TaskActionName[] | undefined, action: TaskActionName) =>
  Boolean(actions?.includes(action));

/** 集号输入（逗号/空格分隔）转为去重正整数列表。 */
export function parseEpisodes(text: string): number[] {
  return [...new Set(text.split(/[,，\s]+/).map((v) => Number(v)).filter((v) => Number.isInteger(v) && v > 0))];
}

/** 任务详情表单提交给 /api/tasks/<id>/correct 的修正载荷；电影不携带季号与集号。 */
export function buildParsedPatch(draft: Partial<IParsedResource>, episodesText: string) {
  const isMovie = draft.media_type === 'movie';
  return {
    title: draft.title,
    media_type: draft.media_type,
    year: draft.year ? Number(draft.year) : null,
    season: isMovie ? null : (draft.season == null ? null : Number(draft.season)),
    episodes: isMovie ? [] : parseEpisodes(episodesText),
    resolution: draft.resolution,
    reason: draft.reason,
  };
}

/** 表单草稿相对服务端识别结果是否有改动；parsed 为 null（解析失败后手动补全）时以空对象作为基线。 */
export function isParsedDirty(
  draft: Partial<IParsedResource>,
  episodesText: string,
  parsed: IParsedResource | null | undefined,
): boolean {
  const base: Partial<IParsedResource> = parsed ?? {};
  const isMovie = draft.media_type === 'movie';
  return (draft.title ?? '') !== (base.title ?? '')
    || (draft.media_type ?? '') !== (base.media_type ?? '')
    || (draft.year ? Number(draft.year) : null) !== (base.year ?? null)
    || (!isMovie && (draft.season == null ? null : Number(draft.season)) !== (base.season ?? null))
    || (!isMovie && parseEpisodes(episodesText).join(',') !== (base.episodes ?? []).join(','))
    || (draft.resolution ?? '') !== (base.resolution ?? '')
    || (draft.reason ?? '') !== (base.reason ?? '');
}
