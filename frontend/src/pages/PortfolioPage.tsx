import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  Bell,
  CalendarDays,
  Check,
  CheckCheck,
  ChevronRight,
  Eye,
  RefreshCw,
  TrendingUp,
  Upload,
} from 'lucide-react';
import { ApiError, api } from '../api/client';
import { AllocationChart } from '../components/AllocationChart';
import { ImportPortfolioModal } from '../components/ImportPortfolioModal';
import { ListExpandFooter, SCROLLABLE_LIST_CLASSES } from '../components/ListExpandFooter';
import { VerdictBadge } from '../components/VerdictBadge';
import { usePersistedListState } from '../hooks/usePersistedListState';
import type {
  PortfolioResponse,
  ProfileOut,
  UnreadAlert,
  UpcomingEarning,
} from '../types/api';
import {
  buildHeldSectors,
  computeEntryPointSignal,
  computeWatchlistSignals,
} from '../utils/watchlistSignals';

interface PortfolioPageProps {
  profile: ProfileOut;
  portfolio: PortfolioResponse | null;
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
  onSelectSymbol: (symbol: string) => void;
  onOpenPositions?: () => void;
  mode?: 'overview' | 'positions';
}

const WEIGHT_PCT_FORMATTER = new Intl.NumberFormat('fr-FR', {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

const POSITIONS_TOGGLE_THRESHOLD = 6;
const WATCHLIST_TOGGLE_THRESHOLD = 5;
const EARNINGS_TOGGLE_THRESHOLD = 5;
const ALERTS_TOGGLE_THRESHOLD = 4;

interface AlertGroupListProps {
  groupKey: string;
  label: string;
  items: UnreadAlert[];
  headingClass: string;
  rowClass: string;
  ackingId: string | null;
  ackingAll: boolean;
  onSelectSymbol: (symbol: string) => void;
  onAckOne: (alertId: string) => void;
}

const AlertGroupList: React.FC<AlertGroupListProps> = ({
  groupKey,
  label,
  items,
  headingClass,
  rowClass,
  ackingId,
  ackingAll,
  onSelectSymbol,
  onAckOne,
}) => {
  const listState = usePersistedListState(`alerts-${groupKey}`, {
    ready: items.length > 0,
  });
  const canToggle = items.length > ALERTS_TOGGLE_THRESHOLD || listState.expanded;

  return (
    <div className="space-y-2">
      <h3 className={`text-xs font-semibold uppercase tracking-wider ${headingClass}`}>
        {label} ({items.length})
      </h3>
      <div
        ref={listState.scrollRef}
        onScroll={listState.onScroll}
        className={`space-y-2 ${
          listState.expanded ? '' : `max-h-[280px] pr-1 ${SCROLLABLE_LIST_CLASSES}`
        }`}
      >
        {items.map((alert) => (
          <div
            key={alert.id}
            className={`flex flex-col sm:flex-row sm:items-center justify-between gap-2 rounded-xl px-3.5 py-2.5 border ${rowClass}`}
          >
            <button
              type="button"
              onClick={() => onSelectSymbol(alert.symbol)}
              className="text-left min-w-0 flex-1 group"
            >
              <div className="flex items-center gap-2">
                <span className="font-bold text-sm group-hover:text-[#6366F1] transition-colors">
                  {alert.symbol}
                </span>
                <span className="text-xs font-semibold text-slate-700 dark:text-[#F8FAFC]">
                  {alert.title}
                </span>
              </div>
              <p className="text-xs text-slate-600 dark:text-[#94A3B8] mt-0.5">
                {alert.detail}
              </p>
            </button>
            <div className="flex items-center gap-2 shrink-0">
              <button
                type="button"
                onClick={() => onSelectSymbol(alert.symbol)}
                className="px-2.5 py-1 rounded-lg text-xs font-semibold text-[#6366F1] hover:bg-[#6366F1]/10 transition-colors"
              >
                Voir la fiche
              </button>
              <button
                type="button"
                onClick={() => onAckOne(alert.id)}
                disabled={ackingId === alert.id || ackingAll}
                aria-label={`Marquer l'alerte ${alert.symbol} comme lue`}
                className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-medium text-slate-500 dark:text-[#94A3B8] hover:bg-slate-200/70 dark:hover:bg-white/[0.08] transition-colors disabled:opacity-50"
              >
                <Check className="w-3.5 h-3.5" />
                Lue
              </button>
            </div>
          </div>
        ))}
      </div>
      {canToggle && (
        <ListExpandFooter
          expanded={listState.expanded}
          totalCount={items.length}
          onToggle={listState.toggleExpanded}
          className="pt-2"
        />
      )}
    </div>
  );
};

type PositionFilter = 'all' | 'stocks' | 'etf';
type PositionStatusFilter = 'all' | 'ACHAT' | 'CONSERVER' | 'VENDRE' | 'unevaluated';
type PositionSort = 'value' | 'name' | 'score';

const POSITION_FILTER_OPTIONS: ReadonlyArray<{
  value: PositionFilter;
  label: string;
}> = [
  { value: 'all', label: 'Tout' },
  { value: 'stocks', label: 'Actions' },
  { value: 'etf', label: 'ETF' },
];

function formatMoney(value: number, currency: string | null): string {
  const code = currency || 'EUR';
  try {
    return new Intl.NumberFormat('fr-FR', {
      style: 'currency',
      currency: code,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(value);
  } catch {
    return `${value.toFixed(2)} ${code}`;
  }
}

function formatShortDateFr(isoString: string): string {
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) {
    return isoString;
  }
  return date.toLocaleDateString('fr-FR', {
    day: 'numeric',
    month: 'short',
  });
}

function formatCountdown(daysUntil: number): string {
  if (daysUntil <= 0) return "Aujourd'hui";
  return `J-${daysUntil}`;
}

function getHealthScoreTone(score: number): {
  text: string;
  bar: string;
  badge: string;
} {
  if (score >= 70) {
    return {
      text: 'text-[#10B981]',
      bar: 'bg-[#10B981]',
      badge: 'bg-[#10B981]/15 text-[#10B981] border-[#10B981]/25',
    };
  }
  if (score >= 45) {
    return {
      text: 'text-[#F59E0B]',
      bar: 'bg-[#F59E0B]',
      badge: 'bg-[#F59E0B]/15 text-[#F59E0B] border-[#F59E0B]/25',
    };
  }
  return {
    text: 'text-[#EF4444]',
    bar: 'bg-[#EF4444]',
    badge: 'bg-[#EF4444]/15 text-[#EF4444] border-[#EF4444]/25',
  };
}

export const PortfolioPage: React.FC<PortfolioPageProps> = ({
  profile,
  portfolio,
  loading,
  error,
  onRefresh,
  onSelectSymbol,
  onOpenPositions,
  mode = 'overview',
}) => {
  const currency = portfolio?.currency ?? profile.base_currency ?? 'EUR';
  const [alerts, setAlerts] = useState<UnreadAlert[]>([]);
  const [ackingAll, setAckingAll] = useState(false);
  const [ackingId, setAckingId] = useState<string | null>(null);
  const [alertsError, setAlertsError] = useState<string | null>(null);
  const [importModalOpen, setImportModalOpen] = useState(false);
  const [positionFilter, setPositionFilter] = useState<PositionFilter>('all');
  const [positionStatusFilter, setPositionStatusFilter] = useState<PositionStatusFilter>('all');
  const [positionSort, setPositionSort] = useState<PositionSort>('value');
  const alertsRequestSeqRef = useRef(0);
  const activeProfileIdRef = useRef(profile.id);

  useEffect(() => {
    activeProfileIdRef.current = profile.id;
    alertsRequestSeqRef.current += 1;
    setAlerts([]);
    setAlertsError(null);
  }, [profile.id]);

  const loadAlerts = useCallback(async () => {
    const reqId = ++alertsRequestSeqRef.current;
    const reqProfileId = profile.id;
    try {
      const res = await api.getAlerts();
      if (
        reqId !== alertsRequestSeqRef.current ||
        activeProfileIdRef.current !== reqProfileId
      ) {
        return;
      }
      setAlerts(res.alerts);
      setAlertsError(null);
    } catch {
      // Ne pas bloquer l'affichage du portefeuille si /api/alerts échoue
    }
  }, [profile.id]);

  useEffect(() => {
    if (mode !== 'overview') return;
    void loadAlerts();
  }, [mode, profile.id, portfolio?.updated_at, loadAlerts]);

  useEffect(() => {
    if (mode !== 'overview') return;
    let lastRefreshAt = Date.now();
    const refreshIfVisible = () => {
      if (document.visibilityState !== 'visible') return;
      const now = Date.now();
      // Évite le double appel lorsque focus et visibilitychange se déclenchent ensemble.
      if (now - lastRefreshAt < 2_000) return;
      lastRefreshAt = now;
      void loadAlerts();
    };
    window.addEventListener('focus', refreshIfVisible);
    document.addEventListener('visibilitychange', refreshIfVisible);
    return () => {
      window.removeEventListener('focus', refreshIfVisible);
      document.removeEventListener('visibilitychange', refreshIfVisible);
    };
  }, [mode, loadAlerts]);

  const handleAckAll = async () => {
    // Invalide tout GET /api/alerts déjà en vol pour éviter de réafficher des alertes acquittées.
    alertsRequestSeqRef.current += 1;
    const reqProfileId = profile.id;
    setAckingAll(true);
    setAlertsError(null);
    try {
      await api.ackAlerts();
      if (activeProfileIdRef.current !== reqProfileId) return;
      alertsRequestSeqRef.current += 1;
      setAlerts([]);
    } catch (err) {
      if (activeProfileIdRef.current !== reqProfileId) return;
      setAlertsError(
        err instanceof ApiError
          ? err.message
          : 'Impossible de marquer les alertes comme lues.',
      );
    } finally {
      if (activeProfileIdRef.current === reqProfileId) {
        setAckingAll(false);
      }
    }
  };

  const handleAckOne = async (alertId: string) => {
    // Invalide tout GET /api/alerts déjà en vol pour éviter de réafficher l'alerte acquittée.
    alertsRequestSeqRef.current += 1;
    const reqProfileId = profile.id;
    setAckingId(alertId);
    setAlertsError(null);
    try {
      await api.ackAlerts([alertId]);
      if (activeProfileIdRef.current !== reqProfileId) return;
      alertsRequestSeqRef.current += 1;
      setAlerts((prev) => prev.filter((item) => item.id !== alertId));
    } catch (err) {
      if (activeProfileIdRef.current !== reqProfileId) return;
      setAlertsError(
        err instanceof ApiError
          ? err.message
          : 'Impossible de marquer cette alerte comme lue.',
      );
    } finally {
      if (activeProfileIdRef.current === reqProfileId) {
        setAckingId(null);
      }
    }
  };

  const rebalanceAlerts = alerts.filter((a) => a.kind === 'REBALANCE');
  const watchAlerts = alerts.filter((a) => a.kind === 'WATCH');

  const filteredPositions = useMemo(() => {
    if (!portfolio) return [];
    const filtered = portfolio.positions.filter((pos) => {
      if (positionFilter === 'etf' && pos.quote_type !== 'ETF') return false;
      if (positionFilter === 'stocks' && pos.quote_type === 'ETF') return false;
      if (positionStatusFilter === 'unevaluated') {
        return !pos.evaluation?.verdict;
      }
      if (positionStatusFilter !== 'all') {
        return pos.evaluation?.verdict?.toUpperCase() === positionStatusFilter;
      }
      return true;
    });
    const compareNullableDesc = (left: number | null, right: number | null): number => {
      if (left === null && right === null) return 0;
      if (left === null) return 1;
      if (right === null) return -1;
      return right - left;
    };
    return [...filtered].sort((a, b) => {
      if (positionSort === 'name') {
        return a.symbol.localeCompare(b.symbol, 'fr');
      }
      if (positionSort === 'score') {
        const scoreDiff = compareNullableDesc(
          a.evaluation?.score ?? null,
          b.evaluation?.score ?? null,
        );
        return scoreDiff !== 0 ? scoreDiff : a.symbol.localeCompare(b.symbol, 'fr');
      }
      const valueDiff = compareNullableDesc(a.market_value, b.market_value);
      return valueDiff !== 0 ? valueDiff : a.symbol.localeCompare(b.symbol, 'fr');
    });
  }, [portfolio, positionFilter, positionStatusFilter, positionSort]);

  const watchlistItems = portfolio?.watchlist ?? [];

  const health = portfolio?.health ?? null;
  const upcomingEarnings = portfolio?.upcoming_earnings ?? [];

  const positionsList = usePersistedListState('portfolio-positions', {
    ready: filteredPositions.length > 0,
  });
  const watchlistState = usePersistedListState('portfolio-watchlist', {
    ready: watchlistItems.length > 0,
  });
  const earningsList = usePersistedListState('portfolio-upcoming-earnings', {
    ready: upcomingEarnings.length > 0,
  });
  const earningsBySymbol = useMemo(() => {
    const map = new Map<string, UpcomingEarning>();
    for (const item of upcomingEarnings) {
      map.set(item.symbol.trim().toUpperCase(), item);
    }
    return map;
  }, [upcomingEarnings]);

  const heldSectors = useMemo(
    () => buildHeldSectors(portfolio?.positions ?? []),
    [portfolio?.positions],
  );

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h1 className="text-xl sm:text-2xl font-bold tracking-tight">
            {mode === 'positions' ? 'Positions & Watchlist' : 'Portefeuille'}
          </h1>
          <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
            {portfolio?.updated_at
              ? `Mis à jour le ${new Date(portfolio.updated_at).toLocaleString('fr-FR')}`
              : 'Valorisation en temps réel'}
          </p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <button
            type="button"
            onClick={() => setImportModalOpen(true)}
            className="inline-flex items-center gap-2 px-3.5 py-2 rounded-xl text-xs font-semibold bg-white dark:bg-[#131A26] border border-slate-200 dark:border-white/[0.08] hover:border-[#6366F1]/50 transition-colors"
          >
            <Upload className="w-3.5 h-3.5" />
            Importer
          </button>
          <button
            type="button"
            onClick={onRefresh}
            disabled={loading}
            className="inline-flex items-center gap-2 px-3.5 py-2 rounded-xl text-xs font-semibold bg-white dark:bg-[#131A26] border border-slate-200 dark:border-white/[0.08] hover:border-[#6366F1]/50 transition-colors disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            Actualiser
          </button>
        </div>
      </div>

      {error && (
        <div
          role="alert"
          className="rounded-xl border border-[#EF4444]/30 bg-[#EF4444]/10 px-4 py-3 text-sm text-[#EF4444]"
        >
          {error}
        </div>
      )}

      {mode === 'overview' && (
        <>
      {/* Score de santé global (Spec 34) */}
      {health && (() => {
        const tone = getHealthScoreTone(health.score);
        const clampedScore = Math.max(0, Math.min(100, Math.round(health.score)));
        const delta = health.weekly_delta;
        const deltaLabel =
          delta === null
            ? null
            : delta > 0
              ? `+${delta}\u00a0pt${delta > 1 ? 's' : ''}`
              : delta < 0
                ? `${delta}\u00a0pt${delta < -1 ? 's' : ''}`
                : '0\u00a0pt';
        const deltaClass =
          delta === null
            ? ''
            : delta > 0
              ? 'bg-[#10B981]/15 text-[#10B981]'
              : delta < 0
                ? 'bg-[#EF4444]/15 text-[#EF4444]'
                : 'bg-slate-100 dark:bg-white/[0.06] text-slate-600 dark:text-[#94A3B8]';
        return (
          <button
            type="button"
            onClick={onOpenPositions}
            aria-label="Score de santé du portefeuille — voir les positions"
            className="card-surface w-full text-left px-4 py-3.5 space-y-2.5 hover:border-[#6366F1]/50 focus:outline-none focus-visible:ring-2 focus-visible:ring-[#6366F1] transition-colors cursor-pointer"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Activity className={`w-4 h-4 ${tone.text}`} />
                <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                  Santé globale
                </h2>
              </div>
              <div className="flex items-center gap-2 tabular-nums">
                <span className={`text-lg font-bold leading-none ${tone.text}`}>
                  {clampedScore}
                  <span className="text-xs font-medium text-slate-500 dark:text-[#94A3B8]">
                    /100
                  </span>
                </span>
                {deltaLabel !== null && (
                  <span
                    className={`inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold ${deltaClass}`}
                    title="Variation par rapport au dernier bilan hebdomadaire"
                  >
                    {deltaLabel}
                  </span>
                )}
                {onOpenPositions && (
                  <ChevronRight className="w-4 h-4 text-slate-400 shrink-0" />
                )}
              </div>
            </div>

            <div className="h-1.5 w-full rounded-full bg-slate-200 dark:bg-white/[0.08] overflow-hidden">
              <div
                className={`h-full rounded-full transition-all duration-300 ${tone.bar}`}
                style={{ width: `${clampedScore}%` }}
              />
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex flex-wrap items-center gap-2 tabular-nums">
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-[#10B981]/10 text-[#10B981] font-medium">
                  Achat : {health.buy_count}
                </span>
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-[#F59E0B]/10 text-[#F59E0B] font-medium">
                  Conserver : {health.hold_count}
                </span>
                <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-[#EF4444]/10 text-[#EF4444] font-medium">
                  Vendre : {health.sell_count}
                </span>
              </div>
              {health.evaluated_weight_pct < 100 && (
                <span className="text-[11px] text-slate-500 dark:text-[#94A3B8] tabular-nums">
                  Couverture : {WEIGHT_PCT_FORMATTER.format(health.evaluated_weight_pct)}&nbsp;% du
                  portefeuille évalué
                </span>
              )}
            </div>
          </button>
        );
      })()}

      {/* Encart alertes non lues */}
      {alerts.length > 0 && (
        <section
          aria-label="Alertes non lues"
          className="card-surface p-5 space-y-4 border-l-4 border-l-[#F59E0B]"
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <Bell className="w-4 h-4 text-[#F59E0B]" />
              <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-700 dark:text-[#F8FAFC]">
                Alertes ({alerts.length})
              </h2>
            </div>
            <button
              type="button"
              onClick={() => void handleAckAll()}
              disabled={ackingAll}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-slate-100 dark:bg-white/[0.06] hover:bg-slate-200 dark:hover:bg-white/[0.12] transition-colors disabled:opacity-50"
            >
              <CheckCheck className="w-3.5 h-3.5" />
              {ackingAll ? 'Acquittement…' : 'Tout marquer comme lu'}
            </button>
          </div>

          {alertsError && (
            <p className="text-xs text-[#EF4444]">{alertsError}</p>
          )}

          {[
            {
              key: 'REBALANCE',
              label: 'À rééquilibrer',
              items: rebalanceAlerts,
              headingClass: 'text-[#EF4444]',
              rowClass: 'bg-[#EF4444]/5 border-[#EF4444]/20',
            },
            {
              key: 'WATCH',
              label: 'À surveiller',
              items: watchAlerts,
              headingClass: 'text-[#3B82F6]',
              rowClass: 'bg-[#3B82F6]/5 border-[#3B82F6]/20',
            },
          ]
            .filter((group) => group.items.length > 0)
            .map((group) => (
              <AlertGroupList
                key={group.key}
                groupKey={group.key}
                label={group.label}
                items={group.items}
                headingClass={group.headingClass}
                rowClass={group.rowClass}
                ackingId={ackingId}
                ackingAll={ackingAll}
                onSelectSymbol={onSelectSymbol}
                onAckOne={(alertId) => void handleAckOne(alertId)}
              />
            ))}
        </section>
      )}

      {/* Graphique de répartition */}
      {portfolio && (
        <AllocationChart
          lines={portfolio.positions.map((p) => ({
            symbol: p.symbol,
            name: p.name,
            quote_type: p.quote_type,
            sector: p.sector,
            country: p.country,
            currency: p.currency,
            native_currency: p.native_currency,
            market_value: p.market_value ?? 0,
            weight_pct: p.weight_pct ?? 0,
            exceeds_max_weight: p.exceeds_max_weight,
          }))}
          cash={portfolio.cash}
          totalValue={portfolio.total_value}
          maxPositionPct={profile.max_position_pct}
          currency={currency}
          onSelectSymbol={onSelectSymbol}
        />
      )}

      {/* Prochains résultats 30j (Spec 34) */}
      {upcomingEarnings.length > 0 && (
        <section
          aria-label="Prochains résultats sur 30 jours"
          className="card-surface overflow-hidden"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-slate-200 dark:border-white/[0.08]">
            <div className="flex items-center gap-2">
              <CalendarDays className="w-4 h-4 text-[#F59E0B]" />
              <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                Prochains résultats (30j)
              </h2>
            </div>
            <span className="text-[11px] text-slate-500 dark:text-[#94A3B8]">
              Réévaluation IA auto après publication
            </span>
          </div>
          <div
            ref={earningsList.scrollRef}
            onScroll={earningsList.onScroll}
            className={`divide-y divide-slate-200 dark:divide-white/[0.06] ${
              earningsList.expanded ? '' : `max-h-[280px] ${SCROLLABLE_LIST_CLASSES}`
            }`}
          >
            {upcomingEarnings.map((earning) => {
              const isImminent = earning.days_until >= 0 && earning.days_until <= 7;
              return (
                <button
                  key={`${earning.symbol}-${earning.earnings_date}`}
                  type="button"
                  onClick={() => onSelectSymbol(earning.symbol)}
                  className="w-full text-left px-4 py-2 hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors flex items-center justify-between gap-3"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    <span className="font-bold text-sm shrink-0">{earning.symbol}</span>
                    <span
                      className={`inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold shrink-0 ${
                        earning.is_held
                          ? 'bg-[#6366F1]/15 text-[#6366F1]'
                          : 'bg-slate-100 dark:bg-white/[0.06] text-slate-600 dark:text-[#94A3B8]'
                      }`}
                    >
                      {earning.is_held ? 'Détenue' : 'Suivie'}
                    </span>
                    {earning.name && earning.name !== earning.symbol && (
                      <span className="text-xs text-slate-500 dark:text-[#94A3B8] truncate">
                        {earning.name}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-2 shrink-0 tabular-nums">
                    <span className="text-xs text-slate-500 dark:text-[#94A3B8]">
                      {formatShortDateFr(earning.earnings_date)}
                    </span>
                    <span
                      className={`inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold ${
                        isImminent
                          ? 'bg-[#F59E0B]/15 text-[#F59E0B]'
                          : 'bg-slate-100 dark:bg-white/[0.06] text-slate-600 dark:text-[#94A3B8]'
                      }`}
                    >
                      {formatCountdown(earning.days_until)}
                    </span>
                  </div>
                </button>
              );
            })}
          </div>
          {(upcomingEarnings.length > EARNINGS_TOGGLE_THRESHOLD || earningsList.expanded) && (
            <ListExpandFooter
              expanded={earningsList.expanded}
              totalCount={upcomingEarnings.length}
              onToggle={earningsList.toggleExpanded}
              className="px-4 py-2"
            />
          )}
        </section>
      )}
        </>
      )}

      {mode === 'positions' && (
        <>
      {/* Positions détenues */}
      <section className="card-surface overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-2.5 px-4 py-3 border-b border-slate-200 dark:border-white/[0.08]">
          <div className="flex items-center gap-2">
            <TrendingUp className="w-4 h-4 text-[#6366F1]" />
            <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
              Positions détenues (
              {positionFilter !== 'all' || positionStatusFilter !== 'all'
                ? `${filteredPositions.length}/${portfolio?.positions.length ?? 0}`
                : (portfolio?.positions.length ?? 0)}
              )
            </h2>
          </div>

          {portfolio && portfolio.positions.length > 0 && (
            <div className="flex flex-wrap items-center gap-2">
              <div
                role="group"
                aria-label="Filtrer les positions"
                className="inline-flex items-center rounded-lg bg-slate-100 dark:bg-white/[0.05] p-0.5 border border-slate-200 dark:border-white/[0.06]"
              >
                {POSITION_FILTER_OPTIONS.map((option) => {
                  const active = positionFilter === option.value;
                  return (
                    <button
                      key={option.value}
                      type="button"
                      onClick={() => setPositionFilter(option.value)}
                      aria-pressed={active}
                      className={`px-2.5 py-1 rounded-md text-xs font-medium transition-colors ${
                        active
                          ? 'bg-white dark:bg-[#1E293B] text-slate-900 dark:text-[#F8FAFC] shadow-sm'
                          : 'text-slate-600 dark:text-[#94A3B8] hover:text-slate-900 dark:hover:text-[#F8FAFC]'
                      }`}
                    >
                      {option.label}
                    </button>
                  );
                })}
              </div>

              <select
                aria-label="Filtrer par statut"
                value={positionStatusFilter}
                onChange={(e) => setPositionStatusFilter(e.target.value as PositionStatusFilter)}
                className="rounded-lg bg-slate-100 dark:bg-[#131A26] border border-slate-200 dark:border-white/[0.08] px-2.5 py-1 text-xs font-medium text-slate-700 dark:text-[#F8FAFC] focus:outline-none focus:ring-2 focus:ring-[#6366F1]/40"
              >
                <option value="all">Statut : Tous</option>
                <option value="ACHAT">Achat</option>
                <option value="CONSERVER">Conserver</option>
                <option value="VENDRE">Vendre</option>
                <option value="unevaluated">Non évalué</option>
              </select>

              <select
                aria-label="Trier les positions"
                value={positionSort}
                onChange={(e) => setPositionSort(e.target.value as PositionSort)}
                className="rounded-lg bg-slate-100 dark:bg-[#131A26] border border-slate-200 dark:border-white/[0.08] px-2.5 py-1 text-xs font-medium text-slate-700 dark:text-[#F8FAFC] focus:outline-none focus:ring-2 focus:ring-[#6366F1]/40"
              >
                <option value="value">Tri : Valeur</option>
                <option value="score">Tri : Note</option>
                <option value="name">Tri : Nom</option>
              </select>
            </div>
          )}
        </div>

        {!portfolio || portfolio.positions.length === 0 ? (
          <div className="p-6 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
            Aucune position détenue. Utilisez l&apos;onglet <strong>Actions &amp; Eval</strong> pour
            ajouter un titre.
          </div>
        ) : filteredPositions.length === 0 ? (
          <div className="p-6 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
            {positionStatusFilter !== 'all'
              ? 'Aucune position ne correspond aux filtres sélectionnés.'
              : positionFilter === 'etf'
                ? 'Aucun ETF détenu dans le portefeuille.'
                : 'Aucune action (hors ETF) détenue dans le portefeuille.'}
          </div>
        ) : (
          <>
            <div
              ref={positionsList.scrollRef}
              onScroll={positionsList.onScroll}
              className={`divide-y divide-slate-200 dark:divide-white/[0.06] ${
                positionsList.expanded
                  ? ''
                  : `max-h-[420px] sm:max-h-[480px] ${SCROLLABLE_LIST_CLASSES}`
              }`}
            >
              {filteredPositions.map((pos) => {
                const overweight =
                  pos.exceeds_max_weight ||
                  (pos.weight_pct != null && pos.weight_pct > profile.max_position_pct);
                const upcoming = earningsBySymbol.get(pos.symbol.trim().toUpperCase());
                const showEarningsBadge =
                  upcoming !== undefined && upcoming.days_until >= 0 && upcoming.days_until <= 7;
                const entryPointSignal = computeEntryPointSignal({
                  price:
                    pos.native_price ??
                    (pos.native_currency && pos.currency && pos.native_currency !== pos.currency
                      ? null
                      : pos.price),
                  fifty_two_week_low: pos.fifty_two_week_low,
                  fifty_two_week_high: pos.fifty_two_week_high,
                  evaluation: pos.evaluation,
                });
                return (
                  <button
                    key={pos.symbol}
                    type="button"
                    onClick={() => onSelectSymbol(pos.symbol)}
                    className="w-full text-left px-4 py-2.5 hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors flex flex-col sm:flex-row sm:items-center justify-between gap-1.5"
                  >
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-bold text-sm leading-tight">{pos.symbol}</span>
                        {pos.quote_type === 'ETF' && (
                          <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase tracking-wide bg-[#6366F1]/15 text-[#6366F1] border border-[#6366F1]/25 shrink-0">
                            ETF
                          </span>
                        )}
                        {pos.name && (
                          <span className="text-xs text-slate-500 dark:text-[#94A3B8] truncate">
                            {pos.name}
                          </span>
                        )}
                        {overweight && (
                          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#EF4444]/15 text-[#EF4444] shrink-0">
                            <AlertTriangle className="w-3 h-3" />
                            &gt; {profile.max_position_pct}%
                          </span>
                        )}
                        {entryPointSignal && (
                          <span
                            title={entryPointSignal.tooltip}
                            className="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#10B981]/15 text-[#10B981] border border-[#10B981]/25 shrink-0"
                          >
                            Point d&apos;entrée
                          </span>
                        )}
                        {showEarningsBadge && upcoming && (
                          <span
                            title="Réévaluation IA auto après publication"
                            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#F59E0B]/15 text-[#F59E0B] border border-[#F59E0B]/25 shrink-0 tabular-nums"
                          >
                            {upcoming.days_until === 0
                              ? "Résultats aujourd'hui"
                              : `Résultats J-${upcoming.days_until}`}
                          </span>
                        )}
                      </div>
                      <div className="text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums mt-0.5 leading-tight">
                        {pos.shares} {pos.shares === 1 ? 'action' : 'actions'} · Cours{' '}
                        {pos.price != null ? formatMoney(pos.price, pos.currency ?? currency) : '—'}
                        {pos.avg_cost != null &&
                          ` · PRU ${formatMoney(pos.avg_cost, pos.currency ?? currency)}`}
                      </div>
                    </div>

                    <div className="flex items-center justify-between sm:justify-end gap-3 shrink-0">
                      <div className="text-left sm:text-right tabular-nums leading-tight">
                        <div className="text-sm font-semibold">
                          {pos.market_value != null
                            ? formatMoney(pos.market_value, pos.currency ?? currency)
                            : '—'}
                        </div>
                        <div
                          className={`text-xs font-medium ${
                            overweight
                              ? 'text-[#EF4444]'
                              : 'text-slate-500 dark:text-[#94A3B8]'
                          }`}
                        >
                          {pos.weight_pct != null
                            ? `${WEIGHT_PCT_FORMATTER.format(pos.weight_pct)}\u00a0%`
                            : '—'}
                        </div>
                      </div>
                      <VerdictBadge
                        verdict={pos.evaluation?.verdict}
                        score={pos.evaluation?.score}
                        quotaExceeded={pos.quota_exceeded}
                      />
                    </div>
                  </button>
                );
              })}
            </div>
            {(filteredPositions.length > POSITIONS_TOGGLE_THRESHOLD || positionsList.expanded) && (
              <ListExpandFooter
                expanded={positionsList.expanded}
                totalCount={filteredPositions.length}
                onToggle={positionsList.toggleExpanded}
                className="px-4 py-2"
              />
            )}
          </>
        )}
      </section>

      {/* Watchlist */}
      <section className="card-surface overflow-hidden">
        <div className="flex items-center gap-2 px-4 py-3 border-b border-slate-200 dark:border-white/[0.08]">
          <Eye className="w-4 h-4 text-[#3B82F6]" />
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Watchlist ({watchlistItems.length})
          </h2>
        </div>

        {!portfolio || watchlistItems.length === 0 ? (
          <div className="p-6 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
            Aucune action suivie en watchlist.
          </div>
        ) : (
          <>
            <div
              ref={watchlistState.scrollRef}
              onScroll={watchlistState.onScroll}
              className={`divide-y divide-slate-200 dark:divide-white/[0.06] ${
                watchlistState.expanded
                  ? ''
                  : `max-h-[320px] sm:max-h-[360px] ${SCROLLABLE_LIST_CLASSES}`
              }`}
            >
              {watchlistItems.map((item) => {
                const upcoming = earningsBySymbol.get(item.symbol.trim().toUpperCase());
                const showEarningsBadge =
                  upcoming !== undefined && upcoming.days_until >= 0 && upcoming.days_until <= 7;
                const signals = computeWatchlistSignals(item, heldSectors);
                return (
                  <button
                    key={item.symbol}
                    type="button"
                    onClick={() => onSelectSymbol(item.symbol)}
                    className="w-full text-left px-4 py-2.5 hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors flex items-center justify-between gap-3"
                  >
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-bold text-sm leading-tight">{item.symbol}</span>
                        {item.quote_type === 'ETF' && (
                          <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase tracking-wide bg-[#6366F1]/15 text-[#6366F1] border border-[#6366F1]/25 shrink-0">
                            ETF
                          </span>
                        )}
                        {item.name && (
                          <span className="text-xs text-slate-500 dark:text-[#94A3B8] truncate">
                            {item.name}
                          </span>
                        )}
                        {signals.entryPoint && (
                          <span
                            title={signals.entryPoint.tooltip}
                            className="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#10B981]/15 text-[#10B981] border border-[#10B981]/25 shrink-0"
                          >
                            Point d&apos;entrée
                          </span>
                        )}
                        {signals.diversifies && (
                          <span
                            title={
                              item.sector
                                ? `Secteur absent du portefeuille (${item.sector})`
                                : 'Secteur absent du portefeuille'
                            }
                            className="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#6366F1]/15 text-[#6366F1] border border-[#6366F1]/25 shrink-0"
                          >
                            Diversifie
                          </span>
                        )}
                        {showEarningsBadge && upcoming && (
                          <span
                            title="Réévaluation IA auto après publication"
                            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#F59E0B]/15 text-[#F59E0B] border border-[#F59E0B]/25 shrink-0 tabular-nums"
                          >
                            {upcoming.days_until === 0
                              ? "Résultats aujourd'hui"
                              : `Résultats J-${upcoming.days_until}`}
                          </span>
                        )}
                      </div>
                      <div className="text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums mt-0.5 leading-tight">
                        Cours {item.price != null ? formatMoney(item.price, item.currency ?? currency) : '—'}
                        {item.sector ? ` · ${item.sector}` : ''}
                      </div>
                    </div>
                    <VerdictBadge
                      verdict={item.evaluation?.verdict}
                      score={item.evaluation?.score}
                      quotaExceeded={item.quota_exceeded}
                    />
                  </button>
                );
              })}
            </div>
            {(watchlistItems.length > WATCHLIST_TOGGLE_THRESHOLD || watchlistState.expanded) && (
              <ListExpandFooter
                expanded={watchlistState.expanded}
                totalCount={watchlistItems.length}
                onToggle={watchlistState.toggleExpanded}
                className="px-4 py-2"
              />
            )}
          </>
        )}
      </section>
        </>
      )}
      <ImportPortfolioModal
        open={importModalOpen}
        existingPositions={[
          ...(portfolio?.positions ?? []).map((p) => ({
            symbol: p.symbol,
            shares: p.shares,
          })),
          ...(portfolio?.watchlist ?? []).map((w) => ({
            symbol: w.symbol,
            shares: 0,
          })),
        ]}
        onClose={() => setImportModalOpen(false)}
        onImported={onRefresh}
      />
    </div>
  );
};
