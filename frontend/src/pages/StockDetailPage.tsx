import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  CheckCircle2,
  ChevronDown,
  Eye,
  ExternalLink,
  Search,
  ShieldAlert,
  ShoppingCart,
  Sparkles,
  Trash2,
  TrendingDown,
} from 'lucide-react';
import { ApiError, api } from '../api/client';
import { AiProgressCard } from '../components/AiProgressCard';
import { EtfDetailsCard } from '../components/EtfDetailsCard';
import { SubscoreBars } from '../components/SubscoreBars';
import { VerdictBadge } from '../components/VerdictBadge';
import { WhatIfSimulator } from '../components/WhatIfSimulator';
import type {
  EvalResponse,
  PortfolioResponse,
  QuotaStatus,
  StockSearchResponse,
  TickerIndexEntry,
} from '../types/api';

const EVAL_PROGRESS_STEPS = [
  'Récupération des données financières…',
  'Analyse des fondamentaux et de la valorisation…',
  "Recherche d'actualités et rédaction du verdict…",
] as const;

const EVAL_PROGRESS_THRESHOLDS = [4, 12] as const;

function formatResetDateFr(isoString: string): string {
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) {
    return isoString;
  }
  const formatted = date.toLocaleDateString('fr-FR', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  });
  return formatted.replace(/^1\s/, '1er ');
}

interface StockDetailPageProps {
  selectedSymbol: string;
  intent?: 'buy' | null;
  onIntentConsumed?: () => void;
  portfolio: PortfolioResponse | null;
  baseCurrency?: string | null;
  maxPositionPct?: number | null;
  quota?: QuotaStatus | null;
  evalJob: { symbol: string; startedAt: number } | null;
  evalResult: EvalResponse | null;
  evalError: { symbol: string; message: string } | null;
  onEvaluateSymbol: (symbol: string) => void;
  onOpenProfile?: () => void;
  onSelectSymbol: (symbol: string) => void;
  onPortfolioChanged: () => void;
}

const TICKER_INDEX_STORAGE_KEY = 'pt_ticker_index_v2';
const MAX_SUGGESTIONS = 8;

let tickerIndexMemoryCache: TickerIndexEntry[] | null = null;
let tickerIndexFetchPromise: Promise<TickerIndexEntry[]> | null = null;

async function loadTickerIndex(): Promise<TickerIndexEntry[]> {
  if (tickerIndexMemoryCache) {
    return tickerIndexMemoryCache;
  }

  try {
    const raw = window.sessionStorage.getItem(TICKER_INDEX_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as unknown;
      if (Array.isArray(parsed) && parsed.length > 0) {
        tickerIndexMemoryCache = parsed as TickerIndexEntry[];
        return tickerIndexMemoryCache;
      }
    }
  } catch {
    // sessionStorage indisponible ou JSON invalide
  }

  if (!tickerIndexFetchPromise) {
    tickerIndexFetchPromise = api
      .getTickerIndex()
      .then((entries) => {
        const valid = Array.isArray(entries) ? entries : [];
        if (valid.length > 0) {
          tickerIndexMemoryCache = valid;
          try {
            window.sessionStorage.setItem(
              TICKER_INDEX_STORAGE_KEY,
              JSON.stringify(valid),
            );
          } catch {
            // Quota sessionStorage dépassé : cache mémoire suffisant
          }
        }
        return valid;
      })
      .catch(() => [])
      .finally(() => {
        tickerIndexFetchPromise = null;
      });
  }

  return tickerIndexFetchPromise;
}

function normalizeSearchText(value: string): string {
  return value
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .trim();
}

