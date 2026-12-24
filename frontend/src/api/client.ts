import type {
  AckAlertsResponse,
  AdvisoryStateResponse,
  AlertSettings,
  AlertsResponse,
  AuthConfigResponse,
  AuthGoogleResponse,
  DeletePositionResponse,
  DiversificationSuggestions,
  EvalResponse,
  ImportCommitRequest,
  ImportCommitResponse,
  ImportPreviewRequest,
  ImportPreviewResponse,
  LogoutResponse,
  PortfolioAdvice,
  PortfolioResponse,
  PositionMutationResponse,
  ProfileOut,
  PushPublicKeyResponse,
  PushSubscriptionPayload,
  QuotaStatus,
  RegisterRequest,
  StockSearchResponse,
  TestAlertResponse,
  TickerIndexEntry,
  TradeRequest,
  UpdateProfileRequest,
  WatchRequest,
} from '../types/api';

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

type UnauthorizedHandler = () => void;

let unauthorizedHandler: UnauthorizedHandler | null = null;

const UNAUTHORIZED_IGNORED_PATHS = new Set([
  '/api/auth/google',
  '/api/auth/register',
]);

export function setOnUnauthorized(handler: UnauthorizedHandler | null): void {
  unauthorizedHandler = handler;
}

const DEFAULT_REQUEST_TIMEOUT_MS = 30_000;
const AI_REQUEST_TIMEOUT_MS = 90_000;

async function request<T>(
  path: string,
  options: RequestInit = {},
  timeoutMs: number = DEFAULT_REQUEST_TIMEOUT_MS,
): Promise<T> {
  const headers = new Headers(options.headers);
  if (options.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const controller = new AbortController();
  let timedOut = false;
  const externalSignal = options.signal;
  const onExternalAbort = () => controller.abort(externalSignal?.reason);
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort(externalSignal.reason);
    } else {
      externalSignal.addEventListener('abort', onExternalAbort, { once: true });
    }
  }
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);

  let response: Response;
  try {
    response = await fetch(path, {
      ...options,
      credentials: 'include',
      headers,
      signal: controller.signal,
    });
  } catch (err) {
    if (timedOut) {
      throw new ApiError(408, 'La requête a expiré. Veuillez réessayer.');
    }
    throw err;
  } finally {
    clearTimeout(timeoutId);
    externalSignal?.removeEventListener('abort', onExternalAbort);
  }

  if (!response.ok) {
    if (response.status === 401 && !UNAUTHORIZED_IGNORED_PATHS.has(path)) {
      unauthorizedHandler?.();
    }
    let detail = `Erreur HTTP ${response.status}`;
    try {
      const payload = (await response.json()) as {
        detail?: string | Array<{ msg?: unknown; loc?: unknown }>;
        message?: string;
      };
      if (typeof payload.detail === 'string' && payload.detail.trim()) {
        detail = payload.detail;
      } else if (Array.isArray(payload.detail)) {
        const messages = payload.detail
          .map((item) => {
            if (!item || typeof item !== 'object') return '';
            const msg = typeof item.msg === 'string' ? item.msg.trim() : '';
            if (!msg) return '';
            const loc = Array.isArray(item.loc)
              ? item.loc
                  .filter((part) => typeof part === 'string' || typeof part === 'number')
                  .filter((part, idx) => !(idx === 0 && part === 'body'))
                  .map(String)
                  .join('.')
              : '';
            return loc ? `${loc}: ${msg}` : msg;
          })
          .filter(Boolean);
        if (messages.length > 0) {
          detail = messages.join(' ; ');
        }
      } else if (typeof payload.message === 'string' && payload.message.trim()) {
        detail = payload.message;
      }
    } catch {
      // Réponse non-JSON
    }
    throw new ApiError(response.status, detail);
  }

  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

