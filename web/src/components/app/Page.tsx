import type { ReactNode } from 'react';
import { cn } from '@/lib/utils';

interface PageProps {
  title: string;
  description?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}

/** 统一的页面外壳：固定最大宽度、单行紧凑页头与边距；底部留白避开移动端标签栏。 */
export function Page({ title, description, actions, children, className }: PageProps) {
  return (
    <div className={cn('mx-auto w-full max-w-[1360px] animate-rise px-4 pb-[calc(7rem+env(safe-area-inset-bottom))] pt-5 sm:px-6 lg:px-8 lg:pb-12 lg:pt-7', className)}>
      <header className="mb-5 flex flex-col gap-3 border-b border-border/80 pb-4 sm:flex-row sm:items-end sm:justify-between">
        <div className="min-w-0">
          <h1 className="font-serif text-[22px] font-bold tracking-[0.01em] text-foreground sm:text-2xl">{title}</h1>
          {description ? <p className="mt-1 max-w-2xl text-[13px] leading-5 text-muted-foreground">{description}</p> : null}
        </div>
        {actions ? <div className="flex shrink-0 flex-wrap items-center gap-2">{actions}</div> : null}
      </header>
      {children}
    </div>
  );
}
