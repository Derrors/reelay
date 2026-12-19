import { appUrl } from '@/api/request';
import { cn } from '@/lib/utils';

/** 与站点图标共用图形，支持部署到子路径。 */
export function BrandMark({ className }: { className?: string }) {
  return (
    <img
      src={appUrl('icon.svg')}
      alt=""
      aria-hidden="true"
      className={cn('shrink-0 rounded-md shadow-xs', className)}
    />
  );
}