export const api = {
  getAuthConfig: (): Promise<AuthConfigResponse> => request('/api/auth/config'),

  loginWithGoogle: (idToken: string): Promise<AuthGoogleResponse> =>
    request('/api/auth/google', {
      method: 'POST',
      body: JSON.stringify({ id_token: idToken }),
    }),

  register: (payload: RegisterRequest): Promise<AuthGoogleResponse> =>
    request('/api/auth/register', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  logout: (): Promise<LogoutResponse> =>
    request('/api/auth/logout', { method: 'POST' }),

  getMe: (): Promise<ProfileOut> => request('/api/me'),

  getQuota: (): Promise<QuotaStatus> => request('/api/quota'),

  getPortfolio: (): Promise<PortfolioResponse> => request('/api/portfolio'),

  previewPortfolioImport: (
    payload: ImportPreviewRequest,
    signal?: AbortSignal,
  ): Promise<ImportPreviewResponse> =>
    request(
      '/api/portfolio/import/preview',
      {
        method: 'POST',
        body: JSON.stringify(payload),
        signal,
      },
      AI_REQUEST_TIMEOUT_MS,
    ),

  commitPortfolioImport: (
    payload: ImportCommitRequest,
    signal?: AbortSignal,
  ): Promise<ImportCommitResponse> =>
    request(
      '/api/portfolio/import/commit',
      {
        method: 'POST',
        body: JSON.stringify(payload),
        signal,
      },
      AI_REQUEST_TIMEOUT_MS,
    ),

  buyPosition: (payload: TradeRequest): Promise<PositionMutationResponse> =>
    request('/api/positions/buy', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  sellPosition: (payload: TradeRequest): Promise<PositionMutationResponse> =>
    request('/api/positions/sell', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  watchSymbol: (payload: WatchRequest): Promise<PositionMutationResponse> =>
    request('/api/positions/watch', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  removeSymbol: (symbol: string): Promise<DeletePositionResponse> =>
    request(`/api/positions/${encodeURIComponent(symbol)}`, {
      method: 'DELETE',
    }),

  searchStock: (
    symbol: string,
    options?: { deferRefresh?: boolean },
  ): Promise<StockSearchResponse> => {
    const query = options?.deferRefresh ? '?defer_refresh=true' : '';
    return request(`/api/stocks/${encodeURIComponent(symbol)}/search${query}`, {
      method: 'POST',
    });
  },

  getTickerIndex: (): Promise<TickerIndexEntry[]> =>
    request('/api/tickers/index'),

  evaluateSymbol: (symbol: string): Promise<EvalResponse> =>
    request(
      `/api/eval/${encodeURIComponent(symbol)}`,
      {
        method: 'POST',
      },
      AI_REQUEST_TIMEOUT_MS,
    ),

  getAdvisory: (): Promise<AdvisoryStateResponse> => request('/api/advisory'),

  suggestDiversification: (): Promise<DiversificationSuggestions> =>
    request('/api/suggest', { method: 'POST' }, AI_REQUEST_TIMEOUT_MS),

  advisePortfolio: (budgetAmount?: number | null): Promise<PortfolioAdvice> =>
    request(
      '/api/advise',
      {
        method: 'POST',
        body: JSON.stringify(
          budgetAmount != null ? { budget_amount: budgetAmount } : {},
        ),
      },
      AI_REQUEST_TIMEOUT_MS,
    ),

  updateProfile: (payload: UpdateProfileRequest): Promise<ProfileOut> =>
    request('/api/profile', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  updateAlerts: (payload: Partial<AlertSettings>): Promise<AlertSettings> =>
    request('/api/profile/alerts', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  getAlerts: (): Promise<AlertsResponse> => request('/api/alerts'),

  ackAlerts: (alertIds?: string[]): Promise<AckAlertsResponse> =>
    request('/api/alerts/ack', {
      method: 'POST',
      body: JSON.stringify(
        alertIds !== undefined ? { alert_ids: alertIds } : {},
      ),
    }),

  sendTestAlert: (): Promise<TestAlertResponse> =>
    request('/api/alerts/test', {
      method: 'POST',
    }),

  getPushPublicKey: (): Promise<PushPublicKeyResponse> =>
    request('/api/push/public-key'),

  subscribePush: (payload: PushSubscriptionPayload): Promise<{ subscribed: boolean; id: string }> =>
    request('/api/push/subscribe', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  unsubscribePush: (endpoint: string): Promise<{ removed: boolean }> =>
    request('/api/push/unsubscribe', {
      method: 'POST',
      body: JSON.stringify({ endpoint }),
    }),
};
