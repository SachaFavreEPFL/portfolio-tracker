import json
import math
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from portfolio_tracker.contracts import (
    CatalogEntry,
    EvaluationBreakdown,
    MarketDataProvider,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
    StockData,
    StockEvaluation,
    normalize_symbol,
)
from portfolio_tracker.json_store import (
    PREFERENCES_PATH_ENV_VAR,
    JsonPortfolioStore,
    JsonStoreError,
)
from portfolio_tracker.portfolio_math import (
    PortfolioMathError,
    compute_portfolio_health,
    compute_upcoming_earnings,
    valuate_portfolio,
    valuate_snapshot,
)


class _FakeMarketDataProvider(MarketDataProvider):
    """Fournisseur factice déterministe pour tester la valorisation sans réseau."""

    def __init__(self, stocks: dict[str, StockData]) -> None:
        self._stocks = stocks
        self.calls: list[tuple[str, bool]] = []

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        self.calls.append((symbol, force_refresh))
        return self._stocks[symbol]


def _make_stock(
    symbol: str,
    price: float | None,
    *,
    currency: str | None = "USD",
) -> StockData:
    return StockData(symbol=symbol, name=f"Company {symbol}", currency=currency, price=price)


@pytest.fixture
def multi_profile_payload() -> dict[str, object]:
    return {
        "profiles": [
            {
                "id": "sacha",
                "name": "Sacha",
                "email": "sacha@example.com",
                "strategy": "Croissance tech et qualité long terme",
                "max_position_pct": 25.0,
                "snapshot": {
                    "updated_at": "2026-12-10T20:00:00+00:00",
                    "cash": 500.0,
                    "positions": [
                        {"symbol": "nvda", "shares": 2.5, "avg_cost": 110.0},
                        {"symbol": " aapl ", "shares": 4, "avg_cost": None},
                        {"symbol": "msft", "shares": 0.0, "avg_cost": None},
                    ],
                },
            },
            {
                "id": "alex",
                "name": "Alex",
                "email": "alex@example.com",
                "strategy": "Rendement et valeurs défensives",
                "max_position_pct": 30.0,
                "snapshot": {
                    "updated_at": "2026-12-10T20:00:00+00:00",
                    "cash": 0.0,
                    "positions": [],
                },
            },
        ]
    }


# --- 1. Contrats (PortfolioPosition, PortfolioSnapshot, PortfolioProfile, PreferencesConfig) ---


def test_portfolio_position_normalizes_symbol_and_accepts_fractions() -> None:
    pos = PortfolioPosition(symbol="  mc.pa ", shares=0.25, avg_cost=650.5)
    assert pos.symbol == "MC.PA"
    assert pos.shares == 0.25
    assert pos.avg_cost == 650.5

    with pytest.raises(ValidationError):
        setattr(pos, "shares", 1.0)


