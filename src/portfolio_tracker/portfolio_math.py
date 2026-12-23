import math

from portfolio_tracker.contracts import (
    AllocationLine,
    MarketDataProvider,
    PortfolioProfile,
    PortfolioSnapshot,
    PortfolioValuation,
)


class PortfolioMathError(Exception):
    """Erreur métier levée lorsque la valorisation d'un portefeuille est impossible."""


def _normalize_currency(currency: str | None) -> str | None:
    if currency is None:
        return None
    cleaned = currency.strip().upper()
    return cleaned or None


def normalize_price_and_currency(
    price: float,
    currency: str | None,
) -> tuple[float, str | None]:
    """Normalise le cours et la devise (convertit les pence GBp/GBX en GBP)."""
    if currency is None:
        return price, None
    raw = currency.strip()
    if not raw:
        return price, None
    # Yahoo Finance cote les titres de Londres en pence (GBp / GBX / GBx) : 100 pence = 1 GBP.
    if raw in {"GBp", "GBX", "GBx"}:
        return price / 100.0, "GBP"
    return price, raw.upper()


def _extract_valid_rate(value: float | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0:
        return None
    return numeric


def _determine_target_currency(
    base_currency: str | None,
    position_currencies: set[str],
) -> str | None:
    normalized_base = _normalize_currency(base_currency)
    if normalized_base is not None:
        return normalized_base
    if not position_currencies:
        return None
    if len(position_currencies) == 1:
        return next(iter(position_currencies))
    # En multi-devises sans base_currency explicite, privilégie EUR puis l'ordre alphabétique.
    if "EUR" in position_currencies:
        return "EUR"
    return sorted(position_currencies)[0]


def _lookup_fx_rate(
    src: str,
    dst: str,
    normalized_fx_rates: dict[str, float],
) -> float | None:
    for key in (f"{src}{dst}", f"{src}/{dst}", f"{src}{dst}=X"):
        if key in normalized_fx_rates:
            rate = _extract_valid_rate(normalized_fx_rates[key])
            if rate is not None:
                return rate

    for key in (f"{dst}{src}", f"{dst}/{src}", f"{dst}{src}=X"):
        if key in normalized_fx_rates:
            inverse = _extract_valid_rate(normalized_fx_rates[key])
            if inverse is not None:
                return 1.0 / inverse

    return None


def _resolve_fx_rate(
    src: str,
    dst: str,
    *,
    provider: MarketDataProvider,
    force_refresh: bool,
    normalized_fx_rates: dict[str, float],
    fx_cache: dict[tuple[str, str], float],
) -> float:
    pair = (src, dst)
    if pair in fx_cache:
        return fx_cache[pair]

    rate = _lookup_fx_rate(src, dst, normalized_fx_rates)

    if rate is None:
        try:
            direct_stock = provider.get(f"{src}{dst}=X", force_refresh=force_refresh)
        except Exception:
            direct_stock = None
        if direct_stock is not None:
            rate = _extract_valid_rate(direct_stock.price)

    if rate is None:
        try:
            inverse_stock = provider.get(f"{dst}{src}=X", force_refresh=force_refresh)
        except Exception:
            inverse_stock = None
        if inverse_stock is not None:
            inverse_rate = _extract_valid_rate(inverse_stock.price)
            if inverse_rate is not None:
                rate = 1.0 / inverse_rate

    if rate is None:
        raise PortfolioMathError(
            f"Taux de change indisponible ou invalide pour la paire {src} -> {dst}."
        )

    fx_cache[pair] = rate
    return rate


def valuate_snapshot(
    snapshot: PortfolioSnapshot,
    provider: MarketDataProvider,
    *,
    profile_id: str,
    max_position_pct: float = 25.0,
    force_refresh: bool = False,
    base_currency: str | None = None,
    fx_rates: dict[str, float] | None = None,
) -> PortfolioValuation:
    """Calcule la valorisation et la répartition déterministe d'un snapshot portefeuille."""
    fetched_positions: list[tuple[str, float, float, str | None]] = []
    position_currencies: set[str] = set()

    for position in snapshot.positions:
        stock = provider.get(position.symbol, force_refresh=force_refresh)
        raw_price = stock.price
        if raw_price is None or not math.isfinite(raw_price) or raw_price <= 0:
            if position.shares <= 0:
                fetched_positions.append((position.symbol, position.shares, 0.0, None))
                continue
            raise PortfolioMathError(
                f"Cours indisponible ou invalide pour le symbole {position.symbol} : {raw_price!r}."
            )
        price, currency = normalize_price_and_currency(raw_price, stock.currency)
        if position.shares > 0 and currency is not None:
            position_currencies.add(currency)
        fetched_positions.append((position.symbol, position.shares, price, currency))

    if (
        snapshot.cash > 0
        and _normalize_currency(base_currency) is None
        and len(position_currencies) > 1
        and "EUR" not in position_currencies
    ):
        raise PortfolioMathError(
            "base_currency est requis pour additionner du cash sur un portefeuille multi-devises sans EUR."
        )

    target_currency = _determine_target_currency(base_currency, position_currencies)
    normalized_fx_rates = (
        {key.strip().upper(): value for key, value in fx_rates.items()} if fx_rates else {}
    )
    fx_cache: dict[tuple[str, str], float] = {}

    priced_positions: list[tuple[str, float, float, float]] = []
    total_equity_value = 0.0

    for symbol, shares, price, currency in fetched_positions:
        converted_price = price
        if shares > 0 and target_currency is not None:
            if currency is None:
                raise PortfolioMathError(
                    f"Devise manquante pour la position détenue {symbol} "
                    f"(devise cible : {target_currency})."
                )
            if currency != target_currency:
                rate = _resolve_fx_rate(
                    currency,
                    target_currency,
                    provider=provider,
                    force_refresh=force_refresh,
                    normalized_fx_rates=normalized_fx_rates,
                    fx_cache=fx_cache,
                )
                converted_price = price * rate
        market_value = shares * converted_price
        total_equity_value += market_value
        priced_positions.append((symbol, shares, converted_price, market_value))

    total_value = total_equity_value + snapshot.cash

    lines: list[AllocationLine] = []
    for symbol, shares, price, market_value in priced_positions:
        weight_pct = (market_value / total_value) * 100.0 if total_value > 0 else 0.0
        lines.append(
            AllocationLine(
                symbol=symbol,
                shares=shares,
                price=price,
                market_value=market_value,
                weight_pct=weight_pct,
                exceeds_max_weight=weight_pct > max_position_pct,
            )
        )

    # Tri déterministe par valeur décroissante, puis par symbole en cas d'égalité.
    lines.sort(key=lambda line: (-line.market_value, line.symbol))

    return PortfolioValuation(
        profile_id=profile_id,
        total_equity_value=total_equity_value,
        cash=snapshot.cash,
        total_value=total_value,
        currency=target_currency,
        lines=lines,
    )


def valuate_portfolio(
    profile: PortfolioProfile,
    provider: MarketDataProvider,
    *,
    force_refresh: bool = False,
    fx_rates: dict[str, float] | None = None,
) -> PortfolioValuation:
    """Valorise le snapshot d'un profil en appliquant sa limite d'exposition."""
    return valuate_snapshot(
        profile.snapshot,
        provider,
        profile_id=profile.id,
        max_position_pct=profile.max_position_pct,
        force_refresh=force_refresh,
        base_currency=profile.base_currency,
        fx_rates=fx_rates,
    )
