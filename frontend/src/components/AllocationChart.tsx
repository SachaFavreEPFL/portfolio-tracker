import React, { useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, ChevronDown, LayoutGrid, PieChart } from 'lucide-react';
import type { QuoteType } from '../types/api';
import {
  ALLOCATION_DIMENSIONS,
  buildAllocationGroups,
  CASH_GROUP_KEY,
  computeTreemapRects,
  type AllocationDimension,
  type AllocationGroup,
  type AllocationViewMode,
} from '../utils/allocation';

export interface AllocationSlice {
  symbol: string;
  name?: string | null;
  quote_type?: QuoteType | null;
  sector?: string | null;
  country?: string | null;
  currency?: string | null;
  native_currency?: string | null;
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

function formatCountLabel(count: number, singular: string, plural: string): string {
  return `${count} ${count > 1 ? plural : singular}`;
}

const LEGEND_TOGGLE_THRESHOLD = 5;
const ALLOCATION_NAV_STORAGE_KEY = 'pt_allocation_nav_v1';

interface PersistedAllocationNav {
  dimension: AllocationDimension;
  viewMode: AllocationViewMode;
  expandedKey: string | null;
  showAllGroups: boolean;
}

const VALID_DIMENSIONS = new Set<AllocationDimension>(
  ALLOCATION_DIMENSIONS.map((item) => item.id)
);

function loadPersistedAllocationNav(): PersistedAllocationNav {
  const defaults: PersistedAllocationNav = {
    dimension: 'symbol',
    viewMode: 'donut',
    expandedKey: null,
    showAllGroups: false,
  };
  try {
    const raw = window.sessionStorage.getItem(ALLOCATION_NAV_STORAGE_KEY);
    if (!raw) return defaults;
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return defaults;
    const candidate = parsed as Partial<PersistedAllocationNav>;
    return {
      dimension:
        typeof candidate.dimension === 'string' &&
        VALID_DIMENSIONS.has(candidate.dimension as AllocationDimension)
          ? (candidate.dimension as AllocationDimension)
          : defaults.dimension,
      viewMode:
        candidate.viewMode === 'donut' || candidate.viewMode === 'treemap'
          ? candidate.viewMode
          : defaults.viewMode,
      expandedKey:
        typeof candidate.expandedKey === 'string' && candidate.expandedKey.length > 0
          ? candidate.expandedKey
          : null,
      showAllGroups: Boolean(candidate.showAllGroups),
    };
  } catch {
    return defaults;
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
  const [dimension, setDimension] = useState<AllocationDimension>(
    () => loadPersistedAllocationNav().dimension
  );
  const [viewMode, setViewMode] = useState<AllocationViewMode>(
    () => loadPersistedAllocationNav().viewMode
  );
  const [activeKey, setActiveKey] = useState<string | null>(null);
  const [expandedKey, setExpandedKey] = useState<string | null>(
    () => loadPersistedAllocationNav().expandedKey
  );
  const [showAllGroups, setShowAllGroups] = useState<boolean>(
    () => loadPersistedAllocationNav().showAllGroups
  );

  // Conserve l'état de navigation du graphique entre les changements d'onglet principal.
  useEffect(() => {
    try {
      const payload: PersistedAllocationNav = {
        dimension,
        viewMode,
        expandedKey,
        showAllGroups,
      };
      window.sessionStorage.setItem(ALLOCATION_NAV_STORAGE_KEY, JSON.stringify(payload));
    } catch {
      // Stockage de session indisponible (WebView restreinte ou quota dépassé)
    }
  }, [dimension, viewMode, expandedKey, showAllGroups]);

  const treemapRef = useRef<HTMLDivElement | null>(null);
  const legendScrollRef = useRef<HTMLDivElement | null>(null);
  const legendItemRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  const pendingScrollKeyRef = useRef<string | null>(null);
  const [treemapWidth, setTreemapWidth] = useState<number>(560);

  const groups = useMemo(
    () => buildAllocationGroups(lines, dimension, maxPositionPct, cash),
    [lines, dimension, maxPositionPct, cash]
  );

  const effectiveTotal = useMemo(() => {
    const computed = groups.reduce((sum, g) => sum + g.market_value, 0);
    return computed > 0 ? computed : totalValue;
  }, [groups, totalValue]);

  const effectiveActiveKey = activeKey ?? expandedKey;

  const activeGroup = useMemo(
    () => (effectiveActiveKey ? groups.find((g) => g.key === effectiveActiveKey) ?? null : null),
    [effectiveActiveKey, groups]
  );

  const isSymbolView = dimension === 'symbol';

  // Réinitialise l'état interactif lors d'un changement d'axe d'analyse.
  const handleDimensionChange = (next: AllocationDimension) => {
    if (next === dimension) return;
    setDimension(next);
    setActiveKey(null);
    setExpandedKey(null);
    setShowAllGroups(false);
  };

  // Scroll la ligne sélectionnée en haut de la liste après le commit React
  // (évite les mesures de hauteur obsolètes lorsqu'un autre secteur se replie).
  useEffect(() => {
    const targetKey = pendingScrollKeyRef.current;
    if (!targetKey || expandedKey !== targetKey) return;
    pendingScrollKeyRef.current = null;

    let raf1 = 0;
    let raf2 = 0;
    raf1 = window.requestAnimationFrame(() => {
      raf2 = window.requestAnimationFrame(() => {
        const item = legendItemRefs.current.get(targetKey);
        if (!item) return;
        const container = legendScrollRef.current;
        // Ne scrolle que la liste interne : sans débordement, scrollIntoView déplacerait toute la page.
        if (!container || container.scrollHeight <= container.clientHeight) return;
        const containerRect = container.getBoundingClientRect();
        const itemRect = item.getBoundingClientRect();
        const nextTop = container.scrollTop + (itemRect.top - containerRect.top);
        container.scrollTo({ top: Math.max(0, nextTop), behavior: 'smooth' });
      });
    });
    return () => {
      window.cancelAnimationFrame(raf1);
      window.cancelAnimationFrame(raf2);
    };
  }, [expandedKey, dimension, viewMode, showAllGroups]);

  const handleGroupClick = (group: AllocationGroup, source: 'chart' | 'legend' = 'legend') => {
    if (group.key === CASH_GROUP_KEY) return;
    if (isSymbolView && source === 'legend' && expandedKey === group.key) {
      onSelectSymbol?.(group.key);
      return;
    }
    if (!isSymbolView && group.members.length === 0) return;

    const nextKey = expandedKey === group.key ? null : group.key;
    pendingScrollKeyRef.current = nextKey && source === 'chart' ? nextKey : null;
    setExpandedKey(nextKey);
  };

  // Suit la largeur réelle du conteneur treemap pour conserver des proportions justes.
  useEffect(() => {
    if (viewMode !== 'treemap') return;
    const node = treemapRef.current;
    if (!node) return;

    const updateWidth = () => {
      const next = Math.round(node.getBoundingClientRect().width);
      if (next > 0) setTreemapWidth(next);
    };

    updateWidth();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(updateWidth);
    observer.observe(node);
    return () => observer.disconnect();
  }, [viewMode, groups.length]);

  const treemapHeight = 280;
  const treemapRects = useMemo(
    () => computeTreemapRects(groups, treemapWidth, treemapHeight),
    [groups, treemapWidth]
  );

  const groupByKey = useMemo(() => {
    const map = new Map<string, AllocationGroup>();
    for (const g of groups) map.set(g.key, g);
    return map;
  }, [groups]);

  // Paramètres SVG du donut (rayon agrandi pour offrir plus d'espace au texte central)
  const radius = 72;
  const circumference = 2 * Math.PI * radius;
  const gapPx = groups.length > 1 ? 2.4 : 0;

  const donutSegments = useMemo(() => {
    let cumulativePct = 0;
    return groups.map((group) => {
      const pct = Math.max(0, Math.min(100, group.weight_pct));
      const rawLength = (pct / 100) * circumference;
      const dashLength = rawLength > gapPx ? rawLength - gapPx : Math.max(rawLength, 0);
      const dashOffset = -((cumulativePct / 100) * circumference + gapPx / 2);
      cumulativePct += pct;
      return {
        group,
        dashLength,
        dashOffset,
      };
    });
  }, [groups, circumference, gapPx]);

  const positionCount = lines.length;
  const centerTitle = activeGroup ? activeGroup.label : 'Total';
  const centerPrimary = activeGroup
    ? `${activeGroup.weight_pct.toFixed(1)} %`
    : formatMoney(effectiveTotal, currency);
  const centerSecondary = activeGroup
    ? formatMoney(activeGroup.market_value, currency)
    : isSymbolView
      ? formatCountLabel(positionCount, 'position', 'positions')
      : formatCountLabel(groups.length, 'groupe', 'groupes');
  const centerTertiary =
    activeGroup && !isSymbolView && activeGroup.members.length > 0
      ? formatCountLabel(activeGroup.members.length, 'position', 'positions')
      : null;

  const canToggleShowAll = groups.length > LEGEND_TOGGLE_THRESHOLD || showAllGroups;
  const legendScrollClass = showAllGroups
    ? ''
    : `${
        viewMode === 'donut' ? 'max-h-[280px]' : 'max-h-[280px]'
      } overflow-y-auto pr-1 [scrollbar-width:thin] [scrollbar-color:rgba(148,163,184,0.45)_transparent] [&::-webkit-scrollbar]:w-1.5 [&::-webkit-scrollbar-track]:bg-transparent [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:bg-slate-300/70 dark:[&::-webkit-scrollbar-thumb]:bg-white/15`;

  return (
    <div className="card-surface p-5">
      {/* En-tête : titre + toggle Donut / Treemap */}
      <div className="flex items-center justify-between gap-3 mb-3">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Répartition du portefeuille
          </h2>
        </div>

        <div
          className="inline-flex shrink-0 items-center rounded-xl bg-slate-100 dark:bg-white/[0.05] p-0.5 border border-slate-200/70 dark:border-white/[0.06]"
          role="group"
          aria-label="Mode de visualisation"
        >
          <button
            type="button"
            onClick={() => setViewMode('donut')}
            aria-label="Vue donut"
            aria-pressed={viewMode === 'donut'}
            title="Vue donut"
            className={`inline-flex items-center justify-center rounded-lg p-1.5 transition-all duration-200 ${
              viewMode === 'donut'
                ? 'bg-white dark:bg-[#1E293B] text-[#6366F1] shadow-sm'
                : 'text-slate-500 dark:text-[#94A3B8] hover:text-slate-800 dark:hover:text-[#F8FAFC]'
            }`}
          >
            <PieChart className="w-4 h-4" />
          </button>
          <button
            type="button"
            onClick={() => setViewMode('treemap')}
            aria-label="Vue treemap"
            aria-pressed={viewMode === 'treemap'}
            title="Vue treemap"
            className={`inline-flex items-center justify-center rounded-lg p-1.5 transition-all duration-200 ${
              viewMode === 'treemap'
                ? 'bg-white dark:bg-[#1E293B] text-[#6366F1] shadow-sm'
                : 'text-slate-500 dark:text-[#94A3B8] hover:text-slate-800 dark:hover:text-[#F8FAFC]'
            }`}
          >
            <LayoutGrid className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Sélecteur d'axe d'analyse (pills en 1 clic) */}
      <div
        className="flex items-center gap-1.5 overflow-x-auto pb-1 mb-5 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
        role="tablist"
        aria-label="Axe de répartition"
      >
        {ALLOCATION_DIMENSIONS.map((item) => {
          const isSelected = item.id === dimension;
          return (
            <button
              key={item.id}
              type="button"
              role="tab"
              aria-selected={isSelected}
              onClick={() => handleDimensionChange(item.id)}
              className={`shrink-0 rounded-full px-3 py-1 text-xs font-medium transition-all duration-200 border ${
                isSelected
                  ? 'bg-[#6366F1] border-[#6366F1] text-white shadow-sm shadow-[#6366F1]/25'
                  : 'bg-slate-100/80 dark:bg-white/[0.04] border-transparent text-slate-600 dark:text-[#94A3B8] hover:bg-slate-200/70 dark:hover:bg-white/[0.08] hover:text-slate-900 dark:hover:text-[#F8FAFC]'
              }`}
            >
              {item.label}
            </button>
          );
        })}
      </div>

      {effectiveTotal <= 0 || groups.length === 0 ? (
        <p className="text-sm text-slate-500 dark:text-[#94A3B8] py-6 text-center">
          Aucune valorisation disponible pour le moment.
        </p>
      ) : (
        <div
          className={
            viewMode === 'donut'
              ? 'grid grid-cols-1 md:grid-cols-[244px_1fr] gap-6 items-start'
              : 'flex flex-col gap-5'
          }
        >
          {/* Visualisation principale : Donut SVG ou Treemap proportionnelle */}
          {viewMode === 'donut' ? (
            <div className="relative mx-auto w-60 h-60 flex items-center justify-center md:sticky md:top-4">
              <svg viewBox="0 0 180 180" className="w-60 h-60 -rotate-90 overflow-visible">
                <circle
                  cx="90"
                  cy="90"
                  r={radius}
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="16"
                  className="text-slate-200/80 dark:text-white/[0.06]"
                />
                {donutSegments.map(({ group, dashLength, dashOffset }) => {
                  const isActive = effectiveActiveKey === group.key;
                  const isDimmed = effectiveActiveKey !== null && !isActive;
                  const isInteractive = group.key !== CASH_GROUP_KEY;
                  return (
                    <circle
                      key={group.key}
                      cx="90"
                      cy="90"
                      r={radius}
                      fill="none"
                      stroke={group.color}
                      strokeWidth={isActive ? 20 : 16}
                      strokeDasharray={`${dashLength} ${circumference}`}
                      strokeDashoffset={dashOffset}
                      strokeLinecap="butt"
                      tabIndex={isInteractive ? 0 : -1}
                      role={isInteractive ? 'button' : undefined}
                      aria-label={`${group.label} : ${group.weight_pct.toFixed(1)} %`}
                      onMouseEnter={() => setActiveKey(group.key)}
                      onMouseLeave={() => setActiveKey(null)}
                      onFocus={() => setActiveKey(group.key)}
                      onBlur={() => setActiveKey(null)}
                      onClick={() => handleGroupClick(group, 'chart')}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault();
                          handleGroupClick(group, 'chart');
                        }
                      }}
                      className={`transition-all duration-300 ease-out outline-none ${
                        isInteractive ? 'cursor-pointer' : 'cursor-default'
                      } ${isDimmed ? 'opacity-40' : 'opacity-100'}`}
                      style={{
                        filter: isActive ? `drop-shadow(0 0 8px ${group.color}88)` : undefined,
                      }}
                    />
                  );
                })}
              </svg>

              {/* Centre dynamique du donut */}
              <div className="absolute inset-0 flex flex-col items-center justify-center text-center px-11 pointer-events-none">
                <span className="max-w-full line-clamp-2 text-[10px] font-medium uppercase tracking-wider leading-tight text-slate-500 dark:text-[#94A3B8]">
                  {centerTitle}
                </span>
                <span
                  className={`font-bold tabular-nums leading-tight mt-0.5 ${
                    activeGroup
                      ? 'text-lg text-slate-900 dark:text-[#F8FAFC]'
                      : 'text-base text-slate-900 dark:text-[#F8FAFC]'
                  }`}
                  style={activeGroup ? { color: activeGroup.color } : undefined}
                >
                  {centerPrimary}
                </span>
                <span className="text-[11px] font-medium tabular-nums text-slate-500 dark:text-[#94A3B8] mt-0.5">
                  {centerSecondary}
                </span>
                {centerTertiary && (
                  <span className="text-[10px] text-slate-400 dark:text-[#94A3B8]/80">
                    {centerTertiary}
                  </span>
                )}
              </div>
            </div>
          ) : (
            <div
              ref={treemapRef}
              className="relative w-full rounded-xl overflow-hidden bg-slate-100/70 dark:bg-white/[0.03]"
              style={{ height: `${treemapHeight}px` }}
              onMouseLeave={() => setActiveKey(null)}
            >
              {treemapRects.map((rect) => {
                const group = groupByKey.get(rect.key);
                if (!group) return null;

                const isActive = effectiveActiveKey === group.key;
                const isDimmed = effectiveActiveKey !== null && !isActive;
                const isInteractive = group.key !== CASH_GROUP_KEY;
                const inset = 2;
                const innerW = Math.max(0, rect.width - inset * 2);
                const innerH = Math.max(0, rect.height - inset * 2);

                const showFull = innerW >= 105 && innerH >= 74;
                const showMedium = !showFull && innerW >= 68 && innerH >= 44;
                const showCompact = !showFull && !showMedium && innerW >= 36 && innerH >= 24;

                return (
                  <button
                    key={rect.key}
                    type="button"
                    disabled={!isInteractive}
                    title={`${group.label} — ${group.weight_pct.toFixed(1)} % · ${formatMoney(group.market_value, currency)}`}
                    onMouseEnter={() => setActiveKey(group.key)}
                    onFocus={() => setActiveKey(group.key)}
                    onBlur={() => setActiveKey(null)}
                    onClick={() => handleGroupClick(group, 'chart')}
                    style={{
                      left: `${rect.x + inset}px`,
                      top: `${rect.y + inset}px`,
                      width: `${innerW}px`,
                      height: `${innerH}px`,
                      backgroundColor: group.color,
                    }}
                    className={`absolute rounded-lg text-left text-white overflow-hidden transition-all duration-300 ease-out flex flex-col justify-between p-2 outline-none ${
                      isInteractive ? 'cursor-pointer' : 'cursor-default'
                    } ${isDimmed ? 'opacity-45' : 'opacity-100'} ${
                      isActive ? 'ring-2 ring-white/90 shadow-lg z-10 brightness-110' : ''
                    }`}
                  >
                    {showFull && (
                      <>
                        <div className="flex items-start justify-between gap-1.5 min-w-0">
                          <span className="text-xs font-semibold leading-tight truncate drop-shadow-sm">
                            {group.label}
                          </span>
                          {!isSymbolView && group.members.length > 0 && (
                            <span className="shrink-0 rounded-full bg-black/20 px-1.5 py-0.5 text-[10px] font-medium tabular-nums">
                              {group.members.length}
                            </span>
                          )}
                        </div>
                        <div className="flex flex-col">
                          <span className="text-base font-bold tabular-nums leading-tight drop-shadow-sm">
                            {group.weight_pct.toFixed(1)} %
                          </span>
                          <span className="text-[11px] text-white/85 tabular-nums truncate">
                            {formatMoney(group.market_value, currency)}
                          </span>
                        </div>
                      </>
                    )}

                    {showMedium && (
                      <div className="flex flex-col justify-between h-full min-w-0">
                        <span className="text-[11px] font-semibold leading-tight truncate drop-shadow-sm">
                          {group.label}
                        </span>
                        <span className="text-xs font-bold tabular-nums drop-shadow-sm">
                          {group.weight_pct.toFixed(1)} %
                        </span>
                      </div>
                    )}

                    {showCompact && (
                      <span className="text-[10px] font-semibold leading-tight truncate drop-shadow-sm">
                        {group.label}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          )}

          {/* Légende interactive & barres horizontales avec dépliage inline */}
          <div className="min-w-0 flex flex-col">
            <div ref={legendScrollRef} className={`space-y-1.5 ${legendScrollClass}`}>
            {groups.map((group) => {
              const isCash = group.key === CASH_GROUP_KEY;
              const isSelected = expandedKey === group.key;
              const isActive = effectiveActiveKey === group.key;
              const isExpanded = !isCash && isSelected;
              const canExpand = !isSymbolView && !isCash && group.members.length > 0;
              const isOverweightRow = isSymbolView && group.isOverweight;

              return (
                <div
                  key={group.key}
                  ref={(node) => {
                    if (node) {
                      legendItemRefs.current.set(group.key, node);
                    } else {
                      legendItemRefs.current.delete(group.key);
                    }
                  }}
                  className={`rounded-xl transition-all duration-200 ${
                    isSelected
                      ? 'bg-[#6366F1]/10 dark:bg-[#6366F1]/15 ring-1 ring-[#6366F1]/40'
                      : isActive
                        ? 'bg-slate-100/90 dark:bg-white/[0.06]'
                        : 'hover:bg-slate-100/70 dark:hover:bg-white/[0.04]'
                  }`}
                >
                  <button
                    type="button"
                    disabled={isCash}
                    aria-expanded={canExpand || (isSymbolView && !isCash) ? isExpanded : undefined}
                    onMouseEnter={() => setActiveKey(group.key)}
                    onMouseLeave={() => setActiveKey(null)}
                    onFocus={() => setActiveKey(group.key)}
                    onBlur={() => setActiveKey(null)}
                    onClick={() => handleGroupClick(group, 'legend')}
                    className={`w-full text-left px-2.5 py-2 rounded-xl transition-colors ${
                      isCash ? 'cursor-default' : 'cursor-pointer'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2 text-xs mb-1.5">
                      <span className="flex items-center gap-2 font-semibold min-w-0">
                        <span
                          className={`inline-block shrink-0 w-2.5 h-2.5 rounded-full transition-transform duration-200 ${
                            isActive ? 'scale-125' : ''
                          }`}
                          style={{ backgroundColor: group.color }}
                        />
                        <span className="truncate text-slate-800 dark:text-[#F8FAFC]">
                          {group.label}
                        </span>
                        {!isSymbolView && !isCash && group.members.length > 0 && (
                          <span className="shrink-0 rounded-full bg-slate-200/80 dark:bg-white/[0.08] px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:text-[#94A3B8] tabular-nums">
                            {group.members.length}
                          </span>
                        )}
                        {isOverweightRow && (
                          <span
                            title={`Dépasse le seuil max (${maxPositionPct}%)`}
                            className="shrink-0 inline-flex items-center gap-0.5 text-[#EF4444] font-medium"
                          >
                            <AlertTriangle className="w-3.5 h-3.5" />
                            <span className="hidden sm:inline">Surpondéré</span>
                          </span>
                        )}
                      </span>

                      <span className="shrink-0 flex items-center gap-1.5 tabular-nums text-slate-500 dark:text-[#94A3B8]">
                        <span>
                          <strong
                            className={
                              isOverweightRow
                                ? 'text-[#EF4444]'
                                : 'text-slate-900 dark:text-[#F8FAFC]'
                            }
                          >
                            {group.weight_pct.toFixed(1)} %
                          </strong>{' '}
                          · {formatMoney(group.market_value, currency)}
                        </span>
                        {canExpand && (
                          <ChevronDown
                            className={`w-3.5 h-3.5 text-slate-400 transition-transform duration-200 ${
                              isExpanded ? 'rotate-180 text-[#6366F1]' : ''
                            }`}
                          />
                        )}
                      </span>
                    </div>

                    <div className="h-1.5 w-full rounded-full bg-slate-200/90 dark:bg-white/[0.06] overflow-hidden">
                      <div
                        className="h-full rounded-full transition-all duration-300 ease-out"
                        style={{
                          width: `${Math.min(100, Math.max(1.5, group.weight_pct))}%`,
                          backgroundColor: group.color,
                          opacity: effectiveActiveKey !== null && !isActive ? 0.45 : 1,
                        }}
                      />
                    </div>
                  </button>

                  {/* Action rapide lorsque la position est surlignée (vue Positions) */}
                  {isSymbolView && !isCash && isSelected && (
                    <div className="px-2.5 pb-2.5 pt-0.5">
                      <div className="ml-4 pl-2.5 border-l border-[#6366F1]/40">
                        <button
                          type="button"
                          onClick={() => onSelectSymbol?.(group.key)}
                          className="w-full flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs font-medium text-[#6366F1] hover:bg-[#6366F1]/10 transition-colors text-left cursor-pointer"
                        >
                          <span className="truncate">
                            {group.sublabel || group.label}
                          </span>
                          <span className="shrink-0 font-semibold">
                            Acheter / Vendre →
                          </span>
                        </button>
                      </div>
                    </div>
                  )}

                  {/* Dépliage inline des positions membres (vues groupées) */}
                  {canExpand && isExpanded && (
                    <div className="px-2.5 pb-2.5 pt-0.5 space-y-1">
                      <div className="ml-4 pl-2.5 border-l border-slate-200 dark:border-white/[0.08] space-y-1">
                        {group.members.map((member) => (
                          <button
                            key={member.symbol}
                            type="button"
                            onClick={() => onSelectSymbol?.(member.symbol)}
                            className="w-full flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs hover:bg-slate-200/60 dark:hover:bg-white/[0.06] transition-colors text-left"
                          >
                            <span className="flex items-center gap-1.5 min-w-0">
                              <span className="font-semibold text-slate-800 dark:text-[#F8FAFC] shrink-0">
                                {member.symbol}
                              </span>
                              {member.name && (
                                <span className="truncate text-slate-500 dark:text-[#94A3B8]">
                                  {member.name}
                                </span>
                              )}
                            </span>
                            <span className="shrink-0 tabular-nums text-slate-500 dark:text-[#94A3B8]">
                              <strong className="text-slate-700 dark:text-[#E2E8F0]">
                                {member.weight_pct.toFixed(1)} %
                              </strong>{' '}
                              · {formatMoney(member.market_value, currency)}
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
            </div>

            {canToggleShowAll && (
              <div className="mt-2 pt-2 border-t border-slate-200/70 dark:border-white/[0.06] flex justify-center">
                <button
                  type="button"
                  onClick={() => setShowAllGroups((prev) => !prev)}
                  aria-expanded={showAllGroups}
                  className="inline-flex items-center gap-1 rounded-full px-3 py-1 text-xs font-medium text-slate-600 dark:text-[#94A3B8] hover:text-[#6366F1] dark:hover:text-[#A5B4FC] hover:bg-slate-100 dark:hover:bg-white/[0.06] transition-colors cursor-pointer"
                >
                  <span>{showAllGroups ? 'Réduire' : `Tout afficher (${groups.length})`}</span>
                  <ChevronDown
                    className={`w-3.5 h-3.5 transition-transform duration-200 ${
                      showAllGroups ? 'rotate-180' : ''
                    }`}
                  />
                </button>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