def test_portfolio_position_accepts_zero_shares() -> None:
    pos = PortfolioPosition(symbol=" nvda ", shares=0)
    assert pos.symbol == "NVDA"
    assert pos.shares == 0.0
    assert pos.avg_cost is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"symbol": "", "shares": 1.0},
        {"symbol": "   ", "shares": 1.0},
        {"symbol": 123, "shares": 1.0},
        {"symbol": "AAPL", "shares": -0.001},
        {"symbol": "AAPL", "shares": -2.5},
        {"symbol": "AAPL", "shares": True},
        {"symbol": "AAPL", "shares": False},
        {"symbol": "AAPL", "shares": float("nan")},
        {"symbol": "AAPL", "shares": 1.0, "avg_cost": 0},
        {"symbol": "AAPL", "shares": 1.0, "avg_cost": -10.0},
        {"symbol": "AAPL", "shares": 1.0, "avg_cost": True},
        {"symbol": "AAPL", "shares": 1.0, "avg_cost": False},
    ],
)
def test_portfolio_position_rejects_invalid_inputs(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PortfolioPosition.model_validate(kwargs)


@pytest.mark.parametrize(
    ("raw_symbol", "expected"),
    [
        ("nvda", "NVDA"),
        ("  mc.pa ", "MC.PA"),
        ("brk-b", "BRK-B"),
        ("^gspc", "^GSPC"),
        ("eurusd=x", "EURUSD=X"),
        ("A123456789012345", "A123456789012345"),
    ],
)
def test_portfolio_position_accepts_valid_strict_symbols(raw_symbol: str, expected: str) -> None:
    pos = PortfolioPosition(symbol=raw_symbol, shares=1.0)
    assert pos.symbol == expected


@pytest.mark.parametrize(
    "bad_symbol",
    [
        "A" * 17,
        "FAIL_EVAL",
        "NV DA",
        "NVDA/AAPL",
        "../etc/passwd",
        "NVDA;DROP",
        "<script>",
        "NVDA\nAAPL",
        "NVDA$1",
        ".",
        "..",
        ".FOO",
        " .foo ",
        "A..B",
    ],
)
def test_portfolio_position_rejects_invalid_symbol_formats(bad_symbol: str) -> None:
    with pytest.raises(ValidationError, match="invalide"):
        PortfolioPosition(symbol=bad_symbol, shares=1.0)


@pytest.mark.parametrize("bad_symbol", [".", "..", ".FOO", " .foo ", "A..B", "..A"])
def test_normalize_symbol_rejects_hidden_and_dotdot_symbols(bad_symbol: str) -> None:
    with pytest.raises(ValueError, match="invalide"):
        normalize_symbol(bad_symbol)


def test_portfolio_snapshot_rejects_duplicate_symbols_after_normalization() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    with pytest.raises(ValidationError, match="doublon"):
        PortfolioSnapshot(
            updated_at=now,
            positions=[
                PortfolioPosition(symbol="nvda", shares=1.0),
                PortfolioPosition(symbol=" NVDA ", shares=2.0),
            ],
        )


@pytest.mark.parametrize("bad_cash", [-0.01, -100, True, False, float("inf")])
def test_portfolio_snapshot_rejects_invalid_cash(bad_cash: object) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    with pytest.raises(ValidationError):
        PortfolioSnapshot.model_validate({"updated_at": now, "positions": [], "cash": bad_cash})


def test_portfolio_profile_migrates_legacy_watchlist_into_snapshot_positions() -> None:
    # Sans snapshot initial : crée des positions à shares=0.0, normalisées, dédoublonnées, ordre conservé.
    profile_without_snapshot = PortfolioProfile.model_validate(
        {
            "id": "sacha",
            "name": "Sacha",
            "email": "sacha@example.com",
            "strategy": "Croissance",
            "watchlist": [" nvda ", "aapl", "NVDA", "msft", " AAPL"],
        }
    )
    assert [(p.symbol, p.shares) for p in profile_without_snapshot.snapshot.positions] == [
        ("NVDA", 0.0),
        ("AAPL", 0.0),
        ("MSFT", 0.0),
    ]
    assert "watchlist" not in profile_without_snapshot.model_dump()

    # Avec snapshot existant (dict) : fusionne sans doublonner ni écraser les positions détenues.
    profile_with_dict_snapshot = PortfolioProfile.model_validate(
        {
            "id": "sacha",
            "name": "Sacha",
            "email": "sacha@example.com",
            "strategy": "Croissance",
            "watchlist": ["nvda", " MSFT ", "NVDA", "asml"],
            "snapshot": {
                "updated_at": "2026-12-10T20:00:00+00:00",
                "cash": 500.0,
                "positions": [
                    {"symbol": "nvda", "shares": 2.5, "avg_cost": 110.0},
                    {"symbol": " aapl ", "shares": 4.0},
                ],
            },
        }
    )
    assert [(p.symbol, p.shares) for p in profile_with_dict_snapshot.snapshot.positions] == [
        ("NVDA", 2.5),
        ("AAPL", 4.0),
        ("MSFT", 0.0),
        ("ASML", 0.0),
    ]
    assert "watchlist" not in profile_with_dict_snapshot.model_dump()

    # Avec snapshot déjà instancié (PortfolioSnapshot) : même comportement de fusion.
    existing_snapshot = PortfolioSnapshot(
        updated_at=datetime(2026, 12, 10, 20, 0, tzinfo=UTC),
        positions=[PortfolioPosition(symbol="NVDA", shares=3.0)],
    )
    profile_with_model_snapshot = PortfolioProfile.model_validate(
        {
            "id": "sacha",
            "name": "Sacha",
            "email": "sacha@example.com",
            "strategy": "Croissance",
            "watchlist": ["NVDA", "asml"],
            "snapshot": existing_snapshot,
        }
    )
    assert [(p.symbol, p.shares) for p in profile_with_model_snapshot.snapshot.positions] == [
        ("NVDA", 3.0),
        ("ASML", 0.0),
    ]

    # watchlist=None ou [] : ignoré sans erreur.
    profile_none_watchlist = PortfolioProfile.model_validate(
        {
            "id": "sacha",
            "name": "Sacha",
            "email": "sacha@example.com",
            "strategy": "Croissance",
            "watchlist": None,
        }
    )
    assert profile_none_watchlist.snapshot.positions == []
    assert "watchlist" not in profile_none_watchlist.model_dump()


@pytest.mark.parametrize(
    "field_overrides",
    [
        {"id": ""},
        {"id": "   "},
        {"name": ""},
        {"name": "  "},
        {"email": ""},
        {"email": "not-an-email"},
        {"strategy": ""},
        {"strategy": "\t\n"},
        {"max_position_pct": 0},
        {"max_position_pct": -5.0},
        {"max_position_pct": 100.01},
        {"max_position_pct": True},
        {"max_position_pct": False},
        {"watchlist": "NVDA"},
        {"watchlist": 123},
        {"watchlist": ["NVDA", "  "]},
    ],
)
def test_portfolio_profile_rejects_invalid_fields(field_overrides: dict[str, object]) -> None:
    base: dict[str, object] = {
        "id": "sacha",
        "name": "Sacha",
        "email": "sacha@example.com",
        "strategy": "Croissance",
        "max_position_pct": 25.0,
    }
    base.update(field_overrides)
    with pytest.raises(ValidationError):
        PortfolioProfile.model_validate(base)


def test_portfolio_profile_accepts_max_position_pct_boundary_100() -> None:
    profile = PortfolioProfile(
        id="concentrated",
        name="Concentrated",
        email="concentrated@example.com",
        strategy="Conviction",
        max_position_pct=100.0,
    )
    assert profile.max_position_pct == 100.0


@pytest.mark.parametrize(
    ("raw_base_currency", "expected"),
    [
        (" usd ", "USD"),
        ("eur", "EUR"),
        ("", None),
        ("   \t  ", None),
        (None, None),
    ],
)
def test_portfolio_profile_normalizes_base_currency(
    raw_base_currency: str | None,
    expected: str | None,
) -> None:
    profile = PortfolioProfile(
        id="sacha",
        name="Sacha",
        email="sacha@example.com",
        strategy="Croissance",
        base_currency=raw_base_currency,
    )
    assert profile.base_currency == expected


@pytest.mark.parametrize("bad_base_currency", [123, 45.6, True, ["EUR"], {"code": "EUR"}])
def test_portfolio_profile_rejects_non_string_base_currency(bad_base_currency: object) -> None:
    with pytest.raises(ValidationError):
        PortfolioProfile.model_validate(
            {
                "id": "sacha",
                "name": "Sacha",
                "email": "sacha@example.com",
                "strategy": "Croissance",
                "base_currency": bad_base_currency,
            }
        )


def test_preferences_config_rejects_duplicate_ids_and_emails() -> None:
    p1 = PortfolioProfile(
        id="sacha",
        name="Sacha",
        email="sacha@example.com",
        strategy="Tech",
    )
    p2_dup_id = PortfolioProfile(
        id="sacha",
        name="Autre",
        email="autre@example.com",
        strategy="Value",
    )
    p2_dup_email = PortfolioProfile(
        id="autre",
        name="Autre",
        email="SACHA@example.com",
        strategy="Value",
    )

    with pytest.raises(ValidationError, match="Identifiant de profil en doublon"):
        PreferencesConfig(profiles=[p1, p2_dup_id])

    with pytest.raises(ValidationError):
        PreferencesConfig(profiles=[p1, p2_dup_email])


def test_preferences_config_validates_complete_multi_profile_fixture(
    multi_profile_payload: dict[str, object],
) -> None:
    config = PreferencesConfig.model_validate(multi_profile_payload)
    assert len(config.profiles) == 2
    assert [(p.symbol, p.shares) for p in config.profiles[0].snapshot.positions] == [
        ("NVDA", 2.5),
        ("AAPL", 4.0),
        ("MSFT", 0.0),
    ]
    assert config.profiles[1].snapshot.positions == []


# --- 2. Valorisation déterministe (portfolio_math.py) ---


def test_valuate_portfolio_computes_exact_weights_sorting_and_max_weight_flag() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    profile = PortfolioProfile(
        id="sacha",
        name="Sacha",
        email="sacha@example.com",
        strategy="Croissance",
        max_position_pct=25.0,
        snapshot=PortfolioSnapshot(
            updated_at=now,
            cash=200.0,
            positions=[
                # AAPL: 2 * 100 = 200 -> 20%
                PortfolioPosition(symbol="AAPL", shares=2.0),
                # NVDA: 3 * 100 = 300 -> 30% (> 25% -> exceeds_max_weight=True)
                PortfolioPosition(symbol="NVDA", shares=3.0),
                # MSFT: 1 * 200 = 200 -> 20% (égalité avec AAPL -> AAPL avant MSFT)
                PortfolioPosition(symbol="MSFT", shares=1.0),
                # ASML: 0.5 * 200 = 100 -> 10%
                PortfolioPosition(symbol="ASML", shares=0.5),
            ],
        ),
    )
    provider = _FakeMarketDataProvider(
        {
            "AAPL": _make_stock("AAPL", 100.0),
            "NVDA": _make_stock("NVDA", 100.0),
            "MSFT": _make_stock("MSFT", 200.0),
            "ASML": _make_stock("ASML", 200.0),
        }
    )

    valuation = valuate_portfolio(profile, provider, force_refresh=True)

    assert valuation.profile_id == "sacha"
    assert valuation.total_equity_value == pytest.approx(800.0)
    assert valuation.cash == pytest.approx(200.0)
    assert valuation.total_value == pytest.approx(1000.0)
    assert [line.symbol for line in valuation.lines] == ["NVDA", "AAPL", "MSFT", "ASML"]

    nvda, aapl, msft, asml = valuation.lines
    assert nvda.market_value == pytest.approx(300.0)
    assert nvda.weight_pct == pytest.approx(30.0)
    assert nvda.exceeds_max_weight is True

    assert aapl.market_value == pytest.approx(200.0)
    assert aapl.weight_pct == pytest.approx(20.0)
    assert aapl.exceeds_max_weight is False

    assert msft.market_value == pytest.approx(200.0)
    assert msft.weight_pct == pytest.approx(20.0)
    assert msft.exceeds_max_weight is False

    assert asml.market_value == pytest.approx(100.0)
    assert asml.weight_pct == pytest.approx(10.0)
    assert asml.exceeds_max_weight is False

    cash_weight_pct = (valuation.cash / valuation.total_value) * 100.0
    total_weight_pct = sum(line.weight_pct for line in valuation.lines) + cash_weight_pct
    assert total_weight_pct == pytest.approx(100.0)
    assert all(refresh is True for _, refresh in provider.calls)


def test_valuate_snapshot_exact_boundary_does_not_exceed_max_weight() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        cash=75.0,
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
    )
    provider = _FakeMarketDataProvider({"AAPL": _make_stock("AAPL", 25.0)})

    valuation = valuate_snapshot(
        snapshot, provider, profile_id="p1", max_position_pct=25.0
    )

    assert len(valuation.lines) == 1
    assert valuation.lines[0].weight_pct == pytest.approx(25.0)
    assert valuation.lines[0].exceeds_max_weight is False


