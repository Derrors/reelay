import type { IUpdateStatus } from '@/lib/types';
import { get, post } from './request';

export const updateApi = {
  /** 结果在服务端缓存 6 小时；带一键升级的进度。 */
  get: () => get<IUpdateStatus>('update'),
  /** 立即联网查询一次。 */
  check: () => post<IUpdateStatus>('update/check'),
  /** 源码部署：升级到最新正式版并重启，后台执行；Docker 部署返回 409。 */
  apply: () => post<IUpdateStatus>('update/apply'),
};

/** 一键升级进行中（含正在重启）。 */
export const isUpgrading = (status?: IUpdateStatus) =>
  status?.upgrade?.state?.status === 'running' || status?.upgrade?.state?.status === 'restarting';

/** 整理 GitHub Release Markdown 更新说明行：去除空行，若首行标题与面板标题重复则跳过。 */
export function parseReleaseNoteLines(text: string): string[] {
  const raw = text.split('\n').map((line) => line.trim()).filter(Boolean);
  return raw.length > 1 && /^#{1,6}\s+.*(?:更新说明|v?\d+\.\d+\.\d+)/i.test(raw[0]) ? raw.slice(1) : raw;
}
