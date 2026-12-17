import React from 'react';
import { AlertTriangle, Eye, RefreshCw, TrendingUp } from 'lucide-react';
import { AllocationChart } from '../components/AllocationChart';
import { VerdictBadge } from '../components/VerdictBadge';
import type { PortfolioResponse, ProfileOut } from '../types/api';

interface PortfolioPageProps {
  profile: ProfileOut;
  portfolio: PortfolioResponse | null;
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
  onSelectSymbol: (symbol: string) => void;
}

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

      {error && (
        <div
          role="alert"
          className="rounded-xl border border-[#EF4444]/30 bg-[#EF4444]/10 px-4 py-3 text-sm text-[#EF4444]"
        >
          {error}
        </div>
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
        </div>
        <div className="card-surface p-5">
          <span className="text-xs font-medium uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Actions investies
          </span>
          <p className="mt-1.5 text-2xl font-bold tabular-nums">
            {portfolio ? formatMoney(portfolio.total_equity_value, currency) : '—'}
          </p>
        </div>
        <div className="card-surface p-5">
          <span className="text-xs font-medium uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Liquidités
          </span>
          <p className="mt-1.5 text-2xl font-bold tabular-nums">
            {portfolio ? formatMoney(portfolio.cash, currency) : '—'}
          </p>
        </div>
      </div>

      {/* Graphique de répartition */}
      {portfolio && (
        <AllocationChart
          lines={portfolio.positions.map((p) => ({
            symbol: p.symbol,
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
        <div className="flex items-center justify-between px-5 py-4 border-b border-slate-200 dark:border-white/[0.08]">
          <div className="flex items-center gap-2">
            <TrendingUp className="w-4 h-4 text-[#6366F1]" />
            <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
              Positions détenues ({portfolio?.positions.length ?? 0})
            </h2>
          </div>
        </div>

        {!portfolio || portfolio.positions.length === 0 ? (
          <div className="p-6 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
            Aucune position détenue. Utilisez l&apos;onglet <strong>Actions &amp; Eval</strong> pour
            ajouter un titre.
          </div>
        ) : (
          <div className="divide-y divide-slate-200 dark:divide-white/[0.06]">
            {portfolio.positions.map((pos) => {
              const overweight =
                pos.exceeds_max_weight ||
                (pos.weight_pct != null && pos.weight_pct > profile.max_position_pct);
              return (
                <button
                  key={pos.symbol}
                  type="button"
                  onClick={() => onSelectSymbol(pos.symbol)}
                  className="w-full text-left px-5 py-3.5 hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors flex flex-col sm:flex-row sm:items-center justify-between gap-2"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="font-bold text-sm">{pos.symbol}</span>
                      {pos.name && (
                        <span className="text-xs text-slate-500 dark:text-[#94A3B8] truncate">
                          {pos.name}
                        </span>
                      )}
                      {overweight && (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold bg-[#EF4444]/15 text-[#EF4444]">
                          <AlertTriangle className="w-3 h-3" />
                          &gt; {profile.max_position_pct}%
                        </span>
                      )}
                    </div>
                    <div className="text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums mt-0.5">
                      {pos.shares} actions · Cours{' '}
                      {pos.price != null ? formatMoney(pos.price, pos.currency ?? currency) : '—'}
                      {pos.avg_cost != null &&
                        ` · PRU ${formatMoney(pos.avg_cost, pos.currency ?? currency)}`}
                    </div>
                  </div>

                  <div className="flex items-center justify-between sm:justify-end gap-4">
                    <div className="text-left sm:text-right tabular-nums">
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
                        {pos.weight_pct != null ? `${pos.weight_pct.toFixed(1)} %` : '—'}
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
        )}
      </section>

      {/* Watchlist */}
      <section className="card-surface overflow-hidden">
        <div className="flex items-center gap-2 px-5 py-4 border-b border-slate-200 dark:border-white/[0.08]">
          <Eye className="w-4 h-4 text-[#3B82F6]" />
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Watchlist ({portfolio?.watchlist.length ?? 0})
          </h2>
        </div>

        {!portfolio || portfolio.watchlist.length === 0 ? (
          <div className="p-6 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
            Aucune action suivie en watchlist.
          </div>
        ) : (
          <div className="divide-y divide-slate-200 dark:divide-white/[0.06]">
            {portfolio.watchlist.map((item) => (
              <button
                key={item.symbol}
                type="button"
                onClick={() => onSelectSymbol(item.symbol)}
                className="w-full text-left px-5 py-3.5 hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors flex items-center justify-between gap-3"
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="font-bold text-sm">{item.symbol}</span>
                    {item.name && (
                      <span className="text-xs text-slate-500 dark:text-[#94A3B8] truncate">
                        {item.name}
                      </span>
                    )}
                  </div>
                  <div className="text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums mt-0.5">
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
        )}
      </section>
    </div>
  );
};
