import React, { useEffect, useState } from 'react';
import {
  CheckCircle2,
  Eye,
  ExternalLink,
  Search,
  ShieldAlert,
  ShoppingCart,
  Trash2,
  TrendingDown,
} from 'lucide-react';
import { ApiError, api } from '../api/client';
import { SubscoreBars } from '../components/SubscoreBars';
import { VerdictBadge } from '../components/VerdictBadge';
import type { EvalResponse, PortfolioResponse } from '../types/api';

interface StockDetailPageProps {
  selectedSymbol: string;
  portfolio: PortfolioResponse | null;
  onSelectSymbol: (symbol: string) => void;
  onPortfolioChanged: () => void;
}

function extractHostname(src: string): string | null {
  if (!/^https?:\/\//i.test(src)) return null;
  try {
    return new URL(src).hostname || null;
  } catch {
    return null;
  }
}

export const StockDetailPage: React.FC<StockDetailPageProps> = ({
  selectedSymbol,
  portfolio,
  onSelectSymbol,
  onPortfolioChanged,
}) => {
  const [symbolInput, setSymbolInput] = useState(selectedSymbol);
  const [evalData, setEvalData] = useState<EvalResponse | null>(null);
  const [evalLoading, setEvalLoading] = useState(false);
  const [evalError, setEvalError] = useState<string | null>(null);

  const [quantity, setQuantity] = useState('1');
  const [tradeLoading, setTradeLoading] = useState(false);
  const [tradeMessage, setTradeMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  const activeSymbol = (evalData?.symbol ?? selectedSymbol ?? '').toUpperCase();

  const currentPosition = portfolio?.positions.find(
    (p) => p.symbol.toUpperCase() === activeSymbol,
  );
  const isWatched = portfolio?.watchlist.some(
    (w) => w.symbol.toUpperCase() === activeSymbol,
  );

  const runEval = async (sym: string) => {
    const cleaned = sym.trim().toUpperCase();
    if (!cleaned) return;
    setEvalLoading(true);
    setEvalError(null);
    setTradeMessage(null);
    try {
      const res = await api.evaluateSymbol(cleaned);
      setEvalData(res);
    } catch (err) {
      setEvalError(
        err instanceof ApiError
          ? err.message
          : `Impossible d'évaluer ${cleaned}.`,
      );
      setEvalData(null);
    } finally {
      setEvalLoading(false);
    }
  };

  useEffect(() => {
    if (selectedSymbol) {
      setSymbolInput(selectedSymbol);
      void runEval(selectedSymbol);
    } else {
      setSymbolInput('');
      setEvalData(null);
      setEvalError(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedSymbol]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = symbolInput.trim().toUpperCase();
    if (!cleaned) return;
    if (cleaned !== selectedSymbol.trim().toUpperCase()) {
      onSelectSymbol(cleaned);
    } else {
      void runEval(cleaned);
    }
  };

  const handleTrade = async (action: 'buy' | 'sell' | 'watch' | 'remove') => {
    const sym = (symbolInput || activeSymbol).trim().toUpperCase();
    if (!sym) return;
    setTradeLoading(true);
    setTradeMessage(null);

    try {
      if (action === 'buy') {
        const qty = Number(quantity);
        if (!Number.isFinite(qty) || qty <= 0) {
          setTradeMessage({ type: 'err', text: 'Quantité invalide.' });
          return;
        }
        const res = await api.buyPosition({ symbol: sym, quantity: qty });
        setTradeMessage({ type: 'ok', text: res.message });
      } else if (action === 'sell') {
        const qty = Number(quantity);
        if (!Number.isFinite(qty) || qty <= 0) {
          setTradeMessage({ type: 'err', text: 'Quantité invalide.' });
          return;
        }
        const res = await api.sellPosition({ symbol: sym, quantity: qty });
        setTradeMessage({ type: 'ok', text: res.message });
      } else if (action === 'watch') {
        const res = await api.watchSymbol({ symbol: sym });
        setTradeMessage({ type: 'ok', text: res.message });
      } else {
        const res = await api.removeSymbol(sym);
        setTradeMessage({ type: 'ok', text: res.message });
      }
      onPortfolioChanged();
    } catch (err) {
      setTradeMessage({
        type: 'err',
        text: err instanceof ApiError ? err.message : "Échec de l'opération.",
      });
    } finally {
      setTradeLoading(false);
    }
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl sm:text-2xl font-bold tracking-tight">Actions &amp; Évaluation</h1>
        <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
          Analyse fondamentale IA sur 100 points et gestion rapide des positions.
        </p>
      </div>

      {/* Barre de recherche */}
      <form onSubmit={handleSearchSubmit} className="flex gap-2">
        <div className="relative flex-1">
          <Search className="w-4 h-4 text-slate-400 dark:text-[#94A3B8] absolute left-3.5 top-1/2 -translate-y-1/2" />
          <input
            type="text"
            value={symbolInput}
            onChange={(e) => setSymbolInput(e.target.value.toUpperCase())}
            placeholder="Symbole boursier (ex. AAPL, MC.PA, MSFT)"
            className="input-surface w-full pl-10 pr-4 py-2.5 text-sm font-medium uppercase"
          />
        </div>
        <button
          type="submit"
          disabled={evalLoading}
          className="px-5 py-2.5 rounded-xl bg-[#6366F1] hover:bg-[#4F46E5] text-white text-sm font-semibold transition-colors disabled:opacity-50"
        >
          {evalLoading ? 'Analyse…' : 'Analyser'}
        </button>
      </form>

      {/* Opérations rapides */}
      <section className="card-surface p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Opérations rapides · {symbolInput || '—'}
          </h2>
          {currentPosition ? (
            <span className="text-xs font-medium text-[#10B981] tabular-nums">
              Détenu : {currentPosition.shares} actions
            </span>
          ) : isWatched ? (
            <span className="text-xs font-medium text-[#3B82F6]">Dans la watchlist</span>
          ) : null}
        </div>

        <div className="flex flex-wrap items-end gap-3">
          <div className="w-32">
            <label className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1">
              Quantité
            </label>
            <input
              type="number"
              min="0.0001"
              step="any"
              value={quantity}
              onChange={(e) => setQuantity(e.target.value)}
              className="input-surface w-full px-3 py-2 text-sm tabular-nums"
            />
          </div>

          <button
            type="button"
            disabled={tradeLoading}
            onClick={() => handleTrade('buy')}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#10B981] hover:bg-[#059669] text-white text-sm font-semibold transition-colors disabled:opacity-50"
          >
            <ShoppingCart className="w-4 h-4" />
            Acheter
          </button>

          <button
            type="button"
            disabled={tradeLoading}
            onClick={() => handleTrade('sell')}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#EF4444]/15 hover:bg-[#EF4444]/25 text-[#EF4444] border border-[#EF4444]/30 text-sm font-semibold transition-colors disabled:opacity-50"
          >
            <TrendingDown className="w-4 h-4" />
            Vendre
          </button>

          <button
            type="button"
            disabled={tradeLoading}
            onClick={() => handleTrade('watch')}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#3B82F6]/15 hover:bg-[#3B82F6]/25 text-[#3B82F6] border border-[#3B82F6]/30 text-sm font-semibold transition-colors disabled:opacity-50"
          >
            <Eye className="w-4 h-4" />
            Suivre
          </button>

          <button
            type="button"
            disabled={tradeLoading}
            onClick={() => handleTrade('remove')}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl border border-slate-300 dark:border-white/[0.1] text-slate-600 dark:text-[#94A3B8] hover:text-[#EF4444] text-sm font-medium transition-colors disabled:opacity-50"
          >
            <Trash2 className="w-4 h-4" />
            Retirer
          </button>
        </div>

        {tradeMessage && (
          <div
            role="status"
            className={`rounded-xl px-4 py-2.5 text-xs font-medium ${
              tradeMessage.type === 'ok'
                ? 'bg-[#10B981]/15 text-[#10B981] border border-[#10B981]/30'
                : 'bg-[#EF4444]/15 text-[#EF4444] border border-[#EF4444]/30'
            }`}
          >
            {tradeMessage.text}
          </div>
        )}
      </section>

      {evalError && (
        <div
          role="alert"
          className="rounded-xl border border-[#EF4444]/30 bg-[#EF4444]/10 px-4 py-3 text-sm text-[#EF4444]"
        >
          {evalError}
        </div>
      )}

      {/* Résultat Eval */}
      {evalData && (
        <section className="card-surface p-5 sm:p-6 space-y-6">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-slate-200 dark:border-white/[0.08] pb-4">
            <div>
              <div className="flex items-center gap-2.5">
                <h2 className="text-xl font-bold tracking-tight">{evalData.symbol}</h2>
                {evalData.stock.name && (
                  <span className="text-sm text-slate-500 dark:text-[#94A3B8]">
                    {evalData.stock.name}
                  </span>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-3 mt-1 text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums">
                {evalData.stock.price != null && (
                  <span className="font-semibold text-slate-900 dark:text-[#F8FAFC]">
                    {evalData.stock.price.toFixed(2)} {evalData.stock.currency ?? ''}
                  </span>
                )}
                {evalData.stock.sector && <span>· {evalData.stock.sector}</span>}
                <span>
                  · {evalData.cached ? 'Catalogue en cache' : 'Analyse fraîche'} (
                  {new Date(evalData.updated_at).toLocaleDateString('fr-FR')})
                </span>
              </div>
            </div>

            <VerdictBadge
              verdict={evalData.evaluation.verdict}
              score={evalData.evaluation.score}
              size="md"
            />
          </div>

          {evalData.evaluation.breakdown && (
            <div className="space-y-2">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                Sous-scores (sur 25)
              </h3>
              <SubscoreBars breakdown={evalData.evaluation.breakdown} />
            </div>
          )}

          <div className="space-y-2">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
              Synthèse
            </h3>
            <p className="text-sm leading-relaxed text-slate-700 dark:text-[#F8FAFC]">
              {evalData.evaluation.summary}
            </p>
            {evalData.evaluation.comment && (
              <p className="text-xs text-slate-500 dark:text-[#94A3B8] italic">
                {evalData.evaluation.comment}
              </p>
            )}
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="rounded-xl p-4 bg-[#10B981]/[0.06] border border-[#10B981]/20 space-y-2">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-[#10B981]">
                <CheckCircle2 className="w-4 h-4" />
                Forces
              </h3>
              <ul className="space-y-1.5 text-xs text-slate-700 dark:text-[#F8FAFC]">
                {evalData.evaluation.strengths.map((item, idx) => (
                  <li key={idx} className="leading-relaxed">
                    • {item}
                  </li>
                ))}
              </ul>
            </div>

            <div className="rounded-xl p-4 bg-[#EF4444]/[0.06] border border-[#EF4444]/20 space-y-2">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-[#EF4444]">
                <ShieldAlert className="w-4 h-4" />
                Risques
              </h3>
              <ul className="space-y-1.5 text-xs text-slate-700 dark:text-[#F8FAFC]">
                {evalData.evaluation.risks.map((item, idx) => (
                  <li key={idx} className="leading-relaxed">
                    • {item}
                  </li>
                ))}
              </ul>
            </div>
          </div>

          {evalData.evaluation.sources.length > 0 && (
            <div className="pt-2 border-t border-slate-200 dark:border-white/[0.08]">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8] mb-2">
                Sources
              </h3>
              <ul className="flex flex-wrap gap-2">
                {evalData.evaluation.sources.map((src, idx) => {
                  const hostname = extractHostname(src);
                  return hostname ? (
                    <li key={idx}>
                      <a
                        href={src}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 text-xs px-2.5 py-1 rounded-lg bg-slate-100 dark:bg-white/[0.05] text-[#6366F1] hover:underline"
                      >
                        <ExternalLink className="w-3 h-3" />
                        {hostname}
                      </a>
                    </li>
                  ) : (
                    <li
                      key={idx}
                      className="text-xs px-2.5 py-1 rounded-lg bg-slate-100 dark:bg-white/[0.05] text-slate-600 dark:text-[#94A3B8]"
                    >
                      {src}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
        </section>
      )}
    </div>
  );
};