def test_valuate_snapshot_empty_and_zero_total_value() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    empty_snapshot = PortfolioSnapshot(updated_at=now, positions=[], cash=0.0)
    provider = _FakeMarketDataProvider({})

    empty_valuation = valuate_snapshot(empty_snapshot, provider, profile_id="empty")
    assert empty_valuation.total_equity_value == 0.0
    assert empty_valuation.cash == 0.0
    assert empty_valuation.total_value == 0.0
    assert empty_valuation.lines == []

    # Position à 0 action et cash à 0 -> total_value == 0 -> weight_pct == 0.0
    zero_shares_snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=[PortfolioPosition(symbol="WATCH", shares=0.0)],
        cash=0.0,
    )
    watch_provider = _FakeMarketDataProvider({"WATCH": _make_stock("WATCH", 100.0)})
    zero_valuation = valuate_snapshot(zero_shares_snapshot, watch_provider, profile_id="zero")
    assert zero_valuation.total_value == 0.0
    assert len(zero_valuation.lines) == 1
    assert zero_valuation.lines[0].weight_pct == 0.0
    assert zero_valuation.lines[0].exceeds_max_weight is False


@pytest.mark.parametrize("bad_price", [None, 0.0, -1.0])
def test_valuate_snapshot_raises_on_missing_or_negative_price(bad_price: float | None) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=[PortfolioPosition(symbol="BAD", shares=1.0)],
    )
    provider = _FakeMarketDataProvider({"BAD": _make_stock("BAD", bad_price)})

    with pytest.raises(PortfolioMathError, match="BAD"):
        valuate_snapshot(snapshot, provider, profile_id="p1")


