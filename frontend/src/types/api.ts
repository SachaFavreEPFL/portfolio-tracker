import type { BreakdownData } from '../components/SubscoreBars';
import type { Verdict } from '../components/VerdictBadge';

export interface AlertSettings {
  enabled: boolean;
  notify_rebalance: boolean;
  notify_watch: boolean;
  score_drop_threshold: number;
  weekly_digest_enabled?: boolean;
}

export type AlertKind = 'REBALANCE' | 'WATCH';

export interface UnreadAlert {
  id: string;
  symbol: string;
  kind: AlertKind;
  title: string;
  detail: string;
  created_at: string;
}

export interface AlertsResponse {
  alerts: UnreadAlert[];
}

export interface AckAlertsResponse {
  acked: number;
  remaining: number;
}

export type QuoteType = 'EQUITY' | 'ETF';
export type AccountType = 'CTO' | 'PEA' | 'CTO_PEA';

export interface ProfileOut {
  id: string;
  name: string;
  email: string | null;
  strategy: string;
  max_position_pct: number;
  base_currency: string | null;
  account_type: AccountType;
  include_etfs: boolean;
  alerts: AlertSettings;
}

export interface AuthConfigResponse {
  google_client_id: string | null;
}

export interface AuthGoogleResponse {
  status: 'authenticated' | 'needs_registration';
  profile?: ProfileOut;
  email?: string;
}

export interface RegisterRequest {
  id_token: string;
  name: string;
  strategy: string;
  max_position_pct: number;
  base_currency: string | null;
  account_type?: AccountType;
  include_etfs: boolean;
  invite_code: string | null;
}

export interface LogoutResponse {
  status: 'logged_out';
}

export interface PortfolioEvalSummary {
  verdict: Verdict;
  score: number;
  breakdown: BreakdownData | null;
  comment: string;
  summary: string;
  updated_at: string;
}

export interface PortfolioPositionItem {
  symbol: string;
  name: string | null;
  quote_type?: QuoteType | null;
  shares: number;
  avg_cost: number | null;
  price: number | null;
  currency: string | null;
  market_value: number | null;
  weight_pct: number | null;
  exceeds_max_weight: boolean;
  sector: string | null;
  country?: string | null;
  native_currency?: string | null;
  native_price?: number | null;
  fifty_two_week_low?: number | null;
  fifty_two_week_high?: number | null;
  earnings_date?: string | null;
  evaluation: PortfolioEvalSummary | null;
  quota_exceeded?: boolean;
}

export interface WatchlistItem {
  symbol: string;
  name: string | null;
  quote_type?: QuoteType | null;
  shares: number;
  price: number | null;
  currency: string | null;
  sector: string | null;
  fifty_two_week_high?: number | null;
  fifty_two_week_low?: number | null;
  earnings_date?: string | null;
  evaluation: PortfolioEvalSummary | null;
  quota_exceeded?: boolean;
}

export interface PortfolioHealthSummary {
  score: number;
  weekly_delta: number | null;
  evaluated_weight_pct: number;
  buy_count: number;
  hold_count: number;
  sell_count: number;
}

export interface UpcomingEarning {
  symbol: string;
  name: string;
  is_held: boolean;
  earnings_date: string;
  days_until: number;
}

export interface PortfolioResponse {
  profile_id: string;
  total_equity_value: number;
  cash: number;
  total_value: number;
  currency: string | null;
  updated_at: string;
  positions: PortfolioPositionItem[];
  watchlist: WatchlistItem[];
  health?: PortfolioHealthSummary | null;
  upcoming_earnings?: UpcomingEarning[];
}

export interface TradeRequest {
  symbol: string;
  quantity: number;
}

export interface WatchRequest {
  symbol: string;
}

export interface PositionMutationResponse {
  status: 'ok';
  message: string;
  position: {
    symbol: string;
    shares: number;
    avg_cost: number | null;
  };
}

export interface DeletePositionResponse {
  status: 'ok';
  message: string;
  symbol: string;
}

export interface EtfHolding {
  symbol?: string | null;
  name: string;
  weight_pct: number;
}

export interface EtfDetails {
  sector_weights: Record<string, number>;
  top_holdings: EtfHolding[];
  expense_ratio_pct?: number | null;
  total_assets?: number | null;
}

export interface StockData {
  symbol: string;
  name?: string | null;
  quote_type?: QuoteType | null;
  price?: number | null;
  currency?: string | null;
  sector?: string | null;
  trailing_pe?: number | null;
  market_cap?: number | null;
  fifty_two_week_high?: number | null;
  fifty_two_week_low?: number | null;
  earnings_date?: string | null;
  etf_details?: EtfDetails | null;
}

