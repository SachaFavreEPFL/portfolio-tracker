import React, { useMemo, useState } from 'react';
import { AlertTriangle, ArrowRight, Calculator, ChevronDown } from 'lucide-react';
import type { PortfolioResponse } from '../types/api';
import {
  MAX_SIMULATION_AMOUNT,
  parseSimulationAmount,
  simulateWhatIfBuy,
} from '../utils/whatIfSimulator';

const QUICK_AMOUNTS = [500, 1000, 2500, 5000] as const;

interface WhatIfSimulatorProps {
  portfolio: PortfolioResponse | null;
  symbol: string;
  price: number;
  currency: string | null | undefined;
  sector?: string | null;
  country?: string | null;
  score?: number | null;
  baseCurrency?: string | null;
  maxPositionPct?: number | null;
}

function formatPct(value: number): string {
  return `${value.toFixed(1).replace('.', ',')} %`;
}

function formatScore(value: number | null): string {
  if (value === null) return '—';
  return `${value.toFixed(1).replace('.', ',')} / 100`;
}

function formatShares(value: number): string {
  if (value >= 100) return value.toFixed(1).replace('.', ',');
  if (value >= 1) return value.toFixed(2).replace('.', ',');
  return value.toFixed(4).replace('.', ',');
}

function formatQuickAmount(value: number): string {
  return value.toLocaleString('fr-FR');
}

