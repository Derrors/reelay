import { useId } from 'react';
import { cn } from '@/lib/utils';

/** Reelay 官方品牌徽标：青碧胶片盘（Reel）展开为向前接力的箭头（Relay）。
 *  使用 useId 生成独立渐变 ID，避免响应式双端渲染（桌面隐藏节点）导致 SVG url(#id) 失效。 */
export function BrandMark({ className }: { className?: string }) {
  const gradId = useId();
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 128 128"
      aria-hidden="true"
      className={cn('shrink-0 rounded-md shadow-xs', className)}
    >
      <defs>
        <linearGradient id={gradId} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#2FB19E" />
          <stop offset="1" stopColor="#1B6967" />
        </linearGradient>
      </defs>
      <rect width="128" height="128" rx="28" fill={`url(#${gradId})`} />
      <g transform="translate(50 54)">
        <circle cx="0" cy="0" r="28" fill="#ffffff" />
        <circle cx="0" cy="0" r="3.36" fill="#1B6967" />
        <circle cx="0" cy="-15.4" r="5.6" fill="#1B6967" />
        <circle cx="14.65" cy="-4.76" r="5.6" fill="#1B6967" />
        <circle cx="9.05" cy="12.46" r="5.6" fill="#1B6967" />
        <circle cx="-9.05" cy="12.46" r="5.6" fill="#1B6967" />
        <circle cx="-14.65" cy="-4.76" r="5.6" fill="#1B6967" />
      </g>
      <path d="M50 82 H86 Q100 82 100 68 V58" fill="none" stroke="#ffffff" strokeWidth="9" strokeLinecap="round" />
      <path d="M88 64 L100 48 L112 64 Z" fill="#ffffff" stroke="#ffffff" strokeWidth="3" strokeLinejoin="round" />
    </svg>
  );
}
