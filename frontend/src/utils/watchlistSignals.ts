export interface EntryPointSignal {
  active: true;
  tooltip: string;
  rangePos: number | null;
  drawdownPct: number | null;
}

export interface WatchlistSignals {
  entryPoint: EntryPointSignal | null;
  diversifies: boolean;
}

export interface WatchlistSignalInput {
  price: number | null;
  fifty_two_week_low?: number | null;
  fifty_two_week_high?: number | null;
  sector?: string | null;
  evaluation?: { score: number } | null;
}

const ENTRY_POINT_MIN_SCORE = 70;
const ENTRY_POINT_MAX_RANGE_POS = 0.30;
const ENTRY_POINT_MAX_DRAWDOWN_RATIO = -0.15;

function normalizeSector(sector: string | null | undefined): string {
  return (sector ?? '').trim().toLowerCase();
}

function isFinitePositive(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

function isFiniteNonNegative(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

export function buildHeldSectors(
  positions: ReadonlyArray<{ shares?: number; sector?: string | null }>,
): Set<string> {
  const sectors = new Set<string>();
  for (const pos of positions) {
    if (pos.shares !== undefined && pos.shares <= 0) continue;
    const normalized = normalizeSector(pos.sector);
    if (normalized) {
      sectors.add(normalized);
    }
  }
  return sectors;
}

export function computeEntryPointSignal(
  item: WatchlistSignalInput,
): EntryPointSignal | null {
  const score = item.evaluation?.score;
  if (typeof score !== 'number' || !Number.isFinite(score) || score < ENTRY_POINT_MIN_SCORE) {
    return null;
  }

  if (!isFinitePositive(item.price)) {
    return null;
  }

  const low52 = isFiniteNonNegative(item.fifty_two_week_low)
    ? item.fifty_two_week_low
    : null;
  const high52 = isFinitePositive(item.fifty_two_week_high)
    ? item.fifty_two_week_high
    : null;

  if (low52 === null && high52 === null) {
    return null;
  }

  const rangePos =
    low52 !== null && high52 !== null && high52 > low52
      ? (item.price - low52) / (high52 - low52)
      : null;

  const drawdownRatio = high52 !== null ? (item.price - high52) / high52 : null;

  const nearLow = rangePos !== null && rangePos <= ENTRY_POINT_MAX_RANGE_POS;
  const significantDrawdown =
    drawdownRatio !== null && drawdownRatio <= ENTRY_POINT_MAX_DRAWDOWN_RATIO;

  if (!nearLow && !significantDrawdown) {
    return null;
  }

  const roundedScore = Math.round(score);
  const drawdownPct = drawdownRatio !== null ? Math.round(drawdownRatio * 100) : null;
  const rangePct = rangePos !== null ? Math.round(Math.max(0, Math.min(1, rangePos)) * 100) : null;

  const details: string[] = [`Score ${roundedScore}`];
  if (significantDrawdown && drawdownPct !== null) {
    details.push(`${drawdownPct}\u00a0% sous le plus haut 52 sem.`);
  }
  if (nearLow && rangePct !== null) {
    details.push(
      significantDrawdown
        ? `${rangePct}\u00a0% de la plage 52 sem.`
        : `à ${rangePct}\u00a0% du plus bas 52 sem.`,
    );
  }

  return {
    active: true,
    tooltip: details.join(' · '),
    rangePos,
    drawdownPct,
  };
}

export function computeDiversifiesSignal(
  sector: string | null | undefined,
  heldSectors: ReadonlySet<string>,
): boolean {
  const normalized = normalizeSector(sector);
  if (!normalized) {
    return false;
  }
  return !heldSectors.has(normalized);
}

export function computeWatchlistSignals(
  item: WatchlistSignalInput,
  heldSectors: ReadonlySet<string>,
): WatchlistSignals {
  return {
    entryPoint: computeEntryPointSignal(item),
    diversifies: computeDiversifiesSignal(item.sector, heldSectors),
  };
}
