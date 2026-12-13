import { Clapperboard, Tv } from 'lucide-react';
import { useState } from 'react';
import { hueOf, posterUrl } from '@/lib/format';
import { cn } from '@/lib/utils';

interface MediaCoverProps {
  title?: string | null;
  posterPath?: string | null;
  mediaType?: string | null;
  className?: string;
  /** 外层已渲染左上角类型角标时隐藏文字封面内置图标，避免重叠。 */
  hideIcon?: boolean;
  /** 外层海报卡下方已展示片名时，仅显示大号首字印章避免上下双倍重复。 */
  monogramOnly?: boolean;
  /** 海报尺寸：小缩略图用 w185，卡片用 w342。 */
  quality?: 'w185' | 'w342' | 'w500';
}

/** 2:3 海报；没有 TMDB 海报或加载失败时，用片名生成配色稳定的文字封面。 */
export function MediaCover({ title, posterPath, mediaType, className, hideIcon = false, monogramOnly = false, quality = 'w342' }: MediaCoverProps) {
  const [failed, setFailed] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const url = failed ? null : posterUrl(posterPath, quality);
  const name = (title || '未识别').trim();
  const hue = hueOf(name);
  const Icon = mediaType === 'movie' ? Clapperboard : Tv;
  return (
    <div className={cn('relative aspect-[2/3] w-full overflow-hidden rounded-lg bg-muted ring-1 ring-black/5 dark:ring-white/10', className)}>
      {url ? (
        <>
          {loaded ? null : <div aria-hidden className="shimmer absolute inset-0" />}
          <img src={url} alt={name} loading="lazy" onLoad={() => setLoaded(true)} onError={() => setFailed(true)}
            className={cn('size-full object-cover transition-opacity duration-500 ease-(--ease-out-strong)', loaded ? 'opacity-100' : 'opacity-0')} />
        </>
      ) : (
        <div
          aria-label={name}
          role="img"
          className={cn('@container flex size-full flex-col p-[9%] text-white', monogramOnly ? 'items-center justify-center' : hideIcon ? 'justify-end' : 'justify-between')}
          style={{ background: `linear-gradient(150deg, hsl(${hue} 42% 42%), hsl(${(hue + 40) % 360} 46% 24%))` }}
        >
          {monogramOnly ? (
            <span className="font-serif text-[38cqw] font-bold leading-none tracking-tight text-white/88 drop-shadow-sm">
              {Array.from(name)[0]}
            </span>
          ) : (
            <>
              {/* 窄缩略图只显示首字，较大的封面显示图标与完整片名 */}
              {hideIcon ? null : <Icon className="hidden size-[16cqw] opacity-70 @[4.5rem]:block" />}
              <div className="hidden @[4.5rem]:block">
                <span className="line-clamp-3 text-[13cqw] font-semibold leading-tight drop-shadow-sm">{name}</span>
              </div>
              <span className="m-auto text-[52cqw] font-semibold leading-none drop-shadow-sm @[4.5rem]:hidden">
                {Array.from(name)[0]}
              </span>
            </>
          )}
        </div>
      )}
    </div>
  );
}
