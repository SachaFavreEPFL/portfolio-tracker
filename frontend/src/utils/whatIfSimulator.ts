import type { PortfolioResponse } from '../types/api';

export const MAX_SIMULATION_AMOUNT = 1_000_000_000;

export interface WhatIfBeforeAfter {
  label: string;
  before: number;
  after: number;
}

export interface WhatIfScoreResult {
  before: number | null;
  after: number | null;
  recalculated: boolean;
}

export interface WhatIfSimulationResult {
  amount: number;
  baseCurrency: string;
  totalBefore: number;
  totalAfter: number;
  positionWeight: {
    before: number;
    after: number;
    exceedsMaxWeight: boolean;
    maxPositionPct: number;
  };
  sectorExposure: WhatIfBeforeAfter | null;
  countryExposure: WhatIfBeforeAfter | null;
  healthScore: WhatIfScoreResult;
  estimatedShares: number | null;
}

export interface WhatIfSimulationInput {
  portfolio: PortfolioResponse | null;
  symbol: string;
  amount: number;
  price: number | null | undefined;
  currency: string | null | undefined;
  sector?: string | null;
  country?: string | null;
  score?: number | null;
  baseCurrency?: string | null;
  maxPositionPct?: number | null;
}

function normalizeLabel(value: string | null | undefined): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function isPositiveFinite(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

function isValidScore(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

/**
 * Parses and validates a user-entered simulation amount in base currency.
 * Returns null if the value is empty, non-finite, <= 0 or > MAX_SIMULATION_AMOUNT.
 */
export function parseSimulationAmount(raw: string): number | null {
  const cleaned = raw.replace(/\s+/g, '').replace(',', '.');
  if (!cleaned) return null;
  const parsed = Number(cleaned);
  if (!Number.isFinite(parsed) || parsed <= 0 || parsed > MAX_SIMULATION_AMOUNT) {
    return null;
  }
  return parsed;
}

/**
 * Pure simulation of buying `amount` (in base currency) as new capital (V1 = V0 + A).
 */
export function simulateWhatIfBuy(input: WhatIfSimulationInput): WhatIfSimulationResult | null {
  const { amount } = input;
  if (!Number.isFinite(amount) || amount <= 0 || amount > MAX_SIMULATION_AMOUNT) {
    return null;
  }

  const targetSymbol = input.symbol.trim().toUpperCase();
  const baseCurrency =
    normalizeLabel(input.baseCurrency) ??
    normalizeLabel(input.portfolio?.currency) ??
    'EUR';
  const maxPositionPct =
    typeof input.maxPositionPct === 'number' && Number.isFinite(input.maxPositionPct)
      ? input.maxPositionPct
      : 25;

  const positions = input.portfolio?.positions ?? [];
  const rawTotal = input.portfolio?.total_value ?? 0;
  const totalBefore = isPositiveFinite(rawTotal) ? rawTotal : 0;
  const totalAfter = totalBefore + amount;

  const existingPosition = positions.find(
    (pos) => pos.symbol.trim().toUpperCase() === targetSymbol,
  );
  const posValueBefore =
    existingPosition && isPositiveFinite(existingPosition.market_value)
      ? existingPosition.market_value
      : 0;
  const posValueAfter = posValueBefore + amount;

  const weightBefore = totalBefore > 0 ? (posValueBefore / totalBefore) * 100 : 0;
  const weightAfter = totalAfter > 0 ? (posValueAfter / totalAfter) * 100 : 0;

  const effectiveSector =
    normalizeLabel(input.sector) ?? normalizeLabel(existingPosition?.sector);
  const effectiveCountry =
    normalizeLabel(input.country) ?? normalizeLabel(existingPosition?.country);

  let sectorExposure: WhatIfBeforeAfter | null = null;
  if (effectiveSector) {
    const sectorKey = effectiveSector.toLowerCase();
    let sectorValueBefore = 0;
    for (const pos of positions) {
      if (!isPositiveFinite(pos.market_value)) continue;
      const isTarget = pos.symbol.trim().toUpperCase() === targetSymbol;
      const posSector = isTarget ? effectiveSector : normalizeLabel(pos.sector);
      if (posSector && posSector.toLowerCase() === sectorKey) {
        sectorValueBefore += pos.market_value;
      }
    }
    const sectorValueAfter = sectorValueBefore + amount;
    sectorExposure = {
      label: effectiveSector,
      before: totalBefore > 0 ? (sectorValueBefore / totalBefore) * 100 : 0,
      after: totalAfter > 0 ? (sectorValueAfter / totalAfter) * 100 : 0,
    };
  }

  let countryExposure: WhatIfBeforeAfter | null = null;
  if (effectiveCountry) {
    const countryKey = effectiveCountry.toLowerCase();
    let countryValueBefore = 0;
    for (const pos of positions) {
      if (!isPositiveFinite(pos.market_value)) continue;
      const isTarget = pos.symbol.trim().toUpperCase() === targetSymbol;
      const posCountry = isTarget ? effectiveCountry : normalizeLabel(pos.country);
      if (posCountry && posCountry.toLowerCase() === countryKey) {
        countryValueBefore += pos.market_value;
      }
    }
    const countryValueAfter = countryValueBefore + amount;
    countryExposure = {
      label: effectiveCountry,
      before: totalBefore > 0 ? (countryValueBefore / totalBefore) * 100 : 0,
      after: totalAfter > 0 ? (countryValueAfter / totalAfter) * 100 : 0,
    };
  }

  // Score de santé global pondéré par la valeur des lignes détenues évaluées (cohérent Spec 34).
  let evalWeightBefore = 0;
  let evalWeightedSumBefore = 0;
  let otherEvalWeight = 0;
  let otherEvalWeightedSum = 0;

  for (const pos of positions) {
    if (!isPositiveFinite(pos.market_value)) continue;
    const posScore = pos.evaluation?.score;
    if (!isValidScore(posScore)) continue;
    evalWeightBefore += pos.market_value;
    evalWeightedSumBefore += pos.market_value * posScore;
    if (pos.symbol.trim().toUpperCase() !== targetSymbol) {
      otherEvalWeight += pos.market_value;
      otherEvalWeightedSum += pos.market_value * posScore;
    }
  }

  const scoreBefore =
    evalWeightBefore > 0 ? evalWeightedSumBefore / evalWeightBefore : null;
  const simulatedScore = isValidScore(input.score) ? input.score : null;

  let healthScore: WhatIfScoreResult;
  if (simulatedScore !== null) {
    const evalWeightAfter = otherEvalWeight + posValueAfter;
    const evalWeightedSumAfter = otherEvalWeightedSum + posValueAfter * simulatedScore;
    healthScore = {
      before: scoreBefore,
      after: evalWeightAfter > 0 ? evalWeightedSumAfter / evalWeightAfter : null,
      recalculated: true,
    };
  } else {
    healthScore = {
      before: scoreBefore,
      after: scoreBefore,
      recalculated: false,
    };
  }

  // Quantité indicative si même devise ou si le prix converti est déductible de la position détenue.
  let estimatedShares: number | null = null;
  const normalizedPriceCurrency = normalizeLabel(input.currency)?.toUpperCase() ?? null;
  const normalizedBaseCurrency = baseCurrency.toUpperCase();

  if (
    isPositiveFinite(input.price) &&
    normalizedPriceCurrency !== null &&
    normalizedPriceCurrency === normalizedBaseCurrency
  ) {
    estimatedShares = amount / input.price;
  } else if (
    existingPosition &&
    isPositiveFinite(existingPosition.market_value) &&
    isPositiveFinite(existingPosition.shares)
  ) {
    const convertedUnitPrice = existingPosition.market_value / existingPosition.shares;
    if (isPositiveFinite(convertedUnitPrice)) {
      estimatedShares = amount / convertedUnitPrice;
    }
  }

  return {
    amount,
    baseCurrency,
    totalBefore,
    totalAfter,
    positionWeight: {
      before: weightBefore,
      after: weightAfter,
      exceedsMaxWeight: maxPositionPct > 0 && weightAfter > maxPositionPct,
      maxPositionPct,
    },
    sectorExposure,
    countryExposure,
    healthScore,
    estimatedShares,
  };
}
