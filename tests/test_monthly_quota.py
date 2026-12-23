"""Tests unitaires isolés pour le quota mensuel d'analyses IA (spec 32)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from portfolio_tracker.catalog_store import CATALOG_DIR_ENV_VAR, JsonCatalogStore
from portfolio_tracker.contracts import (
    CatalogEntry,
    DiversificationIdea,
    DiversificationSuggestions,
    EvaluationBaseline,
    EvaluationBreakdown,
    MonthlyAiQuotaUsage,
    PortfolioAdvice,
    PortfolioAdviceItem,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
    QuotaStatus,
    StockData,
    StockEvaluation,
    SuggestPositionContext,
)
from portfolio_tracker.firestore_store import (
    DEFAULT_MONTHLY_AI_QUOTA,
    DEFAULT_MONTHLY_AI_QUOTA_ENV_VAR,
    FirestoreStoreError,
    InMemoryMonthlyQuotaStore,
    build_quota_status,
    current_month_utc,
    next_month_reset_utc,
    resolve_default_monthly_ai_quota,
)
from portfolio_tracker.json_store import StorePreconditionError
from portfolio_tracker.market_data import StockNotFoundError
from portfolio_tracker.web import (
    PWA_SESSION_COOKIE_NAME,
    _sign_session_token,
    create_app,
)

_SESSION_SECRET = "test-pwa-session-secret-0123456789"


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isole le catalogue local et la configuration de session PWA."""
    monkeypatch.setenv(CATALOG_DIR_ENV_VAR, str(tmp_path / "catalog"))
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("PWA_SESSION_SECRET", _SESSION_SECRET)
    monkeypatch.delenv(DEFAULT_MONTHLY_AI_QUOTA_ENV_VAR, raising=False)
    monkeypatch.delenv("PWA_INVITE_CODE", raising=False)
    monkeypatch.delenv("PWA_MAX_PROFILES", raising=False)


class _FakePortfolioStore:
    def __init__(self, config: PreferencesConfig, *, version: int = 1) -> None:
        self.config = config
        self.version = version

    def load_preferences(self) -> tuple[PreferencesConfig, int]:
        return self.config, self.version

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        if version_token is not None and version_token != self.version:
            raise StorePreconditionError("Conflit optimiste simulé")
        self.config = config
        self.version += 1


class _FakeMarketDataProvider:
    def __init__(self, stocks: dict[str, StockData] | None = None) -> None:
        self._stocks = stocks or {}
        self.calls: list[str] = []

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        _ = force_refresh
        self.calls.append(symbol)
        if symbol not in self._stocks:
            raise StockNotFoundError(f"Symbole introuvable : {symbol}")
        return self._stocks[symbol]


class _FakeEvaluator:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def evaluate(
        self,
        stock: StockData,
        *,
        portfolio_context: str | None = None,
    ) -> StockEvaluation:
        _ = portfolio_context
        self.calls.append(stock.symbol)
        return _make_evaluation(stock.symbol)


class _FakeSuggester:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def suggest_diversification(
        self,
        *,
        held_positions: Sequence[SuggestPositionContext],
        watchlist_positions: Sequence[SuggestPositionContext],
        strategy: str,
        max_position_pct: float,
        include_etfs: bool = True,
    ) -> DiversificationSuggestions:
        _ = (watchlist_positions, strategy, max_position_pct, include_etfs)
        self.calls.append([p.symbol for p in held_positions])
        return DiversificationSuggestions(
            ideas=[
                DiversificationIdea(
                    symbol="JNJ",
                    name="Johnson & Johnson",
                    sector="Santé",
                    rationale="Exposition défensive.",
                ),
                DiversificationIdea(
                    symbol="MC.PA",
                    name="LVMH",
                    sector="Luxe",
                    rationale="Diversification européenne.",
                ),
                DiversificationIdea(
                    symbol="SAP.DE",
                    name="SAP SE",
                    sector="Logiciels",
                    rationale="Revenus récurrents cloud.",
                ),
            ],
            model="gemini-test",
            sources=["https://example.com/suggest"],
        )


