import { toast } from 'sonner';
import { taskApi } from '@/api/tasks';
import { refreshDashboard } from '@/hooks/useDashboard';
import { confirmDialog } from '@/lib/confirm';
import { errorMessage } from '@/lib/utils';

/** 订阅成功的提示；待审批里还有这部剧这一季的条目时，提供「一并转存」（按各自的分类存放）。
 *  onApproved 收到实际转存了的任务，用于刷新页面上的列表。 */
export function announceSubscription(
  show: { title: string; season: number },
  pending: string[],
  onApproved?: (taskIds: string[]) => void,
) {
  let started = false;
  const approve = async () => {
    if (started) return;
    started = true;
    try {
      const r = await taskApi.batch(pending, 'approve');
      const failed = new Set(r.failed.map((f) => f.task_id));
      onApproved?.(pending.filter((id) => !failed.has(id)));
      void refreshDashboard();
      if (r.failed.length) toast.error(`${r.done} 条已转存，${r.failed.length} 条失败：${r.failed[0].error}`);
      else toast.success(`已批准 ${r.done} 条，开始转存`);
    } catch (e) {
      started = false;
      toast.error(errorMessage(e, '批量转存失败'));
    }
  };
  toast.success(`已订阅《${show.title}》第 ${show.season} 季，之后的新集会自动转存`, pending.length ? {
    description: `待审批里还有 ${pending.length} 条属于这部剧`,
    action: { label: `一并转存 ${pending.length} 条`, onClick: () => { void approve(); } },
    duration: 10000,
  } : undefined);
}

/** 「不再接收」会影响后续所有同名/同 TMDB 作品的消息并一并忽略同作品待审批条目，执行前确认。 */
export function confirmIgnoreWork(title: string | null | undefined): Promise<boolean> {
  return confirmDialog({
    title: `不再接收《${title || '这部作品'}》？`,
    description: '之后再收到这部作品的消息会直接过滤忽略，待审批里同一部作品的条目也会一并忽略。随时可在「追剧订阅 → 不再接收」里恢复。',
    confirmText: '确认不再接收',
    destructive: true,
  });
}

/** 「不再接收」成功后的提示。 */
export function announceIgnoredWork(work: { title: string }, rejected: string[], currentTaskId?: string) {
  const others = currentTaskId ? rejected.filter((id) => id !== currentTaskId).length : rejected.length;
  toast.success(`已不再接收《${work.title}》，后续消息将直接过滤`, {
    description: others > 0
      ? `待审批里另有 ${others} 条同一作品已一并忽略；可在「追剧订阅 → 不再接收」恢复`
      : '随时可在「追剧订阅 → 不再接收」恢复',
  });
}
