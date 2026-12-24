import React, { useMemo } from 'react';
import { AlertTriangle, Compass, Lightbulb, ShoppingCart, Sparkles, Target, TrendingDown } from 'lucide-react';
import { AiProgressCard } from '../components/AiProgressCard';
import {
  buildHeldSectors,
  computeEntryPointSignal,
  computeWatchlistSignals,
} from '../utils/watchlistSignals';
import type {
  DiversificationSuggestions,
  PortfolioAdvice,
  PortfolioAdviceItem,
  PortfolioEvalSummary,
  PortfolioResponse,
  ProfileOut,
} from '../types/api';

const SUGGEST_PROGRESS_STEPS = [
  'Analyse de la répartition actuelle du portefeuille…',
  'Recherche de titres complémentaires…',
  'Finalisation des 3 recommandations…',
] as const;

const ADVISE_PROGRESS_STEPS = [
  'Synthèse des positions et scores…',
  'Élaboration des arbitrages et cibles…',
  "Finalisation du plan d'action…",
] as const;

const ADVISORY_PROGRESS_THRESHOLDS = [5, 15] as const;

interface AdvisorySettingsPageProps {
  profile: ProfileOut;
  portfolio: PortfolioResponse | null;
  suggestions: DiversificationSuggestions | null;
  advice: PortfolioAdvice | null;
  budgetInput: string;
  onBudgetInputChange: (value: string) => void;
  suggestLoading: boolean;
  suggestStartedAt?: number | null;
  suggestError: string | null;
  onRunSuggest: () => void;
  adviseLoading: boolean;
  adviseStartedAt?: number | null;
  adviseError: string | null;
  onRunAdvise: () => void;
  onSelectSymbol: (symbol: string, options?: { intent?: 'buy' }) => void;
}

const CRITICAL_SELL_SCORE_MAX = 39;

const ACTION_BADGE: Record<string, string> = {
  RENFORCER: 'bg-[#10B981]/15 text-[#10B981]',
  INITIER: 'bg-[#10B981]/15 text-[#10B981]',
  DIVERSIFIER: 'bg-[#6366F1]/15 text-[#6366F1]',
  CONSERVER: 'bg-[#F59E0B]/15 text-[#F59E0B]',
};

// Le rouge reste réservé aux alertes critiques (verdict VENDRE ou score <= 39) ;
// un allègement ou une vente d'arbitrage sur un titre encore viable s'affiche en ambre.
function isCriticalSell(
  action: PortfolioAdviceItem['action'],
  evaluation: PortfolioEvalSummary | null | undefined,
): boolean {
  if (action !== 'ALLEGER' && action !== 'VENDRE') {
    return false;
  }
  if (!evaluation) {
    return false;
  }
  return evaluation.verdict === 'VENDRE' || evaluation.score <= CRITICAL_SELL_SCORE_MAX;
}

function getActionBadgeClass(
  action: PortfolioAdviceItem['action'],
  evaluation: PortfolioEvalSummary | null | undefined,
): string {
  if (action === 'ALLEGER' || action === 'VENDRE') {
    return isCriticalSell(action, evaluation)
      ? 'bg-[#EF4444]/15 text-[#EF4444]'
      : 'bg-[#F59E0B]/15 text-[#F59E0B]';
  }
  return ACTION_BADGE[action] ?? 'bg-slate-200 dark:bg-white/10';
}

function formatPctFr(value: number): string {
  return new Intl.NumberFormat('fr-FR', {
    minimumFractionDigits: 0,
    maximumFractionDigits: 1,
  }).format(value);
}

function formatAmountDelta(amount: number, currency: string | null | undefined): string {
  const sign = amount > 0 ? '+' : '';
  const code = currency?.trim() || 'EUR';
  try {
    const formatted = new Intl.NumberFormat('fr-FR', {
      style: 'currency',
      currency: code,
      maximumFractionDigits: 0,
    }).format(amount);
    return `≈ ${sign}${formatted}`;
  } catch {
    const formatted = new Intl.NumberFormat('fr-FR', {
      maximumFractionDigits: 0,
    }).format(amount);
    return `≈ ${sign}${formatted} ${code}`;
  }
}