def test_valuate_snapshot_handles_watchlist_missing_price() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=[
            PortfolioPosition(symbol="MC.PA", shares=1.0),
            PortfolioPosition(symbol="WATCHNO", shares=0.0),
        ],
        cash=0.0,
    )
    provider = _FakeMarketDataProvider(
        {
            "MC.PA": _make_stock("MC.PA", 500.0, currency="EUR"),
            "WATCHNO": _make_stock("WATCHNO", None, currency="USD"),
        }
    )
    valuation = valuate_snapshot(
        snapshot,
        provider,
        profile_id="p1",
        base_currency="EUR",
    )
    by_sym = {line.symbol: line for line in valuation.lines}
    assert valuation.currency == "EUR"
    assert by_sym["MC.PA"].weight_pct == pytest.approx(100.0)
    assert by_sym["WATCHNO"].price == 0.0
    assert by_sym["WATCHNO"].weight_pct == 0.0


def test_valuate_snapshot_raises_on_missing_currency_when_target_currency_known() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=[
            PortfolioPosition(symbol="MC.PA", shares=1.0),
            PortfolioPosition(symbol="NOCURR", shares=2.0),
        ],
        cash=0.0,
    )
    provider = _FakeMarketDataProvider(
        {
            "MC.PA": _make_stock("MC.PA", 500.0, currency="EUR"),
            "NOCURR": _make_stock("NOCURR", 100.0, currency=None),
        }
    )
    with pytest.raises(PortfolioMathError, match="NOCURR"):
        valuate_snapshot(snapshot, provider, profile_id="p1", base_currency="EUR")


@pytest.mark.parametrize("non_finite_price", [math.nan, math.inf])
def test_valuate_snapshot_raises_on_non_finite_price(non_finite_price: float) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=[PortfolioPosition(symbol="BAD", shares=1.0)],
    )
    # model_construct contourne la validation StockData pour tester la garde de portfolio_math.py.
    stock = StockData.model_construct(
        symbol="BAD", name="Company BAD", currency="USD", price=non_finite_price
    )
    provider = _FakeMarketDataProvider({"BAD": stock})

    with pytest.raises(PortfolioMathError, match="BAD"):
        valuate_snapshot(snapshot, provider, profile_id="p1")


def test_valuate_snapshot_multi_currency_converts_usd_to_eur_and_caches_fx_lookup() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        cash=140.0,
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="NVDA", shares=1.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
        ],
    )
    provider = _FakeMarketDataProvider(
        {
            "AAPL": _make_stock("AAPL", 100.0, currency="USD"),
            "NVDA": _make_stock("NVDA", 200.0, currency="USD"),
            "MC.PA": _make_stock("MC.PA", 500.0, currency="EUR"),
            "USDEUR=X": _make_stock("USDEUR=X", 0.9, currency="EUR"),
        }
    )

    valuation = valuate_snapshot(
        snapshot,
        provider,
        profile_id="multi",
        max_position_pct=25.0,
        force_refresh=True,
    )

    assert valuation.currency == "EUR"
    assert valuation.total_equity_value == pytest.approx(860.0)
    assert valuation.cash == pytest.approx(140.0)
    assert valuation.total_value == pytest.approx(1000.0)
    assert [line.symbol for line in valuation.lines] == ["MC.PA", "AAPL", "NVDA"]

    mc, aapl, nvda = valuation.lines
    assert mc.price == pytest.approx(500.0)
    assert mc.market_value == pytest.approx(500.0)
    assert mc.weight_pct == pytest.approx(50.0)
    assert mc.exceeds_max_weight is True

    assert aapl.price == pytest.approx(90.0)
    assert aapl.market_value == pytest.approx(180.0)
    assert aapl.weight_pct == pytest.approx(18.0)
    assert aapl.exceeds_max_weight is False

    assert nvda.price == pytest.approx(180.0)
    assert nvda.market_value == pytest.approx(180.0)
    assert nvda.weight_pct == pytest.approx(18.0)
    assert nvda.exceeds_max_weight is False

    fx_calls = [call for call in provider.calls if call[0] == "USDEUR=X"]
    assert fx_calls == [("USDEUR=X", True)]


def test_valuate_snapshot_rejects_ambiguous_cash_on_multi_currency_without_eur() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        cash=100.0,
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="NESN.SW", shares=1.0),
        ],
    )
    provider = _FakeMarketDataProvider(
        {
            "AAPL": _make_stock("AAPL", 100.0, currency="USD"),
            "NESN.SW": _make_stock("NESN.SW", 90.0, currency="CHF"),
            "USDCHF=X": _make_stock("USDCHF=X", 0.9, currency="CHF"),
        }
    )

    with pytest.raises(PortfolioMathError, match="base_currency"):
        valuate_snapshot(snapshot, provider, profile_id="ambiguous")


@pytest.mark.parametrize("direct_fx_price", ["missing", None, 0.0, -0.9])
def test_valuate_snapshot_falls_back_to_inverse_fx_pair(
    direct_fx_price: str | float | None,
) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        cash=0.0,
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
        ],
    )
    stocks: dict[str, StockData] = {
        "AAPL": _make_stock("AAPL", 100.0, currency="USD"),
        "MC.PA": _make_stock("MC.PA", 240.0, currency="EUR"),
        "EURUSD=X": _make_stock("EURUSD=X", 1.25, currency="USD"),
    }
    if direct_fx_price != "missing":
        assert not isinstance(direct_fx_price, str)
        stocks["USDEUR=X"] = _make_stock("USDEUR=X", direct_fx_price, currency="EUR")

    provider = _FakeMarketDataProvider(stocks)

    valuation = valuate_snapshot(snapshot, provider, profile_id="fallback")

    assert valuation.currency == "EUR"
    by_symbol = {line.symbol: line for line in valuation.lines}
    # 100 USD / 1.25 = 80 EUR par action -> 160 EUR pour 2 actions
    assert by_symbol["AAPL"].price == pytest.approx(80.0)
    assert by_symbol["AAPL"].market_value == pytest.approx(160.0)
    assert by_symbol["AAPL"].weight_pct == pytest.approx(40.0)
    assert by_symbol["MC.PA"].market_value == pytest.approx(240.0)
    assert by_symbol["MC.PA"].weight_pct == pytest.approx(60.0)
    assert valuation.total_value == pytest.approx(400.0)
    assert [symbol for symbol, _ in provider.calls if symbol.endswith("=X")] == [
        "USDEUR=X",
        "EURUSD=X",
    ]


