import React from 'react';

export type Verdict = 'ACHAT' | 'CONSERVER' | 'VENDRE';

interface VerdictBadgeProps {
  verdict?: Verdict | string | null;
  score?: number | null;
  size?: 'sm' | 'md';
  quotaExceeded?: boolean;
}

const VERDICT_STYLES: Record<string, string> = {
  ACHAT: 'bg-[#10B981]/15 text-[#10B981] border-[#10B981]/30',
  CONSERVER: 'bg-[#F59E0B]/15 text-[#F59E0B] border-[#F59E0B]/30',
  VENDRE: 'bg-[#EF4444]/15 text-[#EF4444] border-[#EF4444]/30',
};

export const VerdictBadge: React.FC<VerdictBadgeProps> = ({
  verdict,
  score,
  size = 'sm',
  quotaExceeded = false,
}) => {
  if (!verdict && score == null) {
    if (quotaExceeded) {
      return (
        <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-[#F59E0B]/15 text-[#F59E0B] border border-[#F59E0B]/30 whitespace-nowrap">
          Quota atteint
        </span>
      );
    }
    return (
      <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-slate-200/70 dark:bg-white/[0.06] text-slate-500 dark:text-[#94A3B8] whitespace-nowrap">
        En cours d&apos;évaluation
      </span>
    );
  }

  const normalized = verdict ? verdict.toUpperCase() : '';
  const style =
    VERDICT_STYLES[normalized] ??
    'bg-slate-200/70 dark:bg-white/[0.08] text-slate-700 dark:text-[#94A3B8] border-slate-300 dark:border-white/[0.1]';

  const padding = size === 'md' ? 'px-3 py-1 text-sm' : 'px-2.5 py-0.5 text-xs';

  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border font-semibold tracking-tight ${padding} ${style}`}
    >
      {normalized && <span>{normalized}</span>}
      {score != null && (
        <span className="tabular-nums opacity-90">{score}/100</span>
      )}
    </span>
  );
};
