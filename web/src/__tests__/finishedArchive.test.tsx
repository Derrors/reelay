import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { FinishedArchiveSection } from '@/pages/SubscriptionsPage/SubscriptionsPage';

describe('FinishedArchiveSection', () => {
  it('默认折叠，不渲染已完结影视列表且显示数量', () => {
    const html = renderToStaticMarkup(
      <FinishedArchiveSection count={4}>
        <div>尚公主</div>
      </FinishedArchiveSection>,
    );
    expect(html).toContain('已完结归档');
    expect(html).toContain('4 部');
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain('尚公主');
    expect(html).not.toContain('rotate-180');
  });

  it('展开时渲染子内容并旋转箭头', () => {
    const html = renderToStaticMarkup(
      <FinishedArchiveSection count={4} defaultOpen>
        <div>尚公主</div>
      </FinishedArchiveSection>,
    );
    expect(html).toContain('aria-expanded="true"');
    expect(html).toContain('尚公主');
    expect(html).toContain('rotate-180');
  });
});
