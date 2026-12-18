"""Tests unitaires isolés pour les alertes passives (contracts.py & alerts.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from portfolio_tracker.alerts import (
    GcsAlertStateStore,
    JsonAlertStateStore,
    alert_cooldown_key,
    create_alert_state_store,
    evaluate_profile_alerts,
    filter_alerts_by_cooldown,
    format_alerts_messages,
)
from portfolio_tracker.contracts import (
    AlertSettings,
    CatalogEntry,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    StockAlert,
    StockData,
    StockEvaluation,
    Verdict,
)
from portfolio_tracker.gcs_store import NotFound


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


def test_filter_alerts_by_cooldown_prevents_duplicates_until_expiry() -> None:
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    alert = StockAlert(
        symbol="NVDA",
        kind="WATCH",
        title="Dégradation à CONSERVER",
        detail="Verdict passé de ACHAT à CONSERVER.",
    )

    first_batch, state_after_first = filter_alerts_by_cooldown(
        [alert],
        state={},
        cooldown_hours=168,
        now=t0,
    )
    assert first_batch == [alert]
    assert alert_cooldown_key("NVDA", "WATCH") in state_after_first

    # 72h plus tard : encore dans le cooldown de 168h
    second_batch, _ = filter_alerts_by_cooldown(
        [alert],
        state=state_after_first,
        cooldown_hours=168,
        now=t0 + timedelta(hours=72),
    )
    assert second_batch == []

    # 168h plus tard : cooldown expiré
    third_batch, _ = filter_alerts_by_cooldown(
        [alert],
        state=state_after_first,
        cooldown_hours=168,
        now=t0 + timedelta(hours=168),
    )
    assert third_batch == [alert]


def test_format_alerts_messages_groups_and_splits_over_4096() -> None:
    profile = _make_profile(positions=[])
    assert format_alerts_messages(profile, []) == []

    alerts = [
        StockAlert(
            symbol=f"SYM{i}",
            kind="REBALANCE",
            title="Position surpondérée (32.0%)",
            detail="Poids de 32.0% supérieur à la limite de 25.0%. " + ("x" * 120),
        )
        for i in range(40)
    ]
    messages = format_alerts_messages(profile, alerts)
    assert len(messages) >= 2
    for msg in messages:
        assert msg.startswith("🔔 Alertes portefeuille — Sacha")
        assert len(msg) <= 4096


def test_json_alert_state_store_roundtrip_and_security(tmp_path: Path) -> None:
    store = JsonAlertStateStore(directory=tmp_path)
    assert store.load_state("p1") == {}

    ts = datetime(2026, 12, 16, 9, 30, tzinfo=UTC)
    store.save_state("p1", {"NVDA:PRICE_DROP": ts})
    loaded = store.load_state("p1")
    assert loaded == {"NVDA:PRICE_DROP": ts}

    with pytest.raises(ValueError, match="profile_id invalide"):
        store.load_state("../escape")


class _FakeBlob:
    def __init__(self, storage: dict[str, str], name: str) -> None:
        self._storage = storage
        self._name = name

    def download_as_text(self, encoding: str = "utf-8") -> str:
        _ = encoding
        if self._name not in self._storage:
            raise NotFound(self._name)
        return self._storage[self._name]

    def upload_from_string(self, data: str, content_type: str = "") -> None:
        _ = content_type
        self._storage[self._name] = data


class _FakeBucket:
    def __init__(self, storage: dict[str, str]) -> None:
        self._storage = storage

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(self._storage, name)


class _FakeGcsClient:
    def __init__(self) -> None:
        self.storage: dict[str, str] = {}

    def bucket(self, name: str) -> _FakeBucket:
        _ = name
        return _FakeBucket(self.storage)


def test_gcs_alert_state_store_roundtrip_and_factory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client = _FakeGcsClient()
    store = GcsAlertStateStore("my-bucket", client=client)
    assert store.load_state("p1") == {}

    ts = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    store.save_state("p1", {"NVDA:WATCH": ts})
    assert "alerts/state/p1.json" in client.storage
    assert store.load_state("p1") == {"NVDA:WATCH": ts}

    monkeypatch.delenv("PORTFOLIO_GCS_BUCKET", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    local_store = create_alert_state_store(directory=tmp_path)
    assert isinstance(local_store, JsonAlertStateStore)
    assert local_store.directory == tmp_path

    monkeypatch.setenv("PORTFOLIO_GCS_BUCKET", "prod-bucket")
    gcs_store = create_alert_state_store(client=client)
    assert isinstance(gcs_store, GcsAlertStateStore)
