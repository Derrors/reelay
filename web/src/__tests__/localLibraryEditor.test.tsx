import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import type { ITitleGroup } from '@/api/library';
import { appendLibraryPage, initLibraryPages } from '@/lib/libraryPaging';
import { actionBody } from '@/lib/taskActions';
import { isScanRequestComplete, resolveScanRequestOutcome, scanConfigKey } from '@/plugins/local_library/config';
import { LocalLibraryEditor } from '@/plugins/local_library/LocalLibraryEditor';

const noop = () => undefined;

describe('LocalLibraryEditor (R11, R15, T13 & T19)', () => {
  it('未保存的目录或扫描选项修改会禁用正式扫描按钮，但保留草稿目录检测可用', () => {
    const saved = {
      enabled: true,
      roots: [{ path: '/media/A', type: 'auto' }],
      include_strm: true,
      include_video: true,
    };
    const draft = {
      ...saved,
      roots: [{ path: '/media/B', type: 'auto' }],
    };
    expect(scanConfigKey(draft)).not.toBe(scanConfigKey(saved));

    const html = renderToStaticMarkup(
      <LocalLibraryEditor section={draft} savedSection={saved} setSection={noop} />,
    );
    expect(html).toContain('扫描目录或选项已修改且尚未保存');
    // 立即扫描 与 全量重建 按钮均处于 disabled
    expect(html).toMatch(/<button[^>]*\sdisabled=""[^>]*>.*?立即扫描<\/button>/);
    expect(html).toMatch(/<button[^>]*\sdisabled=""[^>]*>.*?全量重建<\/button>/);
    // 检测按钮仍可对草稿路径 /media/B 使用（无 disabled="" 属性）
    expect(html).toMatch(/<button(?![^>]*\sdisabled=)[^>]*>.*?检测<\/button>/);
  });

  it('草稿与已保存扫描设置一致时允许点击扫描', () => {
    const saved = {
      enabled: true,
      roots: [{ path: '/media/A', type: 'auto' }],
      include_strm: true,
      include_video: true,
    };
    const html = renderToStaticMarkup(
      <LocalLibraryEditor section={saved} savedSection={saved} setSection={noop} />,
    );
    expect(html).not.toContain('扫描目录或选项已修改且尚未保存');
    expect(html).toMatch(/<button(?![^>]*\sdisabled=)[^>]*>.*?立即扫描<\/button>/);
    expect(html).toMatch(/<button(?![^>]*\sdisabled=)[^>]*>.*?全量重建<\/button>/);
  });

  it('单调请求序号在合并请求完成后使所有等待端达到终态', () => {
    expect(isScanRequestComplete(1, { scan_pending: true, handled_seq: 0 })).toBe(false);
    expect(isScanRequestComplete(1, { scan_pending: false, handled_seq: 1 })).toBe(true);
    expect(isScanRequestComplete(1, { scan_pending: true, handled_seq: 2 })).toBe(true);
    expect(isScanRequestComplete(0, { scan_pending: true, handled_seq: 0 })).toBe(false);
    expect(isScanRequestComplete(0, { scan_pending: false, handled_seq: 0 })).toBe(true);
  });

  it('T19: 按请求序号独立解析终态，不会把后继成功误报为前一个失败请求的结果', () => {
    const statusAfterB = {
      scan_pending: false,
      handled_seq: 2,
      error: '',
      stats: { works: 10, tv_shows: 4, movies: 6, duration_ms: 120 },
      recent_results: {
        '1': { seq: 1, status: 'error' as const, error: 'disk io error', stats: null },
        '2': { seq: 2, status: 'done' as const, error: '', stats: { works: 10, tv_shows: 4, movies: 6, duration_ms: 120 } },
      },
    };
    const outcomeA = resolveScanRequestOutcome(1, statusAfterB);
    expect(outcomeA.done).toBe(true);
    expect(outcomeA.status).toBe('error');
    expect(outcomeA.error).toBe('disk io error');

    const outcomeB = resolveScanRequestOutcome(2, statusAfterB);
    expect(outcomeB.done).toBe(true);
    expect(outcomeB.status).toBe('done');
    expect(outcomeB.stats?.works).toBe(10);
  });

  it('F8: 精确终态缺失时绝不拿另一配置的高水位或最新结果补齐，历史过期与被取代均明示终态', () => {
    // 场景 1：配置 A 的 seq=1 仍在 pending，配置 B 的 seq=2 已完成 → 对 seq=1 绝不能判为成功
    const statusPendingA = {
      scan_pending: false,
      handled_seq: 2,
      error: '',
      stats: { works: 8, tv_shows: 3, movies: 5, duration_ms: 90 },
      request_state: 'pending' as const,
      request_result: null,
      recent_results: {
        '2': { seq: 2, config_fp: 'fpB', status: 'done' as const, error: '', stats: { works: 8, tv_shows: 3, movies: 5, duration_ms: 90 } },
      },
    };
    expect(resolveScanRequestOutcome(1, statusPendingA)).toEqual({ done: false });
    // 即使不传 request_state，只要是新协议且 seq=1 不在 recent_results（且历史未满 24 条），也不得拿 B 的结果伪报成功
    expect(resolveScanRequestOutcome(1, {
      scan_pending: false,
      handled_seq: 2,
      request_result: null,
      recent_results: {
        '2': { seq: 2, status: 'done' as const, error: '', stats: { works: 8, tv_shows: 3, movies: 5, duration_ms: 90 } },
      },
    })).toEqual({ done: false });

    // 场景 2：seq=1 因超出 24 条历史被淘汰 → 显式返回 expired，不借最新成功伪报 done
    const statusExpired = resolveScanRequestOutcome(1, {
      scan_pending: false,
      handled_seq: 30,
      error: '',
      stats: { works: 12, tv_shows: 5, movies: 7, duration_ms: 100 },
      request_state: 'expired' as const,
      request_result: null,
      recent_results: {
        '30': { seq: 30, status: 'done' as const, error: '', stats: { works: 12, tv_shows: 5, movies: 7, duration_ms: 100 } },
      },
    });
    expect(statusExpired.done).toBe(true);
    expect(statusExpired.status).toBe('expired');
    expect(statusExpired.stats).toBeNull();

    // 场景 3：配置切换后旧请求 seq=1 被标记 superseded → 显式返回 superseded
    const statusSuperseded = resolveScanRequestOutcome(1, {
      scan_pending: false,
      handled_seq: 2,
      request_state: 'superseded' as const,
      request_result: { seq: 1, config_fp: 'fpA', status: 'superseded' as const, error: '扫描目录或配置已变更，该扫描请求已取消', stats: null },
      recent_results: {},
    });
    expect(statusSuperseded.done).toBe(true);
    expect(statusSuperseded.status).toBe('superseded');
  });

  it('T13: 媒体库分页键按 tmdb_kind 区分同 TMDB ID 的动画电影与动画剧集', () => {
    const makeGroup = (overrides: Partial<ITitleGroup>): ITitleGroup => ({
      title: '作品',
      media_type: 'anime',
      tmdb_kind: 'movie',
      year: 2024,
      tmdbid: 55,
      episodes: [],
      episode_pairs: null,
      tasks: 1,
      bytes: 1024,
      resolution: '2160p',
      release: [],
      origin_country: ['JP'],
      genre_ids: [16],
      poster_path: null,
      backdrop_path: null,
      rating: null,
      overview: null,
      save_dir_alias: null,
      files: [],
      updated_at: 1,
      ...overrides,
    });
    const key = (g: ITitleGroup) =>
      `${g.tmdb_kind ?? g.media_type ?? ''}:${g.tmdbid ?? `${g.title}:${g.year ?? ''}`}`;
    const page1 = initLibraryPages(
      { groups: [makeGroup({ title: '动画电影55', tmdb_kind: 'movie' })], total_groups: 2, total_done: 2, estimated_gb: 1 },
      true,
      1,
    );
    const merged = appendLibraryPage(
      page1,
      { groups: [makeGroup({ title: '动画剧集55', tmdb_kind: 'tv', episodes: [1] })], total_groups: 2, total_done: 2, estimated_gb: 1 },
      key,
      1,
    );
    expect(merged.groups.map((g) => g.title)).toEqual(['动画电影55', '动画剧集55']);
  });

  it('S1: 索引不可用与画质不符的独立二次确认载荷均携带对应标志与审批轮次', () => {
    expect(actionBody('approve', { dir: '默认' })).toEqual({ save_dir_alias: '默认' });
    expect(actionBody('approve', { confirmMismatch: true, approvalRound: 2 })).toEqual({
      save_dir_alias: null,
      confirm_mismatch: true,
      approval_round: 2,
    });
    expect(actionBody('approve', { confirmUnavailable: true, approvalRound: 1, dir: '剧集' })).toEqual({
      save_dir_alias: '剧集',
      confirm_unavailable: true,
      approval_round: 1,
    });
    expect(actionBody('approve', { approvalRound: 3 })).toEqual({
      save_dir_alias: null,
      approval_round: 3,
    });
  });
});
