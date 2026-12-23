import type { QuoteType } from '../types/api';

export type AllocationDimension = 'symbol' | 'sector' | 'country' | 'quote_type' | 'currency';
export type AllocationViewMode = 'donut' | 'treemap';

export interface AllocationPositionInput {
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

export interface AllocationMemberPosition {
  symbol: string;
  name?: string | null;
  market_value: number;
  weight_pct: number;
  isOverweight: boolean;
}

export interface AllocationGroup {
  key: string;
  label: string;
  sublabel?: string;
  market_value: number;
  weight_pct: number;
  color: string;
  isOverweight: boolean;
  isFallback?: boolean;
  members: AllocationMemberPosition[];
}

export interface TreemapRect {
  key: string;
  x: number;
  y: number;
  width: number;
  height: number;
}

export const ALLOCATION_DIMENSIONS: ReadonlyArray<{ id: AllocationDimension; label: string }> = [
  { id: 'symbol', label: 'Positions' },
  { id: 'sector', label: 'Secteurs' },
  { id: 'country', label: 'Pays' },
  { id: 'quote_type', label: 'Type' },
  { id: 'currency', label: 'Devises' },
];

export const ALLOCATION_PALETTE = [
  '#6366F1', // Indigo
  '#3B82F6', // Blue
  '#10B981', // Emerald
  '#8B5CF6', // Violet
  '#06B6D4', // Cyan
  '#F59E0B', // Amber
  '#EC4899', // Pink
  '#14B8A6', // Teal
  '#F43F5E', // Rose
  '#0EA5E9', // Sky
] as const;

// Palettes distinctes pour éviter que les vues à peu de catégories (Type, Devises) ne soient visuellement identiques.
const DIMENSION_PALETTES: Readonly<Record<AllocationDimension, readonly string[]>> = {
  symbol: ALLOCATION_PALETTE,
  sector: ALLOCATION_PALETTE,
  country: ALLOCATION_PALETTE,
  quote_type: ['#10B981', '#F59E0B', '#0EA5E9', '#EC4899', '#6366F1'],
  currency: ['#06B6D4', '#8B5CF6', '#F43F5E', '#14B8A6', '#3B82F6', '#F59E0B', '#EC4899', '#0EA5E9'],
};

export const OVERWEIGHT_COLOR = '#EF4444';
export const FALLBACK_COLOR = '#64748B';
export const CASH_COLOR = '#475569';

export const SECTOR_LABELS_FR: Readonly<Record<string, string>> = {
  Technology: 'Technologie',
  'Information Technology': 'Technologie',
  'Financial Services': 'Services financiers',
  Financials: 'Services financiers',
  Healthcare: 'Santé',
  'Health Care': 'Santé',
  'Consumer Cyclical': 'Consommation cyclique',
  'Consumer Discretionary': 'Consommation cyclique',
  'Consumer Defensive': 'Consommation défensive',
  'Consumer Staples': 'Consommation défensive',
  Industrials: 'Industrie',
  'Communication Services': 'Communication',
  Energy: 'Énergie',
  Utilities: 'Services aux collectivités',
  'Real Estate': 'Immobilier',
  'Basic Materials': 'Matériaux de base',
  Materials: 'Matériaux de base',
};

export const COUNTRY_LABELS_FR: Readonly<Record<string, string>> = {
  'United States': 'États-Unis',
  USA: 'États-Unis',
  France: 'France',
  Germany: 'Allemagne',
  'United Kingdom': 'Royaume-Uni',
  UK: 'Royaume-Uni',
  Switzerland: 'Suisse',
  Netherlands: 'Pays-Bas',
  Japan: 'Japon',
  Canada: 'Canada',
  Ireland: 'Irlande',
  Italy: 'Italie',
  Spain: 'Espagne',
  Belgium: 'Belgique',
  Denmark: 'Danemark',
  Sweden: 'Suède',
  Norway: 'Norvège',
  Finland: 'Finlande',
  Austria: 'Autriche',
  Portugal: 'Portugal',
  Poland: 'Pologne',
  China: 'Chine',
  'Hong Kong': 'Hong Kong',
  Taiwan: 'Taïwan',
  'South Korea': 'Corée du Sud',
  India: 'Inde',
  Singapore: 'Singapour',
  Australia: 'Australie',
  Brazil: 'Brésil',
  Mexico: 'Mexique',
  Luxembourg: 'Luxembourg',
  Israel: 'Israël',
  Jersey: 'Jersey',
  Guernsey: 'Guernesey',
  'Cayman Islands': 'Îles Caïmans',
  Bermuda: 'Bermudes',
};

export function translateSector(raw: string): string {
  const trimmed = raw.trim();
  return SECTOR_LABELS_FR[trimmed] ?? trimmed;
}

export function translateCountry(raw: string): string {
  const trimmed = raw.trim();
  return COUNTRY_LABELS_FR[trimmed] ?? trimmed;
}

interface BucketAccumulator {
  key: string;
  label: string;
  sublabel?: string;
  market_value: number;
  isOverweight: boolean;
  isFallback: boolean;
  members: AllocationMemberPosition[];
}

function resolveGroupMeta(
  line: AllocationPositionInput,
  dimension: AllocationDimension
): { key: string; label: string; sublabel?: string; isFallback: boolean } {
  switch (dimension) {
    case 'symbol':
      return {
        key: line.symbol,
        label: line.symbol,
        sublabel: line.name?.trim() || undefined,
        isFallback: false,
      };

    case 'sector': {
      const raw = line.sector?.trim();
      if (!raw) {
        if (line.quote_type === 'ETF') {
          return { key: '__etf_diversified__', label: 'ETF / Diversifié', isFallback: true };
        }
        return { key: '__unknown__', label: 'Non renseigné', isFallback: true };
      }
      const label = translateSector(raw);
      return { key: label, label, isFallback: false };
    }

    case 'country': {
      const raw = line.country?.trim();
      if (!raw) {
        if (line.quote_type === 'ETF') {
          return { key: '__etf_diversified__', label: 'ETF / Diversifié', isFallback: true };
        }
        return { key: '__unknown__', label: 'Non renseigné', isFallback: true };
      }
      const label = translateCountry(raw);
      return { key: label, label, isFallback: false };
    }

    case 'quote_type': {
      if (line.quote_type === 'ETF') {
        return { key: 'ETF', label: 'ETF', isFallback: false };
      }
      if (line.quote_type === 'EQUITY') {
        return { key: 'EQUITY', label: 'Actions', isFallback: false };
      }
      return { key: '__unknown__', label: 'Non renseigné', isFallback: true };
    }

    case 'currency': {
      const raw = (line.native_currency ?? line.currency)?.trim();
      if (!raw) {
        return { key: '__unknown__', label: 'Non renseigné', isFallback: true };
      }
      const code = raw.toUpperCase();
      return { key: code, label: code, isFallback: false };
    }
  }
}

export const CASH_GROUP_KEY = '__CASH__';

function toSafePositiveNumber(value: number): number {
  return Number.isFinite(value) && value > 0 ? value : 0;
}

export function buildAllocationGroups(
  lines: AllocationPositionInput[],
  dimension: AllocationDimension,
  maxPositionPct: number,
  cash = 0
): AllocationGroup[] {
  const safeCash = toSafePositiveNumber(cash);
  const totalEquityValue = lines.reduce(
    (sum, line) => sum + toSafePositiveNumber(line.market_value),
    0
  );
  const effectiveTotal = totalEquityValue + safeCash;

  const buckets = new Map<string, BucketAccumulator>();

  for (const line of lines) {
    const marketValue = toSafePositiveNumber(line.market_value);
    const weightPct = effectiveTotal > 0 ? (marketValue / effectiveTotal) * 100 : 0;
    const isOverweight = line.exceeds_max_weight || weightPct > maxPositionPct;
    const meta = resolveGroupMeta(line, dimension);

    const member: AllocationMemberPosition = {
      symbol: line.symbol,
      name: line.name,
      market_value: marketValue,
      weight_pct: weightPct,
      isOverweight,
    };

    const existing = buckets.get(meta.key);
    if (existing) {
      existing.market_value += marketValue;
      existing.isOverweight = existing.isOverweight || isOverweight;
      existing.members.push(member);
    } else {
      buckets.set(meta.key, {
        key: meta.key,
        label: meta.label,
        sublabel: meta.sublabel,
        market_value: marketValue,
        isOverweight,
        isFallback: meta.isFallback,
        members: [member],
      });
    }
  }

  const groups: AllocationGroup[] = Array.from(buckets.values()).map((bucket) => ({
    key: bucket.key,
    label: bucket.label,
    sublabel: bucket.sublabel,
    market_value: bucket.market_value,
    weight_pct: effectiveTotal > 0 ? (bucket.market_value / effectiveTotal) * 100 : 0,
    color: FALLBACK_COLOR,
    isOverweight: bucket.isOverweight,
    isFallback: bucket.isFallback || undefined,
    members: [...bucket.members].sort((a, b) => b.weight_pct - a.weight_pct),
  }));

  if (safeCash > 0) {
    groups.push({
      key: CASH_GROUP_KEY,
      label: 'Liquidités',
      market_value: safeCash,
      weight_pct: effectiveTotal > 0 ? (safeCash / effectiveTotal) * 100 : 0,
      color: CASH_COLOR,
      isOverweight: false,
      isFallback: true,
      members: [],
    });
  }

  groups.sort((a, b) => b.weight_pct - a.weight_pct);

  // Assign colors after sorting so top slices always receive the strongest palette tones.
  const palette = DIMENSION_PALETTES[dimension];
  let paletteIdx = 0;
  return groups.map((group) => {
    if (group.key === CASH_GROUP_KEY) {
      return { ...group, color: CASH_COLOR };
    }
    if (dimension === 'symbol' && group.isOverweight) {
      return { ...group, color: OVERWEIGHT_COLOR };
    }
    if (group.isFallback) {
      return { ...group, color: FALLBACK_COLOR };
    }
    const color = palette[paletteIdx % palette.length];
    paletteIdx += 1;
    return { ...group, color };
  });
}

interface WeightedItem {
  key: string;
  area: number;
}

function worstAspectRatio(row: WeightedItem[], sideLength: number): number {
  if (row.length === 0 || sideLength <= 0) {
    return Infinity;
  }
  const sum = row.reduce((acc, item) => acc + item.area, 0);
  if (sum <= 0) {
    return Infinity;
  }
  let minArea = Infinity;
  let maxArea = 0;
  for (const item of row) {
    if (item.area < minArea) minArea = item.area;
    if (item.area > maxArea) maxArea = item.area;
  }
  const sideSq = sideLength * sideLength;
  const sumSq = sum * sum;
  return Math.max((sideSq * maxArea) / sumSq, sumSq / (sideSq * minArea));
}

/**
 * Calcule un layout treemap « squarified » (Bruls, Huizinga, van Wijk)
 * garantissant des rectangles équilibrés sans bandes filiformes.
 */
export function computeTreemapRects(
  groups: AllocationGroup[],
  width: number,
  height: number
): TreemapRect[] {
  if (width <= 0 || height <= 0 || groups.length === 0) {
    return [];
  }

  const positive = groups
    .filter((group) => group.market_value > 0)
    .sort((a, b) => b.market_value - a.market_value);

  const totalValue = positive.reduce((sum, group) => sum + group.market_value, 0);
  if (totalValue <= 0 || positive.length === 0) {
    return [];
  }

  const totalArea = width * height;
  const items: WeightedItem[] = positive.map((group) => ({
    key: group.key,
    area: (group.market_value / totalValue) * totalArea,
  }));

  const rects: TreemapRect[] = [];
  let rx = 0;
  let ry = 0;
  let rw = width;
  let rh = height;
  let row: WeightedItem[] = [];
  let remaining = items;

  const layoutRow = (currentRow: WeightedItem[]) => {
    const rowSum = currentRow.reduce((acc, item) => acc + item.area, 0);
    if (rw >= rh) {
      // Colonne verticale le long du bord gauche
      const colWidth = rh > 0 ? rowSum / rh : 0;
      let y = ry;
      for (const item of currentRow) {
        const itemHeight = colWidth > 0 ? item.area / colWidth : 0;
        rects.push({ key: item.key, x: rx, y, width: colWidth, height: itemHeight });
        y += itemHeight;
      }
      rx += colWidth;
      rw = Math.max(0, rw - colWidth);
    } else {
      // Ligne horizontale le long du bord haut
      const rowHeight = rw > 0 ? rowSum / rw : 0;
      let x = rx;
      for (const item of currentRow) {
        const itemWidth = rowHeight > 0 ? item.area / rowHeight : 0;
        rects.push({ key: item.key, x, y: ry, width: itemWidth, height: rowHeight });
        x += itemWidth;
      }
      ry += rowHeight;
      rh = Math.max(0, rh - rowHeight);
    }
  };

  while (remaining.length > 0) {
    const shortSide = Math.min(rw, rh);
    const next = remaining[0];

    if (row.length === 0) {
      row = [next];
      remaining = remaining.slice(1);
      continue;
    }

    const currentWorst = worstAspectRatio(row, shortSide);
    const candidateWorst = worstAspectRatio([...row, next], shortSide);

    if (candidateWorst <= currentWorst) {
      row = [...row, next];
      remaining = remaining.slice(1);
    } else {
      layoutRow(row);
      row = [];
    }
  }

  if (row.length > 0) {
    layoutRow(row);
  }

  return rects;
}
