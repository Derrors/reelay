import type { LucideIcon } from 'lucide-react';
import type { ReactNode } from 'react';
import { cn } from '@/lib/utils';

interface PanelProps {
  title?: ReactNode;
  description?: ReactNode;
  icon?: LucideIcon;
  actions?: ReactNode;
  children?: ReactNode;
  className?: string;
  bodyClassName?: string;
}

/** 带标题栏的内容面板；没有标题时只是一张卡片。 */
export function Panel({ title, description, icon: Icon, actions, children, className, bodyClassName }: PanelProps) {
  const hasBody = children !== undefined && children !== null && children !== false;
  return (
    <section className={cn('glass-panel rounded-lg text-card-foreground shadow-card', className)}>
      {title || actions ? (
        <div className={cn('flex justify-between gap-3 px-4 py-3 sm:px-5 sm:py-3.5',
          hasBody && 'border-b border-border/80',
          description ? 'items-start' : 'items-center')}>
          {/* 只有标题时与图标居中对齐；有描述时图标对齐标题行 */}
          <div className={cn('flex min-w-0 gap-2.5', description ? 'items-start' : 'items-center')}>
            {Icon ? (
              <span className={cn('grid size-7 shrink-0 place-items-center rounded-md bg-muted/90 text-muted-foreground', description && 'mt-0.5')}>
                <Icon className="size-4" />
              </span>
            ) : null}
            <div className="min-w-0">
              {title ? <h2 className="text-sm font-semibold leading-6 tracking-[0.01em]">{title}</h2> : null}
              {description ? <p className="mt-0.5 text-xs leading-5 text-muted-foreground">{description}</p> : null}
            </div>
          </div>
          {actions ? <div className="flex shrink-0 items-center gap-2">{actions}</div> : null}
        </div>
      ) : null}
      {hasBody ? <div className={cn('p-4 sm:p-5', bodyClassName)}>{children}</div> : null}
    </section>
  );
}

/** 两列面板：每列各自往下排，矮面板下面不留空；窄屏合成一列，先左后右。
 *  两张以上面板并排时用它，不要用按行对齐的 grid，否则同一行里矮的那张下面会空出一块。 */
export function PanelColumns({ left, right }: { left: ReactNode; right: ReactNode }) {
  return (
    <div className="grid gap-5 xl:grid-cols-2 xl:items-start">
      <div className="grid min-w-0 gap-5">{left}</div>
      <div className="grid min-w-0 gap-5">{right}</div>
    </div>
  );
}