@pytest.mark.parametrize(
    ("fx_rates", "expected_usd_to_eur"),
    [
        ({"USDEUR": 0.9}, 0.9),
        ({" usd/eur ": 0.9}, 0.9),
        ({"USDEUR=X": 0.9}, 0.9),
        ({"EURUSD": 1.25}, 0.8),
        ({"EUR/USD": 1.25}, 0.8),
        ({"EURUSD=X": 1.25}, 0.8),
    ],
)
def test_valuate_snapshot_uses_explicit_fx_rates_direct_and_inverse(
    fx_rates: dict[str, float],
    expected_usd_to_eur: float,
) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        cash=0.0,
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
    )
    provider = _FakeMarketDataProvider({"AAPL": _make_stock("AAPL", 100.0, currency="USD")})

    valuation = valuate_snapshot(
        snapshot,
        provider,
        profile_id="explicit-fx",
        base_currency=" eur ",
        fx_rates=fx_rates,
    )

    assert valuation.currency == "EUR"
    assert len(valuation.lines) == 1
    assert valuation.lines[0].price == pytest.approx(100.0 * expected_usd_to_eur)
    assert valuation.lines[0].market_value == pytest.approx(100.0 * expected_usd_to_eur)
    assert provider.calls == [("AAPL", False)]


def test_valuate_portfolio_applies_profile_base_currency() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    profile = PortfolioProfile(
        id="sacha",
        name="Sacha",
        email="sacha@example.com",
        strategy="Croissance",
        base_currency=" usd ",
        snapshot=PortfolioSnapshot(
            updated_at=now,
            cash=100.0,
            positions=[
                PortfolioPosition(symbol="MC.PA", shares=2.0),
                PortfolioPosition(symbol="AAPL", shares=1.0),
            ],
        ),
    )
    provider = _FakeMarketDataProvider(
        {
            "MC.PA": _make_stock("MC.PA", 100.0, currency="EUR"),
            "AAPL": _make_stock("AAPL", 150.0, currency="USD"),
        }
    )

    valuation = valuate_portfolio(profile, provider, fx_rates={"EUR/USD": 1.25})

    assert valuation.currency == "USD"
    assert valuation.total_equity_value == pytest.approx(400.0)
    assert valuation.total_value == pytest.approx(500.0)
    by_symbol = {line.symbol: line for line in valuation.lines}
    assert by_symbol["MC.PA"].price == pytest.approx(125.0)
    assert by_symbol["MC.PA"].market_value == pytest.approx(250.0)
    assert by_symbol["MC.PA"].weight_pct == pytest.approx(50.0)
    assert by_symbol["AAPL"].price == pytest.approx(150.0)
    assert by_symbol["AAPL"].weight_pct == pytest.approx(30.0)


@pytest.mark.parametrize(
    ("fx_rates", "fx_stocks"),
    [
        (None, {}),
        (
            None,
            {
                "USDEUR=X": StockData.model_construct(
                    symbol="USDEUR=X", name="FX", currency="EUR", price=0.0
                ),
                "EURUSD=X": StockData.model_construct(
                    symbol="EURUSD=X", name="FX", currency="USD", price=-1.2
                ),
            },
        ),
        (
            {"USDEUR": math.nan, "EURUSD": math.inf},
            {
                "USDEUR=X": StockData.model_construct(
                    symbol="USDEUR=X", name="FX", currency="EUR", price=math.nan
                ),
                "EURUSD=X": StockData.model_construct(
                    symbol="EURUSD=X", name="FX", currency="USD", price=math.inf
                ),
            },
        ),
    ],
)
def test_valuate_snapshot_raises_when_no_valid_fx_rate_available(
    fx_rates: dict[str, float] | None,
    fx_stocks: dict[str, StockData],
) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
        ],
    )
    stocks: dict[str, StockData] = {
        "AAPL": _make_stock("AAPL", 100.0, currency="USD"),
        "MC.PA": _make_stock("MC.PA", 200.0, currency="EUR"),
        **fx_stocks,
    }
    provider = _FakeMarketDataProvider(stocks)

    with pytest.raises(PortfolioMathError, match="USD -> EUR"):
        valuate_snapshot(snapshot, provider, profile_id="no-fx", fx_rates=fx_rates)


@pytest.mark.parametrize("pence_currency", ["GBp", "GBX", "GBx"])
def test_valuate_snapshot_normalizes_pence_currencies_to_gbp(pence_currency: str) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        cash=50.0,
        positions=[PortfolioPosition(symbol="AZN.L", shares=2.0)],
    )
    provider = _FakeMarketDataProvider(
        {"AZN.L": _make_stock("AZN.L", 10000.0, currency=pence_currency)}
    )

    valuation = valuate_snapshot(snapshot, provider, profile_id="uk-pence")

    assert valuation.currency == "GBP"
    assert len(valuation.lines) == 1
    assert valuation.lines[0].price == pytest.approx(100.0)
    assert valuation.lines[0].market_value == pytest.approx(200.0)
    assert valuation.total_equity_value == pytest.approx(200.0)
    assert valuation.total_value == pytest.approx(250.0)
    assert valuation.lines[0].weight_pct == pytest.approx(80.0)