class _FakeAdvisor:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def advise_portfolio(
        self,
        *,
        held_positions: Sequence[SuggestPositionContext],
        watchlist_positions: Sequence[SuggestPositionContext],
        strategy: str,
        max_position_pct: float,
        budget_amount: float | None = None,
        include_etfs: bool = True,
        account_type: str = "CTO_PEA",
    ) -> PortfolioAdvice:
        _ = (watchlist_positions, strategy, max_position_pct, include_etfs, account_type)
        self.calls.append([p.symbol for p in held_positions])
        return PortfolioAdvice(
            diagnosis="Portefeuille équilibré.",
            recommendations=[
                PortfolioAdviceItem(
                    action="ALLEGER",
                    symbol="AAPL",
                    name="Apple Inc.",
                    sector="Technologie",
                    allocation_pct=0.0 if budget_amount is not None else None,
                    rationale="Réduire la concentration.",
                ),
                PortfolioAdviceItem(
                    action="INITIER",
                    symbol="JNJ",
                    name="Johnson & Johnson",
                    sector="Santé",
                    allocation_pct=60.0 if budget_amount is not None else None,
                    rationale="Ancrage défensif.",
                ),
                PortfolioAdviceItem(
                    action="DIVERSIFIER",
                    symbol="MC.PA",
                    name="LVMH",
                    sector="Luxe",
                    allocation_pct=40.0 if budget_amount is not None else None,
                    rationale="Diversification géographique.",
                ),
            ],
            budget_amount=budget_amount,
            model="gemini-test",
            sources=["https://example.com/advise"],
        )


def _make_stock(symbol: str, price: float = 100.0, currency: str = "EUR") -> StockData:
    return StockData(
        symbol=symbol,
        name=f"{symbol} Corp",
        price=price,
        currency=currency,
        sector="Technologie",
        market_cap=1_000_000_000.0,
    )


def _make_evaluation(symbol: str, score: int = 80) -> StockEvaluation:
    return StockEvaluation(
        symbol=symbol,
        verdict="ACHAT",
        score=score,
        breakdown=EvaluationBreakdown(
            fundamentals=20,
            valuation=20,
            catalysts_news=20,
            risks_news=20,
        ),
        comment=f"Commentaire {symbol}.",
        summary=f"Synthèse {symbol}.",
        strengths=["Solidité"],
        risks=["Concurrence"],
        sources=["https://example.com/report"],
        model="gemini-test",
    )


def _make_fresh_catalog_entry(symbol: str, price: float = 100.0) -> CatalogEntry:
    now = datetime.now(UTC)
    return CatalogEntry(
        symbol=symbol,
        stock=_make_stock(symbol, price=price),
        evaluation=_make_evaluation(symbol),
        updated_at=now,
        market_updated_at=now,
        evaluation_updated_at=now,
    )


def _make_profile(
    *,
    profile_id: str = "alice",
    name: str = "Alice",
    email: str = "alice@example.com",
    positions: list[PortfolioPosition] | None = None,
    cash: float = 1000.0,
    monthly_ai_quota_limit: int | None = None,
) -> PortfolioProfile:
    return PortfolioProfile(
        id=profile_id,
        name=name,
        email=email,
        strategy="Croissance équilibrée",
        max_position_pct=25.0,
        base_currency="EUR",
        monthly_ai_quota_limit=monthly_ai_quota_limit,
        snapshot=PortfolioSnapshot(
            updated_at=datetime(2026, 12, 16, 10, 0, tzinfo=UTC),
            positions=positions or [],
            cash=cash,
        ),
    )


def _make_authenticated_client(app: Any, profile_id: str = "alice") -> TestClient:
    token = _sign_session_token(profile_id, _SESSION_SECRET)
    client = TestClient(app, headers={"Origin": "http://testserver"})
    client.cookies.set(PWA_SESSION_COOKIE_NAME, token)
    return client


