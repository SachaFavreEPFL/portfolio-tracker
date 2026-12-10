import json
import math
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from portfolio_tracker.contracts import (
    MarketDataProvider,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
    StockData,
)
from portfolio_tracker.json_store import (
    PREFERENCES_PATH_ENV_VAR,
    JsonPortfolioStore,
    JsonStoreError,
)
from portfolio_tracker.portfolio_math import (
    PortfolioMathError,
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


def _make_stock(symbol: str, price: float | None) -> StockData:
    return StockData(symbol=symbol, name=f"Company {symbol}", currency="USD", price=price)


@pytest.fixture
def multi_profile_payload() -> dict[str, object]:
    return {
        "profiles": [
            {
                "id": "sacha",
                "name": "Sacha",
                "telegram_chat_id": "100001",
                "strategy": "Croissance tech et qualité long terme",
                "max_position_pct": 25.0,
                "watchlist": ["nvda", " MSFT ", "NVDA", "asml"],
                "snapshot": {
                    "updated_at": "2026-12-10T20:00:00+00:00",
                    "cash": 500.0,
                    "positions": [
                        {"symbol": "nvda", "shares": 2.5, "avg_cost": 110.0},
                        {"symbol": " aapl ", "shares": 4, "avg_cost": None},
                    ],
                },
            },
            {
                "id": "alex",
                "name": "Alex",
                "telegram_chat_id": "100002",
                "strategy": "Rendement et valeurs défensives",
                "max_position_pct": 30.0,
                "watchlist": ["tte.pa"],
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


@pytest.mark.parametrize(
    "kwargs",
    [
        {"symbol": "", "shares": 1.0},
        {"symbol": "   ", "shares": 1.0},
        {"symbol": 123, "shares": 1.0},
        {"symbol": "AAPL", "shares": 0},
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


def test_portfolio_profile_normalizes_watchlist_without_duplicates() -> None:
    profile = PortfolioProfile(
        id="sacha",
        name="Sacha",
        telegram_chat_id="12345",
        strategy="Croissance",
        watchlist=[" nvda ", "aapl", "NVDA", "msft", " AAPL"],
    )
    assert profile.watchlist == ["NVDA", "AAPL", "MSFT"]

    profile_none_watchlist = PortfolioProfile.model_validate(
        {
            "id": "sacha",
            "name": "Sacha",
            "telegram_chat_id": "12345",
            "strategy": "Croissance",
            "watchlist": None,
        }
    )
    assert profile_none_watchlist.watchlist == []


@pytest.mark.parametrize(
    "field_overrides",
    [
        {"id": ""},
        {"id": "   "},
        {"name": ""},
        {"name": "  "},
        {"telegram_chat_id": ""},
        {"telegram_chat_id": "   "},
        {"strategy": ""},
        {"strategy": "\t\n"},
        {"max_position_pct": 0},
        {"max_position_pct": -5.0},
        {"max_position_pct": 100.01},
        {"max_position_pct": True},
        {"max_position_pct": False},
        {"watchlist": "NVDA"},
        {"watchlist": ["NVDA", "  "]},
    ],
)
def test_portfolio_profile_rejects_invalid_fields(field_overrides: dict[str, object]) -> None:
    base: dict[str, object] = {
        "id": "sacha",
        "name": "Sacha",
        "telegram_chat_id": "12345",
        "strategy": "Croissance",
        "max_position_pct": 25.0,
        "watchlist": ["NVDA"],
    }
    base.update(field_overrides)
    with pytest.raises(ValidationError):
        PortfolioProfile.model_validate(base)


def test_portfolio_profile_accepts_max_position_pct_boundary_100() -> None:
    profile = PortfolioProfile(
        id="concentrated",
        name="Concentrated",
        telegram_chat_id="999",
        strategy="Conviction",
        max_position_pct=100.0,
    )
    assert profile.max_position_pct == 100.0


def test_preferences_config_rejects_duplicate_ids_and_chat_ids() -> None:
    p1 = PortfolioProfile(
        id="sacha",
        name="Sacha",
        telegram_chat_id="111",
        strategy="Tech",
    )
    p2_dup_id = PortfolioProfile(
        id="sacha",
        name="Autre",
        telegram_chat_id="222",
        strategy="Value",
    )
    p2_dup_chat = PortfolioProfile(
        id="autre",
        name="Autre",
        telegram_chat_id="111",
        strategy="Value",
    )

    with pytest.raises(ValidationError, match="Identifiant de profil en doublon"):
        PreferencesConfig(profiles=[p1, p2_dup_id])

    with pytest.raises(ValidationError, match="telegram_chat_id en doublon"):
        PreferencesConfig(profiles=[p1, p2_dup_chat])


def test_preferences_config_validates_complete_multi_profile_fixture(
    multi_profile_payload: dict[str, object],
) -> None:
    config = PreferencesConfig.model_validate(multi_profile_payload)
    assert len(config.profiles) == 2
    assert config.profiles[0].watchlist == ["NVDA", "MSFT", "ASML"]
    assert [p.symbol for p in config.profiles[0].snapshot.positions] == ["NVDA", "AAPL"]
    assert config.profiles[1].snapshot.positions == []


# --- 2. Valorisation déterministe (portfolio_math.py) ---


def test_valuate_portfolio_computes_exact_weights_sorting_and_max_weight_flag() -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    profile = PortfolioProfile(
        id="sacha",
        name="Sacha",
        telegram_chat_id="100001",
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

    # Position valorisée à 0 et cash à 0 -> total_value == 0 -> weight_pct == 0.0
    zero_price_snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=[PortfolioPosition(symbol="ZERO", shares=5.0)],
        cash=0.0,
    )
    zero_provider = _FakeMarketDataProvider({"ZERO": _make_stock("ZERO", 0.0)})
    zero_valuation = valuate_snapshot(zero_price_snapshot, zero_provider, profile_id="zero")
    assert zero_valuation.total_value == 0.0
    assert len(zero_valuation.lines) == 1
    assert zero_valuation.lines[0].weight_pct == 0.0
    assert zero_valuation.lines[0].exceeds_max_weight is False


@pytest.mark.parametrize("bad_price", [None, -1.0])
def test_valuate_snapshot_raises_on_missing_or_negative_price(bad_price: float | None) -> None:
    now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=[PortfolioPosition(symbol="BAD", shares=1.0)],
    )
    provider = _FakeMarketDataProvider({"BAD": _make_stock("BAD", bad_price)})

    with pytest.raises(PortfolioMathError, match="BAD"):
        valuate_snapshot(snapshot, provider, profile_id="p1")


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
                telegram_chat_id="12345",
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
        '{"profiles": [{"id": "a", "name": "A", "telegram_chat_id": "1", "strategy": "S", "max_position_pct": NaN}]}',
        json.dumps(
            {
                "profiles": [
                    {
                        "id": "dup",
                        "name": "A",
                        "telegram_chat_id": "1",
                        "strategy": "S",
                    },
                    {
                        "id": "dup",
                        "name": "B",
                        "telegram_chat_id": "2",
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