export const WhatIfSimulator: React.FC<WhatIfSimulatorProps> = ({
  portfolio,
  symbol,
  price,
  currency,
  sector = null,
  country = null,
  score = null,
  baseCurrency = null,
  maxPositionPct = null,
}) => {
  const [expanded, setExpanded] = useState(false);
  const [amountInput, setAmountInput] = useState('');

  const effectiveCurrency = (baseCurrency ?? portfolio?.currency ?? 'EUR').toUpperCase();
  const parsedAmount = useMemo(() => parseSimulationAmount(amountInput), [amountInput]);
  const hasInput = amountInput.trim().length > 0;
  const isInvalid = hasInput && parsedAmount === null;

  const result = useMemo(() => {
    if (parsedAmount === null) return null;
    return simulateWhatIfBuy({
      portfolio,
      symbol,
      amount: parsedAmount,
      price,
      currency,
      sector,
      country,
      score,
      baseCurrency: effectiveCurrency,
      maxPositionPct,
    });
  }, [
    portfolio,
    symbol,
    parsedAmount,
    price,
    currency,
    sector,
    country,
    score,
    effectiveCurrency,
    maxPositionPct,
  ]);

  return (
    <section className="card-surface overflow-hidden min-w-0">
      <button
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        className="w-full px-5 py-4 flex items-center justify-between gap-3 text-left hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors"
      >
        <div className="flex items-center gap-2.5 min-w-0">
          <Calculator className="w-4 h-4 text-[#6366F1] shrink-0" />
          <span className="text-sm font-semibold text-slate-900 dark:text-[#F8FAFC]">
            Simuler un achat
          </span>
          <span className="hidden sm:inline text-xs text-slate-500 dark:text-[#94A3B8]">
            Impact avant / après sans appel IA
          </span>
        </div>
        <ChevronDown
          className={`w-4 h-4 text-slate-400 dark:text-[#94A3B8] shrink-0 transition-transform ${
            expanded ? 'rotate-180' : ''
          }`}
        />
      </button>

      {expanded && (
        <div className="px-5 pb-5 pt-2 border-t border-slate-200 dark:border-white/[0.08] space-y-4 min-w-0">
          <div className="space-y-2.5">
            <div className="flex flex-wrap items-end gap-3">
              <div className="w-48 max-w-full">
                <label
                  htmlFor="what-if-amount-input"
                  className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1"
                >
                  Montant envisagé ({effectiveCurrency})
                </label>
                <input
                  id="what-if-amount-input"
                  type="number"
                  min="0.01"
                  max={MAX_SIMULATION_AMOUNT}
                  step="any"
                  inputMode="decimal"
                  value={amountInput}
                  onChange={(e) => setAmountInput(e.target.value)}
                  placeholder="ex. 1 000"
                  className="input-surface w-full px-3 py-2 text-sm tabular-nums"
                />
              </div>

              <div className="flex flex-wrap items-center gap-1.5 pb-0.5">
                {QUICK_AMOUNTS.map((preset) => {
                  const isActive = parsedAmount === preset;
                  return (
                    <button
                      key={preset}
                      type="button"
                      onClick={() => setAmountInput(String(preset))}
                      className={`px-2.5 py-1.5 rounded-lg text-xs font-medium tabular-nums border transition-colors ${
                        isActive
                          ? 'bg-[#6366F1]/15 text-[#6366F1] border-[#6366F1]/35'
                          : 'border-slate-200 dark:border-white/[0.1] text-slate-600 dark:text-[#94A3B8] hover:bg-slate-100 dark:hover:bg-white/[0.05]'
                      }`}
                    >
                      {formatQuickAmount(preset)}
                    </button>
                  );
                })}
              </div>
            </div>

            {isInvalid && (
              <p role="alert" className="text-xs text-[#EF4444]">
                Saisissez un montant strictement positif (max.{' '}
                {MAX_SIMULATION_AMOUNT.toLocaleString('fr-FR')} {effectiveCurrency}).
              </p>
            )}
          </div>

          {result && (
            <div className="space-y-3 min-w-0">
              {result.positionWeight.exceedsMaxWeight && (
                <div
                  role="alert"
                  className="inline-flex items-center gap-2 rounded-xl px-3 py-2 text-xs font-medium bg-[#F59E0B]/15 text-[#B45309] dark:text-[#FBBF24] border border-[#F59E0B]/30"
                >
                  <AlertTriangle className="w-4 h-4 shrink-0" />
                  <span>
                    Dépasse votre plafond de {formatPct(result.positionWeight.maxPositionPct)}
                  </span>
                </div>
              )}

              <div className="divide-y divide-slate-100 dark:divide-white/[0.06] rounded-xl border border-slate-200 dark:border-white/[0.08] bg-slate-50/70 dark:bg-[#0B0F17]/50 px-4">
                <div className="py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="text-slate-600 dark:text-[#94A3B8]">
                    Poids de {symbol.toUpperCase()}
                  </span>
                  <span className="inline-flex items-center gap-1.5 font-semibold tabular-nums text-slate-900 dark:text-[#F8FAFC]">
                    <span className="text-slate-500 dark:text-[#94A3B8] font-medium">
                      {formatPct(result.positionWeight.before)}
                    </span>
                    <ArrowRight className="w-3.5 h-3.5 text-slate-400" />
                    <span
                      className={
                        result.positionWeight.exceedsMaxWeight
                          ? 'text-[#D97706] dark:text-[#FBBF24]'
                          : undefined
                      }
                    >
                      {formatPct(result.positionWeight.after)}
                    </span>
                  </span>
                </div>

                {result.sectorExposure && (
                  <div className="py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span className="text-slate-600 dark:text-[#94A3B8]">
                      Secteur · {result.sectorExposure.label}
                    </span>
                    <span className="inline-flex items-center gap-1.5 font-semibold tabular-nums text-slate-900 dark:text-[#F8FAFC]">
                      <span className="text-slate-500 dark:text-[#94A3B8] font-medium">
                        {formatPct(result.sectorExposure.before)}
                      </span>
                      <ArrowRight className="w-3.5 h-3.5 text-slate-400" />
                      <span>{formatPct(result.sectorExposure.after)}</span>
                    </span>
                  </div>
                )}

                {result.countryExposure && (
                  <div className="py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span className="text-slate-600 dark:text-[#94A3B8]">
                      Pays · {result.countryExposure.label}
                    </span>
                    <span className="inline-flex items-center gap-1.5 font-semibold tabular-nums text-slate-900 dark:text-[#F8FAFC]">
                      <span className="text-slate-500 dark:text-[#94A3B8] font-medium">
                        {formatPct(result.countryExposure.before)}
                      </span>
                      <ArrowRight className="w-3.5 h-3.5 text-slate-400" />
                      <span>{formatPct(result.countryExposure.after)}</span>
                    </span>
                  </div>
                )}

                <div className="py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <div className="flex flex-col">
                    <span className="text-slate-600 dark:text-[#94A3B8]">
                      Score de santé global
                    </span>
                    {!result.healthScore.recalculated && (
                      <span className="text-[11px] text-slate-400 dark:text-[#94A3B8]/80">
                        Titre non évalué — score global non recalculé
                      </span>
                    )}
                  </div>
                  <span className="inline-flex items-center gap-1.5 font-semibold tabular-nums text-slate-900 dark:text-[#F8FAFC]">
                    <span className="text-slate-500 dark:text-[#94A3B8] font-medium">
                      {formatScore(result.healthScore.before)}
                    </span>
                    <ArrowRight className="w-3.5 h-3.5 text-slate-400" />
                    <span>{formatScore(result.healthScore.after)}</span>
                  </span>
                </div>
              </div>

              <p className="text-[11px] text-slate-500 dark:text-[#94A3B8] tabular-nums">
                Hypothèse : apport de nouveau capital (portefeuille total{' '}
                {result.totalBefore.toLocaleString('fr-FR', { maximumFractionDigits: 0 })} →{' '}
                {result.totalAfter.toLocaleString('fr-FR', { maximumFractionDigits: 0 })}{' '}
                {result.baseCurrency}).
                {result.estimatedShares !== null && (
                  <>
                    {' '}
                    ≈ {formatShares(result.estimatedShares)} actions (indicatif).
                  </>
                )}
              </p>
            </div>
          )}
        </div>
      )}
    </section>
  );
};