def _make_app(
    *,
    tmp_path: Path,
    profiles: list[PortfolioProfile],
    quota_store: InMemoryMonthlyQuotaStore | None = None,
    default_monthly_ai_quota: int | None = None,
    stocks: dict[str, StockData] | None = None,
    cached_entries: list[CatalogEntry] | None = None,
    evaluator: _FakeEvaluator | None = None,
    suggester: _FakeSuggester | None = None,
    advisor: _FakeAdvisor | None = None,
) -> tuple[Any, _FakeEvaluator, _FakeMarketDataProvider, InMemoryMonthlyQuotaStore]:
    catalog = JsonCatalogStore(directory=tmp_path / "catalog")
    for entry in cached_entries or []:
        catalog.save_entry(entry)
    fake_market = _FakeMarketDataProvider(stocks=stocks)
    fake_eval = evaluator or _FakeEvaluator()
    q_store = quota_store or InMemoryMonthlyQuotaStore()
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=profiles)),
        catalog_store=catalog,
        monthly_quota_store=q_store,
        default_monthly_ai_quota=default_monthly_ai_quota,
        market_data=fake_market,
        evaluator=fake_eval,
        suggester=suggester or _FakeSuggester(),
        advisor=advisor or _FakeAdvisor(),
        ai_cooldown_seconds=0.0,
    )
    return app, fake_eval, fake_market, q_store


# ---------------------------------------------------------------------------
# Contrats & helpers quota
# ---------------------------------------------------------------------------


def test_quota_helpers_month_and_reset_at() -> None:
    mid_year = datetime(2026, 6, 15, 14, 30, tzinfo=UTC)
    assert current_month_utc(mid_year) == "2026-06"
    assert next_month_reset_utc(mid_year) == datetime(2026, 7, 1, 0, 0, tzinfo=UTC)

    december = datetime(2026, 12, 23, 21, 0, tzinfo=UTC)
    assert current_month_utc(december) == "2026-12"
    assert next_month_reset_utc(december) == datetime(2027, 1, 1, 0, 0, tzinfo=UTC)


def test_resolve_default_monthly_ai_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_default_monthly_ai_quota() == DEFAULT_MONTHLY_AI_QUOTA
    assert resolve_default_monthly_ai_quota(5) == 5

    monkeypatch.setenv(DEFAULT_MONTHLY_AI_QUOTA_ENV_VAR, "12")
    assert resolve_default_monthly_ai_quota() == 12
    assert resolve_default_monthly_ai_quota(3) == 3


def test_contracts_quota_validation() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    usage = MonthlyAiQuotaUsage(
        month="2026-12",
        symbols=["msft", "AAPL", " aapl "],
        updated_at=now,
    )
    assert usage.symbols == ["AAPL", "MSFT"]

    status = build_quota_status(usage, limit=5, now=now)
    assert isinstance(status, QuotaStatus)
    assert status.used == 2
    assert status.remaining == 3
    assert status.reset_at == datetime(2027, 1, 1, 0, 0, tzinfo=UTC)

    with pytest.raises(ValidationError):
        _make_profile(monthly_ai_quota_limit=-1)
    with pytest.raises(ValidationError):
        _make_profile(monthly_ai_quota_limit=True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# InMemoryMonthlyQuotaStore
# ---------------------------------------------------------------------------


def test_in_memory_quota_store_idempotence_dedup_and_limit() -> None:
    store = InMemoryMonthlyQuotaStore()
    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)

    assert store.get_usage("alice", "2026-12") is None

    u1 = store.try_claim_symbols(
        "alice",
        "2026-12",
        ["aapl", " AAPL ", "msft", "nvda"],
        limit=2,
        now=now,
    )
    assert u1.symbols == ["AAPL", "MSFT"]

    # Idempotence : rappeler un symbole déjà présent ne consomme pas de slot.
    u2 = store.try_claim_symbols("alice", "2026-12", ["AAPL", "tsla"], limit=2, now=now)
    assert u2.symbols == ["AAPL", "MSFT"]

    # Limite à 0 : aucun nouveau symbole ne peut être réclamé.
    u_zero = store.try_claim_symbols("bob", "2026-12", ["AAPL"], limit=0, now=now)
    assert u_zero.symbols == []

    status_alice = store.get_quota_status("alice", limit=2, now=now)
    assert status_alice.used == 2
    assert status_alice.remaining == 0
    assert status_alice.reset_at == datetime(2027, 1, 1, 0, 0, tzinfo=UTC)


