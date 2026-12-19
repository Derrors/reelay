import { describe, expect, it } from 'vitest';
import { parseReleaseNoteLines } from '@/api/update';
import { actionBody, buildParsedPatch, isParsedDirty, parseEpisodes } from '@/lib/taskActions';
import type { IParsedResource } from '@/lib/types';

const sampleTv: IParsedResource = {
  title: '山海长歌',
  media_type: 'tv',
  year: 2026,
  season: 1,
  episodes: [5, 6],
  resolution: '4K',
  size: '9.45 GB',
  reason: 'TMDB 匹配',
};

describe('任务详情识别结果编辑与脏状态', () => {
  it('解析逗号、中文逗号与空格分隔的集号并去重过滤非法值', () => {
    expect(parseEpisodes('1, 2，3 2 0 -1 abc')).toEqual([1, 2, 3]);
    expect(parseEpisodes('')).toEqual([]);
  });

  it('未修改任何字段时不是脏状态，修改单个字段后变为脏状态', () => {
    expect(isParsedDirty(sampleTv, '5, 6', sampleTv)).toBe(false);
    expect(isParsedDirty({ ...sampleTv, title: '山海长歌（修订）' }, '5, 6', sampleTv)).toBe(true);
    expect(isParsedDirty(sampleTv, '5, 6, 7', sampleTv)).toBe(true);
  });

  it('解析失败导致 parsed 为 null 时，手动输入任意字段即可触发脏状态并保存', () => {
    expect(isParsedDirty({}, '', null)).toBe(false);
    expect(isParsedDirty({ title: '手工补全片名' }, '', null)).toBe(true);
    expect(isParsedDirty({ media_type: 'movie' }, '', null)).toBe(true);
    expect(isParsedDirty({}, '1, 2', null)).toBe(true);
    expect(isParsedDirty({ season: 0 }, '', null)).toBe(true);
  });

  it('切换为电影时清空季号与集号，且保留第 0 季特别篇', () => {
    expect(buildParsedPatch({ ...sampleTv, media_type: 'movie' }, '5, 6')).toEqual({
      title: '山海长歌',
      media_type: 'movie',
      year: 2026,
      season: null,
      episodes: [],
      resolution: '4K',
      reason: 'TMDB 匹配',
    });
    expect(buildParsedPatch({ ...sampleTv, season: 0 }, '1')).toMatchObject({ season: 0, episodes: [1] });
    expect(isParsedDirty({ ...sampleTv, media_type: 'movie' }, '5, 6', sampleTv)).toBe(true);
  });

  it('后端已判为电影但带有误提取的季/集号时，未编辑不误判为脏状态', () => {
    const dirtyMovie: IParsedResource = { ...sampleTv, media_type: 'movie', season: 1, episodes: [1] };
    expect(isParsedDirty(dirtyMovie, '1', dirtyMovie)).toBe(false);
    expect(isParsedDirty({ ...dirtyMovie, title: '新片名' }, '1', dirtyMovie)).toBe(true);
  });
});

describe('版本更新说明行整理', () => {
  it('跳过与面板标题重复的首行版本号/更新说明标题', () => {
    expect(parseReleaseNoteLines('# v1.5.11 更新说明\n\n- 修复待审批溢出\n- 优化深色模式')).toEqual([
      '- 修复待审批溢出',
      '- 优化深色模式',
    ]);
    expect(parseReleaseNoteLines('## Reelay 1.5.11\n- 新增功能')).toEqual(['- 新增功能']);
  });

  it('保留非重复子标题与单行内容', () => {
    expect(parseReleaseNoteLines('### 破坏性变更\n- 配置项重命名')).toEqual(['### 破坏性变更', '- 配置项重命名']);
    expect(parseReleaseNoteLines('# v1.5.11 更新说明')).toEqual(['# v1.5.11 更新说明']);
  });
});

describe('审批请求载荷（含画质不符独立二次确认）', () => {
  it('普通批准不携带 confirm_mismatch，二次确认携带独立标记与审批轮次', () => {
    expect(actionBody('approve', { dir: '电影' })).toEqual({ save_dir_alias: '电影' });
    expect(actionBody('approve', { confirmMismatch: true, approvalRound: 2 })).toEqual({
      save_dir_alias: null,
      confirm_mismatch: true,
      approval_round: 2,
    });
  });
});