def test_valuate_snapshot_keeps_gbp_unscaled() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        cash=50.0,
        positions=[PortfolioPosition(symbol="AZN.L", shares=2.0)],
    )
    provider = _FakeMarketDataProvider(
        {"AZN.L": _make_stock("AZN.L", 100.0, currency="GBP")}
    )

    valuation = valuate_snapshot(snapshot, provider, profile_id="uk-gbp")

    assert valuation.currency == "GBP"
    assert len(valuation.lines) == 1
    assert valuation.lines[0].price == pytest.approx(100.0)
    assert valuation.lines[0].market_value == pytest.approx(200.0)
    assert valuation.total_equity_value == pytest.approx(200.0)
    assert valuation.total_value == pytest.approx(250.0)


def test_valuate_portfolio_multi_currency_pence_with_explicit_fx_rates() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    profile = PortfolioProfile(
        id="sacha-uk",
        name="Sacha",
        email="sacha-uk@example.com",
        strategy="Qualité Europe",
        base_currency="EUR",
        snapshot=PortfolioSnapshot(
            updated_at=now,
            cash=100.0,
            positions=[
                PortfolioPosition(symbol="AZN.L", shares=2.0),
                PortfolioPosition(symbol="MC.PA", shares=1.0),
            ],
        ),
    )
    provider = _FakeMarketDataProvider(
        {
            "AZN.L": _make_stock("AZN.L", 10000.0, currency="GBp"),
            "MC.PA": _make_stock("MC.PA", 200.0, currency="EUR"),
        }
    )

    valuation = valuate_portfolio(profile, provider, fx_rates={"GBPEUR": 1.15})

    assert valuation.currency == "EUR"
    assert valuation.total_equity_value == pytest.approx(430.0)
    assert valuation.total_value == pytest.approx(530.0)
    by_symbol = {line.symbol: line for line in valuation.lines}
    assert by_symbol["AZN.L"].price == pytest.approx(115.0)
    assert by_symbol["AZN.L"].market_value == pytest.approx(230.0)
    assert by_symbol["MC.PA"].price == pytest.approx(200.0)
    assert by_symbol["MC.PA"].market_value == pytest.approx(200.0)


@pytest.mark.parametrize(
    ("fx_stocks", "expected_gbp_to_eur"),
    [
        (
            {"GBPEUR=X": _make_stock("GBPEUR=X", 1.2, currency="EUR")},
            1.2,
        ),
        (
            {"EURGBP=X": _make_stock("EURGBP=X", 0.8, currency="GBP")},
            1.25,
        ),
    ],
)
def test_valuate_snapshot_multi_currency_pence_via_provider_fx(
    fx_stocks: dict[str, StockData],
    expected_gbp_to_eur: float,
) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        cash=0.0,
        positions=[
            PortfolioPosition(symbol="AZN.L", shares=1.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
        ],
    )
    provider = _FakeMarketDataProvider(
        {
            "AZN.L": _make_stock("AZN.L", 10000.0, currency="GBX"),
            "MC.PA": _make_stock("MC.PA", 200.0, currency="EUR"),
            **fx_stocks,
        }
    )

    valuation = valuate_snapshot(snapshot, provider, profile_id="uk-provider-fx")

    assert valuation.currency == "EUR"
    by_symbol = {line.symbol: line for line in valuation.lines}
    assert by_symbol["AZN.L"].price == pytest.approx(100.0 * expected_gbp_to_eur)
    assert by_symbol["AZN.L"].market_value == pytest.approx(100.0 * expected_gbp_to_eur)
    assert by_symbol["MC.PA"].price == pytest.approx(200.0)


# --- 3. Stockage JSON atomique (JsonPortfolioStore) ---


def test_json_store_returns_empty_config_when_file_missing(tmp_path: Path) -> None:
    store = JsonPortfolioStore(path=tmp_path / "missing" / "preferences.json")
    config, token = store.load_preferences()
    assert config == PreferencesConfig(profiles=[])
    assert token is None


def test_json_store_save_and_load_round_trip(
    tmp_path: Path, multi_profile_payload: dict[str, object]
) -> None:
    target = tmp_path / "nested" / "preferences.json"
    store = JsonPortfolioStore(path=target)
    expected = PreferencesConfig.model_validate(multi_profile_payload)

    store.save_preferences(expected, version_token="ignored-local")
    assert target.is_file()

    loaded, token = store.load_preferences()
    assert loaded == expected
    assert token is None


def test_json_store_uses_env_var_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_target = tmp_path / "env_prefs.json"
    monkeypatch.setenv(PREFERENCES_PATH_ENV_VAR, str(env_target))

    store = JsonPortfolioStore()
    assert store.path == env_target

    config = PreferencesConfig(
        profiles=[
            PortfolioProfile(
                id="sacha",
                name="Sacha",
                email="sacha@example.com",
                strategy="Tech",
            )
        ]
    )
    store.save_preferences(config)
    loaded, _ = store.load_preferences()
    assert loaded == config


@pytest.mark.parametrize(
    "raw_content",
    [
        "{invalid json",
        '{"profiles": [{"id": "a", "name": "A", "email": "a@example.com", "strategy": "S", "max_position_pct": NaN}]}',
        json.dumps(
            {
                "profiles": [
                    {
                        "id": "dup",
                        "name": "A",
                        "email": "a@example.com",
                        "strategy": "S",
                    },
                    {
                        "id": "dup",
                        "name": "B",
                        "email": "b@example.com",
                        "strategy": "S",
                    },
                ]
            }
        ),
    ],
)
def test_json_store_raises_on_invalid_json_or_schema(
    tmp_path: Path, raw_content: str
) -> None:
    target = tmp_path / "preferences.json"
    target.write_text(raw_content, encoding="utf-8")
    store = JsonPortfolioStore(path=target)

    with pytest.raises(JsonStoreError):
        store.load_preferences()