def test_in_memory_quota_store_isolation_by_month_and_profile() -> None:
    store = InMemoryMonthlyQuotaStore()
    dec = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    jan = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)

    store.try_claim_symbols("alice", "2026-12", ["AAPL"], limit=1, now=dec)
    store.try_claim_symbols("bob", "2026-12", ["MSFT"], limit=1, now=dec)
    store.try_claim_symbols("alice", "2027-01", ["NVDA"], limit=1, now=jan)

    assert store.get_usage("alice", "2026-12") is not None
    assert store.get_usage("alice", "2026-12").symbols == ["AAPL"]  # type: ignore[union-attr]
    assert store.get_usage("bob", "2026-12").symbols == ["MSFT"]  # type: ignore[union-attr]
    assert store.get_usage("alice", "2027-01").symbols == ["NVDA"]  # type: ignore[union-attr]


def test_in_memory_quota_store_release_symbol() -> None:
    store = InMemoryMonthlyQuotaStore()
    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)

    store.try_claim_symbols("alice", "2026-12", ["AAPL", "MSFT"], limit=2, now=now)
    released = store.release_symbol("alice", "2026-12", "aapl", now=now)
    assert released is not None
    assert released.symbols == ["MSFT"]

    # Une fois libéré, un nouveau symbole peut prendre la place.
    after = store.try_claim_symbols("alice", "2026-12", ["NVDA"], limit=2, now=now)
    assert after.symbols == ["MSFT", "NVDA"]

    # Libération sur mois ou symbole inexistant : sans erreur.
    assert store.release_symbol("alice", "2025-01", "AAPL", now=now) is None


# ---------------------------------------------------------------------------
# Intégration web.py
# ---------------------------------------------------------------------------


def test_get_quota_requires_auth_and_returns_status(tmp_path: Path) -> None:
    app, _, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[_make_profile()],
        default_monthly_ai_quota=5,
    )
    anon_client = TestClient(app)
    assert anon_client.get("/api/quota").status_code == 401

    client = _make_authenticated_client(app)
    resp = client.get("/api/quota")
    assert resp.status_code == 200
    body = resp.json()
    assert body["month"] == current_month_utc()
    assert body["limit"] == 5
    assert body["used"] == 0
    assert body["remaining"] == 5
    assert body["symbols"] == []
    assert "reset_at" in body


def test_eval_cache_hit_consumes_one_credit_and_deduplicates(tmp_path: Path) -> None:
    app, fake_eval, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[_make_profile()],
        default_monthly_ai_quota=3,
        cached_entries=[_make_fresh_catalog_entry("AAPL")],
    )
    client = _make_authenticated_client(app)

    r1 = client.post("/api/eval/AAPL")
    assert r1.status_code == 200
    assert r1.json()["cached"] is True
    assert fake_eval.calls == []

    q1 = client.get("/api/quota").json()
    assert q1["used"] == 1
    assert q1["remaining"] == 2
    assert q1["symbols"] == ["AAPL"]

    # Même symbole rappelé dans le même mois : toujours 1 crédit.
    r2 = client.post("/api/eval/aapl")
    assert r2.status_code == 200
    q2 = client.get("/api/quota").json()
    assert q2["used"] == 1
    assert q2["remaining"] == 2


def test_eval_limit_reached_blocks_new_symbol_but_allows_existing(tmp_path: Path) -> None:
    app, fake_eval, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[_make_profile()],
        default_monthly_ai_quota=1,
        cached_entries=[
            _make_fresh_catalog_entry("AAPL"),
            _make_fresh_catalog_entry("MSFT"),
        ],
    )
    client = _make_authenticated_client(app)

    # 1er symbole : OK, atteint le plafond 1/1.
    assert client.post("/api/eval/AAPL").status_code == 200

    # Nouveau symbole (même en cache) -> 429 avec message FR explicite.
    reset_str = next_month_reset_utc().strftime("%d/%m/%Y")
    blocked = client.post("/api/eval/MSFT")
    assert blocked.status_code == 429
    detail = blocked.json()["detail"]
    assert "1/1" in detail
    assert reset_str in detail
    assert fake_eval.calls == []

    # Symbole déjà décompté -> toujours 200.
    allowed_again = client.post("/api/eval/AAPL")
    assert allowed_again.status_code == 200
    assert client.get("/api/quota").json()["used"] == 1


