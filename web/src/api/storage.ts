// 115 网盘：只读浏览目录，以及扫码登录 / 文件管理授权两种凭证
import { apiUrl, del, get, post, put, query } from './request';

export interface IDirItem {
  id: string;
  name: string;
}

export interface IDirListing {
  items: IDirItem[];
  /** 从根目录到当前目录的路径，含根目录本身（id 为 0）。 */
  path: IDirItem[];
  next_offset: number | null;
  via: string;
}

export interface IAuth115Side {
  state: 'unknown' | 'active' | 'expired' | 'error';
  configured: boolean;
  source?: 'file' | 'none';
  error?: string;
  checked_at?: number | null;
  has_access_token?: boolean;
  has_refresh_token?: boolean;
  app_id?: number | null;
  updated_at?: number;
}

interface IAuth115Traffic {
  cooling_down: boolean;
  cooldown_until?: number | null;
  cooldown_remaining?: number;
  cooldown_reason?: string;
  open_qps?: number;
  cookie_qps?: number;
  share_qps?: number;
}

export interface IAuth115Status {
  cookie: IAuth115Side;
  oauth: IAuth115Side;
  traffic?: IAuth115Traffic;
  ready: boolean;
  writes_via: 'oauth' | 'cookie' | 'none';
}

export interface IQrStart { uid: string; qrcode_url: string; app_id?: number; app?: string; expires_at: number }
export interface IQrStatus { status: number; message: string; authenticated: boolean; state?: string }

/** 两种扫码：cookie 是扫码登录（接收分享），oauth 是文件管理授权（改名整理）。 */
export type QrMode = 'cookie' | 'oauth';

const qrBase = (mode: QrMode) => (mode === 'cookie' ? 'auth115/cookie/qr' : 'auth115/oauth/qr');

export const storageApi = {
  // 列目录/探活/写 Cookie 可能触发 115 串行请求，给 60s；扫码状态是 ~30s 长轮询（后端读超时 45s），给 65s。
  dirs: (cid: string, offset = 0) => get<IDirListing>(`storage/dirs${query({ cid, offset })}`, 60_000),
  auth115Status: () => get<IAuth115Status>('auth115/status'),
  auth115Ping: () => post<{ cookie: string; oauth: string; status: IAuth115Status }>('auth115/ping', undefined, 60_000),
  auth115SetCookie: (cookies: string) => put<{ ok: boolean; state: string }>('auth115/cookie', { cookies }, 60_000),
  qrStart: (mode: QrMode) => post<IQrStart>(qrBase(mode), undefined, 40_000),
  qrStatus: (mode: QrMode, uid: string) => get<IQrStatus>(`${qrBase(mode)}${query({ uid })}`, 65_000),
  qrImageUrl: (mode: QrMode, uid: string) => apiUrl(`${qrBase(mode)}/image${query({ uid })}`),
  auth115ClearOauth: () => del<{ ok: boolean }>('auth115/oauth'),
};
