import { ArrowRight, CheckCircle2 } from 'lucide-react';
import { Link } from 'react-router-dom';
import { MediaCover } from '@/components/app/MediaCover';
import { episodeLabel, relativeTime } from '@/lib/format';
import { STATE_META } from '@/lib/status';
import type { IDashboard, ITaskSummary, TaskState } from '@/lib/types';

/** 4 段接力步骤索引（0=识别、1=排队、2=转存、3=整理），不虚构字节传输百分比。 */
const STAGE_STEPS = ['识别', '排队', '转存', '整理'] as const;
const STAGE_INDEX: Partial<Record<TaskState, number>> = {
  received: 0,
  parsed: 0,
  queued: 1,
  saving: 2,
  stored: 2,
  organizing: 3,
};

/** 窄片格里的紧凑季集码（去掉宽间隔，避免把体积数字挤截断）。 */
function compactReelCode(item: ITaskSummary): string {
  const ep = episodeLabel(item.season, item.episodes, item.episode_pairs);
  if (ep) return ep.replace(/\s*·\s*/g, '');
  return item.resolution || (item.year ? String(item.year) : '已入库');
}

interface ReelBarProps {
  dashboard: IDashboard | null;
  active: ITaskSummary[];
  recent: ITaskSummary[];
  /** 刚刚批准入轨的任务 ID：触发底部接力轨滑入与青蓝脉冲反馈。 */
  recentlyQueuedId?: string | null;
  onOpenTask: (taskId: string) => void;
}

/** 底部 35mm 胶片接力轨：左段显示正在转存/整理的任务进度（青蓝进行中色调），右段用连续胶片格展示最近入库的 5 部作品。 */
export function ReelBar({ dashboard, active, recent, recentlyQueuedId, onOpenTask }: ReelBarProps) {
  const totalDone = dashboard?.done ?? 0;
  const activeCount = Math.max(dashboard?.active ?? 0, active.length);
  const shownActive = active.slice(0, 2);

  return (
    <footer className="min-w-0 border-t border-border bg-sidebar px-5 py-4 lg:grid lg:grid-cols-[356px_minmax(0,1fr)] lg:gap-7 lg:px-7">
      {/* 左段：正在接力转存 */}
      <div className="mb-5 flex flex-col justify-between lg:mb-0">
        <div className="mb-2.5 flex items-center justify-between text-xs">
          <span className="font-semibold tracking-[0.02em] text-foreground">
            正在接力转存 · <span className="font-mono text-info-ink tabular-nums">{activeCount}</span>
          </span>
          <Link to="/tasks?group=active" className="text-faint hover:text-primary-ink">
            全部任务 →
          </Link>
        </div>

        {shownActive.length > 0 ? (
          <div className="space-y-2.5">
            {shownActive.map((task) => {
              const ep = episodeLabel(task.season, task.episodes, task.episode_pairs);
              const stepIdx = STAGE_INDEX[task.state] ?? 1;
              const stateLabel = STATE_META[task.state]?.label ?? task.state;
              const isJustQueued = task.task_id === recentlyQueuedId;
              return (
                <button
                  key={task.task_id}
                  type="button"
                  onClick={() => onOpenTask(task.task_id)}
                  className={
                    isJustQueued
                      ? 'animate-reel-dock group -mx-2 block w-[calc(100%+1rem)] rounded-md px-2 py-1 text-left outline-none'
                      : 'group -mx-2 block w-[calc(100%+1rem)] rounded-md px-2 py-1 text-left transition-colors hover:bg-accent/55 outline-none'
                  }
                >
                  <div className="flex items-baseline justify-between gap-2 text-[13px]">
                    <span className="min-w-0 truncate font-medium text-foreground group-hover:text-primary-ink">
                      {task.title || '识别中…'}{ep ? ` · ${ep}` : ''}
                    </span>
                    <span className="shrink-0 font-mono text-xs text-info-ink">
                      {stateLabel}
                    </span>
                  </div>
                  <div className="mt-1.5 grid grid-cols-4 gap-1" aria-label={`当前阶段：${stateLabel}`}>
                    {STAGE_STEPS.map((name, idx) => (
                      <span
                        key={name}
                        title={name}
                        className={
                          idx < stepIdx
                            ? 'h-1 rounded-[1px] bg-info'
                            : idx === stepIdx
                              ? 'h-1 rounded-[1px] bg-info-ink'
                              : 'h-1 rounded-[1px] bg-muted'
                        }
                      />
                    ))}
                  </div>
                  <div className="mt-1 truncate font-mono text-[11.5px] text-faint">
                    {task.save_dir_alias ? `目录：${task.save_dir_alias}` : (task.source || '等待 115 回执')}
                  </div>
                </button>
              );
            })}
          </div>
        ) : (
          <div className="flex items-center gap-3 rounded-md bg-card/75 px-3.5 py-3 text-xs text-muted-foreground">
            <CheckCircle2 className="size-4 shrink-0 text-success-ink" />
            <div className="min-w-0">
              <div className="font-medium text-foreground">接力通道空闲</div>
              <div className="mt-0.5 truncate text-faint">
                24 小时已入库 {dashboard?.recent?.done_24h ?? 0} 部 · 收到 {dashboard?.recent?.received_24h ?? 0} 条消息
              </div>
            </div>
          </div>
        )}
      </div>

      {/* 右段：35mm 连续胶片入库轨 */}
      <div className="min-w-0">
        <div className="mb-2.5 flex items-center justify-between text-xs">
          <span className="font-semibold tracking-[0.02em] text-foreground">
            最近入库胶片轨 · <span className="font-mono text-faint tabular-nums">累计 {totalDone}</span>
          </span>
          <Link to="/library" className="inline-flex items-center gap-1 text-faint hover:text-primary-ink">
            查看完整媒体库<ArrowRight className="size-3" />
          </Link>
        </div>

        {recent.length > 0 ? (
          <div className="grid grid-cols-2 gap-px overflow-hidden rounded-md border border-border/85 bg-border/65 sm:grid-cols-3 lg:grid-cols-5">
            {recent.slice(0, 5).map((item) => {
              const code = compactReelCode(item);
              return (
                <button
                  key={item.task_id}
                  type="button"
                  onClick={() => onOpenTask(item.task_id)}
                  className="press group flex min-w-0 items-center gap-2.5 bg-card/90 p-2 text-left transition-colors hover:bg-accent"
                >
                  <MediaCover
                    title={item.title}
                    posterPath={item.poster_path}
                    mediaType={item.media_type}
                    quality="w185"
                    className="w-10 shrink-0 rounded-sm"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-[13px] font-semibold text-foreground group-hover:text-primary-ink">
                      {item.title || '未命名作品'}
                    </div>
                    <div className="mt-0.5 truncate font-mono text-[11.5px] text-primary-ink tabular-nums">
                      {code}
                    </div>
                    <div className="mt-0.5 flex items-center justify-between gap-1 font-mono text-[11px] text-faint tabular-nums">
                      <span className="truncate">{item.size || '—'}</span>
                      <span className="shrink-0 font-sans">{relativeTime(item.updated_at)}</span>
                    </div>
                  </div>
                </button>
              );
            })}
          </div>
        ) : (
          <div className="rounded-md bg-card/60 px-4 py-5 text-xs text-muted-foreground">
            还没有入库的影视资源，批准一条待审资源后就会出现在这条胶片轨上。
          </div>
        )}
      </div>
    </footer>
  );
}