def test_eval_technical_404_releases_claimed_symbol(tmp_path: Path) -> None:
    app, fake_eval, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[_make_profile()],
        default_monthly_ai_quota=1,
        stocks={},  # Aucun titre connu -> 404 StockNotFoundError
    )
    client = _make_authenticated_client(app)

    resp = client.post("/api/eval/UNKNOWN")
    assert resp.status_code == 404
    assert fake_eval.calls == []

    quota = client.get("/api/quota").json()
    assert quota["used"] == 0
    assert quota["remaining"] == 1
    assert quota["symbols"] == []


def test_portfolio_keeps_all_valuations_but_filters_evaluations_by_quota(
    tmp_path: Path,
) -> None:
    positions = [
        PortfolioPosition(symbol="AAPL", shares=10.0),  # 10 * 200 = 2000 (priorité 1)
        PortfolioPosition(symbol="MSFT", shares=2.0),   # 2 * 100 = 200   (priorité 2)
        PortfolioPosition(symbol="NVDA", shares=0.0),   # watchlist       (priorité 3)
    ]
    app, _, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[_make_profile(positions=positions)],
        default_monthly_ai_quota=1,
        cached_entries=[
            _make_fresh_catalog_entry("AAPL", price=200.0),
            _make_fresh_catalog_entry("MSFT", price=100.0),
            _make_fresh_catalog_entry("NVDA", price=50.0),
        ],
    )
    client = _make_authenticated_client(app)

    resp = client.get("/api/portfolio")
    assert resp.status_code == 200
    data = resp.json()

    by_symbol = {p["symbol"]: p for p in data["positions"]}
    assert set(by_symbol.keys()) == {"AAPL", "MSFT"}
    assert by_symbol["AAPL"]["market_value"] == pytest.approx(2000.0)
    assert by_symbol["AAPL"]["evaluation"] is not None
    assert by_symbol["AAPL"]["quota_exceeded"] is False

    assert by_symbol["MSFT"]["market_value"] == pytest.approx(200.0)
    assert by_symbol["MSFT"]["evaluation"] is None
    assert by_symbol["MSFT"]["quota_exceeded"] is True

    watchlist = {w["symbol"]: w for w in data["watchlist"]}
    assert "NVDA" in watchlist
    assert watchlist["NVDA"]["evaluation"] is None
    assert watchlist["NVDA"]["quota_exceeded"] is True

    quota = client.get("/api/quota").json()
    assert quota["used"] == 1
    assert quota["symbols"] == ["AAPL"]


def test_profile_monthly_ai_quota_limit_overrides_default(tmp_path: Path) -> None:
    alice = _make_profile(profile_id="alice", monthly_ai_quota_limit=2)
    bob = _make_profile(profile_id="bob", email="bob@example.com", monthly_ai_quota_limit=None)
    app, _, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[alice, bob],
        default_monthly_ai_quota=1,
        cached_entries=[
            _make_fresh_catalog_entry("AAPL"),
            _make_fresh_catalog_entry("MSFT"),
        ],
    )
    alice_client = _make_authenticated_client(app, profile_id="alice")
    bob_client = _make_authenticated_client(app, profile_id="bob")

    assert alice_client.get("/api/quota").json()["limit"] == 2
    assert bob_client.get("/api/quota").json()["limit"] == 1

    # Alice peut analyser 2 symboles ; Bob est bloqué dès le 2e (isolation + surcharge).
    assert alice_client.post("/api/eval/AAPL").status_code == 200
    assert alice_client.post("/api/eval/MSFT").status_code == 200

    assert bob_client.post("/api/eval/AAPL").status_code == 200
    assert bob_client.post("/api/eval/MSFT").status_code == 429


