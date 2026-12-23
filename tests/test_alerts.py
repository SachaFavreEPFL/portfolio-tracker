"""Tests unitaires isolés pour les alertes passives (contracts.py & alerts.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from portfolio_tracker.alerts import (
    JsonAlertStateStore,
    build_weekly_digest_payload,
    compute_profile_weights,
    create_alert_state_store,
    evaluate_profile_alerts,
)
from portfolio_tracker.contracts import (
    AlertHistoryEntry,
    AlertSettings,
    CatalogEntry,
    PortfolioHealthSummary,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    StockAlert,
    StockData,
    StockEvaluation,
    UpcomingEarning,
    Verdict,
)


def _make_entry(
    symbol: str,
    *,
    price: float = 100.0,
    score: int = 55,
    verdict: Verdict = "CONSERVER",
    low_52w: float | None = 70.0,
    high_52w: float | None = 130.0,
    currency: str = "USD",
) -> CatalogEntry:
    return CatalogEntry(
        symbol=symbol,
        stock=StockData(
            symbol=symbol,
            name=f"{symbol} Corp",
            currency=currency,
            price=price,
            fifty_two_week_low=low_52w,
            fifty_two_week_high=high_52w,
        ),
        evaluation=StockEvaluation(
            symbol=symbol,
            verdict=verdict,
            score=score,
            comment="Synthèse test.",
            summary="Résumé test.",
            strengths=["Croissance"],
            risks=["Valorisation"],
            model="gemini-test",
        ),
        updated_at=datetime(2026, 12, 16, 8, 0, tzinfo=UTC),
    )


def _make_profile(
    *,
    positions: list[PortfolioPosition],
    cash: float = 0.0,
    max_position_pct: float = 25.0,
    alerts: AlertSettings | None = None,
) -> PortfolioProfile:
    return PortfolioProfile(
        id="p1",
        name="Sacha",
        email="sacha@example.com",
        strategy="Croissance long terme",
        max_position_pct=max_position_pct,
        alerts=alerts or AlertSettings(),
        snapshot=PortfolioSnapshot(
            updated_at=datetime(2026, 12, 16, 8, 0, tzinfo=UTC),
            positions=positions,
            cash=cash,
        ),
    )


def test_profile_alerts_retrocompatible_without_or_with_none_alerts() -> None:
    raw_without = {
        "id": "p1",
        "name": "Sacha",
        "email": "sacha@example.com",
        "strategy": "Croissance",
    }
    profile_without = PortfolioProfile.model_validate(raw_without)
    assert profile_without.alerts == AlertSettings()
    assert profile_without.alerts.enabled is True

    raw_with_none = {**raw_without, "alerts": None}
    profile_with_none = PortfolioProfile.model_validate(raw_with_none)
    assert profile_with_none.alerts == AlertSettings()


def test_evaluate_alerts_skips_variation_when_previous_is_none() -> None:
    profile = _make_profile(
        positions=[PortfolioPosition(symbol="NVDA", shares=2)],
        cash=1000.0,
    )
    current = _make_entry("NVDA", price=100.0, score=85, verdict="ACHAT", low_52w=60.0, high_52w=140.0)

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries={"NVDA": None},
        current_entries={"NVDA": current},
    )
    assert alerts == []


def test_evaluate_alerts_rebalance_on_holder_overweight_or_sell() -> None:
    # NVDA : 40% du portefeuille (> max_position_pct=25%) -> REBALANCE même sans previous
    # AAPL : 20% du portefeuille (<= 25%) mais passage à VENDRE -> REBALANCE
    # MSFT : watchlist (shares=0) qui passe à VENDRE -> aucune alerte (pas détenu)
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=4),
            PortfolioPosition(symbol="AAPL", shares=2),
            PortfolioPosition(symbol="MSFT", shares=0),
        ],
        cash=400.0,
        max_position_pct=25.0,
    )
    curr_nvda = _make_entry("NVDA", price=100.0, score=75, verdict="ACHAT")
    prev_aapl = _make_entry("AAPL", price=100.0, score=55, verdict="CONSERVER")
    curr_aapl = _make_entry("AAPL", price=100.0, score=35, verdict="VENDRE")
    prev_msft = _make_entry("MSFT", price=100.0, score=55, verdict="CONSERVER")
    curr_msft = _make_entry("MSFT", price=100.0, score=35, verdict="VENDRE")

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries={"NVDA": None, "AAPL": prev_aapl, "MSFT": prev_msft},
        current_entries={"NVDA": curr_nvda, "AAPL": curr_aapl, "MSFT": curr_msft},
    )

    assert [(a.symbol, a.kind) for a in alerts] == [
        ("NVDA", "REBALANCE"),
        ("AAPL", "REBALANCE"),
    ]
    assert "surpondérée" in alerts[0].title.lower()
    assert "vendre" in alerts[1].title.lower()


def test_evaluate_alerts_rebalance_combines_overweight_and_sell_into_single_alert() -> None:
    profile = _make_profile(
        positions=[PortfolioPosition(symbol="NVDA", shares=10)],
        cash=0.0,
        max_position_pct=25.0,
    )
    prev_nvda = _make_entry("NVDA", price=100.0, score=55, verdict="CONSERVER")
    curr_nvda = _make_entry("NVDA", price=100.0, score=35, verdict="VENDRE")

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries={"NVDA": prev_nvda},
        current_entries={"NVDA": curr_nvda},
    )
    assert len(alerts) == 1
    assert alerts[0].kind == "REBALANCE"
    assert "VENDRE" in alerts[0].detail


def test_evaluate_alerts_watch_for_holder_degradation_and_watchlist_upgrade() -> None:
    # NVDA (détenu) : ACHAT -> CONSERVER => WATCH
    # AAPL (détenu) : CONSERVER (60) -> CONSERVER (48) (-12 pts >= 10) => WATCH
    # MSFT (watchlist, shares=0) : CONSERVER -> ACHAT => WATCH
    # GOOGL (watchlist, shares=0) : ACHAT (85) -> CONSERVER (60) => aucune alerte (pas détenu)
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2),
            PortfolioPosition(symbol="AAPL", shares=2),
            PortfolioPosition(symbol="MSFT", shares=0),
            PortfolioPosition(symbol="GOOGL", shares=0),
        ],
        cash=600.0,
        max_position_pct=25.0,
        alerts=AlertSettings(score_drop_threshold=10),
    )
    prev_nvda = _make_entry("NVDA", price=100.0, score=74, verdict="ACHAT")
    curr_nvda = _make_entry("NVDA", price=100.0, score=68, verdict="CONSERVER")

    prev_aapl = _make_entry("AAPL", price=100.0, score=60, verdict="CONSERVER")
    curr_aapl = _make_entry("AAPL", price=100.0, score=48, verdict="CONSERVER")

    prev_msft = _make_entry("MSFT", price=100.0, score=55, verdict="CONSERVER")
    curr_msft = _make_entry("MSFT", price=100.0, score=75, verdict="ACHAT")

    prev_googl = _make_entry("GOOGL", price=100.0, score=85, verdict="ACHAT")
    curr_googl = _make_entry("GOOGL", price=100.0, score=60, verdict="CONSERVER")

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries={
            "NVDA": prev_nvda,
            "AAPL": prev_aapl,
            "MSFT": prev_msft,
            "GOOGL": prev_googl,
        },
        current_entries={
            "NVDA": curr_nvda,
            "AAPL": curr_aapl,
            "MSFT": curr_msft,
            "GOOGL": curr_googl,
        },
    )
    assert [(a.symbol, a.kind) for a in alerts] == [
        ("NVDA", "WATCH"),
        ("AAPL", "WATCH"),
        ("MSFT", "WATCH"),
    ]
    assert {a.kind for a in alerts} == {"WATCH"}


def test_evaluate_alerts_ignores_legacy_noise_signals() -> None:
    # Forte hausse/baisse de prix, proximité 52w, forte hausse de score isolée sur détenu :
    # aucun de ces anciens signaux ne doit générer d'alerte.
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2),
            PortfolioPosition(symbol="MSFT", shares=0),
        ],
        cash=1000.0,
        max_position_pct=25.0,
    )
    prev_nvda = _make_entry("NVDA", price=100.0, score=50, verdict="CONSERVER", low_52w=60.0, high_52w=140.0)
    curr_nvda = _make_entry("NVDA", price=138.0, score=85, verdict="ACHAT", low_52w=60.0, high_52w=140.0)

    prev_msft = _make_entry("MSFT", price=100.0, score=55, verdict="CONSERVER", low_52w=60.0, high_52w=140.0)
    curr_msft = _make_entry("MSFT", price=61.0, score=55, verdict="CONSERVER", low_52w=60.0, high_52w=140.0)

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries={"NVDA": prev_nvda, "MSFT": prev_msft},
        current_entries={"NVDA": curr_nvda, "MSFT": curr_msft},
    )
    assert alerts == []


def test_evaluate_alerts_respects_enabled_and_category_flags() -> None:
    curr_overweight = _make_entry("NVDA", price=100.0, score=80, verdict="ACHAT")
    prev_msft = _make_entry("MSFT", price=100.0, score=55, verdict="CONSERVER")
    curr_msft = _make_entry("MSFT", price=100.0, score=75, verdict="ACHAT")

    disabled_profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=10),
            PortfolioPosition(symbol="MSFT", shares=0),
        ],
        alerts=AlertSettings(enabled=False),
    )
    assert (
        evaluate_profile_alerts(
            disabled_profile,
            previous_entries={"NVDA": None, "MSFT": prev_msft},
            current_entries={"NVDA": curr_overweight, "MSFT": curr_msft},
        )
        == []
    )

    only_watch_profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=10),
            PortfolioPosition(symbol="MSFT", shares=0),
        ],
        alerts=AlertSettings(notify_rebalance=False, notify_watch=True),
    )
    watch_only_alerts = evaluate_profile_alerts(
        only_watch_profile,
        previous_entries={"NVDA": None, "MSFT": prev_msft},
        current_entries={"NVDA": curr_overweight, "MSFT": curr_msft},
    )
    assert [(a.symbol, a.kind) for a in watch_only_alerts] == [("MSFT", "WATCH")]

    only_rebalance_profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=10),
            PortfolioPosition(symbol="MSFT", shares=0),
        ],
        alerts=AlertSettings(notify_rebalance=True, notify_watch=False),
    )
    rebalance_only_alerts = evaluate_profile_alerts(
        only_rebalance_profile,
        previous_entries={"NVDA": None, "MSFT": prev_msft},
        current_entries={"NVDA": curr_overweight, "MSFT": curr_msft},
    )
    assert [(a.symbol, a.kind) for a in rebalance_only_alerts] == [("NVDA", "REBALANCE")]


def test_evaluate_alerts_emits_watch_on_sell_score_drop_when_rebalance_disabled() -> None:
    profile_watch_only = _make_profile(
        positions=[PortfolioPosition(symbol="NVDA", shares=2)],
        cash=1000.0,
        max_position_pct=100.0,
        alerts=AlertSettings(
            notify_rebalance=False,
            notify_watch=True,
            score_drop_threshold=10,
        ),
    )
    prev_nvda = _make_entry("NVDA", price=100.0, score=75, verdict="ACHAT")
    curr_nvda = _make_entry("NVDA", price=100.0, score=35, verdict="VENDRE")

    alerts_watch_only = evaluate_profile_alerts(
        profile_watch_only,
        previous_entries={"NVDA": prev_nvda},
        current_entries={"NVDA": curr_nvda},
    )
    assert [(a.symbol, a.kind) for a in alerts_watch_only] == [("NVDA", "WATCH")]
    assert "-40 pts" in alerts_watch_only[0].title

    profile_both = profile_watch_only.model_copy(
        update={"alerts": AlertSettings(notify_rebalance=True, notify_watch=True, score_drop_threshold=10)}
    )
    alerts_both = evaluate_profile_alerts(
        profile_both,
        previous_entries={"NVDA": prev_nvda},
        current_entries={"NVDA": curr_nvda},
    )
    assert [(a.symbol, a.kind) for a in alerts_both] == [("NVDA", "REBALANCE")]


def test_compute_profile_weights_returns_empty_when_cash_currency_mismatches_without_fx() -> None:
    profile = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=10.0)],
        cash=10000.0,
    ).model_copy(update={"base_currency": "EUR"})
    entries = {"AAPL": _make_entry("AAPL", price=100.0, score=75, verdict="ACHAT", currency="USD")}
    assert compute_profile_weights(profile, entries, market_data=None) == {}


def test_overweight_alert_fires_only_on_threshold_crossing() -> None:
    profile = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
        cash=1000.0,
        max_position_pct=25.0,
    )
    # 100 * 2 / 1200 = 16.7% <= 25% -> 200 * 2 / 1400 = 28.6% > 25%
    below = _make_entry("AAPL", price=100.0, currency="EUR")
    above = _make_entry("AAPL", price=200.0, currency="EUR")

    crossed = evaluate_profile_alerts(
        profile,
        previous_entries={"AAPL": below},
        current_entries={"AAPL": above},
    )
    assert [a.kind for a in crossed] == ["REBALANCE"]

    # Déjà surpondérée (28.6% > 25%) -> ne se redéclenche pas
    stayed_above = evaluate_profile_alerts(
        profile,
        previous_entries={"AAPL": above},
        current_entries={"AAPL": _make_entry("AAPL", price=210.0, currency="EUR")},
    )
    assert stayed_above == []


def test_json_alert_state_store_records_global_history(tmp_path: Path) -> None:
    store = JsonAlertStateStore(directory=tmp_path)
    assert store.list_history() == []

    ts1 = datetime(2026, 12, 16, 9, 30, tzinfo=UTC)
    ts2 = datetime(2026, 12, 16, 10, 30, tzinfo=UTC)
    a1 = StockAlert(
        symbol="NVDA",
        kind="WATCH",
        title="Dégradation à CONSERVER",
        detail="Verdict passé de ACHAT à CONSERVER.",
    )
    a2 = StockAlert(
        symbol="AAPL",
        kind="REBALANCE",
        title="Passage à VENDRE",
        detail="Verdict passé de CONSERVER à VENDRE.",
    )
    store.record_alerts([a1], now=ts1)
    store.record_alerts([a2], now=ts2)

    history = store.list_history()
    assert [entry.symbol for entry in history] == ["AAPL", "NVDA"]
    assert history[0].triggered_at == ts2
    assert history[1].triggered_at == ts1
    assert (tmp_path / "history.json").is_file()


def test_json_alert_state_store_caps_history_to_max_entries(tmp_path: Path) -> None:
    store = JsonAlertStateStore(directory=tmp_path, max_entries=2)
    base_ts = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    for idx, symbol in enumerate(["AAA", "BBB", "CCC"]):
        store.record_alerts(
            [
                StockAlert(
                    symbol=symbol,
                    kind="WATCH",
                    title=f"Alerte {symbol}",
                    detail=f"Détail {symbol}",
                )
            ],
            now=base_ts + timedelta(minutes=idx),
        )

    history = store.list_history(limit=10)
    assert [entry.symbol for entry in history] == ["CCC", "BBB"]


def test_evaluate_profile_alerts_no_false_rebalance_when_new_position_added() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=8.0),
            PortfolioPosition(symbol="MSFT", shares=2.0),
            PortfolioPosition(symbol="NVDA", shares=1.0),
        ],
        max_position_pct=50.0,
    )
    prev_entries: dict[str, CatalogEntry | None] = {
        "AAPL": _make_entry("AAPL", price=100.0, verdict="ACHAT", score=80),
        "MSFT": _make_entry("MSFT", price=100.0, verdict="ACHAT", score=80),
    }
    curr_entries: dict[str, CatalogEntry] = {
        "AAPL": _make_entry("AAPL", price=100.0, verdict="ACHAT", score=80),
        "MSFT": _make_entry("MSFT", price=100.0, verdict="ACHAT", score=80),
        "NVDA": _make_entry("NVDA", price=100.0, verdict="ACHAT", score=80),
    }

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries=prev_entries,
        current_entries=curr_entries,
    )
    assert [a for a in alerts if a.symbol == "AAPL" and a.kind == "REBALANCE"] == []


def test_evaluate_profile_alerts_keeps_full_denominator_when_previous_entry_is_none() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=4.0),
            PortfolioPosition(symbol="MSFT", shares=4.0),
        ],
        max_position_pct=50.0,
    )
    # Sans MSFT dans le dénominateur, le poids précédent d'AAPL serait faussé à 100%,
    # ce qui supprimerait à tort l'alerte de franchissement (50.0% -> 54.5%).
    prev_entries: dict[str, CatalogEntry | None] = {
        "AAPL": _make_entry("AAPL", price=100.0, verdict="ACHAT", score=80),
        "MSFT": None,
    }
    curr_entries: dict[str, CatalogEntry] = {
        "AAPL": _make_entry("AAPL", price=120.0, verdict="ACHAT", score=80),
        "MSFT": _make_entry("MSFT", price=100.0, verdict="ACHAT", score=80),
    }

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries=prev_entries,
        current_entries=curr_entries,
    )
    assert [a.symbol for a in alerts if a.kind == "REBALANCE"] == ["AAPL"]


def test_alert_state_store_factory_defaults_to_json_locally(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("PORTFOLIO_FIRESTORE_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    local_store = create_alert_state_store(directory=tmp_path)
    assert isinstance(local_store, JsonAlertStateStore)
    assert local_store.directory == tmp_path


class _StaticMarketDataProvider:
    def __init__(self, items: dict[str, StockData | Exception]) -> None:
        self._items = items
        self.calls: list[str] = []

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        _ = force_refresh
        self.calls.append(symbol)
        if symbol not in self._items:
            raise RuntimeError(f"Donnée absente pour {symbol}")
        value = self._items[symbol]
        if isinstance(value, Exception):
            raise value
        return value


def test_compute_profile_weights_converts_usd_eur_via_market_data() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
        ],
        cash=0.0,
    )
    current_entries = {
        "AAPL": _make_entry("AAPL", price=200.0, currency="USD"),
        "MC.PA": _make_entry("MC.PA", price=180.0, currency="EUR"),
    }
    provider = _StaticMarketDataProvider(
        {
            "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.9, currency="EUR"),
        }
    )

    weights = compute_profile_weights(profile, current_entries, market_data=provider)

    # 200 USD * 0.9 = 180 EUR, donc égalité parfaite 50% / 50% avec MC.PA (180 EUR).
    assert weights["AAPL"] == pytest.approx(50.0)
    assert weights["MC.PA"] == pytest.approx(50.0)
    assert "USDEUR=X" in provider.calls


def test_evaluate_profile_alerts_uses_fx_converted_weights() -> None:
    # Avec un taux USDEUR=X = 0.5 : AAPL (200 USD -> 100 EUR) pèse 50% (<= 55%),
    # alors que sans conversion FX il pèserait 200 / 300 = 66.7% (> 55%).
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
        ],
        cash=0.0,
        max_position_pct=55.0,
    )
    prev_entries = {
        "AAPL": _make_entry("AAPL", price=190.0, currency="USD", score=60, verdict="CONSERVER"),
        "MC.PA": _make_entry("MC.PA", price=100.0, currency="EUR", score=60, verdict="CONSERVER"),
    }
    curr_entries = {
        "AAPL": _make_entry("AAPL", price=200.0, currency="USD", score=60, verdict="CONSERVER"),
        "MC.PA": _make_entry("MC.PA", price=100.0, currency="EUR", score=60, verdict="CONSERVER"),
    }
    provider = _StaticMarketDataProvider(
        {
            "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.5, currency="EUR"),
        }
    )

    alerts_converted = evaluate_profile_alerts(
        profile,
        previous_entries=prev_entries,
        current_entries=curr_entries,
        market_data=provider,
    )
    assert alerts_converted == []

    # Sans market_data et avec devises mixtes (USD + EUR), le repli refuse de sommer
    # des devises hétérogènes : aucune fausse alerte REBALANCE n'est émise.
    alerts_mixed_without_fx = evaluate_profile_alerts(
        profile,
        previous_entries=prev_entries,
        current_entries=curr_entries,
    )
    assert alerts_mixed_without_fx == []


def test_compute_profile_weights_returns_empty_on_mixed_currencies_when_valuate_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
        ],
        cash=0.0,
    )
    current_entries = {
        "AAPL": _make_entry("AAPL", price=200.0, currency="USD"),
        "MC.PA": _make_entry("MC.PA", price=200.0, currency="EUR"),
    }

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("FX provider indisponible")

    monkeypatch.setattr("portfolio_tracker.alerts.valuate_snapshot", _boom)

    with caplog.at_level("WARNING"):
        weights = compute_profile_weights(
            profile,
            current_entries,
            market_data=_StaticMarketDataProvider({}),
        )

    assert weights == {}
    assert "FX provider indisponible" in caplog.text
    assert "devises mixtes" in caplog.text


def test_compute_profile_weights_returns_empty_when_held_position_missing_or_unpriced(
    caplog: pytest.LogCaptureFixture,
) -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MSFT", shares=4.0),
        ],
        cash=0.0,
    )
    aapl_entry = _make_entry("AAPL", price=100.0, currency="USD")
    unpriced_msft = CatalogEntry(
        symbol="MSFT",
        stock=StockData(symbol="MSFT", name="Microsoft Corp", currency="USD", price=None),
        evaluation=None,
        updated_at=datetime(2026, 12, 16, 8, 0, tzinfo=UTC),
    )

    with caplog.at_level("WARNING"):
        assert compute_profile_weights(profile, {"AAPL": aapl_entry}) == {}
        assert (
            compute_profile_weights(profile, {"AAPL": aapl_entry, "MSFT": unpriced_msft})
            == {}
        )
    assert "MSFT" in caplog.text


def test_compute_profile_weights_ignores_unpriced_watchlist_positions() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
            PortfolioPosition(symbol="WATCHME", shares=0.0),
        ],
        cash=0.0,
    ).model_copy(update={"base_currency": "EUR"})
    aapl_entry = _make_entry("AAPL", price=200.0, currency="USD")
    mc_entry = _make_entry("MC.PA", price=500.0, currency="EUR")
    calls: list[str] = []

    class _FxOnlyProvider:
        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            _ = force_refresh
            calls.append(symbol)
            if symbol == "USDEUR=X":
                return StockData(symbol="USDEUR=X", name="USD/EUR", currency="EUR", price=0.9)
            raise RuntimeError(f"Ne devrait pas être appelé pour {symbol}")

    weights = compute_profile_weights(
        profile,
        {"AAPL": aapl_entry, "MC.PA": mc_entry},
        market_data=_FxOnlyProvider(),
    )
    assert "WATCHME" not in calls
    assert set(weights.keys()) == {"AAPL", "MC.PA"}
    assert abs(sum(weights.values()) - 100.0) < 0.01


def test_rebalance_sell_alert_fires_even_when_already_overweight() -> None:
    profile = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
        cash=1000.0,
        max_position_pct=25.0,
    )
    previous = _make_entry("AAPL", price=200.0, currency="EUR", verdict="CONSERVER", score=55)
    current = _make_entry("AAPL", price=210.0, currency="EUR", verdict="VENDRE", score=30)

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries={"AAPL": previous},
        current_entries={"AAPL": current},
    )
    assert [a.title for a in alerts] == ["Passage à VENDRE"]


def test_compute_profile_weights_returns_empty_on_missing_currency_with_known_currency() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="MC.PA", shares=1.0),
            PortfolioPosition(symbol="NOCURR", shares=2.0),
        ],
        cash=0.0,
    ).model_copy(update={"base_currency": "EUR"})
    mc_entry = _make_entry("MC.PA", price=500.0, currency="EUR")
    noc_base = _make_entry("NOCURR", price=100.0, currency="EUR")
    noc_entry = noc_base.model_copy(
        update={"stock": noc_base.stock.model_copy(update={"currency": None})}
    )
    assert compute_profile_weights(profile, {"MC.PA": mc_entry, "NOCURR": noc_entry}) == {}


def test_alert_settings_weekly_digest_default_true() -> None:
    assert AlertSettings().weekly_digest_enabled is True
    assert AlertSettings.model_validate({"enabled": True}).weekly_digest_enabled is True
    assert AlertSettings(weekly_digest_enabled=False).weekly_digest_enabled is False


def test_build_weekly_digest_payload_active_and_calm_without_quota() -> None:
    health = PortfolioHealthSummary(
        score=74,
        weekly_delta=2,
        evaluated_weight_pct=100.0,
        buy_count=3,
        hold_count=1,
        sell_count=0,
    )
    earnings = [
        UpcomingEarning(
            symbol="AAPL",
            name="Apple",
            is_held=True,
            earnings_date="2026-12-25T16:00:00+00:00",
            days_until=2,
        ),
        UpcomingEarning(
            symbol="MSFT",
            name="Microsoft",
            is_held=False,
            earnings_date="2026-12-23T20:00:00+00:00",
            days_until=0,
        ),
    ]
    alerts = [
        AlertHistoryEntry(
            id="a1",
            symbol="NVDA",
            kind="REBALANCE",
            title="Position surpondérée",
            detail="Détail",
            triggered_at=datetime(2026, 12, 22, 8, 0, tzinfo=UTC),
        )
    ]

    title, body = build_weekly_digest_payload(
        health=health,
        upcoming_earnings_7d=earnings,
        recent_alerts=alerts,
    )
    assert title == "Bilan hebdo · Santé 74/100 (+2)"
    assert "AAPL (J-2)" in body
    assert "MSFT (Aujourd'hui)" in body
    assert "NVDA (Position surpondérée)" in body
    assert "Voir les 3 points à vérifier" in body
    assert "quota" not in title.lower()
    assert "quota" not in body.lower()

    calm_title, calm_body = build_weekly_digest_payload(
        health=health.model_copy(update={"weekly_delta": None}),
        upcoming_earnings_7d=[],
        recent_alerts=[],
    )
    assert calm_title == "Bilan hebdo · Santé 74/100"
    assert calm_body == "Tout est calme cette semaine."
    assert "quota" not in calm_body.lower()

    empty_title, empty_body = build_weekly_digest_payload(
        health=None,
        upcoming_earnings_7d=[],
        recent_alerts=[],
    )
    assert empty_title == "Bilan hebdo"
    assert empty_body == "Tout est calme cette semaine."


def test_json_alert_state_store_weekly_digest_state_roundtrip(tmp_path: Path) -> None:
    store = JsonAlertStateStore(directory=tmp_path)
    assert store.get_weekly_digest_state("alice") == (None, None)

    ts = datetime(2026, 12, 23, 7, 0, tzinfo=UTC)
    store.save_weekly_digest_state("alice", 72, now=ts)
    score, score_at = store.get_weekly_digest_state("alice")
    assert score == 72
    assert score_at == ts
    assert store.get_weekly_digest_state("bob") == (None, None)
