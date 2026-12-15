import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { StatusBadge, ToneBadge } from '@/components/app/StatusBadge';
import { STATE_META } from '@/lib/status';

// 组件测试在 node 环境里用 react-dom/server 渲染成 HTML 断言，不依赖 DOM。
describe('StatusBadge', () => {
  it('显示状态的中文文案', () => {
    expect(renderToStaticMarkup(<StatusBadge state="done" />)).toContain(STATE_META.done.label);
  });

  it('只有进行中的状态带呼吸点', () => {
    expect(renderToStaticMarkup(<StatusBadge state="saving" />)).toContain('animate-pulse');
    expect(renderToStaticMarkup(<StatusBadge state="done" />)).not.toContain('animate-pulse');
    expect(renderToStaticMarkup(<StatusBadge state="failed" />)).not.toContain('animate-pulse');
  });

  it('ToneBadge 可以去掉圆点', () => {
    const withDot = renderToStaticMarkup(<ToneBadge tone="info">x</ToneBadge>);
    const noDot = renderToStaticMarkup(<ToneBadge tone="info" dot={false}>x</ToneBadge>);
    expect(withDot.match(/<span/g)).toHaveLength(2);
    expect(noDot.match(/<span/g)).toHaveLength(1);
  });
});