def test_buy_and_watch_remain_allowed_at_quota_limit(tmp_path: Path) -> None:
    app, _, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[_make_profile(cash=5000.0)],
        default_monthly_ai_quota=1,
        stocks={
            "AAPL": _make_stock("AAPL", price=100.0),
            "MSFT": _make_stock("MSFT", price=150.0),
            "NVDA": _make_stock("NVDA", price=120.0),
        },
        cached_entries=[_make_fresh_catalog_entry("AAPL", price=100.0)],
    )
    client = _make_authenticated_client(app)

    # Atteindre le plafond 1/1.
    assert client.post("/api/eval/AAPL").status_code == 200
    assert client.get("/api/quota").json()["remaining"] == 0

    buy_resp = client.post(
        "/api/positions/buy",
        json={"symbol": "MSFT", "quantity": 2.0},
    )
    assert buy_resp.status_code == 200

    watch_resp = client.post(
        "/api/positions/watch",
        json={"symbol": "NVDA"},
    )
    assert watch_resp.status_code == 200


def test_suggest_and_advise_not_blocked_by_quota_excluded_positions(
    tmp_path: Path,
) -> None:
    positions = [
        PortfolioPosition(symbol="AAPL", shares=10.0),  # dans le quota
        PortfolioPosition(symbol="MSFT", shares=2.0),   # exclue du quota, non évaluée
    ]
    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()
    app, fake_eval, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[_make_profile(positions=positions)],
        default_monthly_ai_quota=1,
        stocks={
            "AAPL": _make_stock("AAPL", price=200.0),
            "MSFT": _make_stock("MSFT", price=100.0),
        },
        cached_entries=[_make_fresh_catalog_entry("AAPL", price=200.0)],
        suggester=suggester,
        advisor=advisor,
    )
    client = _make_authenticated_client(app)

    # Pré-remplit le quota avec AAPL via /api/portfolio.
    assert client.get("/api/portfolio").status_code == 200
    assert client.get("/api/quota").json()["symbols"] == ["AAPL"]

    suggest_resp = client.post("/api/suggest", json={"include_etfs": True})
    assert suggest_resp.status_code == 200
    assert len(suggester.calls) == 1

    advise_resp = client.post("/api/advise", json={"budget_amount": 1000.0})
    assert advise_resp.status_code == 200
    assert len(advisor.calls) == 1

    # MSFT (exclue par le quota) n'a pas déclenché d'évaluation Gemini cachée.
    assert "MSFT" not in fake_eval.calls


