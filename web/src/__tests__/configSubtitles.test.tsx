import { renderToStaticMarkup } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { BasicTab } from '@/pages/ConfigPage/BasicTab';
import { SourcesTab } from '@/pages/ConfigPage/SourcesTab';

const noop = () => undefined;

describe('管理台设置页「伴随外挂字幕」控件渲染', () => {
  it('BasicTab 默认处理方式面板渲染「伴随外挂字幕」开关并反映默认与关闭态', () => {
    const baseProps = {
      catalog: null,
      update: noop,
      setField: noop,
      dirNames: { '0': '根目录' },
      rememberDir: noop,
      dirty: false,
      applySections: async () => true,
    };

    const htmlDefault = renderToStaticMarkup(
      <MemoryRouter>
        <BasicTab
          {...baseProps}
          config={{
            save_dirs: { 默认: '0' },
            defaults: { approval_mode: 'manual', save_to: '默认', include_subtitles: true },
            forward: { enabled: false },
            sources: [],
          }}
        />
      </MemoryRouter>,
    );
    expect(htmlDefault).toContain('伴随外挂字幕');
    expect(htmlDefault).toContain('Jellyfin / Emby');

    const htmlOff = renderToStaticMarkup(
      <MemoryRouter>
        <BasicTab
          {...baseProps}
          config={{
            save_dirs: { 默认: '0' },
            defaults: { approval_mode: 'manual', save_to: '默认', include_subtitles: false },
            forward: { enabled: false },
            sources: [],
          }}
        />
      </MemoryRouter>,
    );
    expect(htmlOff).toContain('伴随外挂字幕');
    expect(htmlOff).toContain('仅转存与整理正片视频');
  });

  it('SourcesTab 将 source.include_subtitles 计入高级设置 overrides 并在未覆盖时展示摘要', () => {
    const htmlInherited = renderToStaticMarkup(
      <MemoryRouter>
        <SourcesTab
          catalog={null}
          update={noop}
          config={{
            save_dirs: { 默认: '0' },
            defaults: { approval_mode: 'manual', save_to: '默认', parser: 'llm', decision: 'subscription', include_subtitles: true },
            sources: [{ bot: '@resource_bot', save_to: '默认' }],
          }}
        />
      </MemoryRouter>,
    );
    expect(htmlInherited).toContain('伴随外挂字幕、关键词过滤、收藏偏好');

    const htmlOverridden = renderToStaticMarkup(
      <MemoryRouter>
        <SourcesTab
          catalog={null}
          update={noop}
          config={{
            save_dirs: { 默认: '0' },
            defaults: { approval_mode: 'manual', save_to: '默认', parser: 'llm', decision: 'subscription', include_subtitles: true },
            sources: [{ bot: '@resource_bot', save_to: '默认', include_subtitles: false }],
          }}
        />
      </MemoryRouter>,
    );
    expect(htmlOverridden).toContain('已单独设置 1 项');
  });
});
