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


def test_evaluate_alerts_targeting_matrix_possessor_vs_watcher() -> None:
    # Possesseur : NVDA (20% du portefeuille, sous max_position_pct=25%) + CASH
    # Watcher : MSFT (shares=0)
    holder_profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2),
            PortfolioPosition(symbol="MSFT", shares=0),
        ],
        cash=800.0,
        max_position_pct=25.0,
    )
    prev_nvda = _make_entry("NVDA", price=100.0, score=50, verdict="CONSERVER", low_52w=60.0, high_52w=140.0)
    curr_nvda = _make_entry("NVDA", price=115.0, score=75, verdict="ACHAT", low_52w=60.0, high_52w=118.0)

    prev_msft = _make_entry("MSFT", price=100.0, score=50, verdict="CONSERVER", low_52w=60.0, high_52w=140.0)
    curr_msft = _make_entry("MSFT", price=115.0, score=75, verdict="ACHAT", low_52w=60.0, high_52w=118.0)

    alerts = evaluate_profile_alerts(
        holder_profile,
        previous_entries={"NVDA": prev_nvda, "MSFT": prev_msft},
        current_entries={"NVDA": curr_nvda, "MSFT": curr_msft},
    )
    nvda_kinds = {a.kind for a in alerts if a.symbol == "NVDA"}
    msft_kinds = {a.kind for a in alerts if a.symbol == "MSFT"}

    # Possesseur : VERDICT_UPGRADE (sous 25%), SCORE_SURGE, PRICE_SURGE, NEAR_52W_HIGH
    assert nvda_kinds == {"VERDICT_UPGRADE", "SCORE_SURGE", "PRICE_SURGE", "NEAR_52W_HIGH"}
    # Watcher : VERDICT_UPGRADE, SCORE_SURGE (pas PRICE_SURGE ni NEAR_52W_HIGH)
    assert msft_kinds == {"VERDICT_UPGRADE", "SCORE_SURGE"}


def test_evaluate_alerts_downgrade_drop_and_near_52w_low_matrix() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2),
            PortfolioPosition(symbol="MSFT", shares=0),
        ],
        cash=800.0,
        max_position_pct=25.0,
    )
    prev_nvda = _make_entry("NVDA", price=100.0, score=55, verdict="CONSERVER", low_52w=85.0, high_52w=140.0)
    curr_nvda = _make_entry("NVDA", price=86.0, score=35, verdict="VENDRE", low_52w=85.0, high_52w=140.0)

    prev_msft = _make_entry("MSFT", price=100.0, score=55, verdict="CONSERVER", low_52w=85.0, high_52w=140.0)
    curr_msft = _make_entry("MSFT", price=86.0, score=35, verdict="VENDRE", low_52w=85.0, high_52w=140.0)

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries={"NVDA": prev_nvda, "MSFT": prev_msft},
        current_entries={"NVDA": curr_nvda, "MSFT": curr_msft},
    )
    nvda_kinds = {a.kind for a in alerts if a.symbol == "NVDA"}
    msft_kinds = {a.kind for a in alerts if a.symbol == "MSFT"}

    assert nvda_kinds == {"VERDICT_DOWNGRADE", "SCORE_DROP", "PRICE_DROP", "NEAR_52W_LOW"}
    # Watcher : PRICE_DROP (point d'entrée) + NEAR_52W_LOW, mais jamais VENDRE ni SCORE_DROP
    assert msft_kinds == {"PRICE_DROP", "NEAR_52W_LOW"}


def test_evaluate_alerts_overweight_blocks_verdict_upgrade_for_holder() -> None:
    profile = _make_profile(
        positions=[PortfolioPosition(symbol="NVDA", shares=10)],
        cash=0.0,
        max_position_pct=25.0,
    )
    prev_nvda = _make_entry("NVDA", price=100.0, score=55, verdict="CONSERVER")
    curr_nvda = _make_entry("NVDA", price=102.0, score=75, verdict="ACHAT")

    alerts = evaluate_profile_alerts(
        profile,
        previous_entries={"NVDA": prev_nvda},
        current_entries={"NVDA": curr_nvda},
    )
    kinds = {a.kind for a in alerts}
    assert "OVERWEIGHT" in kinds
    assert "VERDICT_UPGRADE" not in kinds


def test_evaluate_alerts_respects_disabled_flag_and_notify_overweight_false() -> None:
    disabled_profile = _make_profile(
        positions=[PortfolioPosition(symbol="NVDA", shares=10)],
        alerts=AlertSettings(enabled=False),
    )
    curr = _make_entry("NVDA", price=100.0, score=80, verdict="ACHAT")
    assert (
        evaluate_profile_alerts(
            disabled_profile,
            previous_entries={"NVDA": None},
            current_entries={"NVDA": curr},
        )
        == []
    )

    no_overweight_profile = _make_profile(
        positions=[PortfolioPosition(symbol="NVDA", shares=10)],
        alerts=AlertSettings(notify_overweight=False),
    )
    assert (
        evaluate_profile_alerts(
            no_overweight_profile,
            previous_entries={"NVDA": None},
            current_entries={"NVDA": curr},
        )
        == []
    )


def test_filter_alerts_by_cooldown_prevents_duplicates_until_expiry() -> None:
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    alert = StockAlert(
        symbol="NVDA",
        kind="PRICE_DROP",
        title="Forte baisse",
        detail="-10%",
    )

    first_batch, state_after_first = filter_alerts_by_cooldown(
        [alert],
        state={},
        cooldown_hours=72,
        now=t0,
    )
    assert first_batch == [alert]
    assert alert_cooldown_key("NVDA", "PRICE_DROP") in state_after_first

    # 24h plus tard : encore dans le cooldown de 72h
    second_batch, _ = filter_alerts_by_cooldown(
        [alert],
        state=state_after_first,
        cooldown_hours=72,
        now=t0 + timedelta(hours=24),
    )
    assert second_batch == []

    # 72h plus tard : cooldown expiré
    third_batch, _ = filter_alerts_by_cooldown(
        [alert],
        state=state_after_first,
        cooldown_hours=72,
        now=t0 + timedelta(hours=72),
    )
    assert third_batch == [alert]


def test_format_alerts_messages_groups_and_splits_over_4096() -> None:
    profile = _make_profile(positions=[])
    assert format_alerts_messages(profile, []) == []

    alerts = [
        StockAlert(
            symbol=f"SYM{i}",
            kind="SCORE_SURGE",
            title="Forte hausse de note (+15 pts)",
            detail="Note passée de 60/100 à 75/100. " + ("x" * 120),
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
    store.save_state("p1", {"NVDA:VERDICT_UPGRADE": ts})
    assert "alerts/state/p1.json" in client.storage
    assert store.load_state("p1") == {"NVDA:VERDICT_UPGRADE": ts}

    monkeypatch.delenv("PORTFOLIO_GCS_BUCKET", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    local_store = create_alert_state_store(directory=tmp_path)
    assert isinstance(local_store, JsonAlertStateStore)
    assert local_store.directory == tmp_path

    monkeypatch.setenv("PORTFOLIO_GCS_BUCKET", "prod-bucket")
    gcs_store = create_alert_state_store(client=client)
    assert isinstance(gcs_store, GcsAlertStateStore)
