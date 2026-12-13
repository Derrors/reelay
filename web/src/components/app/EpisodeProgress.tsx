import { cn } from '@/lib/utils';

const NUMBERED_UP_TO = 24;
const CELLS_UP_TO = 60;

/** 一季的 35mm 集数收录连续轨：
 *  已入库（胶片青）、缺集（安全灯红）、已播未收（中灰）、未播（暗底）。
 *  24 集及以内画带编号的 35mm 帧格，25–60 集画紧密胶片小格，更多时画比例轨。 */
export function EpisodeProgress({ have, missing, total, aired, className }: {
  have: number[]; missing: number[]; total: number | null; aired: number | null; className?: string;
}) {
  const haveSet = new Set(have);
  const missingSet = new Set(missing);
  const count = Math.max(total ?? 0, aired ?? 0, ...have, ...missing);
  if (!count) return null;

  const stateOf = (ep: number) => (
    haveSet.has(ep) ? 'have'
      : missingSet.has(ep) ? 'missing'
        : aired !== null && ep <= aired ? 'aired' : 'future'
  );
  const labelOf = { have: '已入库', missing: '缺集', aired: '已播', future: '未播' } as const;

  if (count <= NUMBERED_UP_TO) {
    const cellStyle = {
      have: 'bg-success/22 font-medium text-success-ink',
      missing: 'bg-destructive/26 font-semibold text-destructive-ink',
      aired: 'bg-hover-2 text-muted-foreground',
      future: 'bg-muted/80 text-faint',
    };
    return (
      <div
        className={cn('grid gap-1', className)}
        style={{ gridTemplateColumns: `repeat(${Math.min(count, 12)}, minmax(0, 1fr))` }}
        role="img"
        aria-label={`已入库 ${have.length} 集${missing.length ? `，缺 ${missing.length} 集` : ''}，共 ${count} 集`}
      >
        {Array.from({ length: count }, (_, i) => i + 1).map((ep) => {
          const st = stateOf(ep);
          return (
            <span
              key={ep}
              title={`第 ${ep} 集 · ${labelOf[st]}`}
              className={cn('grid h-[22px] place-items-center rounded-sm font-mono text-[11px] tabular-nums transition-colors', cellStyle[st])}
            >
              {String(ep).padStart(2, '0')}
            </span>
          );
        })}
      </div>
    );
  }

  if (count <= CELLS_UP_TO) {
    const barStyle = { have: 'bg-success', missing: 'bg-destructive', aired: 'bg-hover-2', future: 'bg-muted' };
    return (
      <div
        className={cn('flex gap-[2px]', className)}
        role="img"
        aria-label={`已入库 ${have.length} 集${missing.length ? `，缺 ${missing.length} 集` : ''}，共 ${count} 集`}
      >
        {Array.from({ length: count }, (_, i) => i + 1).map((ep) => {
          const st = stateOf(ep);
          return (
            <span
              key={ep}
              title={`第 ${ep} 集 · ${labelOf[st]}`}
              className={cn('h-2 min-w-0 flex-1 rounded-[1px] transition-colors', barStyle[st])}
            />
          );
        })}
      </div>
    );
  }

  const pct = (n: number) => `${Math.min(100, (n / count) * 100)}%`;
  return (
    <div
      className={cn('flex h-2 overflow-hidden rounded-sm bg-muted', className)}
      role="img"
      aria-label={`已入库 ${have.length} / ${count} 集`}
    >
      <span className="bg-success" style={{ width: pct(have.length) }} />
      <span className="bg-destructive" style={{ width: pct(missing.length) }} />
    </div>
  );
}
