import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { InboxBatchBar } from '@/pages/InboxPage/InboxPage';

const noop = () => undefined;

const baseProps = {
  allSelected: true,
  chosenCount: 3,
  totalCount: 3,
  working: false,
  dirs: ['电影', '剧集'],
  batchDir: '',
  canReparse: true,
  reparseCount: 3,
  hasAdvice: true,
  onToggleAll: noop,
  onBatchDirChange: noop,
  onReparse: noop,
  onFollowAdvice: noop,
  onReject: noop,
  onApprove: noop,
};

describe('InboxBatchBar', () => {
  it('选中可重新识别的条目时渲染并启用「重新识别」按钮', () => {
    const html = renderToStaticMarkup(<InboxBatchBar {...baseProps} />);
    expect(html).toContain('重新识别');
    expect(html).toMatch(/<button(?![^>]*\sdisabled=)[^>]*>.*?重新识别<\/span><\/button>/);
    expect(html).toContain('按建议');
    expect(html).toContain('忽略');
    expect(html).toContain('转存');
  });

  it('未选中可重新识别条目或正在执行时禁用「重新识别」按钮', () => {
    const none = renderToStaticMarkup(<InboxBatchBar {...baseProps} chosenCount={0} reparseCount={0} allSelected={false} />);
    expect(none).toMatch(/<button[^>]*\sdisabled=""[^>]*>.*?重新识别<\/span><\/button>/);

    const busy = renderToStaticMarkup(<InboxBatchBar {...baseProps} working />);
    expect(busy).toMatch(/<button[^>]*\sdisabled=""[^>]*>.*?重新识别<\/span><\/button>/);

    const notAllowed = renderToStaticMarkup(<InboxBatchBar {...baseProps} reparseCount={0} />);
    expect(notAllowed).toMatch(/<button[^>]*\sdisabled=""[^>]*>.*?重新识别<\/span><\/button>/);
    expect(notAllowed).toMatch(/<button(?![^>]*\sdisabled=)[^>]*>.*?转存/);
  });

  it('服务端未开放重新识别操作时不显示按钮', () => {
    const html = renderToStaticMarkup(<InboxBatchBar {...baseProps} canReparse={false} reparseCount={0} />);
    expect(html).not.toContain('重新识别');
  });
});
