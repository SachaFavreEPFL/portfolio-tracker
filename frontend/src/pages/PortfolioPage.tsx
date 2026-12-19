import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Bell,
  Check,
  CheckCheck,
  Eye,
  RefreshCw,
  TrendingUp,
  Upload,
} from 'lucide-react';
import { ApiError, api } from '../api/client';
import { AllocationChart } from '../components/AllocationChart';
import { ImportPortfolioModal } from '../components/ImportPortfolioModal';
import { VerdictBadge } from '../components/VerdictBadge';
import type { PortfolioResponse, ProfileOut, UnreadAlert } from '../types/api';

interface PortfolioPageProps {
  profile: ProfileOut;
  portfolio: PortfolioResponse | null;
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
  onSelectSymbol: (symbol: string) => void;
}

const WEIGHT_PCT_FORMATTER = new Intl.NumberFormat('fr-FR', {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

const POSITIONS_INITIAL_LIMIT = 8;
const WATCHLIST_INITIAL_LIMIT = 5;

type PositionFilter = 'all' | 'stocks' | 'etf';
type PositionSort = 'weight' | 'value' | 'name';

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

export const PortfolioPage: React.FC<PortfolioPageProps> = ({
  profile,
  portfolio,
  loading,
  error,
  onRefresh,
  onSelectSymbol,
}) => {
  const currency = portfolio?.currency ?? profile.base_currency ?? 'EUR';
  const [alerts, setAlerts] = useState<UnreadAlert[]>([]);
  const [ackingAll, setAckingAll] = useState(false);
  const [ackingId, setAckingId] = useState<string | null>(null);
  const [alertsError, setAlertsError] = useState<string | null>(null);
  const [importModalOpen, setImportModalOpen] = useState(false);
  const [positionFilter, setPositionFilter] = useState<PositionFilter>('all');
  const [positionSort, setPositionSort] = useState<PositionSort>('weight');
  const [showAllPositions, setShowAllPositions] = useState(false);
  const [showAllWatchlist, setShowAllWatchlist] = useState(false);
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
    void loadAlerts();
  }, [profile.id, portfolio?.updated_at, loadAlerts]);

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

  const kpiSummary = useMemo(() => {
    if (!portfolio) return null;
    const totalPositions = portfolio.positions.length;
    const stockPositions = portfolio.positions.filter((p) => p.quote_type !== 'ETF');
    const etfPositions = portfolio.positions.filter((p) => p.quote_type === 'ETF');
    const stocksValue = stockPositions.reduce((sum, p) => sum + (p.market_value ?? 0), 0);
    const etfValue = etfPositions.reduce((sum, p) => sum + (p.market_value ?? 0), 0);
    const totalValue = portfolio.total_value;
    const stocksPct = totalValue > 0 ? (stocksValue / totalValue) * 100 : 0;
    const etfPct = totalValue > 0 ? (etfValue / totalValue) * 100 : 0;
    return {
      totalPositions,
      stocksCount: stockPositions.length,
      stocksValue,
      stocksPct,
      etfCount: etfPositions.length,
      etfValue,
      etfPct,
    };
  }, [portfolio]);

  const filteredPositions = useMemo(() => {
    if (!portfolio) return [];
    const filtered = portfolio.positions.filter((pos) => {
      if (positionFilter === 'etf') return pos.quote_type === 'ETF';
      if (positionFilter === 'stocks') return pos.quote_type !== 'ETF';
      return true;
    });
    return [...filtered].sort((a, b) => {
      if (positionSort === 'name') {
        return a.symbol.localeCompare(b.symbol, 'fr');
      }
      if (positionSort === 'value') {
        const diff = (b.market_value ?? -Infinity) - (a.market_value ?? -Infinity);
        return diff !== 0 ? diff : a.symbol.localeCompare(b.symbol, 'fr');
      }
      const weightDiff = (b.weight_pct ?? -Infinity) - (a.weight_pct ?? -Infinity);
      if (weightDiff !== 0) return weightDiff;
      const valueDiff = (b.market_value ?? -Infinity) - (a.market_value ?? -Infinity);
      return valueDiff !== 0 ? valueDiff : a.symbol.localeCompare(b.symbol, 'fr');
    });
  }, [portfolio, positionFilter, positionSort]);

  const visiblePositions = showAllPositions
    ? filteredPositions
    : filteredPositions.slice(0, POSITIONS_INITIAL_LIMIT);
  const hiddenPositionsCount = Math.max(0, filteredPositions.length - POSITIONS_INITIAL_LIMIT);

  const watchlistItems = portfolio?.watchlist ?? [];
  const visibleWatchlist = showAllWatchlist
    ? watchlistItems
    : watchlistItems.slice(0, WATCHLIST_INITIAL_LIMIT);
  const hiddenWatchlistCount = Math.max(0, watchlistItems.length - WATCHLIST_INITIAL_LIMIT);

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h1 className="text-xl sm:text-2xl font-bold tracking-tight">Portefeuille</h1>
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
              <div key={group.key} className="space-y-2">
                <h3
                  className={`text-xs font-semibold uppercase tracking-wider ${group.headingClass}`}
                >
                  {group.label} ({group.items.length})
                </h3>
                <div className="space-y-2">
                  {group.items.map((alert) => (
                    <div
                      key={alert.id}
                      className={`flex flex-col sm:flex-row sm:items-center justify-between gap-2 rounded-xl px-3.5 py-2.5 border ${group.rowClass}`}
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
                          onClick={() => void handleAckOne(alert.id)}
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
              </div>
            ))}
        </section>
      )}

      {/* KPIs */}
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
        <div className="card-surface p-5">
          <span className="text-xs font-medium uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Valeur totale
          </span>
          <p className="mt-1.5 text-2xl font-bold tabular-nums">
            {portfolio ? formatMoney(portfolio.total_value, currency) : '—'}
          </p>
          {portfolio && kpiSummary && (
            <p className="mt-1 text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums">
              {kpiSummary.totalPositions}{' '}
              {kpiSummary.totalPositions <= 1 ? 'position' : 'positions'}
              {portfolio.cash > 0 &&
                ` · dont ${formatMoney(portfolio.cash, currency)} en liquidités`}
            </p>
          )}
        </div>
        <div className="card-surface p-5">
          <span className="text-xs font-medium uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Actions (hors ETF)
          </span>
          <p className="mt-1.5 text-2xl font-bold tabular-nums">
            {kpiSummary ? formatMoney(kpiSummary.stocksValue, currency) : '—'}
          </p>
          {kpiSummary && (
            <p className="mt-1 text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums">
              {WEIGHT_PCT_FORMATTER.format(kpiSummary.stocksPct)}&nbsp;% du total ·{' '}
              {kpiSummary.stocksCount} {kpiSummary.stocksCount <= 1 ? 'ligne' : 'lignes'}
            </p>
          )}
        </div>
        <div className="card-surface p-5">
          <span className="text-xs font-medium uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            ETF
          </span>
          <p className="mt-1.5 text-2xl font-bold tabular-nums">
            {kpiSummary ? formatMoney(kpiSummary.etfValue, currency) : '—'}
          </p>
          {kpiSummary && (
            <p className="mt-1 text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums">
              {WEIGHT_PCT_FORMATTER.format(kpiSummary.etfPct)}&nbsp;% du total ·{' '}
              {kpiSummary.etfCount} {kpiSummary.etfCount <= 1 ? 'ligne' : 'lignes'}
            </p>
          )}
        </div>
      </div>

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

      {/* Positions détenues */}
      <section className="card-surface overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-2.5 px-4 py-3 border-b border-slate-200 dark:border-white/[0.08]">
          <div className="flex items-center gap-2">
            <TrendingUp className="w-4 h-4 text-[#6366F1]" />
            <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
              Positions détenues ({portfolio?.positions.length ?? 0})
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
                aria-label="Trier les positions"
                value={positionSort}
                onChange={(e) => setPositionSort(e.target.value as PositionSort)}
                className="rounded-lg bg-slate-100 dark:bg-[#131A26] border border-slate-200 dark:border-white/[0.08] px-2.5 py-1 text-xs font-medium text-slate-700 dark:text-[#F8FAFC] focus:outline-none focus:ring-2 focus:ring-[#6366F1]/40"
              >
                <option value="weight">Tri : Poids</option>
                <option value="value">Tri : Valeur</option>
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
            {positionFilter === 'etf'
              ? 'Aucun ETF détenu dans le portefeuille.'
              : 'Aucune action (hors ETF) détenue dans le portefeuille.'}
          </div>
        ) : (
          <>
            <div className="divide-y divide-slate-200 dark:divide-white/[0.06]">
              {visiblePositions.map((pos) => {
                const overweight =
                  pos.exceeds_max_weight ||
                  (pos.weight_pct != null && pos.weight_pct > profile.max_position_pct);
                return (
                  <button
                    key={pos.symbol}
                    type="button"
                    onClick={() => onSelectSymbol(pos.symbol)}
                    className="w-full text-left px-4 py-2.5 hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors flex flex-col sm:flex-row sm:items-center justify-between gap-1.5"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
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
                      />
                    </div>
                  </button>
                );
              })}
            </div>

            {filteredPositions.length > POSITIONS_INITIAL_LIMIT && (
              <div className="flex justify-center border-t border-slate-200 dark:border-white/[0.06] px-4 py-2.5">
                <button
                  type="button"
                  onClick={() => setShowAllPositions((prev) => !prev)}
                  className="px-3 py-1 rounded-lg text-xs font-semibold text-[#6366F1] hover:bg-[#6366F1]/10 transition-colors"
                >
                  {showAllPositions
                    ? 'Réduire'
                    : `Afficher les ${hiddenPositionsCount} autres`}
                </button>
              </div>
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
            <div className="divide-y divide-slate-200 dark:divide-white/[0.06]">
              {visibleWatchlist.map((item) => (
                <button
                  key={item.symbol}
                  type="button"
                  onClick={() => onSelectSymbol(item.symbol)}
                  className="w-full text-left px-4 py-2.5 hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors flex items-center justify-between gap-3"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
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
                    </div>
                    <div className="text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums mt-0.5 leading-tight">
                      Cours {item.price != null ? formatMoney(item.price, item.currency ?? currency) : '—'}
                      {item.sector ? ` · ${item.sector}` : ''}
                    </div>
                  </div>
                  <VerdictBadge
                    verdict={item.evaluation?.verdict}
                    score={item.evaluation?.score}
                  />
                </button>
              ))}
            </div>

            {watchlistItems.length > WATCHLIST_INITIAL_LIMIT && (
              <div className="flex justify-center border-t border-slate-200 dark:border-white/[0.06] px-4 py-2.5">
                <button
                  type="button"
                  onClick={() => setShowAllWatchlist((prev) => !prev)}
                  className="px-3 py-1 rounded-lg text-xs font-semibold text-[#6366F1] hover:bg-[#6366F1]/10 transition-colors"
                >
                  {showAllWatchlist
                    ? 'Réduire'
                    : `Afficher les ${hiddenWatchlistCount} autres`}
                </button>
              </div>
            )}
          </>
        )}
      </section>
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
