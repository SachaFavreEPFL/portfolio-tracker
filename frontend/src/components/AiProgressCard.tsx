import React, { useEffect, useState } from 'react';
import { Sparkles } from 'lucide-react';

export interface AiProgressCardProps {
  title: string;
  startedAt: number | null;
  steps: readonly string[];
  thresholds?: readonly number[];
  hint?: string;
}

const DEFAULT_THRESHOLDS: readonly number[] = [5, 15];

function computeElapsedSeconds(startedAt: number): number {
  return Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
}

function getStepIndex(
  elapsedSec: number,
  stepsLength: number,
  thresholds: readonly number[],
): number {
  if (stepsLength <= 1) return 0;
  let index = 0;
  for (let i = 0; i < thresholds.length && i < stepsLength - 1; i += 1) {
    if (elapsedSec >= thresholds[i]) {
      index = i + 1;
    }
  }
  return index;
}

export const AiProgressCard: React.FC<AiProgressCardProps> = ({
  title,
  startedAt,
  steps,
  thresholds = DEFAULT_THRESHOLDS,
  hint,
}) => {
  const [fallbackStart] = useState<number>(() => Date.now());
  const effectiveStart = startedAt ?? fallbackStart;

  const [elapsedSec, setElapsedSec] = useState<number>(() =>
    computeElapsedSeconds(effectiveStart),
  );

  useEffect(() => {
    setElapsedSec(computeElapsedSeconds(effectiveStart));
    const timer = window.setInterval(() => {
      setElapsedSec(computeElapsedSeconds(effectiveStart));
    }, 1000);
    return () => {
      window.clearInterval(timer);
    };
  }, [effectiveStart]);

  const currentStep =
    steps[getStepIndex(elapsedSec, steps.length, thresholds)] ?? 'Traitement en cours…';

  return (
    <div
      role="status"
      className="rounded-xl p-4 bg-[#6366F1]/[0.07] dark:bg-[#6366F1]/[0.12] border border-[#6366F1]/25 space-y-3 min-w-0"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex items-center gap-2.5 min-w-0">
          <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[#6366F1]/15 text-[#6366F1]">
            <Sparkles className="w-4 h-4 animate-pulse" />
          </span>
          <div className="min-w-0">
            <p className="text-sm font-semibold text-slate-900 dark:text-[#F8FAFC] leading-snug">
              {title}
            </p>
            <p
              aria-live="polite"
              aria-atomic="true"
              className="text-xs text-[#4F46E5] dark:text-[#A5B4FC] mt-0.5"
            >
              {currentStep}
            </p>
          </div>
        </div>
        <span
          aria-hidden="true"
          className="shrink-0 text-xs font-semibold tabular-nums text-[#6366F1] bg-[#6366F1]/10 px-2 py-0.5 rounded-full"
        >
          {elapsedSec}&nbsp;s
        </span>
      </div>

      <div
        aria-hidden="true"
        className="ai-progress-bar h-1.5 w-full bg-[#6366F1]/15"
      />

      {hint && (
        <p className="text-[11px] text-slate-500 dark:text-[#94A3B8] leading-relaxed">
          {hint}
        </p>
      )}
    </div>
  );
};
