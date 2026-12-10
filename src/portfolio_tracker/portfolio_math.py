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


def valuate_snapshot(
    snapshot: PortfolioSnapshot,
    provider: MarketDataProvider,
    *,
    profile_id: str,
    max_position_pct: float = 25.0,
    force_refresh: bool = False,
) -> PortfolioValuation:
    """Calcule la valorisation et la répartition déterministe d'un snapshot portefeuille."""
    priced_positions: list[tuple[str, float, float, float]] = []
    total_equity_value = 0.0

    for position in snapshot.positions:
        stock = provider.get(position.symbol, force_refresh=force_refresh)
        price = stock.price
        if price is None or not math.isfinite(price) or price < 0:
            raise PortfolioMathError(
                f"Cours indisponible ou invalide pour le symbole {position.symbol} : {price!r}."
            )
        market_value = position.shares * price
        total_equity_value += market_value
        priced_positions.append((position.symbol, position.shares, price, market_value))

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
        lines=lines,
    )


def valuate_portfolio(
    profile: PortfolioProfile,
    provider: MarketDataProvider,
    *,
    force_refresh: bool = False,
) -> PortfolioValuation:
    """Valorise le snapshot d'un profil en appliquant sa limite d'exposition."""
    return valuate_snapshot(
        profile.snapshot,
        provider,
        profile_id=profile.id,
        max_position_pct=profile.max_position_pct,
        force_refresh=force_refresh,
    )