def test_advisory_quota_increments_and_enforces_429(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Les appels lourds (suggest/advise) incrémentent le quota partagé et bloquent à 429."""
    monkeypatch.setenv("PWA_SESSION_SECRET", _SESSION_SECRET)
    monkeypatch.delenv("PORTFOLIO_FIRESTORE_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)

    catalog = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog.save_entry(_make_fresh_catalog_entry("AAPL", price=200.0))
    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()
    adv_quota_store = InMemoryMonthlyQuotaStore()
    app = create_app(
        store=_FakePortfolioStore(
            PreferencesConfig(
                profiles=[
                    _make_profile(
                        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)]
                    )
                ]
            )
        ),
        catalog_store=catalog,
        monthly_quota_store=InMemoryMonthlyQuotaStore(),
        advisory_quota_store=adv_quota_store,
        default_monthly_advisory_quota=2,
        market_data=_FakeMarketDataProvider(stocks={"AAPL": _make_stock("AAPL", price=200.0)}),
        evaluator=_FakeEvaluator(),
        suggester=suggester,
        advisor=advisor,
        ai_cooldown_seconds=0.0,
    )
    client = _make_authenticated_client(app)

    assert client.get("/api/quota").json()["advisory"]["used"] == 0

    resp_suggest = client.post("/api/suggest")
    assert resp_suggest.status_code == 200
    assert len(suggester.calls) == 1
    adv_after_suggest = client.get("/api/quota").json()["advisory"]
    assert adv_after_suggest["used"] == 1
    assert adv_after_suggest["remaining"] == 1
    assert len(adv_after_suggest["symbols"]) == 1
    assert adv_after_suggest["symbols"][0].startswith("SG-")
    assert len(adv_after_suggest["symbols"][0]) <= 16

    resp_advise = client.post("/api/advise", json={"budget_amount": 500.0})
    assert resp_advise.status_code == 200
    assert len(advisor.calls) == 1
    adv_after_advise = client.get("/api/quota").json()["advisory"]
    assert adv_after_advise["used"] == 2
    assert adv_after_advise["remaining"] == 0
    assert any(s.startswith("AD-") and len(s) <= 16 for s in adv_after_advise["symbols"])

    resp_blocked = client.post("/api/suggest")
    assert resp_blocked.status_code == 429
    assert len(suggester.calls) == 1


def test_advisory_quota_fail_closed_returns_503(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """En cas d'erreur Firestore sur le quota advisory, l'API renvoie 503 sans appeler Gemini."""
    monkeypatch.setenv("PWA_SESSION_SECRET", _SESSION_SECRET)
    monkeypatch.delenv("PORTFOLIO_FIRESTORE_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)

    class _FailingQuotaStore(InMemoryMonthlyQuotaStore):
        def try_claim_symbols(
            self,
            profile_id: str,
            month: str,
            symbols: Sequence[str],
            *,
            limit: int,
            now: datetime | None = None,
        ) -> MonthlyAiQuotaUsage:
            raise FirestoreStoreError("Firestore indisponible")

    catalog = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog.save_entry(_make_fresh_catalog_entry("AAPL", price=200.0))
    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()
    app = create_app(
        store=_FakePortfolioStore(
            PreferencesConfig(
                profiles=[
                    _make_profile(
                        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)]
                    )
                ]
            )
        ),
        catalog_store=catalog,
        monthly_quota_store=InMemoryMonthlyQuotaStore(),
        advisory_quota_store=_FailingQuotaStore(),
        default_monthly_advisory_quota=2,
        market_data=_FakeMarketDataProvider(stocks={"AAPL": _make_stock("AAPL", price=200.0)}),
        evaluator=_FakeEvaluator(),
        suggester=suggester,
        advisor=advisor,
        ai_cooldown_seconds=0.0,
    )
    client = _make_authenticated_client(app)

    resp_suggest = client.post("/api/suggest")
    assert resp_suggest.status_code == 503
    assert suggester.calls == []

    resp_advise = client.post("/api/advise", json={"budget_amount": 500.0})
    assert resp_advise.status_code == 503
    assert advisor.calls == []


def test_api_eval_symbol_uses_should_refresh_gemini_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/api/eval/{symbol} applique should_refresh_gemini (15j si calme, refresh dès >=5% hors cooldown)."""
    monkeypatch.setenv("PWA_SESSION_SECRET", _SESSION_SECRET)
    monkeypatch.delenv("PORTFOLIO_FIRESTORE_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)

    now = datetime.now(UTC)
    calm_stock_old = _make_stock("CALM", price=100.0)
    moved_stock_old = _make_stock("MOVE", price=100.0)
    cached_entries = [
        CatalogEntry(
            symbol="CALM",
            stock=calm_stock_old,
            evaluation=_make_evaluation("CALM"),
            evaluation_baseline=EvaluationBaseline.from_stock(calm_stock_old),
            updated_at=now - timedelta(days=10),
            market_updated_at=now - timedelta(days=10),
            evaluation_updated_at=now - timedelta(days=10),
        ),
        CatalogEntry(
            symbol="MOVE",
            stock=moved_stock_old,
            evaluation=_make_evaluation("MOVE"),
            evaluation_baseline=EvaluationBaseline.from_stock(moved_stock_old),
            updated_at=now - timedelta(days=2),
            market_updated_at=now - timedelta(days=2),
            evaluation_updated_at=now - timedelta(days=2),
        ),
    ]
    app, fake_eval, _, _ = _make_app(
        tmp_path=tmp_path,
        profiles=[_make_profile()],
        stocks={
            "CALM": _make_stock("CALM", price=101.0),
            "MOVE": _make_stock("MOVE", price=108.0),
        },
        cached_entries=cached_entries,
    )
    client = _make_authenticated_client(app)

    resp_calm = client.post("/api/eval/CALM")
    assert resp_calm.status_code == 200
    assert resp_calm.json()["cached"] is True
    assert resp_calm.json()["stock"]["price"] == 101.0
    assert fake_eval.calls == []

    resp_move = client.post("/api/eval/MOVE")
    assert resp_move.status_code == 200
    assert resp_move.json()["cached"] is False
    assert resp_move.json()["stock"]["price"] == 108.0
    assert fake_eval.calls == ["MOVE"]
