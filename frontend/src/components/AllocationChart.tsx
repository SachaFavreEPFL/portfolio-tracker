import React from 'react';
import { AlertTriangle } from 'lucide-react';

export interface AllocationSlice {
  symbol: string;
  market_value: number;
  weight_pct: number;
  exceeds_max_weight: boolean;
}

interface AllocationChartProps {
  lines: AllocationSlice[];
  cash: number;
  totalValue: number;
  maxPositionPct: number;
  currency: string;
  onSelectSymbol?: (symbol: string) => void;
}

const SLICE_COLORS = [
  '#6366F1', // Indigo
  '#3B82F6', // Blue
  '#10B981', // Emerald
  '#8B5CF6', // Violet
  '#06B6D4', // Cyan
  '#F59E0B', // Amber
  '#EC4899', // Pink
];

function formatMoney(value: number, currency: string): string {
  try {
    return new Intl.NumberFormat('fr-FR', {
      style: 'currency',
      currency: currency || 'EUR',
      maximumFractionDigits: 0,
    }).format(value);
  } catch {
    return `${value.toFixed(0)} ${currency || 'EUR'}`;
  }
}

export const AllocationChart: React.FC<AllocationChartProps> = ({
  lines,
  cash,
  totalValue,
  maxPositionPct,
  currency,
  onSelectSymbol,
}) => {
  const sorted = [...lines].sort((a, b) => b.weight_pct - a.weight_pct);
  const cashPct = totalValue > 0 ? (cash / totalValue) * 100 : 0;

  // Build SVG donut segments
  const radius = 56;
  const circumference = 2 * Math.PI * radius;
  let cumulativePct = 0;

  const segments = sorted.map((line, idx) => {
    const pct = Math.max(0, Math.min(100, line.weight_pct));
    const dashLength = (pct / 100) * circumference;
    const dashOffset = -((cumulativePct / 100) * circumference);
    cumulativePct += pct;
    const isOverweight = line.exceeds_max_weight || line.weight_pct > maxPositionPct;
    const color = isOverweight ? '#EF4444' : SLICE_COLORS[idx % SLICE_COLORS.length];
    return {
      key: line.symbol,
      color,
      dashLength,
      dashOffset,
      isOverweight,
    };
  });

  if (cashPct > 0.1) {
    const dashLength = (Math.min(100, cashPct) / 100) * circumference;
    const dashOffset = -((cumulativePct / 100) * circumference);
    segments.push({
      key: 'CASH',
      color: '#475569',
      dashLength,
      dashOffset,
      isOverweight: false,
    });
  }

  return (
    <div className="card-surface p-5">
      <div className="flex items-center justify-between mb-4">
        <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
          Répartition du portefeuille
        </h2>
        <span className="text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums">
          Plafond pos. {maxPositionPct.toFixed(0)} %
        </span>
      </div>

      {totalValue <= 0 ? (
        <p className="text-sm text-slate-500 dark:text-[#94A3B8] py-6 text-center">
          Aucune valorisation disponible pour le moment.
        </p>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-[160px_1fr] gap-6 items-center">
          {/* Donut SVG */}
          <div className="relative mx-auto w-40 h-40 flex items-center justify-center">
            <svg viewBox="0 0 144 144" className="w-40 h-40 -rotate-90">
              <circle
                cx="72"
                cy="72"
                r={radius}
                fill="none"
                stroke="currentColor"
                strokeWidth="18"
                className="text-slate-200 dark:text-white/[0.06]"
              />
              {segments.map((seg) => (
                <circle
                  key={seg.key}
                  cx="72"
                  cy="72"
                  r={radius}
                  fill="none"
                  stroke={seg.color}
                  strokeWidth="18"
                  strokeDasharray={`${seg.dashLength} ${circumference}`}
                  strokeDashoffset={seg.dashOffset}
                  strokeLinecap="butt"
                />
              ))}
            </svg>
            <div className="absolute inset-0 flex flex-col items-center justify-center text-center pointer-events-none">
              <span className="text-[11px] uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                Total
              </span>
              <span className="text-sm font-bold tabular-nums">
                {formatMoney(totalValue, currency)}
              </span>
            </div>
          </div>

          {/* Barres horizontales */}
          <div className="space-y-2.5">
            {sorted.map((line, idx) => {
              const isOverweight = line.exceeds_max_weight || line.weight_pct > maxPositionPct;
              const color = isOverweight ? '#EF4444' : SLICE_COLORS[idx % SLICE_COLORS.length];
              return (
                <button
                  key={line.symbol}
                  type="button"
                  onClick={() => onSelectSymbol?.(line.symbol)}
                  className="w-full text-left group rounded-lg p-1.5 -mx-1.5 hover:bg-slate-100 dark:hover:bg-white/[0.04] transition-colors"
                >
                  <div className="flex items-center justify-between text-xs mb-1">
                    <span className="flex items-center gap-1.5 font-semibold">
                      <span
                        className="inline-block w-2.5 h-2.5 rounded-full"
                        style={{ backgroundColor: color }}
                      />
                      <span>{line.symbol}</span>
                      {isOverweight && (
                        <span
                          title={`Dépasse le seuil max (${maxPositionPct}%)`}
                          className="inline-flex items-center gap-0.5 text-[#EF4444] font-medium"
                        >
                          <AlertTriangle className="w-3.5 h-3.5" />
                          Surpondéré
                        </span>
                      )}
                    </span>
                    <span className="tabular-nums text-slate-600 dark:text-[#94A3B8]">
                      <strong className={isOverweight ? 'text-[#EF4444]' : 'text-slate-900 dark:text-[#F8FAFC]'}>
                        {line.weight_pct.toFixed(1)} %
                      </strong>{' '}
                      · {formatMoney(line.market_value, currency)}
                    </span>
                  </div>
                  <div className="h-1.5 w-full rounded-full bg-slate-200 dark:bg-white/[0.06] overflow-hidden">
                    <div
                      className="h-full rounded-full transition-all duration-300"
                      style={{
                        width: `${Math.min(100, Math.max(2, line.weight_pct))}%`,
                        backgroundColor: color,
                      }}
                    />
                  </div>
                </button>
              );
            })}

            {cash > 0 && (
              <div className="pt-1">
                <div className="flex items-center justify-between text-xs mb-1">
                  <span className="flex items-center gap-1.5 font-medium text-slate-600 dark:text-[#94A3B8]">
                    <span className="inline-block w-2.5 h-2.5 rounded-full bg-[#475569]" />
                    Liquidités
                  </span>
                  <span className="tabular-nums text-slate-600 dark:text-[#94A3B8]">
                    <strong className="text-slate-900 dark:text-[#F8FAFC]">
                      {cashPct.toFixed(1)} %
                    </strong>{' '}
                    · {formatMoney(cash, currency)}
                  </span>
                </div>
                <div className="h-1.5 w-full rounded-full bg-slate-200 dark:bg-white/[0.06] overflow-hidden">
                  <div
                    className="h-full rounded-full bg-[#475569]"
                    style={{ width: `${Math.min(100, Math.max(2, cashPct))}%` }}
                  />
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
