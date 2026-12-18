import { cloneElement, Fragment, isValidElement, useId, type ReactElement, type ReactNode } from 'react';
import { cn } from '@/lib/utils';

/** 表单项：标签在上（13px 中粗），说明在下（12px 弱化）；extra 放在标签行右侧（如计数、状态）。 */
export function Field({ label, hint, extra, children, className }: {
  label: ReactNode; hint?: ReactNode; extra?: ReactNode; children: ReactNode; className?: string;
}) {
  const hintId = useId();
  // 把说明 id 挂到唯一控件上，读屏会在朗读标签后补充说明；合并控件已有的 aria-describedby。
  let control = children;
  // Fragment 不能接收 aria-* 透传，跳过以免 React 对 Fragment 传未知 prop 报警。
  if (hint && isValidElement(children) && children.type !== Fragment) {
    const existing = (children.props as { 'aria-describedby'?: string } | null)?.['aria-describedby'];
    control = cloneElement(children as ReactElement<{ 'aria-describedby'?: string }>, {
      'aria-describedby': [existing, hintId].filter(Boolean).join(' '),
    });
  }
  return (
    <div className={cn('min-w-0 space-y-1.5', className)}>
      <label className="block space-y-1.5">
        <span className="flex min-h-5 items-center justify-between gap-2 text-[13px] font-medium leading-5 text-foreground">
          {label}
          {extra ? <span className="font-normal">{extra}</span> : null}
        </span>
        {control}
      </label>
      {hint ? <p id={hintId} className="text-xs leading-5 text-muted-foreground">{hint}</p> : null}
    </div>
  );
}
