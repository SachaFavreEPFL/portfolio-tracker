import React from 'react';
import type { EtfDetails } from '../types/api';

interface EtfDetailsCardProps {
  details: EtfDetails;
  currency?: string | null;
}

const formatPercent = (value: number, maxDecimals = 2): string =>
  `${value.toLocaleString('fr-FR', {
    minimumFractionDigits: maxDecimals === 2 ? 2 : 1,
    maximumFractionDigits: maxDecimals,
  })} %`;

const formatAssets = (value: number, currency?: string | null): string => {
  const unit = currency ? ` ${currency}` : '';
  if (value >= 1e9) {
    return `${(value / 1e9).toLocaleString('fr-FR', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })} Md${unit}`;
  }
  if (value >= 1e6) {
    return `${(value / 1e6).toLocaleString('fr-FR', {
      maximumFractionDigits: 0,
    })} M${unit}`;
  }
  return `${value.toLocaleString('fr-FR', { maximumFractionDigits: 0 })}${unit}`;
};

export const EtfDetailsCard: React.FC<EtfDetailsCardProps> = ({ details, currency }) => {
  const hasTer = details.expense_ratio_pct != null;
  const hasAssets = details.total_assets != null && details.total_assets > 0;
  const sortedSectors = Object.entries(details.sector_weights ?? {})
    .filter(([, weight]) => typeof weight === 'number' && weight > 0)
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .slice(0, 6);
  const holdings = (details.top_holdings ?? []).slice(0, 10);

  if (!hasTer && !hasAssets && sortedSectors.length === 0 && holdings.length === 0) {
    return null;
  }

  const maxSectorWeight = sortedSectors.length > 0 ? Math.max(...sortedSectors.map(([, w]) => w)) : 1;
  const maxHoldingWeight = holdings.length > 0 ? Math.max(...holdings.map((h) => h.weight_pct)) : 1;

  return (
    <div className="rounded-xl p-4 bg-slate-50 dark:bg-[#0B0F17]/60 border border-slate-200 dark:border-white/[0.06] space-y-4 min-w-0">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
          Caractéristiques ETF
        </h3>
        <span className="text-[10px] font-medium text-slate-400 dark:text-[#64748B]">
          Données structurées yfinance
        </span>
      </div>

      {(hasTer || hasAssets) && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 min-w-0">
          {hasTer && (
            <div className="rounded-lg px-3 py-2 bg-white dark:bg-white/[0.03] border border-slate-200/80 dark:border-white/[0.06]">
              <p className="text-[11px] text-slate-500 dark:text-[#94A3B8]">Frais courants (TER)</p>
              <p className="text-sm font-semibold text-slate-900 dark:text-[#F8FAFC] tabular-nums mt-0.5">
                {formatPercent(details.expense_ratio_pct as number, 2)}
              </p>
            </div>
          )}
          {hasAssets && (
            <div className="rounded-lg px-3 py-2 bg-white dark:bg-white/[0.03] border border-slate-200/80 dark:border-white/[0.06]">
              <p className="text-[11px] text-slate-500 dark:text-[#94A3B8]">Encours (AUM)</p>
              <p className="text-sm font-semibold text-slate-900 dark:text-[#F8FAFC] tabular-nums mt-0.5">
                {formatAssets(details.total_assets as number, currency)}
              </p>
            </div>
          )}
        </div>
      )}

      {(sortedSectors.length > 0 || holdings.length > 0) && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4 min-w-0">
          {sortedSectors.length > 0 && (
            <div className="space-y-2 min-w-0">
              <h4 className="text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                Répartition sectorielle
              </h4>
              <div className="space-y-2">
                {sortedSectors.map(([sector, weight]) => {
                  const barWidth = Math.max(2, Math.min(100, (weight / maxSectorWeight) * 100));
                  return (
                    <div key={sector} className="space-y-1 min-w-0">
                      <div className="flex items-center justify-between gap-2 text-xs tabular-nums">
                        <span className="text-slate-700 dark:text-[#E2E8F0] truncate">
                          {sector}
                        </span>
                        <span className="font-medium text-slate-900 dark:text-[#F8FAFC] shrink-0">
                          {formatPercent(weight, 1)}
                        </span>
                      </div>
                      <div className="h-1.5 rounded-full bg-slate-200/80 dark:bg-white/[0.06] overflow-hidden">
                        <div
                          className="h-full rounded-full bg-[#6366F1]"
                          style={{ width: `${barWidth}%` }}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {holdings.length > 0 && (
            <div className="space-y-2 min-w-0">
              <h4 className="text-[11px] font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                Principales lignes (Top {holdings.length})
              </h4>
              <div className="space-y-1.5 max-h-[240px] overflow-y-auto pr-1 [scrollbar-width:thin] [scrollbar-color:rgba(148,163,184,0.45)_transparent] [&::-webkit-scrollbar]:w-1.5 [&::-webkit-scrollbar-track]:bg-transparent [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:bg-slate-300/70 dark:[&::-webkit-scrollbar-thumb]:bg-white/15">
                {holdings.map((holding, idx) => {
                  const barWidth = Math.max(
                    2,
                    Math.min(100, (holding.weight_pct / maxHoldingWeight) * 100),
                  );
                  return (
                    <div
                      key={`${holding.symbol ?? holding.name}-${idx}`}
                      className="space-y-0.5 min-w-0"
                    >
                      <div className="flex items-center justify-between gap-2 text-xs tabular-nums">
                        <span className="text-slate-700 dark:text-[#E2E8F0] truncate">
                          {holding.symbol && (
                            <span className="font-semibold text-slate-900 dark:text-[#F8FAFC] mr-1.5">
                              {holding.symbol}
                            </span>
                          )}
                          <span className="text-slate-500 dark:text-[#94A3B8]">
                            {holding.name}
                          </span>
                        </span>
                        <span className="font-medium text-slate-900 dark:text-[#F8FAFC] shrink-0">
                          {formatPercent(holding.weight_pct, 2)}
                        </span>
                      </div>
                      <div className="h-1 rounded-full bg-slate-200/80 dark:bg-white/[0.06] overflow-hidden">
                        <div
                          className="h-full rounded-full bg-[#10B981]/80"
                          style={{ width: `${barWidth}%` }}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
};
