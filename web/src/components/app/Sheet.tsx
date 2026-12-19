import * as DialogPrimitive from '@radix-ui/react-dialog';
import { X } from 'lucide-react';
import type { ReactNode } from 'react';
import { Backdrop } from '@/components/app/Backdrop';
import { cn } from '@/lib/utils';

interface SheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  description?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
  side?: 'right' | 'left';
  className?: string;
  /** TMDB 剧照：从抽屉最顶上铺下来，标题压在上面，向下渐隐。 */
  backdrop?: string | null;
}

/** 侧边抽屉：详情、移动端导航等需要保留上下文的场景使用；实底不透字确保暗房与冲印室双主题清晰可读。 */
export function Sheet({ open, onOpenChange, title, description, children, footer, side = 'right', className, backdrop }: SheetProps) {
  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/45 backdrop-blur-[2px] data-[state=open]:animate-in data-[state=open]:fade-in-0 data-[state=closed]:animate-out data-[state=closed]:fade-out-0 dark:bg-black/65" />
        <DialogPrimitive.Content
          // 打开时聚焦抽屉本身而不是关闭按钮：屏幕阅读器照常进入，关闭按钮不会一打开就亮着焦点框
          onOpenAutoFocus={(e) => { e.preventDefault(); (e.currentTarget as HTMLElement).focus({ preventScroll: true }); }}
          // 点击或聚焦浮在抽屉之上的 toast（如「一并转存 N 条」）时，不把这次交互当成点在遮罩外关闭抽屉
          onInteractOutside={(e) => {
            const target = e.target instanceof Element ? e.target : null;
            if (target?.closest('[data-sonner-toaster]')) e.preventDefault();
          }}
          className={cn(
            'fixed inset-y-0 z-50 flex w-full flex-col bg-popover text-popover-foreground shadow-overlay outline-none duration-300 data-[state=open]:ease-(--ease-out-strong)',
            'data-[state=open]:animate-in data-[state=closed]:animate-out',
            side === 'right'
              ? 'right-0 border-l border-line-strong data-[state=open]:slide-in-from-right data-[state=closed]:slide-out-to-right sm:max-w-xl'
              : 'left-0 border-r border-line-strong data-[state=open]:slide-in-from-left data-[state=closed]:slide-out-to-left sm:max-w-xs',
            className,
          )}
        >
          {backdrop ? <Backdrop path={backdrop} veil className="h-72" /> : null}
          <div className={cn('relative flex items-start justify-between gap-4 px-5 pb-4 pt-[max(1rem,env(safe-area-inset-top))]',
            !backdrop && 'border-b border-border')}>
            <div className="min-w-0">
              <DialogPrimitive.Title className="truncate font-serif text-lg font-bold leading-6 tracking-[0.01em] text-foreground">
                {title}
              </DialogPrimitive.Title>
              {description ? (
                <DialogPrimitive.Description className="mt-0.5 truncate font-mono text-xs text-faint">
                  {description}
                </DialogPrimitive.Description>
              ) : <DialogPrimitive.Description className="sr-only">详情</DialogPrimitive.Description>}
            </div>
            <DialogPrimitive.Close className={cn('press -mr-1 grid size-9 shrink-0 place-items-center rounded-md text-muted-foreground hover:bg-accent hover:text-foreground sm:size-8',
              backdrop && 'bg-background/70 backdrop-blur-sm')}>
              <X className="size-4" />
              <span className="sr-only">关闭</span>
            </DialogPrimitive.Close>
          </div>
          <div className={cn('relative min-h-0 flex-1 overflow-y-auto px-5 pt-5', footer ? 'pb-5' : 'pb-[calc(1.25rem+env(safe-area-inset-bottom))]')}>
            {children}
          </div>
          {footer ? (
            <div className="relative border-t border-border bg-sidebar px-5 pb-[calc(0.875rem+env(safe-area-inset-bottom))] pt-3.5">
              {footer}
            </div>
          ) : null}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
