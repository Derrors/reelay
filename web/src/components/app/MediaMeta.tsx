import { episodeLabel, mediaTypeLabel } from '@/lib/format';
import { cn } from '@/lib/utils';

interface MediaMetaProps {
  mediaType?: string | null;
  season?: number | null;
  episodes?: number[] | null;
  /** 跨多季合集的（季, 集），有值时显示「S01–S03 · 30 集」。 */
  pairs?: number[][] | null;
  resolution?: string | null;
  size?: string | null;
  showType?: boolean;
  className?: string;
}

/** 媒体信息行：类型 · 季集 · 清晰度 · 大小，缺失的项自动省略。 */
export function MediaMeta({ mediaType, season, episodes, pairs, resolution, size, showType = true, className }: MediaMetaProps) {
  const parts = [
    showType && mediaType ? mediaTypeLabel(mediaType) : '',
    mediaType === 'movie' ? '' : episodeLabel(season, episodes, pairs),
    resolution ?? '',
    size ?? '',
  ].filter(Boolean);
  if (!parts.length) return null;
  return (
    <div className={cn('overflow-hidden text-xs text-muted-foreground', className)}>
      {/* 负边距裁切行首分隔点：换行后既不会在行尾悬点，也不会在行首露点 */}
      <div className="-ml-3.5 flex flex-wrap items-center gap-y-0.5">
        {parts.map((part, i) => (
          <span key={i} className="inline-flex items-center">
            <span aria-hidden className="w-3.5 text-center text-muted-foreground/45">·</span>
            <span className={cn(i === 0 && showType ? 'text-foreground/75' : '', 'tabular-nums')}>{part}</span>
          </span>
        ))}
      </div>
    </div>
  );
}
