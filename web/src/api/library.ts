import { get, query } from './request';

/** 媒体库里的一部作品：同一片名的已入库任务汇总。 */
export interface ITitleGroup {
  title: string;
  media_type: string | null;
  year: number | null;
  tmdbid: number | null;
  episodes: number[];
  /** 跨多季时按（季, 集）列出已收录的集；单季为 null。 */
  episode_pairs: number[][] | null;
  tasks: number;
  bytes: number;
  /** 典型清晰度，如 2160p。 */
  resolution: string | null;
  /** 版本标签，如「简体中字」「杜比视界」。 */
  release: string[];
  origin_country: string[];
  genre_ids: number[];
  poster_path: string | null;
  /** TMDB 剧照（详情顶部的横幅）。 */
  backdrop_path: string | null;
  /** TMDB 评分。 */
  rating: number | null;
  overview: string | null;
  save_dir_alias: string | null;
  files: string[];
  updated_at: number;
}

export interface ILibraryResp {
  /** 本次返回的作品（分页时只是一部分）。 */
  groups: ITitleGroup[];
  /** 全部匹配的作品数，不随分页变化。 */
  total_groups: number;
  total_done: number;
  estimated_gb: number;
}

export interface ILibraryParams {
  q?: string;
  mediaType?: string;
  /** recent（最近入库，默认）或 size（体积从大到小）；按片名排序要读全部后在浏览器里做（中文拼音排序）。 */
  sort?: 'recent' | 'size';
  /** 不传则返回全部匹配的作品。 */
  limit?: number;
  offset?: number;
}

export const libraryApi = {
  list: ({ q, mediaType, sort, limit, offset }: ILibraryParams = {}) =>
    get<ILibraryResp>(`library${query({ q, media_type: mediaType, sort, limit, offset })}`),
};