function formatAdviceTarget(
  rec: PortfolioAdviceItem,
  fallbackCurrency: string | null | undefined,
): string | null {
  const deltaText =
    rec.estimated_amount_delta != null &&
    Number.isFinite(rec.estimated_amount_delta) &&
    rec.estimated_amount_delta !== 0
      ? formatAmountDelta(rec.estimated_amount_delta, rec.currency ?? fallbackCurrency)
      : null;

  if (rec.allocation_pct != null && Number.isFinite(rec.allocation_pct)) {
    const base = `${formatPctFr(rec.allocation_pct)}\u00a0% du budget`;
    return deltaText ? `${base} · ${deltaText}` : base;
  }

  if (rec.target_weight_pct != null && Number.isFinite(rec.target_weight_pct)) {
    if (rec.target_weight_pct === 0 || rec.action === 'VENDRE') {
      const base = `Cible ${formatPctFr(rec.target_weight_pct)}\u00a0% · tout vendre`;
      return deltaText ? `${base} (${deltaText})` : base;
    }
    const base = `Cible ${formatPctFr(rec.target_weight_pct)}\u00a0%`;
    return deltaText ? `${base} · ${deltaText}` : base;
  }

  if (rec.action === 'VENDRE') {
    const base = 'Cible 0\u00a0% · tout vendre';
    return deltaText ? `${base} (${deltaText})` : base;
  }

  return deltaText;
}