def test_json_store_cleans_temp_file_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "preferences.json"
    store = JsonPortfolioStore(path=target)
    config = PreferencesConfig(profiles=[])

    def failing_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError("Simulated replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(JsonStoreError, match="Impossible d'enregistrer"):
        store.save_preferences(config)

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_json_store_thread_safe_concurrent_reads_and_writes(tmp_path: Path) -> None:
    target = tmp_path / "preferences.json"
    store = JsonPortfolioStore(path=target)

    def _build_config(cash_value: float, shares_value: float) -> PreferencesConfig:
        return PreferencesConfig(
            profiles=[
                PortfolioProfile(
                    id="sacha",
                    name="Sacha",
                    email="sacha@example.com",
                    strategy="Croissance",
                    snapshot=PortfolioSnapshot(
                        updated_at=datetime(2026, 12, 10, 20, 0, tzinfo=UTC),
                        cash=cash_value,
                        positions=[PortfolioPosition(symbol="NVDA", shares=shares_value)],
                    ),
                )
            ]
        )

    store.save_preferences(_build_config(100.0, 1.0))

    num_writers = 4
    num_readers = 4
    barrier = threading.Barrier(num_writers + num_readers)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    read_count = 0
    read_count_lock = threading.Lock()

    def _writer(worker_id: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for iteration in range(1, 21):
                cfg = _build_config(
                    cash_value=float(worker_id * 100 + iteration),
                    shares_value=float(iteration),
                )
                store.save_preferences(cfg)
        except BaseException as exc:  # pragma: no cover - ne doit pas se produire
            with errors_lock:
                errors.append(exc)

    def _reader() -> None:
        nonlocal read_count
        try:
            barrier.wait(timeout=5.0)
            for _ in range(30):
                loaded, token = store.load_preferences()
                assert token is None
                assert len(loaded.profiles) == 1
                assert loaded.profiles[0].id == "sacha"
                assert len(loaded.profiles[0].snapshot.positions) == 1
                with read_count_lock:
                    read_count += 1
        except BaseException as exc:  # pragma: no cover - ne doit pas se produire
            with errors_lock:
                errors.append(exc)

    threads = [
        *[threading.Thread(target=_writer, args=(idx,)) for idx in range(num_writers)],
        *[threading.Thread(target=_reader) for _ in range(num_readers)],
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15.0)
        assert not thread.is_alive()

    assert errors == []
    assert read_count == num_readers * 30

    final_config, final_token = store.load_preferences()
    assert final_token is None
    assert len(final_config.profiles) == 1
    assert final_config.profiles[0].id == "sacha"
    # Aucun fichier temporaire résiduel après écritures concurrentes.
    assert [path.name for path in tmp_path.iterdir()] == ["preferences.json"]


# --- 4. Rétrocompatibilité StockData / StockEvaluation et validation EvaluationBreakdown ---


def test_stock_data_and_evaluation_backward_compatible_without_new_fields() -> None:
    legacy_stock_json = json.dumps(
        {
            "symbol": "NVDA",
            "name": "NVIDIA Corporation",
            "currency": "USD",
            "price": 140.5,
            "forward_pe": 35.1,
        }
    )
    stock = StockData.model_validate_json(legacy_stock_json)
    assert stock.symbol == "NVDA"
    assert stock.sector is None
    assert stock.free_cash_flow is None
    assert stock.operating_cash_flow is None
    assert stock.return_on_equity is None
    assert stock.earnings_growth is None

    legacy_eval_json = json.dumps(
        {
            "symbol": "NVDA",
            "verdict": "ACHAT",
            "score": 82,
            "comment": "Croissance IA solide.",
            "summary": "Fondamentaux solides.",
            "strengths": ["Moat logiciel"],
            "risks": ["Valorisation exigeante"],
            "model": "gemini-4-hydrogen",
        }
    )
    evaluation = StockEvaluation.model_validate_json(legacy_eval_json)
    assert evaluation.score == 82
    assert evaluation.breakdown is None
    assert evaluation.sources == []


def test_evaluation_breakdown_bounds_and_immutability() -> None:
    min_breakdown = EvaluationBreakdown(
        fundamentals=0,
        valuation=0,
        catalysts_news=0,
        risks_news=0,
    )
    assert min_breakdown.fundamentals == 0

    max_breakdown = EvaluationBreakdown(
        fundamentals=25,
        valuation=25,
        catalysts_news=25,
        risks_news=25,
    )
    assert max_breakdown.risks_news == 25

    with pytest.raises(ValidationError):
        setattr(max_breakdown, "fundamentals", 10)


@pytest.mark.parametrize("field_name", ["fundamentals", "valuation", "catalysts_news", "risks_news"])
@pytest.mark.parametrize("bad_value", [-1, 26, True, False, 12.5, "abc"])
def test_evaluation_breakdown_rejects_out_of_bounds_and_booleans(
    field_name: str, bad_value: object
) -> None:
    payload: dict[str, object] = {
        "fundamentals": 15,
        "valuation": 15,
        "catalysts_news": 15,
        "risks_news": 15,
    }
    payload[field_name] = bad_value
    with pytest.raises(ValidationError):
        EvaluationBreakdown.model_validate(payload)


def test_stock_evaluation_breakdown_coherence() -> None:
    valid_breakdown = EvaluationBreakdown(
        fundamentals=22,
        valuation=18,
        catalysts_news=21,
        risks_news=19,
    )
    evaluation = StockEvaluation(
        symbol="NVDA",
        verdict="ACHAT",
        score=80,
        breakdown=valid_breakdown,
        comment="Croissance soutenue.",
        summary="Synthèse factuelle.",
        strengths=["Marges"],
        risks=["Cycle"],
        model="gemini-4-hydrogen",
    )
    assert evaluation.breakdown == valid_breakdown

    with pytest.raises(ValidationError, match="breakdown"):
        StockEvaluation(
            symbol="NVDA",
            verdict="ACHAT",
            score=81,
            breakdown=valid_breakdown,
            comment="Croissance soutenue.",
            summary="Synthèse factuelle.",
            strengths=["Marges"],
            risks=["Cycle"],
            model="gemini-4-hydrogen",
        )

    evaluation_without_breakdown = StockEvaluation(
        symbol="NVDA",
        verdict="CONSERVER",
        score=60,
        breakdown=None,
        comment="Valorisation tendue.",
        summary="Synthèse factuelle.",
        strengths=["Solidité"],
        risks=["Multiple élevé"],
        model="gemini-4-hydrogen",
    )
    assert evaluation_without_breakdown.breakdown is None


def test_valuate_snapshot_ignores_watchlist_currency_and_fx() -> None:
    class _SingleCurrencyProvider:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            self.calls.append(symbol)
            if symbol == "AAPL":
                return StockData(symbol="AAPL", name="Apple", price=100.0, currency="USD")
            if symbol == "MC.PA":
                return StockData(symbol="MC.PA", name="LVMH", price=700.0, currency="EUR")
            raise AssertionError(f"Requête FX inattendue : {symbol}")

        def search(self, query: str) -> StockData:
            return self.get(query)

    snapshot = PortfolioSnapshot(
        updated_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="MC.PA", shares=0.0),
        ],
        cash=50.0,
    )
    provider = _SingleCurrencyProvider()
    valuation = valuate_snapshot(
        snapshot,
        provider,
        profile_id="alice",
        base_currency=None,
    )

    assert valuation.currency == "USD"
    assert valuation.total_equity_value == 200.0
    assert valuation.total_value == 250.0
    assert provider.calls == ["AAPL", "MC.PA"]
    by_symbol = {line.symbol: line for line in valuation.lines}
    assert by_symbol["AAPL"].market_value == 200.0
    assert by_symbol["MC.PA"].market_value == 0.0


