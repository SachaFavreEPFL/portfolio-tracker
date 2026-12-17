import React from 'react';

export interface BreakdownData {
  fundamentals: number;
  valuation: number;
  catalysts_news: number;
  risks_news: number;
}

interface SubscoreBarsProps {
  breakdown: BreakdownData;
}

const LABELS: { key: keyof BreakdownData; label: string }[] = [
  { key: 'fundamentals', label: 'Fondamentaux' },
  { key: 'valuation', label: 'Valorisation' },
  { key: 'catalysts_news', label: 'Catalyseurs & News' },
  { key: 'risks_news', label: 'Maîtrise des risques' },
];

export const SubscoreBars: React.FC<SubscoreBarsProps> = ({ breakdown }) => {
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
      {LABELS.map(({ key, label }) => {
        const value = breakdown[key];
        const pct = Math.min(100, Math.max(0, (value / 25) * 100));
        const barColor =
          value >= 18 ? 'bg-[#10B981]' : value >= 11 ? 'bg-[#6366F1]' : 'bg-[#EF4444]';
        return (
          <div
            key={key}
            className="rounded-xl p-3 bg-slate-50 dark:bg-[#0B0F17]/70 border border-slate-200 dark:border-white/[0.06]"
          >
            <div className="flex items-center justify-between text-xs mb-1.5">
              <span className="font-medium text-slate-600 dark:text-[#94A3B8]">{label}</span>
              <span className="font-semibold tabular-nums">
                {value} <span className="text-slate-400 dark:text-[#94A3B8]">/ 25</span>
              </span>
            </div>
            <div className="h-2 w-full rounded-full bg-slate-200 dark:bg-white/[0.08] overflow-hidden">
              <div
                className={`h-full rounded-full transition-all duration-300 ${barColor}`}
                style={{ width: `${pct}%` }}
              />
            </div>
          </div>
        );
      })}
    </div>
  );
};
