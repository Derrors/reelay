// Telegram 个人账号网页登录（扫码 / 手机号验证码 / 两步验证）与连接状态
import { apiUrl, del, get, post, query } from './request';

export interface ITelegramAccount {
  id: string;
  username: string;
  name: string;
}

export function formatTelegramAccount(account: ITelegramAccount | null | undefined): string {
  if (!account) return '';
  if (account.username) return `@${account.username}（ID ${account.id}）`;
  return account.name && account.name !== account.id ? `${account.name}（ID ${account.id}）` : `ID ${account.id}`;
}

export interface ITelegramSideStatus {
  configured: boolean;
  label?: string;
  status: string;
  error?: string;
  observed_at?: number;
}

export interface ITelegramAuthStatus {
  api_configured: boolean;
  session_exists: boolean;
  owner_id: string;
  account: ITelegramAccount | null;
  listener: ITelegramSideStatus;
  control_bot: ITelegramSideStatus;
}

export type TelegramFlowStatus = 'waiting' | 'need_code' | 'need_password' | 'done' | 'expired' | 'error';

export interface ITelegramAuthFlow {
  flow_id: string;
  mode: 'qr' | 'phone';
  status: TelegramFlowStatus;
  message: string;
  error?: string | null;
  qr_version: number;
  account?: ITelegramAccount | null;
  owner_id_filled?: boolean;
  expires_at: number;
}

const TG_TIMEOUT_MS = 65_000;

export const telegramApi = {
  status: () => get<ITelegramAuthStatus>('telegram/auth/status'),
  startQr: () => post<ITelegramAuthFlow>('telegram/auth/qr', undefined, TG_TIMEOUT_MS),
  qrImageUrl: (flowId: string, version: number) => apiUrl(`telegram/auth/qr/image${query({ flow_id: flowId, v: version })}`),
  startPhone: (phone: string) => post<ITelegramAuthFlow>('telegram/auth/phone', { phone }, TG_TIMEOUT_MS),
  submitCode: (flowId: string, code: string) => post<ITelegramAuthFlow>('telegram/auth/code', { flow_id: flowId, code }, TG_TIMEOUT_MS),
  submitPassword: (flowId: string, password: string) =>
    post<ITelegramAuthFlow>('telegram/auth/password', { flow_id: flowId, password }, TG_TIMEOUT_MS),
  flowStatus: (flowId: string) => get<ITelegramAuthFlow>(`telegram/auth/flow/${encodeURIComponent(flowId)}`),
  cancelFlow: (flowId: string) => del<{ ok: boolean }>(`telegram/auth/flow/${encodeURIComponent(flowId)}`),
  logout: () => post<{ ok: boolean }>('telegram/auth/logout'),
};