def test_compute_portfolio_health_weighted_partial_coverage_and_counts() -> None:
    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    profile = PortfolioProfile(
        id="p1",
        name="Alice",
        email="alice@example.com",
        strategy="Croissance",
        snapshot=PortfolioSnapshot(
            updated_at=now,
            cash=100.0,
            positions=[
                PortfolioPosition(symbol="AAPL", shares=1.0),  # 100, score 80 (ACHAT)
                PortfolioPosition(symbol="MSFT", shares=3.0),  # 300, score 60 (CONSERVER)
                PortfolioPosition(symbol="IBM", shares=1.0),   # 100, score 30 (VENDRE)
                PortfolioPosition(symbol="UNEV", shares=5.0),  # 500, non évalué
                PortfolioPosition(symbol="WATCH", shares=0.0), # watchlist ignorée
            ],
        ),
    )
    provider = _FakeMarketDataProvider(
        {
            "AAPL": _make_stock("AAPL", 100.0, currency="EUR"),
            "MSFT": _make_stock("MSFT", 100.0, currency="EUR"),
            "IBM": _make_stock("IBM", 100.0, currency="EUR"),
            "UNEV": _make_stock("UNEV", 100.0, currency="EUR"),
            "WATCH": _make_stock("WATCH", 100.0, currency="EUR"),
        }
    )
    valuation = valuate_portfolio(profile, provider)

    def _entry(sym: str, score: int | None, verdict: str = "CONSERVER") -> CatalogEntry:
        evaluation = (
            StockEvaluation(
                symbol=sym,
                verdict=verdict,  # type: ignore[arg-type]
                score=score,
                comment="OK",
                summary="Résumé",
                strengths=["S"],
                risks=["R"],
                model="m",
            )
            if score is not None
            else None
        )
        return CatalogEntry(
            symbol=sym,
            stock=_make_stock(sym, 100.0, currency="EUR"),
            evaluation=evaluation,
            updated_at=now,
        )

    entries: dict[str, CatalogEntry | None] = {
        "AAPL": _entry("AAPL", 80, "ACHAT"),
        "MSFT": _entry("MSFT", 60, "CONSERVER"),
        "IBM": _entry("IBM", 30, "VENDRE"),
        "UNEV": _entry("UNEV", None),
        "WATCH": _entry("WATCH", 95, "ACHAT"),
    }

    health = compute_portfolio_health(valuation, entries, weekly_delta=2)
    assert health is not None
    # (100*80 + 300*60 + 100*30) / 500 = 29000 / 500 = 58
    assert health.score == 58
    assert health.weekly_delta == 2
    assert health.evaluated_weight_pct == pytest.approx(50.0)
    assert health.buy_count == 1
    assert health.hold_count == 1
    assert health.sell_count == 1

    assert compute_portfolio_health(None, entries) is None
    assert compute_portfolio_health(valuation, {"UNEV": _entry("UNEV", None)}) is None


def test_compute_upcoming_earnings_filters_and_sorts() -> None:
    now = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
    profile = PortfolioProfile(
        id="p1",
        name="Alice",
        email="alice@example.com",
        strategy="Croissance",
        snapshot=PortfolioSnapshot(
            updated_at=now,
            positions=[
                PortfolioPosition(symbol="MSFT", shares=2.0),
                PortfolioPosition(symbol="AAPL", shares=0.0),
                PortfolioPosition(symbol="PAST", shares=1.0),
                PortfolioPosition(symbol="LATE", shares=1.0),
                PortfolioPosition(symbol="NONE", shares=1.0),
            ],
        ),
    )

    def _entry_with_date(sym: str, dt: datetime | None) -> CatalogEntry:
        return CatalogEntry(
            symbol=sym,
            stock=StockData(
                symbol=sym,
                name=f"{sym} Corp",
                currency="USD",
                price=100.0,
                earnings_date=dt,
            ),
            updated_at=now,
        )

    entries: dict[str, CatalogEntry | None] = {
        "MSFT": _entry_with_date("MSFT", now + timedelta(days=5)),
        "AAPL": _entry_with_date("AAPL", now + timedelta(days=5)),
        "PAST": _entry_with_date("PAST", now - timedelta(days=1)),
        "LATE": _entry_with_date("LATE", now + timedelta(days=31)),
        "NONE": _entry_with_date("NONE", None),
    }

    upcoming = compute_upcoming_earnings(profile, entries, now=now, window_days=30)
    assert [(item.symbol, item.is_held, item.days_until) for item in upcoming] == [
        ("AAPL", False, 5),
        ("MSFT", True, 5),
    ]