export interface StockEvaluation {
  symbol: string;
  verdict: Verdict;
  score: number;
  breakdown: BreakdownData | null;
  comment: string;
  summary: string;
  strengths: string[];
  risks: string[];
  model: string;
  sources: string[];
}

export interface EvalResponse {
  symbol: string;
  cached: boolean;
  updated_at: string;
  stock: StockData;
  evaluation: StockEvaluation;
}

export interface StockSearchResponse {
  symbol: string;
  stock: StockData;
  market_updated_at: string;
  evaluation: StockEvaluation | null;
  evaluation_updated_at: string | null;
  market_refreshed?: boolean;
  market_refresh_queued?: boolean;
}

export interface DiversificationIdea {
  symbol: string;
  name: string;
  sector: string;
  rationale: string;
}

export interface DiversificationSuggestions {
  ideas: DiversificationIdea[];
  model: string;
  sources: string[];
}

export type AdviseActionType =
  | 'RENFORCER'
  | 'INITIER'
  | 'DIVERSIFIER'
  | 'ALLEGER'
  | 'VENDRE'
  | 'CONSERVER';

export interface PortfolioAdviceItem {
  action: AdviseActionType;
  symbol: string;
  name: string;
  sector: string;
  allocation_pct: number | null;
  target_weight_pct?: number | null;
  estimated_amount_delta?: number | null;
  currency?: string | null;
  rationale: string;
}

export interface PortfolioAdvice {
  diagnosis: string;
  recommendations: PortfolioAdviceItem[];
  budget_amount: number | null;
  model: string;
  sources: string[];
}

export interface AdvisoryStateResponse {
  suggestions: DiversificationSuggestions | null;
  suggestions_updated_at: string | null;
  suggest_in_progress: boolean;
  suggest_in_progress_since: string | null;
  advice: PortfolioAdvice | null;
  advice_updated_at: string | null;
  advise_in_progress: boolean;
  advise_in_progress_since: string | null;
}

export interface UpdateProfileRequest {
  name?: string;
  strategy?: string;
  max_position_pct?: number;
  base_currency?: string | null;
  account_type?: AccountType;
  include_etfs?: boolean;
}

export interface TickerIndexEntry {
  s: string;
  n: string;
  e: string;
  t: string;
}

export type ImportMode = 'merge' | 'replace';
export type ImportRowStatus = 'matched' | 'ambiguous' | 'not_found';
export type ImportDiffAction =
  | 'add'
  | 'update'
  | 'sum_duplicate'
  | 'unchanged'
  | 'remove'
  | 'skip';
export type ImportResolutionSource = 'deterministic' | 'gemini_fallback' | 'none';
export type ImportMimeType = 'image/png' | 'image/jpeg' | 'image/webp';
export type ImportEvaluationStatus =
  | 'already_evaluated'
  | 'evaluated'
  | 'pending'
  | 'failed';

export interface ImportPreviewRequest {
  image_base64: string;
  mime_type: ImportMimeType;
  mode?: ImportMode;
}

export interface ImportPreviewRow {
  row_id: string;
  raw_name: string;
  raw_symbol: string | null;
  raw_isin: string | null;
  status: ImportRowStatus;
  matched_symbol: string | null;
  matched_name: string | null;
  resolution_source: ImportResolutionSource;
  shares: number;
  existing_shares: number | null;
  resulting_shares: number | null;
  duplicate_count: number;
  included: boolean;
  diff_action: ImportDiffAction;
  note?: string | null;
}

export interface ImportPreviewResponse {
  mode: ImportMode;
  rows: ImportPreviewRow[];
  existing_count: number;
  projected_count: number;
  exceeds_max_positions: boolean;
  max_positions: number;
  removed_symbols: string[];
}

export interface ImportCommitItem {
  symbol: string;
  shares: number;
}

export interface ImportCommitRequest {
  mode: ImportMode;
  positions: ImportCommitItem[];
}

export interface ImportSymbolResult {
  symbol: string;
  status: ImportEvaluationStatus;
  error?: string | null;
}

export interface PushPublicKeyResponse {
  enabled: boolean;
  public_key: string | null;
}

export interface PushSubscriptionPayload {
  endpoint: string;
  keys: {
    p256dh: string;
    auth: string;
  };
}

export interface TestAlertResponse {
  alert: UnreadAlert;
  push: {
    enabled: boolean;
    sent: number;
    removed: number;
  };
}

export interface QuotaStatus {
  month: string;
  limit: number;
  used: number;
  remaining: number;
  reset_at: string;
  symbols: string[];
  advisory?: Omit<QuotaStatus, 'advisory'> | null;
}

export interface ImportCommitResponse {
  status: 'ok';
  mode: ImportMode;
  applied_count: number;
  total_positions: number;
  results: ImportSymbolResult[];
  updated_at: string;
}