function filterTickerSuggestions(
  index: TickerIndexEntry[],
  query: string,
): TickerIndexEntry[] {
  const raw = query.trim();
  if (!raw || index.length === 0) return [];

  const upperQuery = raw.toUpperCase();
  const normQuery = normalizeSearchText(raw);
  const tokens = normQuery.split(/\s+/).filter(Boolean);

  const matches: Array<{ tier: number; entry: TickerIndexEntry }> = [];

  for (const entry of index) {
    const sym = entry.s.toUpperCase();
    const normName = normalizeSearchText(entry.n);

    let tier = -1;
    if (sym === upperQuery) {
      tier = 0;
    } else if (sym.startsWith(upperQuery)) {
      tier = 1;
    } else if (normQuery && normName.startsWith(normQuery)) {
      tier = 2;
    } else if (sym.includes(upperQuery)) {
      tier = 3;
    } else if (normQuery && normName.includes(normQuery)) {
      tier = 4;
    } else if (
      tokens.length > 1 &&
      tokens.every((tok) => normName.includes(tok))
    ) {
      tier = 5;
    }

    if (tier >= 0) {
      matches.push({ tier, entry });
    }
  }

  matches.sort((a, b) => {
    if (a.tier !== b.tier) return a.tier - b.tier;
    if (a.entry.s.length !== b.entry.s.length) {
      return a.entry.s.length - b.entry.s.length;
    }
    return a.entry.s.localeCompare(b.entry.s);
  });

  return matches.slice(0, MAX_SUGGESTIONS).map((m) => m.entry);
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
  intent = null,
  onIntentConsumed,
  portfolio,
  baseCurrency = null,
  maxPositionPct = null,
  quota = null,
  evalJob,
  evalResult,
  evalError,
  onEvaluateSymbol,
  onOpenProfile,
  onSelectSymbol,
  onPortfolioChanged,
}) => {
  const [symbolInput, setSymbolInput] = useState(selectedSymbol);
  const [searchData, setSearchData] = useState<StockSearchResponse | null>(null);
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [evalCached, setEvalCached] = useState<boolean | null>(null);
  const [showSources, setShowSources] = useState(false);

  const [quantity, setQuantity] = useState('1');
  const [tradeLoading, setTradeLoading] = useState(false);
  const [tradeMessage, setTradeMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  const [tickerIndex, setTickerIndex] = useState<TickerIndexEntry[]>(
    () => tickerIndexMemoryCache ?? [],
  );
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);

  const searchContainerRef = useRef<HTMLDivElement | null>(null);
  const quickOpsRef = useRef<HTMLElement | null>(null);
  const quantityInputRef = useRef<HTMLInputElement | null>(null);
  const searchRequestSeqRef = useRef(0);
  const tradeRequestSeqRef = useRef(0);

  const activeSymbol = (searchData?.symbol ?? selectedSymbol ?? '').toUpperCase();
  const isEvalRunningForCurrent =
    evalJob !== null && evalJob.symbol.toUpperCase() === activeSymbol;
  const isAnotherEvalRunning = evalJob !== null && !isEvalRunningForCurrent;
  const currentEvalError =
    evalError && evalError.symbol.toUpperCase() === activeSymbol
      ? evalError.message
      : null;
  const isSymbolCountedInQuota =
    quota !== null && activeSymbol !== '' && quota.symbols.includes(activeSymbol);
  const showLowQuotaWarning =
    quota !== null && quota.remaining > 0 && quota.remaining <= 3;
  const showQuotaExhaustedWarning =
    quota !== null && quota.remaining === 0 && !isSymbolCountedInQuota;

  const currentPosition = portfolio?.positions.find(
    (p) => p.symbol.toUpperCase() === activeSymbol,
  );
  const isWatched = portfolio?.watchlist.some(
    (w) => w.symbol.toUpperCase() === activeSymbol,
  );

  const runSearch = async (sym: string, options?: { deferRefresh?: boolean }) => {
    const cleaned = sym.trim().toUpperCase();
    if (!cleaned) return;
    const reqId = ++searchRequestSeqRef.current;
    // Toute nouvelle recherche invalide un trade encore en vol sur l'ancien titre.
    tradeRequestSeqRef.current += 1;
    setSearchLoading(true);
    setTradeLoading(false);
    setSearchError(null);
    setEvalCached(null);
    setShowSources(false);
    setTradeMessage(null);
    try {
      const res = await api.searchStock(cleaned, options);
      if (reqId !== searchRequestSeqRef.current) return;
      setSearchData(res);
    } catch (err) {
      if (reqId !== searchRequestSeqRef.current) return;
      setSearchError(
        err instanceof ApiError
          ? err.message
          : `Impossible de trouver ${cleaned}.`,
      );
      setSearchData(null);
    } finally {
      if (reqId === searchRequestSeqRef.current) {
        setSearchLoading(false);
      }
    }
  };

  useEffect(() => {
    if (!evalResult) return;
    const resSym = evalResult.symbol.toUpperCase();
    if (resSym !== activeSymbol) return;
    setSearchData((prev) => {
      if (!prev || prev.symbol.toUpperCase() !== resSym) {
        return {
          symbol: evalResult.symbol,
          stock: evalResult.stock,
          market_updated_at: evalResult.updated_at,
          evaluation: evalResult.evaluation,
          evaluation_updated_at: evalResult.updated_at,
        };
      }
      if (prev.evaluation_updated_at === evalResult.updated_at && prev.evaluation !== null) {
        return prev;
      }
      return {
        symbol: evalResult.symbol,
        stock: evalResult.stock,
        market_updated_at: prev.market_updated_at || evalResult.updated_at,
        evaluation: evalResult.evaluation,
        evaluation_updated_at: evalResult.updated_at,
      };
    });
    setEvalCached(evalResult.cached);
    setShowSources(false);
  }, [evalResult, activeSymbol]);

  useEffect(() => {
    let cancelled = false;
    void loadTickerIndex().then((entries) => {
      if (!cancelled && entries.length > 0) {
        setTickerIndex(entries);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (
        searchContainerRef.current &&
        !searchContainerRef.current.contains(event.target as Node)
      ) {
        setDropdownOpen(false);
        setActiveIndex(-1);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const suggestions = useMemo(
    () => filterTickerSuggestions(tickerIndex, symbolInput),
    [tickerIndex, symbolInput],
  );

  useEffect(() => {
    setActiveIndex(-1);
  }, [suggestions]);

  useEffect(() => {
    setDropdownOpen(false);
    setActiveIndex(-1);
    if (selectedSymbol) {
      setSymbolInput(selectedSymbol);
      void runSearch(selectedSymbol, { deferRefresh: true });
    } else {
      searchRequestSeqRef.current += 1;
      tradeRequestSeqRef.current += 1;
      setSearchLoading(false);
      setTradeLoading(false);
      setTradeMessage(null);
      setSymbolInput('');
      setSearchData(null);
      setSearchError(null);
      setEvalCached(null);
      setShowSources(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedSymbol]);

  useEffect(() => {
    if (intent === 'buy' && selectedSymbol) {
      const timer = window.setTimeout(() => {
        quickOpsRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        quantityInputRef.current?.focus();
        quantityInputRef.current?.select();
        onIntentConsumed?.();
      }, 50);
      return () => window.clearTimeout(timer);
    }
  }, [intent, selectedSymbol, onIntentConsumed]);

  const triggerStockSearch = (sym: string) => {
    const cleaned = sym.trim().toUpperCase();
    if (!cleaned) return;
    setDropdownOpen(false);
    setActiveIndex(-1);
    if (cleaned !== selectedSymbol.trim().toUpperCase()) {
      onSelectSymbol(cleaned);
    } else {
      void runSearch(cleaned);
    }
  };

  const handleSelectSuggestion = (entry: TickerIndexEntry) => {
    setSymbolInput(entry.s);
    triggerStockSearch(entry.s);
  };

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (dropdownOpen && activeIndex >= 0 && activeIndex < suggestions.length) {
      handleSelectSuggestion(suggestions[activeIndex]);
      return;
    }
    triggerStockSearch(symbolInput);
  };

  const handleSearchKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (!dropdownOpen || suggestions.length === 0) {
      if (e.key === 'ArrowDown' && suggestions.length > 0) {
        setDropdownOpen(true);
        setActiveIndex(0);
        e.preventDefault();
      }
      return;
    }

    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setActiveIndex((prev) => (prev + 1) % suggestions.length);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setActiveIndex((prev) => (prev <= 0 ? suggestions.length - 1 : prev - 1));
    } else if (e.key === 'Escape') {
      e.preventDefault();
      setDropdownOpen(false);
      setActiveIndex(-1);
    }
  };

  const handleTrade = async (action: 'buy' | 'sell' | 'watch' | 'remove') => {
    const sym = activeSymbol.trim().toUpperCase();
    if (!sym) return;
    const reqId = ++tradeRequestSeqRef.current;
    setTradeLoading(true);
    setTradeMessage(null);

    try {
      if (action === 'buy') {
        const qty = Number(quantity);
        if (!Number.isFinite(qty) || qty <= 0) {
          if (reqId === tradeRequestSeqRef.current) {
            setTradeMessage({ type: 'err', text: 'Quantité invalide.' });
          }
          return;
        }
        const res = await api.buyPosition({ symbol: sym, quantity: qty });
        if (reqId !== tradeRequestSeqRef.current) return;
        setTradeMessage({ type: 'ok', text: res.message });
      } else if (action === 'sell') {
        const qty = Number(quantity);
        if (!Number.isFinite(qty) || qty <= 0) {
          if (reqId === tradeRequestSeqRef.current) {
            setTradeMessage({ type: 'err', text: 'Quantité invalide.' });
          }
          return;
        }
        const res = await api.sellPosition({ symbol: sym, quantity: qty });
        if (reqId !== tradeRequestSeqRef.current) return;
        setTradeMessage({ type: 'ok', text: res.message });
      } else if (action === 'watch') {
        const res = await api.watchSymbol({ symbol: sym });
        if (reqId !== tradeRequestSeqRef.current) return;
        setTradeMessage({ type: 'ok', text: res.message });
      } else {
        const res = await api.removeSymbol(sym);
        if (reqId !== tradeRequestSeqRef.current) return;
        setTradeMessage({ type: 'ok', text: res.message });
      }
      onPortfolioChanged();
    } catch (err) {
      if (reqId !== tradeRequestSeqRef.current) return;
      setTradeMessage({
        type: 'err',
        text: err instanceof ApiError ? err.message : "Échec de l'opération.",
      });
    } finally {
      if (reqId === tradeRequestSeqRef.current) {
        setTradeLoading(false);
      }
    }
  };

  return (
    <div className="space-y-6 min-w-0">
      <div>
        <h1 className="text-xl sm:text-2xl font-bold tracking-tight">Actions &amp; Évaluation</h1>
        <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
          Recherche marché instantanée, analyse fondamentale IA sur 100 points et gestion des positions.
        </p>
      </div>

      {/* Barre de recherche */}
      <form onSubmit={handleSearchSubmit} className="flex gap-2 min-w-0">
        <div ref={searchContainerRef} className="relative flex-1 min-w-0">
          <Search className="w-4 h-4 text-slate-400 dark:text-[#94A3B8] absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none" />
          <input
            type="text"
            role="combobox"
            aria-expanded={dropdownOpen && suggestions.length > 0}
            aria-controls="ticker-autocomplete-listbox"
            aria-activedescendant={
              activeIndex >= 0 && suggestions[activeIndex]
                ? `ticker-option-${suggestions[activeIndex].s}`
                : undefined
            }
            aria-autocomplete="list"
            autoComplete="off"
            value={symbolInput}
            onChange={(e) => {
              setSymbolInput(e.target.value);
              setDropdownOpen(true);
            }}
            onFocus={() => {
              if (symbolInput.trim() && suggestions.length > 0) {
                setDropdownOpen(true);
              }
            }}
            onKeyDown={handleSearchKeyDown}
            placeholder="Symbole ou nom (ex. AAPL, Amazon, CW8.PA)"
            className="input-surface w-full pl-10 pr-4 py-2.5 text-sm font-medium"
          />

          {dropdownOpen && suggestions.length > 0 && (
            <ul
              id="ticker-autocomplete-listbox"
              role="listbox"
              aria-label="Suggestions de titres"
              className="absolute left-0 right-0 top-full mt-1.5 z-30 max-h-80 overflow-y-auto rounded-xl bg-white dark:bg-[#131A26] border border-slate-200 dark:border-white/[0.1] shadow-lg divide-y divide-slate-100 dark:divide-white/[0.06]"
            >
              {suggestions.map((entry, idx) => {
                const isActive = idx === activeIndex;
                return (
                  <li
                    key={entry.s}
                    id={`ticker-option-${entry.s}`}
                    role="option"
                    aria-selected={isActive}
                  >
                    <button
                      type="button"
                      onClick={() => handleSelectSuggestion(entry)}
                      onMouseEnter={() => setActiveIndex(idx)}
                      className={`w-full px-3.5 py-2.5 flex items-center justify-between gap-3 text-left transition-colors ${
                        isActive
                          ? 'bg-[#6366F1]/10 dark:bg-[#6366F1]/20'
                          : 'hover:bg-slate-50 dark:hover:bg-white/[0.04]'
                      }`}
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <span className="font-bold text-sm text-slate-900 dark:text-[#F8FAFC] shrink-0 tabular-nums">
                          {entry.s}
                        </span>
                        <span className="text-xs text-slate-600 dark:text-[#94A3B8] truncate">
                          {entry.n}
                        </span>
                      </div>
                      <div className="flex items-center gap-1.5 shrink-0">
                        {entry.t && (
                          <span
                            className={`px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase tracking-wide ${
                              entry.t.toUpperCase() === 'ETF'
                                ? 'bg-[#6366F1]/15 text-[#6366F1] border border-[#6366F1]/25'
                                : 'bg-slate-100 dark:bg-white/[0.07] text-slate-600 dark:text-[#94A3B8]'
                            }`}
                          >
                            {entry.t}
                          </span>
                        )}
                        {entry.e && (
                          <span className="text-[11px] font-medium text-slate-400 dark:text-[#94A3B8]/80">
                            {entry.e}
                          </span>
                        )}
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
        <button
          type="submit"
          disabled={searchLoading}
          className="shrink-0 px-4 sm:px-5 py-2.5 rounded-xl bg-[#6366F1] hover:bg-[#4F46E5] text-white text-sm font-semibold transition-colors disabled:opacity-50"
        >
          {searchLoading ? 'Recherche…' : 'Rechercher'}
        </button>
      </form>

      {/* Opérations rapides */}
      <section ref={quickOpsRef} className="card-surface p-5 space-y-4 min-w-0">
        <div className="flex flex-wrap items-center justify-between gap-2 min-w-0">
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Opérations rapides · {activeSymbol || '—'}
          </h2>
          {currentPosition ? (
            <span className="text-xs font-medium text-[#10B981] tabular-nums">
              Détenu : {currentPosition.shares} actions
            </span>
          ) : isWatched ? (
            <span className="text-xs font-medium text-[#3B82F6]">Dans la watchlist</span>
          ) : null}
        </div>

        <div className="flex flex-wrap items-end gap-3 min-w-0">
          <div className="w-32">
            <label
              htmlFor="quick-trade-quantity"
              className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1"
            >
              Quantité
            </label>
            <input
              id="quick-trade-quantity"
              ref={quantityInputRef}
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
            disabled={tradeLoading || searchLoading || !activeSymbol || (!searchData && !currentPosition && !isWatched)}
            onClick={() => handleTrade('buy')}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#10B981] hover:bg-[#059669] text-white text-sm font-semibold transition-colors disabled:opacity-50"
          >
            <ShoppingCart className="w-4 h-4" />
            Acheter
          </button>

          <button
            type="button"
            disabled={tradeLoading || searchLoading || !activeSymbol || (!searchData && !currentPosition && !isWatched)}
            onClick={() => handleTrade('sell')}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#EF4444]/15 hover:bg-[#EF4444]/25 text-[#EF4444] border border-[#EF4444]/30 text-sm font-semibold transition-colors disabled:opacity-50"
          >
            <TrendingDown className="w-4 h-4" />
            Vendre
          </button>

          <button
            type="button"
            disabled={tradeLoading || searchLoading || !activeSymbol || (!searchData && !currentPosition && !isWatched)}
            onClick={() => handleTrade('watch')}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#3B82F6]/15 hover:bg-[#3B82F6]/25 text-[#3B82F6] border border-[#3B82F6]/30 text-sm font-semibold transition-colors disabled:opacity-50"
          >
            <Eye className="w-4 h-4" />
            Suivre
          </button>

          <button
            type="button"
            disabled={tradeLoading || searchLoading || !activeSymbol || (!searchData && !currentPosition && !isWatched)}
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

      {searchData &&
        typeof searchData.stock.price === 'number' &&
        Number.isFinite(searchData.stock.price) &&
        searchData.stock.price > 0 && (
          <WhatIfSimulator
            key={searchData.symbol.toUpperCase()}
            portfolio={portfolio}
            symbol={searchData.symbol}
            price={searchData.stock.price}
            currency={searchData.stock.currency}
            sector={searchData.stock.sector ?? currentPosition?.sector ?? null}
            country={currentPosition?.country ?? null}
            score={searchData.evaluation?.score ?? currentPosition?.evaluation?.score ?? null}
            baseCurrency={baseCurrency ?? portfolio?.currency ?? 'EUR'}
            maxPositionPct={maxPositionPct}
          />
        )}

      {searchError && (
        <div
          role="alert"
          className="rounded-xl border border-[#EF4444]/30 bg-[#EF4444]/10 px-4 py-3 text-sm text-[#EF4444]"
        >
          {searchError}
        </div>
      )}

      {currentEvalError && (
        <div
          role="alert"
          className="rounded-xl border border-[#EF4444]/30 bg-[#EF4444]/10 px-4 py-3 text-sm text-[#EF4444]"
        >
          {currentEvalError}
        </div>
      )}

      {/* Résultat Marché & Eval */}
      {searchData && (
        <section className="card-surface p-5 sm:p-6 space-y-6 min-w-0">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-slate-200 dark:border-white/[0.08] pb-4 min-w-0">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2.5 min-w-0">
                <h2 className="text-xl font-bold tracking-tight">{searchData.symbol}</h2>
                {searchData.stock.quote_type === 'ETF' && (
                  <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase tracking-wide bg-[#6366F1]/15 text-[#6366F1] border border-[#6366F1]/25 shrink-0">
                    ETF
                  </span>
                )}
                {searchData.stock.name && (
                  <span className="text-sm text-slate-500 dark:text-[#94A3B8] truncate max-w-full">
                    {searchData.stock.name}
                  </span>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 mt-1 text-xs text-slate-500 dark:text-[#94A3B8] tabular-nums min-w-0">
                {searchData.stock.price != null && (
                  <span className="font-semibold text-slate-900 dark:text-[#F8FAFC]">
                    {searchData.stock.price.toFixed(2)} {searchData.stock.currency ?? ''}
                  </span>
                )}
                {searchData.stock.sector && <span>· {searchData.stock.sector}</span>}
                <span>
                  · Cours au {new Date(searchData.market_updated_at).toLocaleDateString('fr-FR')}
                </span>
                {searchData.market_refresh_queued && (
                  <span className="text-slate-400 dark:text-[#64748B]">
                    · Actualisation du cours en cours…
                  </span>
                )}
                {searchData.evaluation_updated_at && (
                  <span>
                    ·{' '}
                    {evalCached === false
                      ? 'Analyse fraîche'
                      : 'Analyse IA'}{' '}
                    ({new Date(searchData.evaluation_updated_at).toLocaleDateString('fr-FR')})
                  </span>
                )}
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-3 shrink-0">
              {searchData.evaluation && (
                <VerdictBadge
                  verdict={searchData.evaluation.verdict}
                  score={searchData.evaluation.score}
                  size="md"
                />
              )}
              {!searchData.evaluation && (
                <div className="flex flex-col items-start sm:items-end gap-1.5">
                  <button
                    type="button"
                    onClick={() => onEvaluateSymbol(searchData.symbol)}
                    disabled={isEvalRunningForCurrent || isAnotherEvalRunning || searchLoading}
                    title={
                      isAnotherEvalRunning && evalJob
                        ? `Analyse de ${evalJob.symbol} déjà en cours`
                        : undefined
                    }
                    className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold transition-colors ${
                      isEvalRunningForCurrent
                        ? 'bg-[#6366F1]/15 text-[#4F46E5] dark:text-[#A5B4FC] border border-[#6366F1]/30 cursor-wait'
                        : 'bg-[#6366F1] hover:bg-[#4F46E5] text-white disabled:opacity-50'
                    }`}
                  >
                    <Sparkles
                      className={`w-3.5 h-3.5 shrink-0 ${isEvalRunningForCurrent ? 'animate-pulse' : ''}`}
                    />
                    {isEvalRunningForCurrent ? 'En cours…' : 'Analyser (IA)'}
                  </button>

                  {showLowQuotaWarning && quota && (
                    <span className="text-[11px] font-medium text-[#D97706] dark:text-[#F59E0B] tabular-nums">
                      {quota.remaining} analyse{quota.remaining > 1 ? 's' : ''} restante
                      {quota.remaining > 1 ? 's' : ''} ce mois-ci
                    </span>
                  )}

                  {showQuotaExhaustedWarning && quota && (
                    <span className="text-[11px] font-medium text-[#EF4444] bg-[#EF4444]/10 border border-[#EF4444]/25 rounded-lg px-2 py-1">
                      Quota atteint · Reset le {formatResetDateFr(quota.reset_at)}
                      {onOpenProfile && (
                        <>
                          {' · '}
                          <button
                            type="button"
                            onClick={onOpenProfile}
                            className="underline hover:no-underline font-semibold"
                          >
                            Voir le profil
                          </button>
                        </>
                      )}
                    </span>
                  )}
                </div>
              )}
            </div>
          </div>

          {searchData.stock.quote_type === 'ETF' && searchData.stock.etf_details && (
            <EtfDetailsCard
              details={searchData.stock.etf_details}
              currency={searchData.stock.currency}
            />
          )}

          {isEvalRunningForCurrent && evalJob && (
            <AiProgressCard
              title={`Analyse IA de ${evalJob.symbol} en cours`}
              startedAt={evalJob.startedAt}
              steps={EVAL_PROGRESS_STEPS}
              thresholds={EVAL_PROGRESS_THRESHOLDS}
              hint="Vous pouvez changer d'onglet : la recherche continue en arrière-plan."
            />
          )}

          {searchData.evaluation ? (
            <>
              {searchData.evaluation.breakdown && (
                <div className="space-y-2 min-w-0">
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                    Sous-scores (sur 25)
                  </h3>
                  <SubscoreBars breakdown={searchData.evaluation.breakdown} />
                </div>
              )}

              <div className="space-y-2 min-w-0">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                  Synthèse
                </h3>
                <p className="text-sm leading-relaxed text-slate-700 dark:text-[#F8FAFC]">
                  {searchData.evaluation.summary}
                </p>
                {searchData.evaluation.comment && (
                  <p className="text-xs text-slate-500 dark:text-[#94A3B8] italic">
                    {searchData.evaluation.comment}
                  </p>
                )}
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4 min-w-0">
                <div className="rounded-xl p-4 bg-[#10B981]/[0.06] border border-[#10B981]/20 space-y-2 min-w-0">
                  <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-[#10B981]">
                    <CheckCircle2 className="w-4 h-4 shrink-0" />
                    Forces
                  </h3>
                  <ul className="space-y-1.5 text-xs text-slate-700 dark:text-[#F8FAFC]">
                    {searchData.evaluation.strengths.map((item, idx) => (
                      <li key={idx} className="leading-relaxed">
                        • {item}
                      </li>
                    ))}
                  </ul>
                </div>

                <div className="rounded-xl p-4 bg-[#EF4444]/[0.06] border border-[#EF4444]/20 space-y-2 min-w-0">
                  <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-[#EF4444]">
                    <ShieldAlert className="w-4 h-4 shrink-0" />
                    Risques
                  </h3>
                  <ul className="space-y-1.5 text-xs text-slate-700 dark:text-[#F8FAFC]">
                    {searchData.evaluation.risks.map((item, idx) => (
                      <li key={idx} className="leading-relaxed">
                        • {item}
                      </li>
                    ))}
                  </ul>
                </div>
              </div>

              {searchData.evaluation.sources.length > 0 && (
                <div className="pt-2 border-t border-slate-200 dark:border-white/[0.08] min-w-0">
                  <button
                    type="button"
                    onClick={() => setShowSources((prev) => !prev)}
                    aria-expanded={showSources}
                    className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8] hover:text-slate-900 dark:hover:text-[#F8FAFC] transition-colors"
                  >
                    <ChevronDown
                      className={`w-4 h-4 transition-transform ${showSources ? 'rotate-180' : ''}`}
                    />
                    Sources ({searchData.evaluation.sources.length})
                  </button>
                  {showSources && (
                    <ul className="flex flex-wrap gap-2 mt-2 min-w-0">
                      {searchData.evaluation.sources.map((src, idx) => {
                        const hostname = extractHostname(src);
                        return hostname ? (
                          <li key={idx} className="max-w-full min-w-0">
                            <a
                              href={src}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-1 max-w-full text-xs px-2.5 py-1 rounded-lg bg-slate-100 dark:bg-white/[0.05] text-[#6366F1] hover:underline break-all"
                            >
                              <ExternalLink className="w-3 h-3 shrink-0" />
                              <span className="truncate">{hostname}</span>
                            </a>
                          </li>
                        ) : (
                          <li
                            key={idx}
                            className="max-w-full text-xs px-2.5 py-1 rounded-lg bg-slate-100 dark:bg-white/[0.05] text-slate-600 dark:text-[#94A3B8] break-all"
                          >
                            {src}
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              )}
            </>
          ) : isEvalRunningForCurrent ? null : (
            <div className="rounded-xl p-4 bg-slate-50 dark:bg-[#0B0F17]/70 border border-slate-200 dark:border-white/[0.06] text-xs text-slate-500 dark:text-[#94A3B8]">
              Aucune analyse IA en cache pour ce titre. Cliquez sur{' '}
              <strong className="text-slate-700 dark:text-[#F8FAFC]">Analyser (IA)</strong>{' '}
              pour lancer l&apos;évaluation fondamentale sur 100 points.
            </div>
          )}
        </section>
      )}
    </div>
  );
};