export const AdvisorySettingsPage: React.FC<AdvisorySettingsPageProps> = ({
  profile,
  portfolio,
  suggestions,
  advice,
  budgetInput,
  onBudgetInputChange,
  suggestLoading,
  suggestStartedAt = null,
  suggestError,
  onRunSuggest,
  adviseLoading,
  adviseStartedAt = null,
  adviseError,
  onRunAdvise,
  onSelectSymbol,
}) => {
  const unevaluatedPositions = (portfolio?.positions ?? []).filter(
    (pos) => pos.evaluation == null,
  );
  const quotaExceededSymbols = unevaluatedPositions
    .filter((pos) => pos.quota_exceeded)
    .map((pos) => pos.symbol);
  const unevaluatedSymbols = unevaluatedPositions
    .filter((pos) => !pos.quota_exceeded)
    .map((pos) => pos.symbol);
  const isPortfolioPendingEval =
    unevaluatedSymbols.length > 0 || quotaExceededSymbols.length > 0;
  const formatSymbolList = (symbols: string[]): string => {
    const preview = symbols.slice(0, 5).join(', ');
    const suffix =
      symbols.length > 5
        ? ` (+${symbols.length - 5} autre${symbols.length - 5 > 1 ? 's' : ''})`
        : '';
    return `${preview}${suffix}`;
  };
  const pendingEvalMessage =
    quotaExceededSymbols.length > 0 && unevaluatedSymbols.length === 0
      ? `Quota mensuel d'analyses IA atteint : ${quotaExceededSymbols.length} position${quotaExceededSymbols.length > 1 ? 's' : ''} non évaluée${quotaExceededSymbols.length > 1 ? 's' : ''} (${formatSymbolList(quotaExceededSymbols)}).`
      : quotaExceededSymbols.length > 0
        ? `Quota mensuel d'analyses IA atteint (${formatSymbolList(quotaExceededSymbols)}) et ${unevaluatedSymbols.length} position${unevaluatedSymbols.length > 1 ? 's' : ''} en cours d'évaluation (${formatSymbolList(unevaluatedSymbols)}).`
        : `En attente de l'évaluation du portefeuille (${unevaluatedSymbols.length} position${unevaluatedSymbols.length > 1 ? 's' : ''} en cours d'évaluation : ${formatSymbolList(unevaluatedSymbols)}).`;

  const opportunities = useMemo(() => {
    if (!portfolio) {
      return [];
    }
    const heldSectors = buildHeldSectors(portfolio.positions);
    const adviceActionBySymbol = new Map<string, PortfolioAdviceItem['action']>();
    if (advice) {
      for (const rec of advice.recommendations) {
        adviceActionBySymbol.set(rec.symbol.trim().toUpperCase(), rec.action);
      }
    }
    const isBlockedByAdvice = (symbol: string): boolean => {
      const action = adviceActionBySymbol.get(symbol.trim().toUpperCase());
      return action === 'ALLEGER' || action === 'VENDRE';
    };
    const isConfirmedByAdvice = (symbol: string): boolean => {
      const action = adviceActionBySymbol.get(symbol.trim().toUpperCase());
      return action === 'RENFORCER' || action === 'INITIER';
    };
    type OpportunityItem = {
      symbol: string;
      name: string | null;
      source: 'held' | 'watchlist';
      overweight: boolean;
      score: number;
      tooltip: string;
      diversifies: boolean;
      confirmedByAi: boolean;
      sector: string | null;
    };
    const items: OpportunityItem[] = [];

    for (const pos of portfolio.positions) {
      if (isBlockedByAdvice(pos.symbol)) {
        continue;
      }
      const overweight =
        pos.exceeds_max_weight ||
        (pos.weight_pct != null && pos.weight_pct > profile.max_position_pct);
      const signal = computeEntryPointSignal({
        price:
          pos.native_price ??
          (pos.native_currency && pos.currency && pos.native_currency !== pos.currency
            ? null
            : pos.price),
        fifty_two_week_low: pos.fifty_two_week_low,
        fifty_two_week_high: pos.fifty_two_week_high,
        evaluation: pos.evaluation,
      });
      if (signal && pos.evaluation) {
        items.push({
          symbol: pos.symbol,
          name: pos.name,
          source: 'held',
          overweight,
          score: pos.evaluation.score,
          tooltip: signal.tooltip,
          diversifies: false,
          confirmedByAi: isConfirmedByAdvice(pos.symbol),
          sector: pos.sector,
        });
      }
    }

    for (const item of portfolio.watchlist) {
      if (isBlockedByAdvice(item.symbol)) {
        continue;
      }
      const signals = computeWatchlistSignals(item, heldSectors);
      if (signals.entryPoint && item.evaluation) {
        items.push({
          symbol: item.symbol,
          name: item.name,
          source: 'watchlist',
          overweight: false,
          score: item.evaluation.score,
          tooltip: signals.entryPoint.tooltip,
          diversifies: signals.diversifies,
          confirmedByAi: isConfirmedByAdvice(item.symbol),
          sector: item.sector,
        });
      }
    }

    return items.sort((a, b) => b.score - a.score || a.symbol.localeCompare(b.symbol));
  }, [advice, portfolio, profile.max_position_pct]);

  const handleSuggest = () => {
    onRunSuggest();
  };

  const handleAdvise = (e: React.FormEvent) => {
    e.preventDefault();
    onRunAdvise();
  };

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl sm:text-2xl font-bold tracking-tight">
            Conseil
          </h1>
          <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
            Points d&apos;entrée détectés à partir de vos évaluations IA, idées de diversification et plan d&apos;action personnalisé.
          </p>
        </div>
      </div>

      {/* Points d'entrée détectés (règles déterministes sur prix + score IA) */}
      {opportunities.length > 0 && (
        <section className="card-surface p-5 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Target className="w-4 h-4 text-[#10B981]" />
              <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                Points d&apos;entrée détectés ({opportunities.length})
              </h2>
            </div>
            <span className="text-[11px] text-slate-500 dark:text-[#94A3B8]">
              Filtre déterministe : prix + score IA
            </span>
          </div>
          <div className="divide-y divide-slate-200 dark:divide-white/[0.06] rounded-xl border border-slate-200 dark:border-white/[0.06] overflow-hidden">
            {opportunities.map((opp) => (
              <button
                key={`${opp.source}-${opp.symbol}`}
                type="button"
                onClick={() => onSelectSymbol(opp.symbol)}
                title={opp.tooltip}
                className="w-full text-left px-3.5 py-2.5 hover:bg-slate-50 dark:hover:bg-white/[0.03] transition-colors flex flex-wrap items-center justify-between gap-2"
              >
                <div className="min-w-0 flex flex-wrap items-center gap-1.5">
                  <span className="font-bold text-sm leading-tight">{opp.symbol}</span>
                  <span
                    className={`inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold shrink-0 ${
                      opp.source === 'held'
                        ? 'bg-[#6366F1]/15 text-[#6366F1]'
                        : 'bg-slate-100 dark:bg-white/[0.06] text-slate-600 dark:text-[#94A3B8]'
                    }`}
                  >
                    {opp.source === 'held' ? 'Détenue' : 'Suivie'}
                  </span>
                  {opp.name && (
                    <span className="text-xs text-slate-500 dark:text-[#94A3B8] truncate">
                      {opp.name}
                    </span>
                  )}
                  {opp.overweight && (
                    <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#EF4444]/15 text-[#EF4444] shrink-0">
                      <AlertTriangle className="w-3 h-3" />
                      &gt; {profile.max_position_pct}%
                    </span>
                  )}
                  <span className="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#10B981]/15 text-[#10B981] border border-[#10B981]/25 shrink-0">
                    Point d&apos;entrée
                  </span>
                  {opp.confirmedByAi && (
                    <span
                      title="Aligné avec votre dernier diagnostic IA"
                      className="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#10B981]/10 text-[#059669] dark:text-[#34D399] border border-[#10B981]/20 shrink-0"
                    >
                      Confirmé IA
                    </span>
                  )}
                  {opp.diversifies && (
                    <span
                      title={
                        opp.sector
                          ? `Secteur absent du portefeuille (${opp.sector})`
                          : 'Secteur absent du portefeuille'
                      }
                      className="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-semibold bg-[#6366F1]/15 text-[#6366F1] border border-[#6366F1]/25 shrink-0"
                    >
                      Diversifie
                    </span>
                  )}
                </div>
                <div className="text-right shrink-0">
                  <span className="text-xs font-semibold text-[#10B981] tabular-nums">
                    {opp.score}/100
                  </span>
                  <div className="text-[11px] text-slate-500 dark:text-[#94A3B8]">
                    {opp.tooltip.replace(/^Score\s+\d+\s*·\s*/, '')}
                  </div>
                </div>
              </button>
            ))}
          </div>
        </section>
      )}

      {/* Section Advise */}
      <section className="card-surface p-5 space-y-4">
        <div className="flex items-center gap-2">
          <Compass className="w-4 h-4 text-[#6366F1]" />
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Diagnostic &amp; Plan d&apos;action
          </h2>
        </div>

        <form onSubmit={handleAdvise} className="flex flex-wrap gap-2 items-center">
          <input
            type="number"
            min="1"
            step="any"
            value={budgetInput}
            onChange={(e) => onBudgetInputChange(e.target.value)}
            placeholder={`Budget optionnel (${profile.base_currency ?? 'EUR'})`}
            className="input-surface px-3.5 py-2 text-sm tabular-nums w-60"
          />
          <button
            type="submit"
            disabled={adviseLoading || isPortfolioPendingEval}
            title={isPortfolioPendingEval ? pendingEvalMessage : undefined}
            className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold transition-colors ${
              adviseLoading
                ? 'bg-[#6366F1]/15 text-[#4F46E5] dark:text-[#A5B4FC] border border-[#6366F1]/30 cursor-wait'
                : 'bg-[#6366F1] hover:bg-[#4F46E5] text-white disabled:opacity-50'
            }`}
          >
            {adviseLoading && <Sparkles className="w-3.5 h-3.5 animate-pulse shrink-0" />}
            {adviseLoading ? 'En cours…' : 'Lancer le diagnostic'}
          </button>
        </form>

        {adviseLoading && (
          <AiProgressCard
            title="Diagnostic de portefeuille en cours"
            startedAt={adviseStartedAt}
            steps={ADVISE_PROGRESS_STEPS}
            thresholds={ADVISORY_PROGRESS_THRESHOLDS}
            hint="Vous pouvez changer d'onglet : le diagnostic continue en arrière-plan."
          />
        )}

        {isPortfolioPendingEval && (
          <p className="text-xs rounded-lg px-3 py-2 bg-[#F59E0B]/10 text-[#F59E0B] border border-[#F59E0B]/25">
            {pendingEvalMessage}
          </p>
        )}

        {adviseError && <p className="text-xs text-[#EF4444]">{adviseError}</p>}

        {advice && (
          <div className="space-y-4 pt-2">
            <div className="rounded-xl p-4 bg-slate-50 dark:bg-[#0B0F17]/70 border border-slate-200 dark:border-white/[0.06]">
              <p className="text-sm leading-relaxed">{advice.diagnosis}</p>
            </div>
            <div className="space-y-2.5">
              {advice.recommendations.map((rec) => {
                const targetSummary = formatAdviceTarget(rec, profile.base_currency);
                const positionEval = portfolio?.positions.find(
                  (pos) => pos.symbol.trim().toUpperCase() === rec.symbol.trim().toUpperCase(),
                )?.evaluation;
                const criticalSell = isCriticalSell(rec.action, positionEval);
                return (
                <div
                  key={rec.symbol}
                  className="w-full text-left rounded-xl p-4 bg-slate-50 dark:bg-[#0B0F17]/70 border border-slate-200 dark:border-white/[0.06] hover:border-[#6366F1]/50 transition-colors space-y-2"
                >
                  <div className="flex items-start sm:items-center justify-between gap-3">
                    <button
                      type="button"
                      onClick={() => onSelectSymbol(rec.symbol)}
                      className="flex-1 min-w-0 flex flex-wrap items-center gap-2 text-left rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-[#6366F1]"
                    >
                      <span
                        className={`px-2 py-0.5 rounded-full text-[11px] font-bold ${getActionBadgeClass(
                          rec.action,
                          positionEval,
                        )}`}
                      >
                        {rec.action}
                      </span>
                      {targetSummary && (
                        <span className="text-xs font-medium tabular-nums text-slate-600 dark:text-[#CBD5E1]">
                          {targetSummary}
                        </span>
                      )}
                      <span className="font-bold text-sm">{rec.symbol}</span>
                      <span className="text-xs text-slate-500 dark:text-[#94A3B8]">
                        {rec.name} · {rec.sector}
                      </span>
                    </button>
                    <div className="shrink-0 flex items-center gap-2.5">
                      {rec.action === 'ALLEGER' || rec.action === 'VENDRE' ? (
                        <button
                          type="button"
                          onClick={() => onSelectSymbol(rec.symbol)}
                          className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
                            criticalSell
                              ? 'bg-[#EF4444] hover:bg-[#DC2626] text-white'
                              : 'bg-[#F59E0B] hover:bg-[#D97706] text-slate-950'
                          }`}
                        >
                          <TrendingDown className="w-3.5 h-3.5" />
                          {rec.action === 'VENDRE' ? 'Vendre' : 'Alléger'}
                        </button>
                      ) : rec.action === 'CONSERVER' ? (
                        <button
                          type="button"
                          onClick={() => onSelectSymbol(rec.symbol)}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-slate-200 hover:bg-slate-300 dark:bg-white/[0.08] dark:hover:bg-white/[0.14] text-slate-800 dark:text-[#F8FAFC] text-xs font-semibold transition-colors"
                        >
                          Voir
                        </button>
                      ) : (
                        <button
                          type="button"
                          onClick={() => onSelectSymbol(rec.symbol, { intent: 'buy' })}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#10B981] hover:bg-[#059669] text-white text-xs font-semibold transition-colors"
                        >
                          <ShoppingCart className="w-3.5 h-3.5" />
                          Acheter
                        </button>
                      )}
                    </div>
                  </div>
                  <p className="text-xs leading-relaxed text-slate-700 dark:text-[#F8FAFC]">
                    {rec.rationale}
                  </p>
                </div>
                );
              })}
            </div>
          </div>
        )}
      </section>

      {/* Section Suggest */}
      <section className="card-surface p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Lightbulb className="w-4 h-4 text-[#F59E0B]" />
            <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
              Idées de diversification (3 titres)
            </h2>
          </div>
          <button
            type="button"
            onClick={handleSuggest}
            disabled={suggestLoading || isPortfolioPendingEval}
            title={isPortfolioPendingEval ? pendingEvalMessage : undefined}
            className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold transition-colors ${
              suggestLoading
                ? 'bg-[#6366F1]/15 text-[#4F46E5] dark:text-[#A5B4FC] border border-[#6366F1]/30 cursor-wait'
                : 'bg-[#6366F1] hover:bg-[#4F46E5] text-white disabled:opacity-50'
            }`}
          >
            {suggestLoading && <Sparkles className="w-3.5 h-3.5 animate-pulse shrink-0" />}
            {suggestLoading ? 'En cours…' : 'Générer 3 idées'}
          </button>
        </div>

        {suggestLoading && (
          <AiProgressCard
            title="Génération de 3 idées de diversification"
            startedAt={suggestStartedAt}
            steps={SUGGEST_PROGRESS_STEPS}
            thresholds={ADVISORY_PROGRESS_THRESHOLDS}
            hint="Vous pouvez changer d'onglet : la recherche continue en arrière-plan."
          />
        )}

        {isPortfolioPendingEval && (
          <p className="text-xs rounded-lg px-3 py-2 bg-[#F59E0B]/10 text-[#F59E0B] border border-[#F59E0B]/25">
            {pendingEvalMessage}
          </p>
        )}

        {suggestError && (
          <p className="text-xs text-[#EF4444]">{suggestError}</p>
        )}

        {suggestions && (
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            {suggestions.ideas.map((idea) => (
              <div
                key={idea.symbol}
                className="flex flex-col justify-between text-left rounded-xl p-4 bg-slate-50 dark:bg-[#0B0F17]/70 border border-slate-200 dark:border-white/[0.06] hover:border-[#6366F1]/50 transition-colors space-y-3"
              >
                <button
                  type="button"
                  onClick={() => onSelectSymbol(idea.symbol)}
                  className="text-left space-y-1.5 w-full rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-[#6366F1]"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-bold text-sm">{idea.symbol}</span>
                    <span className="text-[11px] px-2 py-0.5 rounded-full bg-[#6366F1]/15 text-[#6366F1] truncate">
                      {idea.sector}
                    </span>
                  </div>
                  <div className="text-xs font-medium text-slate-600 dark:text-[#94A3B8]">
                    {idea.name}
                  </div>
                  <p className="text-xs leading-relaxed text-slate-700 dark:text-[#F8FAFC]">
                    {idea.rationale}
                  </p>
                </button>
                <div className="pt-1 flex justify-end">
                  <button
                    type="button"
                    onClick={() => onSelectSymbol(idea.symbol, { intent: 'buy' })}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#10B981] hover:bg-[#059669] text-white text-xs font-semibold transition-colors"
                  >
                    <ShoppingCart className="w-3.5 h-3.5" />
                    Acheter
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

    </div>
  );
};
