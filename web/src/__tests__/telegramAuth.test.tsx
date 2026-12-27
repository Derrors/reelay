import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { formatTelegramAccount, type ITelegramAuthStatus } from '@/api/telegram';
import { TelegramAuthSummary } from '@/components/TelegramAuthCard';

const noop = () => undefined;

const makeStatus = (patch: Partial<ITelegramAuthStatus> = {}): ITelegramAuthStatus => ({
  api_configured: true,
  session_exists: false,
  owner_id: '',
  account: null,
  listener: { configured: true, status: 'not_logged_in' },
  control_bot: { configured: false, status: 'not_configured' },
  ...patch,
});

describe('TelegramAuthSummary & formatTelegramAccount', () => {
  it('按用户名、展示名与数字 ID 格式化账号标识', () => {
    expect(formatTelegramAccount({ id: '42', username: 'alice', name: 'Alice' })).toBe('@alice（ID 42）');
    expect(formatTelegramAccount({ id: '42', username: '', name: 'Alice' })).toBe('Alice（ID 42）');
    expect(formatTelegramAccount({ id: '42', username: '', name: '42' })).toBe('ID 42');
    expect(formatTelegramAccount(null)).toBe('');
  });

  it('未配置 API ID / Hash 时禁用扫码和手机号登录按钮并隐藏清除会话', () => {
    const html = renderToStaticMarkup(
      <TelegramAuthSummary
        status={makeStatus({ api_configured: false, listener: { configured: false, status: 'not_configured' } })}
        busy={false}
        activeMode={null}
        onStartQr={noop}
        onOpenPhone={noop}
        onLogout={noop}
      />,
    );
    expect(html).toContain('填写并保存 API ID 与 API Hash');
    expect(html).toMatch(/<button[^>]*\sdisabled=""[^>]*>.*?扫码登录<\/button>/);
    expect(html).toMatch(/<button[^>]*\sdisabled=""[^>]*>.*?手机号登录<\/button>/);
    expect(html).not.toContain('清除会话');
  });

  it('已配置凭证未登录时启用扫码登录与手机号登录', () => {
    const html = renderToStaticMarkup(
      <TelegramAuthSummary
        status={makeStatus()}
        busy={false}
        activeMode={null}
        onStartQr={noop}
        onOpenPhone={noop}
        onLogout={noop}
      />,
    );
    expect(html).toMatch(/<button(?![^>]*\sdisabled=)[^>]*>.*?扫码登录<\/button>/);
    expect(html).toMatch(/<button(?![^>]*\sdisabled=)[^>]*>.*?手机号登录<\/button>/);
    expect(html).not.toContain('清除会话');
  });

  it('已登录且在线时显示账号标识、重新扫码登录与清除会话按钮', () => {
    const html = renderToStaticMarkup(
      <TelegramAuthSummary
        status={makeStatus({
          session_exists: true,
          account: { id: '9988', username: 'derrors', name: 'Derrors' },
          listener: { configured: true, status: 'connected' },
          control_bot: { configured: true, status: 'connected' },
        })}
        busy={false}
        activeMode={null}
        onStartQr={noop}
        onOpenPhone={noop}
        onLogout={noop}
      />,
    );
    expect(html).toContain('@derrors（ID 9988）');
    expect(html).toContain('重新扫码登录');
    expect(html).toContain('清除会话');
  });

  it('连接异常时直接展示错误原因', () => {
    const html = renderToStaticMarkup(
      <TelegramAuthSummary
        status={makeStatus({
          session_exists: true,
          listener: { configured: true, status: 'error', error: 'Telegram 监听会话已失效' },
          control_bot: { configured: true, status: 'error', error: '控制 Bot 的会话已失效' },
        })}
        busy={false}
        activeMode={null}
        onStartQr={noop}
        onOpenPhone={noop}
        onLogout={noop}
      />,
    );
    expect(html).toContain('Telegram 监听会话已失效');
    expect(html).toContain('控制 Bot 的会话已失效');
  });
});
