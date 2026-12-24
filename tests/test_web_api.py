"""Tests unitaires isolés pour l'API REST PWA (/api/auth/* et /api/*)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args

import pytest
from fastapi.testclient import TestClient
from google.oauth2 import id_token

from portfolio_tracker.alerts import JsonAlertStateStore
from portfolio_tracker.catalog_store import CATALOG_DIR_ENV_VAR, JsonCatalogStore
from portfolio_tracker.contracts import (
    MAX_CATALOG_ENTRIES,
    MAX_PORTFOLIO_POSITIONS,
    MAX_POSITION_SHARES,
    AlertKind,
    CatalogEntry,
    DiversificationIdea,
    DiversificationSuggestions,
    EvaluationBreakdown,
    PortfolioAdvice,
    PortfolioAdviceItem,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
    StockAlert,
    StockData,
    StockEvaluation,
    SuggestPositionContext,
)
from portfolio_tracker.evaluator import EvaluationError
from portfolio_tracker.firestore_store import (
    FirestorePortfolioStore,
    FirestoreStoreError,
    InMemoryAlertInboxStore,
    InMemoryApiUsageStore,
    InMemoryMonthlyQuotaStore,
    current_month_utc,
)
from portfolio_tracker.json_store import StorePreconditionError
from portfolio_tracker.market_data import MarketDataError, StockNotFoundError
from portfolio_tracker.web import (
    CONTENT_SECURITY_POLICY,
    MAX_CATALOG_ENTRIES_ENV_VAR,
    MONTHLY_JOB_SECRET_HEADER,
    PWA_SESSION_COOKIE_NAME,
    _sign_session_token,
    _SlidingWindowRateLimiter,
    create_app,
    resolve_max_catalog_entries,
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isole le catalogue local et la configuration OAuth/session PWA."""
    monkeypatch.setenv(CATALOG_DIR_ENV_VAR, str(tmp_path / "catalog"))
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("PWA_SESSION_SECRET", "test-pwa-session-secret-0123456789")
    monkeypatch.delenv("PWA_INVITE_CODE", raising=False)
    monkeypatch.delenv("PWA_MAX_PROFILES", raising=False)


class _FakePortfolioStore:
    def __init__(
        self,
        config: PreferencesConfig,
        *,
        version: int = 1,
        precondition_failures_before_success: int = 0,
    ) -> None:
        self.config = config
        self.version = version
        self.remaining_precondition_failures = precondition_failures_before_success
        self.save_calls: int = 0

    def load_preferences(self) -> tuple[PreferencesConfig, int]:
        return self.config, self.version

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        _ = version_token
        self.save_calls += 1
        if self.remaining_precondition_failures > 0:
            self.remaining_precondition_failures -= 1
            raise StorePreconditionError("Conflit optimiste simulé")
        self.config = config
        self.version += 1


class _FakeMarketDataProvider:
    def __init__(self, stocks: dict[str, StockData] | None = None) -> None:
        self._stocks = stocks or {}
        self.calls: list[tuple[str, bool]] = []

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        self.calls.append((symbol, force_refresh))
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
        return StockEvaluation(
            symbol=stock.symbol,
            verdict="ACHAT",
            score=84,
            breakdown=EvaluationBreakdown(
                fundamentals=22,
                valuation=20,
                catalysts_news=21,
                risks_news=21,
            ),
            comment=f"Thèse solide sur {stock.symbol}.",
            summary=f"Synthèse pour {stock.symbol}.",
            strengths=["Croissance rentable"],
            risks=["Valorisation exigeante"],
            sources=["https://example.com/report"],
            model="gemini-test",
        )


class _FakeSuggester:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.detailed_calls: list[dict[str, Any]] = []

    def suggest_diversification(
        self,
        *,
        held_positions: Sequence[SuggestPositionContext],
        watchlist_positions: Sequence[SuggestPositionContext],
        strategy: str,
        max_position_pct: float,
        include_etfs: bool = True,
    ) -> DiversificationSuggestions:
        self.calls.append((strategy, [p.symbol for p in held_positions]))
        self.detailed_calls.append(
            {
                "held_positions": list(held_positions),
                "watchlist_positions": list(watchlist_positions),
                "strategy": strategy,
                "max_position_pct": max_position_pct,
                "include_etfs": include_etfs,
            }
        )
        return DiversificationSuggestions(
            ideas=[
                DiversificationIdea(
                    symbol="JNJ",
                    name="Johnson & Johnson",
                    sector="Santé",
                    rationale="Exposition défensive peu corrélée à la tech.",
                ),
                DiversificationIdea(
                    symbol="MC.PA",
                    name="LVMH",
                    sector="Luxe",
                    rationale="Diversification européenne et pouvoir de prix.",
                ),
                DiversificationIdea(
                    symbol="SAP.DE",
                    name="SAP SE",
                    sector="Logiciels",
                    rationale="Revenus récurrents cloud en Europe.",
                ),
            ],
            model="gemini-test",
            sources=["https://example.com/suggest"],
        )


class _FakeAdvisor:
    def __init__(self) -> None:
        self.calls: list[float | None] = []
        self.detailed_calls: list[dict[str, Any]] = []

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
        self.calls.append(budget_amount)
        self.detailed_calls.append(
            {
                "held_positions": list(held_positions),
                "watchlist_positions": list(watchlist_positions),
                "strategy": strategy,
                "max_position_pct": max_position_pct,
                "budget_amount": budget_amount,
                "include_etfs": include_etfs,
                "account_type": account_type,
            }
        )
        is_budget = budget_amount is not None
        return PortfolioAdvice(
            diagnosis="Portefeuille concentré sur la technologie.",
            recommendations=[
                PortfolioAdviceItem(
                    action="ALLEGER",
                    symbol="AAPL",
                    name="Apple Inc.",
                    sector="Technologie",
                    allocation_pct=0.0 if is_budget else None,
                    rationale="Réduire la concentration au-dessus du plafond.",
                ),
                PortfolioAdviceItem(
                    action="INITIER",
                    symbol="JNJ",
                    name="Johnson & Johnson",
                    sector="Santé",
                    allocation_pct=60.0 if is_budget else None,
                    rationale="Ancrage défensif.",
                ),
                PortfolioAdviceItem(
                    action="DIVERSIFIER",
                    symbol="MC.PA",
                    name="LVMH",
                    sector="Luxe",
                    allocation_pct=40.0 if is_budget else None,
                    rationale="Diversification géographique.",
                ),
            ],
            budget_amount=budget_amount,
            model="gemini-test",
            sources=["https://example.com/advise"],
        )


def _mock_google_id_token(
    monkeypatch: pytest.MonkeyPatch,
    tokens: dict[str, dict[str, Any]],
) -> None:
    def _fake_verify(token: str, request: Any, audience: str | None = None) -> dict[str, Any]:
        _ = (request, audience)
        if token not in tokens:
            raise ValueError("Jeton Google invalide")
        return {"iss": "https://accounts.google.com", **tokens[token]}

    monkeypatch.setattr(id_token, "verify_oauth2_token", _fake_verify)


def _make_profile(
    *,
    profile_id: str = "alice",
    name: str = "Alice",
    email: str = "alice@example.com",
    positions: list[PortfolioPosition] | None = None,
    cash: float = 500.0,
) -> PortfolioProfile:
    return PortfolioProfile(
        id=profile_id,
        name=name,
        email=email,
        strategy="Croissance équilibrée",
        max_position_pct=25.0,
        base_currency="EUR",
        snapshot=PortfolioSnapshot(
            updated_at=datetime(2026, 12, 16, 10, 0, tzinfo=UTC),
            positions=positions or [],
            cash=cash,
        ),
    )


def test_auth_google_login_logout_and_me_flow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {
            "valid-alice": {"email": "Alice@Example.com", "email_verified": True},
            "unverified-alice": {"email": "alice@example.com", "email_verified": False},
            "unknown-user": {"email": "new@example.com", "email_verified": True},
        },
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    # Sans cookie : /api/me -> 401
    assert client.get("/api/me").status_code == 401

    # Jeton invalide ou e-mail non vérifié -> 401
    assert client.post("/api/auth/google", json={"id_token": "bad-token"}).status_code == 401
    assert client.post("/api/auth/google", json={"id_token": "unverified-alice"}).status_code == 401

    # Utilisateur absent -> needs_registration sans poser pt_session
    resp_new = client.post("/api/auth/google", json={"id_token": "unknown-user"})
    assert resp_new.status_code == 200
    assert resp_new.json() == {"status": "needs_registration", "email": "new@example.com"}
    assert "pt_session" not in client.cookies

    # Utilisateur existant -> authenticated + cookie HttpOnly signé
    resp_ok = client.post("/api/auth/google", json={"id_token": "valid-alice"})
    assert resp_ok.status_code == 200
    body_ok = resp_ok.json()
    assert body_ok["status"] == "authenticated"
    assert body_ok["profile"]["id"] == "alice"
    assert body_ok["profile"]["email"] == "alice@example.com"
    assert "pt_session" in client.cookies
    set_cookie_header = resp_ok.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie_header
    assert "samesite=lax" in set_cookie_header

    # GET /api/me avec cookie valide
    me_resp = client.get("/api/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["id"] == "alice"

    # Cookie falsifié rejeté
    tampered_client = TestClient(app)
    tampered_client.cookies.set("pt_session", "tampered.invalid.signature")
    assert tampered_client.get("/api/me").status_code == 401

    # Logout supprime le cookie
    logout_resp = client.post("/api/auth/logout")
    assert logout_resp.status_code == 200
    assert logout_resp.json() == {"status": "logged_out"}
    assert client.get("/api/me").status_code == 401


def test_auth_register_validation_limits_and_optimistic_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("PWA_INVITE_CODE", "SECRET-INVITE")
    monkeypatch.setenv("PWA_MAX_PROFILES", "2")

    alice = _make_profile()
    store = _FakePortfolioStore(
        PreferencesConfig(profiles=[alice]),
        precondition_failures_before_success=1,
    )
    _mock_google_id_token(
        monkeypatch,
        {
            "alice-token": {"email": "alice@example.com", "email_verified": True},
            "bob-token": {"email": "bob@example.com", "email_verified": True},
            "carol-token": {"email": "carol@example.com", "email_verified": True},
        },
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    # Code d'invitation invalide -> 403
    bad_invite = client.post(
        "/api/auth/register",
        json={
            "id_token": "bob-token",
            "name": "Bob",
            "strategy": "Rendement",
            "invite_code": "WRONG",
        },
    )
    assert bad_invite.status_code == 403

    # Email déjà enregistré -> 409
    dup_resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "alice-token",
            "name": "Alice Bis",
            "strategy": "Croissance",
            "invite_code": "SECRET-INVITE",
        },
    )
    assert dup_resp.status_code == 409

    # Inscription valide avec conflit optimiste GCS sur le 1er essai -> retry et succès 201
    ok_resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "bob-token",
            "name": "Bob",
            "strategy": "Rendement européen",
            "max_position_pct": 20.0,
            "base_currency": "EUR",
            "invite_code": "SECRET-INVITE",
        },
    )
    assert ok_resp.status_code == 201
    ok_body = ok_resp.json()
    assert ok_body["status"] == "authenticated"
    assert ok_body["profile"]["email"] == "bob@example.com"
    assert "telegram_chat_id" not in ok_body["profile"]
    assert store.save_calls >= 2
    assert len(store.config.profiles) == 2

    # Plafond PWA_MAX_PROFILES atteint -> 403
    max_resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "carol-token",
            "name": "Carol",
            "strategy": "Croissance",
            "invite_code": "SECRET-INVITE",
        },
    )
    assert max_resp.status_code == 403


def test_business_api_endpoints_and_strict_session_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile(
        profile_id="alice",
        name="Alice",
        email="alice@example.com",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=10.0, avg_cost=150.0),
            PortfolioPosition(symbol="MSFT", shares=0.0),
        ],
        cash=500.0,
    )
    bob = _make_profile(
        profile_id="bob",
        name="Bob",
        email="bob@example.com",
        positions=[PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=100.0)],
        cash=1000.0,
    )
    carol = _make_profile(
        profile_id="carol",
        name="Carol",
        email="carol@example.com",
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice, bob, carol]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime.now(UTC)
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(
                symbol="AAPL",
                name="Apple Inc.",
                price=200.0,
                currency="EUR",
                sector="Technologie",
            ),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=72,
                breakdown=EvaluationBreakdown(
                    fundamentals=20,
                    valuation=16,
                    catalysts_news=18,
                    risks_news=18,
                ),
                comment="Valorisation élevée.",
                summary="Qualité élevée.",
                strengths=["Écosystème solide"],
                risks=["Valorisation exigeante"],
                model="gemini-test",
            ),
            updated_at=now,
        )
    )
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(
                symbol="AAPL",
                name="Apple Inc.",
                price=200.0,
                currency="EUR",
                sector="Technologie",
            ),
            "MSFT": StockData(
                symbol="MSFT",
                name="Microsoft Corp.",
                price=400.0,
                currency="EUR",
                sector="Technologie",
            ),
            "NVDA": StockData(
                symbol="NVDA",
                name="NVIDIA Corp.",
                price=120.0,
                currency="EUR",
                sector="Semi-conducteurs",
            ),
            "ASML.AS": StockData(
                symbol="ASML.AS",
                name="ASML Holding",
                price=700.0,
                currency="EUR",
                sector="Semi-conducteurs",
            ),
        }
    )
    evaluator = _FakeEvaluator()
    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()

    _mock_google_id_token(
        monkeypatch,
        {
            "alice-token": {"email": "alice@example.com", "email_verified": True},
            "bob-token": {"email": "bob@example.com", "email_verified": True},
            "carol-token": {"email": "carol@example.com", "email_verified": True},
        },
    )

    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        suggester=suggester,
        advisor=advisor,
        ai_cooldown_seconds=60.0,
    )

    anon = TestClient(app, headers={"Origin": "http://testserver"})
    for method, path in (
        ("GET", "/api/portfolio"),
        ("POST", "/api/positions/buy"),
        ("POST", "/api/positions/sell"),
        ("POST", "/api/positions/watch"),
        ("DELETE", "/api/positions/AAPL"),
        ("POST", "/api/eval/AAPL"),
        ("POST", "/api/suggest"),
        ("POST", "/api/advise"),
        ("PATCH", "/api/profile"),
        ("PATCH", "/api/profile/alerts"),
        ("GET", "/api/alerts"),
        ("POST", "/api/alerts/ack"),
    ):
        assert anon.request(method, path).status_code == 401

    alice_client = TestClient(app, headers={"Origin": "http://testserver"})
    bob_client = TestClient(app, headers={"Origin": "http://testserver"})
    carol_client = TestClient(app, headers={"Origin": "http://testserver"})
    assert alice_client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200
    assert bob_client.post("/api/auth/google", json={"id_token": "bob-token"}).status_code == 200
    assert carol_client.post("/api/auth/google", json={"id_token": "carol-token"}).status_code == 200

    # GET /api/portfolio : valorisation isolée pour Alice uniquement
    pf_resp = alice_client.get("/api/portfolio")
    assert pf_resp.status_code == 200
    pf = pf_resp.json()
    assert pf["profile_id"] == "alice"
    assert [p["symbol"] for p in pf["positions"]] == ["AAPL"]
    assert pf["positions"][0]["exceeds_max_weight"] is True
    assert pf["positions"][0]["evaluation"]["score"] == 72
    assert [w["symbol"] for w in pf["watchlist"]] == ["MSFT"]

    # POST /api/positions/buy & sell
    buy_resp = alice_client.post("/api/positions/buy", json={"symbol": "asml.as", "quantity": 2})
    assert buy_resp.status_code == 200
    assert buy_resp.json()["position"]["symbol"] == "ASML.AS"
    assert buy_resp.json()["position"]["shares"] == 2.0
    assert buy_resp.json()["market_refresh_queued"] is True
    assert buy_resp.json()["evaluation_queued"] is True

    sell_bad = alice_client.post("/api/positions/sell", json={"symbol": "ASML.AS", "quantity": 5})
    assert sell_bad.status_code == 400

    sell_watch = alice_client.post("/api/positions/sell", json={"symbol": "MSFT", "quantity": 1})
    assert sell_watch.status_code == 400

    sell_ok = alice_client.post("/api/positions/sell", json={"symbol": "ASML.AS", "quantity": 2})
    assert sell_ok.status_code == 200

    # POST /api/positions/watch & DELETE /api/positions/{symbol}
    watch_dup = alice_client.post("/api/positions/watch", json={"symbol": "AAPL"})
    assert watch_dup.status_code == 409

    watch_ok = alice_client.post("/api/positions/watch", json={"symbol": "NVDA"})
    assert watch_ok.status_code == 200

    del_held = alice_client.delete("/api/positions/AAPL")
    assert del_held.status_code == 400

    del_missing = alice_client.delete("/api/positions/UNKNOWN")
    assert del_missing.status_code == 404

    del_ok = alice_client.delete("/api/positions/NVDA")
    assert del_ok.status_code == 200
    assert del_ok.json()["symbol"] == "NVDA"

    # POST /api/eval/{symbol} : hit catalogue frais puis calcul (sur un profil distinct) et erreur sûre
    eval_cached = alice_client.post("/api/eval/AAPL")
    assert eval_cached.status_code == 200
    assert eval_cached.json()["cached"] is True
    assert eval_cached.json()["evaluation"]["score"] == 72

    # ASML.AS a déjà été évalué initialement lors de l'achat d'Alice : hit catalogue partagé.
    eval_fresh = carol_client.post("/api/eval/ASML.AS")
    assert eval_fresh.status_code == 200
    assert eval_fresh.json()["cached"] is True
    assert eval_fresh.json()["evaluation"]["score"] == 84

    eval_missing = alice_client.post("/api/eval/NOPE")
    assert eval_missing.status_code == 404

    # POST /api/suggest & /api/advise + cooldown isolé par profil
    suggest_resp = alice_client.post("/api/suggest")
    assert suggest_resp.status_code == 200
    assert len(suggest_resp.json()["ideas"]) == 3

    advise_cooldown = alice_client.post("/api/advise", json={"budget_amount": 1000.0})
    assert advise_cooldown.status_code == 429

    # Bob n'est PAS bloqué par le cooldown d'Alice
    bob_advise = bob_client.post("/api/advise", json={"budget_amount": 1000.0})
    assert bob_advise.status_code == 200
    assert bob_advise.json()["budget_amount"] == 1000.0
    assert len(bob_advise.json()["recommendations"]) == 3

    # PATCH /api/profile & /api/profile/alerts isolés par session
    patch_profile = alice_client.patch(
        "/api/profile",
        json={"strategy": "Croissance tech", "max_position_pct": 30.0},
    )
    assert patch_profile.status_code == 200
    assert patch_profile.json()["strategy"] == "Croissance tech"
    assert patch_profile.json()["max_position_pct"] == 30.0

    patch_alerts = alice_client.patch(
        "/api/profile/alerts",
        json={"enabled": False, "score_drop_threshold": 15},
    )
    assert patch_alerts.status_code == 200
    assert patch_alerts.json()["enabled"] is False
    assert patch_alerts.json()["score_drop_threshold"] == 15
    assert "cooldown_hours" not in patch_alerts.json()

    # Vérifie que Bob n'a subi aucune mutation ni fuite
    bob_me = bob_client.get("/api/me").json()
    assert bob_me["strategy"] == "Croissance équilibrée"
    assert bob_me["max_position_pct"] == 25.0
    assert bob_me["alerts"]["enabled"] is True
    bob_pf = bob_client.get("/api/portfolio").json()
    assert bob_pf["profile_id"] == "bob"
    assert [p["symbol"] for p in bob_pf["positions"]] == ["NVDA"]


def test_api_eval_cooldown_applies_only_on_cache_miss_and_sets_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile(profile_id="alice", name="Alice", email="alice@example.com")
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(
                symbol="AAPL",
                name="Apple Inc.",
                price=200.0,
                currency="EUR",
                sector="Technologie",
            ),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=72,
                breakdown=EvaluationBreakdown(
                    fundamentals=20,
                    valuation=16,
                    catalysts_news=18,
                    risks_news=18,
                ),
                comment="Valorisation élevée.",
                summary="Qualité élevée.",
                strengths=["Écosystème solide"],
                risks=["Valorisation exigeante"],
                model="gemini-test",
            ),
            updated_at=datetime.now(UTC),
        )
    )
    market_data = _FakeMarketDataProvider(
        {
            "ASML.AS": StockData(
                symbol="ASML.AS",
                name="ASML Holding",
                price=700.0,
                currency="EUR",
                sector="Semi-conducteurs",
            ),
            "MSFT": StockData(
                symbol="MSFT",
                name="Microsoft Corp.",
                price=400.0,
                currency="EUR",
                sector="Technologie",
            ),
        }
    )
    evaluator = _FakeEvaluator()
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        ai_cooldown_seconds=60.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Les hits catalogue frais ne déclenchent jamais le cooldown
    for _ in range(2):
        hit = client.post("/api/eval/AAPL")
        assert hit.status_code == 200
        assert hit.json()["cached"] is True
    assert evaluator.calls == []

    # Premier miss : calcul IA + enregistrement du cooldown
    first_miss = client.post("/api/eval/ASML.AS")
    assert first_miss.status_code == 200
    assert first_miss.json()["cached"] is False
    assert evaluator.calls == ["ASML.AS"]

    # Second miss dans la fenêtre : 429 avec Retry-After, sans appel évaluateur
    second_miss = client.post("/api/eval/MSFT")
    assert second_miss.status_code == 429
    assert "Retry-After" in second_miss.headers
    assert int(second_miss.headers["Retry-After"]) >= 1
    assert evaluator.calls == ["ASML.AS"]

    # Un hit catalogue frais reste autorisé pendant le cooldown
    hit_during_cooldown = client.post("/api/eval/AAPL")
    assert hit_during_cooldown.status_code == 200
    assert hit_during_cooldown.json()["cached"] is True


def test_auth_register_returns_503_on_cloud_run_when_invite_code_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("K_SERVICE", "portfolio-tracker")
    monkeypatch.setenv("PWA_INVITE_CODE", "   ")

    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"bob-token": {"email": "bob@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "bob-token",
            "name": "Bob",
            "strategy": "Croissance",
            "invite_code": "ANY",
        },
    )
    assert resp.status_code == 503
    assert "invitation" in resp.json()["detail"].lower()


def test_api_responses_include_security_headers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    unauth_resp = client.get("/api/me")
    assert unauth_resp.status_code == 401
    for resp in (
        unauth_resp,
        client.post("/api/auth/google", json={"id_token": "alice-token"}),
        client.get("/api/portfolio"),
    ):
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("X-Frame-Options") == "DENY"
        assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
        assert resp.headers.get("Cross-Origin-Opener-Policy") == "same-origin-allow-popups"
        csp = resp.headers.get("Content-Security-Policy")
        assert csp == CONTENT_SECURITY_POLICY
        assert csp is not None
        directives = {
            part.strip().split(" ", 1)[0]: part.strip()
            for part in csp.split(";")
            if part.strip()
        }
        assert "https://accounts.google.com" in directives["style-src"]


def test_api_profile_update_ignores_unknown_legacy_fields(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    login = client.post("/api/auth/google", json={"id_token": "alice-token"})
    assert login.status_code == 200

    resp = client.patch(
        "/api/profile",
        json={"name": "Alice Updated", "telegram_chat_id": "9999"},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "Alice Updated"
    assert "telegram_chat_id" not in resp.json()


def test_auth_config_returns_google_client_id_or_none(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = _FakePortfolioStore(PreferencesConfig(profiles=[]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")

    app_configured = create_app(
        store=store,
        catalog_store=catalog_store,
        google_oauth_client_id="test-client-id",
    )
    resp_configured = TestClient(app_configured).get("/api/auth/config")
    assert resp_configured.status_code == 200
    assert resp_configured.json() == {"google_client_id": "test-client-id"}
    assert resp_configured.headers.get("Cross-Origin-Opener-Policy") == "same-origin-allow-popups"

    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    app_missing = create_app(
        store=store,
        catalog_store=catalog_store,
        google_oauth_client_id=None,
    )
    resp_missing = TestClient(app_missing).get("/api/auth/config")
    assert resp_missing.status_code == 200
    assert resp_missing.json() == {"google_client_id": None}
    assert resp_missing.headers.get("Cross-Origin-Opener-Policy") == "same-origin-allow-popups"


def test_auth_register_rejects_overlong_fields(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = _FakePortfolioStore(PreferencesConfig(profiles=[]))
    _mock_google_id_token(
        monkeypatch,
        {"bob-token": {"email": "bob@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    overlong_name = client.post(
        "/api/auth/register",
        json={
            "id_token": "bob-token",
            "name": f"  {'a' * 81}  ",
            "strategy": "Croissance",
        },
    )
    assert overlong_name.status_code == 422

    overlong_strategy = client.post(
        "/api/auth/register",
        json={
            "id_token": "bob-token",
            "name": "Bob",
            "strategy": f"  {'s' * 501}  ",
        },
    )
    assert overlong_strategy.status_code == 422


def test_profile_update_rejects_overlong_or_blank_fields(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    for payload in (
        {"name": "a" * 81},
        {"strategy": "s" * 501},
        {"name": "   "},
        {"strategy": "   "},
        {"name": ""},
        {"strategy": ""},
    ):
        resp = client.patch("/api/profile", json=payload)
        assert resp.status_code == 422


def test_api_csrf_blocks_cross_origin_and_allows_same_or_forwarded_origin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider(
            {
                "AAPL": StockData(
                    symbol="AAPL",
                    name="Apple Inc.",
                    price=200.0,
                    currency="USD",
                    sector="Technologie",
                )
            }
        ),
    )
    client = TestClient(app)
    assert (
        client.post(
            "/api/auth/google",
            json={"id_token": "alice-token"},
            headers={"Origin": "http://testserver"},
        ).status_code
        == 200
    )

    # Rejet 403 sans Origin ni Referer sur les requêtes mutantes /api/*
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 403
    assert client.post("/api/positions/watch", json={"symbol": "AAPL"}).status_code == 403
    assert client.patch("/api/profile", json={"name": "Mallory"}).status_code == 403
    assert client.delete("/api/positions/AAPL").status_code == 403

    # Rejet 403 sur Origin ou Referer tiers pour POST, PATCH et DELETE
    for headers in (
        {"Origin": "https://evil.example"},
        {"Referer": "https://evil.example/page"},
    ):
        post_resp = client.post("/api/positions/watch", json={"symbol": "AAPL"}, headers=headers)
        assert post_resp.status_code == 403
        patch_resp = client.patch("/api/profile", json={"name": "Mallory"}, headers=headers)
        assert patch_resp.status_code == 403
        delete_resp = client.delete("/api/positions/AAPL", headers=headers)
        assert delete_resp.status_code == 403

    # Accepté avec Origin même hôte (http://testserver)
    patch_same = client.patch(
        "/api/profile",
        json={"name": "Alice Same"},
        headers={"Origin": "http://testserver"},
    )
    assert patch_same.status_code == 200

    # Hors Cloud Run (K_SERVICE absent), X-Forwarded-* est ignoré -> rejet 403
    forwarded_headers = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "app.example.com",
        "Origin": "https://app.example.com",
    }
    post_forwarded_untrusted = client.post(
        "/api/positions/watch",
        json={"symbol": "AAPL"},
        headers=forwarded_headers,
    )
    assert post_forwarded_untrusted.status_code == 403

    # Sur Cloud Run (K_SERVICE défini), X-Forwarded-Proto / X-Forwarded-Host alignés sur Origin -> 200
    monkeypatch.setenv("K_SERVICE", "portfolio-tracker")
    post_forwarded = client.post(
        "/api/positions/watch",
        json={"symbol": "AAPL"},
        headers=forwarded_headers,
    )
    assert post_forwarded.status_code == 200

    delete_same = client.delete(
        "/api/positions/AAPL",
        headers={"Origin": "http://testserver"},
    )
    assert delete_same.status_code == 200


class _FakeFirestoreSnapshot:
    def __init__(self, doc_id: str, data: dict[str, Any] | None, *, exists: bool = True) -> None:
        self.id = doc_id
        self._data = dict(data) if data is not None else None
        self.exists = exists

    def to_dict(self) -> dict[str, Any] | None:
        return dict(self._data) if self._data is not None else None


class _FakeFirestoreTransaction:
    def __init__(self, client: _FakeFirestoreClient) -> None:
        self._client = client

    def set(self, doc_ref: _FakeFirestoreDocRef, data: dict[str, Any]) -> None:
        doc_ref.set(data)


class _FakeFirestoreDocRef:
    def __init__(self, collection: _FakeFirestoreCollectionRef, doc_id: str) -> None:
        self._collection = collection
        self.id = doc_id

    def get(self, *, transaction: _FakeFirestoreTransaction | None = None) -> _FakeFirestoreSnapshot:
        _ = transaction
        if self.id not in self._collection.docs:
            return _FakeFirestoreSnapshot(self.id, None, exists=False)
        return _FakeFirestoreSnapshot(self.id, self._collection.docs[self.id], exists=True)

    def set(self, data: dict[str, Any]) -> None:
        self._collection.docs[self.id] = dict(data)


class _FakeFirestoreQuery:
    def __init__(self, docs: dict[str, dict[str, Any]], field: str, op: str, value: Any) -> None:
        self._docs = docs
        self._field = field
        self._op = op
        self._value = value
        self._limit: int | None = None

    def limit(self, count: int) -> _FakeFirestoreQuery:
        self._limit = count
        return self

    def stream(self) -> list[_FakeFirestoreSnapshot]:
        matches = [
            _FakeFirestoreSnapshot(k, v, exists=True)
            for k, v in self._docs.items()
            if self._op == "==" and v.get(self._field) == self._value
        ]
        if self._limit is not None:
            return matches[: self._limit]
        return matches


class _FakeFirestoreCollectionRef:
    def __init__(self, client: _FakeFirestoreClient, name: str) -> None:
        self.docs: dict[str, dict[str, Any]] = client.collections.setdefault(name, {})

    def document(self, doc_id: str) -> _FakeFirestoreDocRef:
        return _FakeFirestoreDocRef(self, doc_id)

    def where(self, field: str, op: str, value: Any) -> _FakeFirestoreQuery:
        return _FakeFirestoreQuery(self.docs, field, op, value)

    def stream(
        self, *, transaction: _FakeFirestoreTransaction | None = None
    ) -> list[_FakeFirestoreSnapshot]:
        _ = transaction
        return [_FakeFirestoreSnapshot(k, v, exists=True) for k, v in self.docs.items()]


class _FakeFirestoreClient:
    def __init__(self) -> None:
        self.collections: dict[str, dict[str, dict[str, Any]]] = {}
        self.transactions: list[_FakeFirestoreTransaction] = []

    def collection(self, name: str) -> _FakeFirestoreCollectionRef:
        return _FakeFirestoreCollectionRef(self, name)

    def transaction(self) -> _FakeFirestoreTransaction:
        tx = _FakeFirestoreTransaction(self)
        self.transactions.append(tx)
        return tx


def test_api_register_and_mutations_use_firestore_transactions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie le chemin transactionnel FirestorePortfolioStore via /api/auth/register et /api/positions/*."""
    fake_client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=fake_client)
    monkeypatch.setenv("PWA_MAX_PROFILES", "1")
    _mock_google_id_token(
        monkeypatch,
        {
            "alice-token": {"email": "Alice@Example.com", "email_verified": True},
            "bob-token": {"email": "bob@example.com", "email_verified": True},
        },
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider(
            {
                "AAPL": StockData(
                    symbol="AAPL",
                    name="Apple Inc.",
                    price=200.0,
                    currency="USD",
                    sector="Technologie",
                )
            }
        ),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    reg_resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "alice-token",
            "name": "Alice",
            "strategy": "Croissance long terme",
            "max_position_pct": 25.0,
        },
    )
    assert reg_resp.status_code == 201
    assert reg_resp.json()["profile"]["email"] == "alice@example.com"

    # Plafond PWA_MAX_PROFILES=1 -> 403
    limit_resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "bob-token",
            "name": "Bob",
            "strategy": "Dividende",
        },
    )
    assert limit_resp.status_code == 403

    # Doublon d'e-mail -> 409 (vérifié avant ou pendant la transaction)
    dup_resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "alice-token",
            "name": "Alice 2",
            "strategy": "Dividende",
        },
    )
    assert dup_resp.status_code == 409

    # Mutation transactionnelle via /api/positions/watch
    watch_resp = client.post("/api/positions/watch", json={"symbol": "AAPL"})
    assert watch_resp.status_code == 200
    assert watch_resp.json()["position"]["symbol"] == "AAPL"
    saved_profile = store.get_profile("alice")
    assert saved_profile is not None
    assert [pos.symbol for pos in saved_profile.snapshot.positions] == ["AAPL"]
    assert len(fake_client.transactions) >= 2


def test_auth_rate_limiting_returns_429_with_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie le rate limiting (429 + Retry-After) sur /api/auth/google et /api/auth/register."""
    monkeypatch.setenv("K_SERVICE", "portfolio-tracker")
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        auth_rate_limit_max=2,
        auth_rate_limit_window_seconds=60.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    # 2 premières requêtes acceptées pour l'IP 1.2.3.4
    for _ in range(2):
        ok = client.post(
            "/api/auth/google",
            json={"id_token": "alice-token"},
            headers={"X-Forwarded-For": "1.2.3.4"},
        )
        assert ok.status_code == 200

    # 3e requête sur /api/auth/google bloquée en 429 avec Retry-After
    limited_google = client.post(
        "/api/auth/google",
        json={"id_token": "alice-token"},
        headers={"X-Forwarded-For": "1.2.3.4"},
    )
    assert limited_google.status_code == 429
    assert "Retry-After" in limited_google.headers
    assert int(limited_google.headers["Retry-After"]) >= 1

    # /api/auth/register partage la fenêtre par IP et retourne aussi 429 + Retry-After
    limited_register = client.post(
        "/api/auth/register",
        json={"id_token": "alice-token", "name": "Alice", "strategy": "Croissance"},
        headers={"X-Forwarded-For": "1.2.3.4"},
    )
    assert limited_register.status_code == 429
    assert "Retry-After" in limited_register.headers
    assert int(limited_register.headers["Retry-After"]) >= 1

    # Une autre IP reste autorisée jusqu'à son propre quota
    other_ip_resp = client.post(
        "/api/auth/google",
        json={"id_token": "alice-token"},
        headers={"X-Forwarded-For": "5.6.7.8"},
    )
    assert other_ip_resp.status_code == 200


def test_auth_rate_limiting_ignores_spoofed_x_forwarded_for_prefix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie que seule l'IP de droite de X-Forwarded-For fait foi (anti-spoofing)."""
    monkeypatch.setenv("K_SERVICE", "portfolio-tracker")
    monkeypatch.setenv("PWA_INVITE_CODE", "test-invite")
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {
            "alice-token": {"email": "alice@example.com", "email_verified": True},
            "bob-token": {"email": "bob@example.com", "email_verified": True},
            "carol-token": {"email": "carol@example.com", "email_verified": True},
        },
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        auth_rate_limit_max=2,
        auth_rate_limit_window_seconds=60.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    # Deux requêtes avec préfixe spoofé différent mais même IP réelle (1.2.3.4)
    resp_google = client.post(
        "/api/auth/google",
        json={"id_token": "alice-token"},
        headers={"X-Forwarded-For": "10.0.0.1, 1.2.3.4"},
    )
    assert resp_google.status_code == 200

    resp_register = client.post(
        "/api/auth/register",
        json={
            "id_token": "bob-token",
            "name": "Bob",
            "strategy": "Croissance",
            "invite_code": "test-invite",
        },
        headers={"X-Forwarded-For": "10.0.0.2, 1.2.3.4"},
    )
    assert resp_register.status_code == 201

    # 3e requête sur /api/auth/google et /api/auth/register -> 429 avec Retry-After
    limited_google = client.post(
        "/api/auth/google",
        json={"id_token": "alice-token"},
        headers={"X-Forwarded-For": "10.0.0.3, 1.2.3.4"},
    )
    assert limited_google.status_code == 429
    assert int(limited_google.headers["Retry-After"]) >= 1

    limited_register = client.post(
        "/api/auth/register",
        json={
            "id_token": "carol-token",
            "name": "Carol",
            "strategy": "Croissance",
            "invite_code": "test-invite",
        },
        headers={"X-Forwarded-For": "10.0.0.4, 1.2.3.4"},
    )
    assert limited_register.status_code == 429
    assert int(limited_register.headers["Retry-After"]) >= 1

    # Une autre IP réelle avec le même préfixe spoofé reste autorisée
    other_google = client.post(
        "/api/auth/google",
        json={"id_token": "alice-token"},
        headers={"X-Forwarded-For": "10.0.0.1, 5.6.7.8"},
    )
    assert other_google.status_code == 200

    other_register = client.post(
        "/api/auth/register",
        json={
            "id_token": "carol-token",
            "name": "Carol",
            "strategy": "Croissance",
            "invite_code": "test-invite",
        },
        headers={"X-Forwarded-For": "10.0.0.1, 5.6.7.8"},
    )
    assert other_register.status_code == 201

    # Segments vides en fin d'en-tête : "9.9.9.9, " doit résoudre vers "9.9.9.9"
    assert (
        client.post(
            "/api/auth/google",
            json={"id_token": "alice-token"},
            headers={"X-Forwarded-For": "9.9.9.9, "},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/auth/google",
            json={"id_token": "alice-token"},
            headers={"X-Forwarded-For": "9.9.9.9, , "},
        ).status_code
        == 200
    )
    limited_empty_seg = client.post(
        "/api/auth/google",
        json={"id_token": "alice-token"},
        headers={"X-Forwarded-For": "9.9.9.9"},
    )
    assert limited_empty_seg.status_code == 429
    assert int(limited_empty_seg.headers["Retry-After"]) >= 1


def test_sliding_window_rate_limiter_evicts_expired_then_lru_within_max_entries() -> None:
    """Vérifie la borne max_entries : purge des expirés d'abord, puis éviction LRU."""
    now = [100.0]
    limiter = _SlidingWindowRateLimiter(
        lambda: 2,
        lambda: 10.0,
        clock=lambda: now[0],
        max_entries=2,
    )

    assert limiter.check_and_record("ip-a") is None
    now[0] = 105.0
    assert limiter.check_and_record("ip-b") is None
    assert len(limiter._hits) == 2

    # À t=111.0, ip-a (100.0) est expirée tandis qu'ip-b (105.0) reste active
    now[0] = 111.0
    assert limiter.check_and_record("ip-c") is None
    assert len(limiter._hits) <= 2
    assert list(limiter._hits.keys()) == ["ip-b", "ip-c"]

    # Réactiver ip-b pour qu'ip-c devienne la moins récemment utilisée (LRU)
    now[0] = 112.0
    assert limiter.check_and_record("ip-b") is None

    # Aucune clé n'est expirée à t=113.0 : ip-c (LRU) doit être évincée
    now[0] = 113.0
    assert limiter.check_and_record("ip-d") is None
    assert len(limiter._hits) <= 2
    assert list(limiter._hits.keys()) == ["ip-b", "ip-d"]

    # ip-b a conservé son compteur (2 hits) et déclenche un Retry-After au 3e appel
    retry_after = limiter.check_and_record("ip-b")
    assert retry_after is not None
    assert retry_after >= 1.0


def test_firestore_targeted_reads_skip_load_preferences(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie que api_auth_google et _get_authenticated_profile font des lectures Firestore ciblées."""
    fake_client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=fake_client)
    alice = _make_profile(profile_id="alice", name="Alice", email="alice@example.com")
    store.save_profile(alice)

    def _forbid_load_preferences() -> tuple[PreferencesConfig, int]:
        raise AssertionError("load_preferences() ne doit pas être appelé")

    monkeypatch.setattr(store, "load_preferences", _forbid_load_preferences)

    get_profile_calls: list[str] = []
    get_by_email_calls: list[str] = []
    orig_get_profile = store.get_profile
    orig_get_profile_by_email = store.get_profile_by_email

    def _spy_get_profile(profile_id: str) -> PortfolioProfile | None:
        get_profile_calls.append(profile_id)
        return orig_get_profile(profile_id)

    def _spy_get_profile_by_email(email: str) -> PortfolioProfile | None:
        get_by_email_calls.append(email)
        return orig_get_profile_by_email(email)

    monkeypatch.setattr(store, "get_profile", _spy_get_profile)
    monkeypatch.setattr(store, "get_profile_by_email", _spy_get_profile_by_email)

    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    # 1. Connexion Google -> get_profile_by_email sans load_preferences
    login_resp = client.post("/api/auth/google", json={"id_token": "alice-token"})
    assert login_resp.status_code == 200
    assert login_resp.json()["profile"]["id"] == "alice"
    assert get_by_email_calls == ["alice@example.com"]
    assert get_profile_calls == []

    # 2. /api/me -> get_profile sans load_preferences
    me_resp = client.get("/api/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["id"] == "alice"
    assert get_profile_calls == ["alice"]

    # 3. Erreur FirestoreStoreError -> 503 sur get_profile et get_profile_by_email
    def _raise_firestore_error(_arg: str) -> PortfolioProfile | None:
        raise FirestoreStoreError("Firestore indisponible")

    monkeypatch.setattr(store, "get_profile_by_email", _raise_firestore_error)
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 503

    monkeypatch.setattr(store, "get_profile", _raise_firestore_error)
    assert client.get("/api/me").status_code == 503

    # 4. Profil supprimé (None) -> 401
    monkeypatch.setattr(store, "get_profile", lambda _pid: None)
    assert client.get("/api/me").status_code == 401


def test_api_search_stock_updates_market_data_and_preserves_existing_evaluation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    existing_eval_dt = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    existing_eval = StockEvaluation(
        symbol="AAPL",
        verdict="ACHAT",
        score=85,
        comment="Thèse intacte.",
        summary="Croissance solide.",
        strengths=["Marges élevées"],
        risks=["Valorisation"],
        model="gemini-test",
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD"),
            evaluation=existing_eval,
            updated_at=existing_eval_dt,
            market_updated_at=existing_eval_dt,
            evaluation_updated_at=existing_eval_dt,
        )
    )
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=215.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft Corp.", price=430.0, currency="USD"),
        }
    )
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    quota_store = InMemoryMonthlyQuotaStore()
    quota_store.try_claim_symbols(
        alice.id,
        current_month_utc(datetime.now(UTC)),
        ["AAPL"],
        limit=10,
        now=datetime.now(UTC),
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        monthly_quota_store=quota_store,
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # 1. Symbole jamais analysé -> stock mis à jour, evaluation=None
    resp_msft = client.post("/api/stocks/msft/search")
    assert resp_msft.status_code == 200
    body_msft = resp_msft.json()
    assert body_msft["symbol"] == "MSFT"
    assert body_msft["stock"]["price"] == 430.0
    assert body_msft["market_updated_at"] is not None
    assert body_msft["evaluation"] is None
    assert body_msft["evaluation_updated_at"] is None

    saved_msft = catalog_store.get_entry("MSFT")
    assert saved_msft is not None
    assert saved_msft.stock.price == 430.0
    assert saved_msft.evaluation is None
    assert saved_msft.market_updated_at is not None

    # 2. Symbole déjà analysé -> stock et market_updated_at mis à jour, évaluation préservée
    resp_aapl = client.post("/api/stocks/ aapl /search")
    assert resp_aapl.status_code == 200
    body_aapl = resp_aapl.json()
    assert body_aapl["symbol"] == "AAPL"
    assert body_aapl["stock"]["price"] == 215.0
    assert body_aapl["evaluation"]["score"] == 85
    assert body_aapl["evaluation"]["verdict"] == "ACHAT"
    assert datetime.fromisoformat(body_aapl["evaluation_updated_at"]) == existing_eval_dt
    assert datetime.fromisoformat(body_aapl["market_updated_at"]) > existing_eval_dt

    saved_aapl = catalog_store.get_entry("AAPL")
    assert saved_aapl is not None
    assert saved_aapl.stock.price == 215.0
    assert saved_aapl.evaluation == existing_eval
    assert saved_aapl.evaluation_updated_at == existing_eval_dt


def test_api_search_stock_never_calls_gemini_nor_triggers_or_consumes_ai_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=210.0, currency="USD"),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=130.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft Corp.", price=430.0, currency="USD"),
        }
    )
    evaluator = _FakeEvaluator()
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        google_oauth_client_id="test-client-id",
        ai_cooldown_seconds=60.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Appels répétés à /search : jamais de 429 ni d'appel Gemini
    for _ in range(3):
        resp = client.post("/api/stocks/AAPL/search")
        assert resp.status_code == 200
    assert evaluator.calls == []

    # Le cooldown IA n'a pas été consommé : un appel /api/eval/NVDA juste après réussit
    eval_resp = client.post("/api/eval/NVDA")
    assert eval_resp.status_code == 200
    assert evaluator.calls == ["NVDA"]

    # Même pendant un cooldown IA actif (429 sur /api/eval), /search reste disponible
    blocked_eval = client.post("/api/eval/MSFT")
    assert blocked_eval.status_code == 429
    search_during_cooldown = client.post("/api/stocks/AAPL/search")
    assert search_during_cooldown.status_code == 200


def test_api_search_stock_handles_errors_401_400_404_502(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _ErrorMarketDataProvider(_FakeMarketDataProvider):
        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            if symbol == "DOWN":
                raise MarketDataError("Yahoo Finance 503")
            return super().get(symbol, force_refresh=force_refresh)

    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    market_data = _ErrorMarketDataProvider(stocks={})
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=market_data,
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    # 401 si non authentifié
    assert client.post("/api/stocks/AAPL/search").status_code == 401

    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # 400 si symbole invalide
    assert client.post("/api/stocks/bad symbol!/search").status_code == 400

    # 404 si introuvable
    assert client.post("/api/stocks/MISSING/search").status_code == 404

    # 502 si erreur fournisseur
    assert client.post("/api/stocks/DOWN/search").status_code == 502


def test_api_search_stock_rate_limiting_returns_429_with_retry_after_and_isolates_profiles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie le rate limiting par profil (429 + Retry-After) sur POST /api/stocks/{symbol}/search."""
    alice = _make_profile(profile_id="alice", name="Alice", email="alice@example.com")
    bob = _make_profile(profile_id="bob", name="Bob", email="bob@example.com")
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice, bob]))
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=215.0, currency="USD")}
    )
    _mock_google_id_token(
        monkeypatch,
        {
            "alice-token": {"email": "alice@example.com", "email_verified": True},
            "bob-token": {"email": "bob@example.com", "email_verified": True},
        },
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=market_data,
        google_oauth_client_id="test-client-id",
        search_rate_limit_max=2,
        search_rate_limit_window_seconds=60.0,
    )
    alice_client = TestClient(app, headers={"Origin": "http://testserver"})
    bob_client = TestClient(app, headers={"Origin": "http://testserver"})

    assert alice_client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200
    assert bob_client.post("/api/auth/google", json={"id_token": "bob-token"}).status_code == 200

    # 2 premières recherches autorisées pour Alice
    for _ in range(2):
        ok = alice_client.post("/api/stocks/AAPL/search")
        assert ok.status_code == 200

    # 3e recherche pour Alice bloquée en 429 avec Retry-After
    limited = alice_client.post("/api/stocks/AAPL/search")
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
    assert int(limited.headers["Retry-After"]) >= 1

    # Bob dispose de son propre quota indépendant
    bob_resp = bob_client.post("/api/stocks/AAPL/search")
    assert bob_resp.status_code == 200


def test_api_search_stock_rate_limiting_respects_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie la configuration du rate limit de recherche via les variables d'environnement."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=215.0, currency="USD")}
    )
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    monkeypatch.setenv("PORTFOLIO_SEARCH_RATE_LIMIT_MAX", "1")
    monkeypatch.setenv("PORTFOLIO_SEARCH_RATE_LIMIT_WINDOW_SECONDS", "30")

    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=market_data,
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    assert client.post("/api/stocks/AAPL/search").status_code == 200
    limited = client.post("/api/stocks/AAPL/search")
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
    assert 1 <= int(limited.headers["Retry-After"]) <= 30


def test_api_search_stock_preserves_concurrent_evaluation_via_atomic_update(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie qu'une évaluation écrite pendant la recherche marché est préservée et retournée."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")

    initial_dt = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    concurrent_eval_dt = datetime(2026, 12, 18, 11, 59, tzinfo=UTC)
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD"),
            evaluation=None,
            updated_at=initial_dt,
            market_updated_at=initial_dt,
            evaluation_updated_at=None,
        )
    )

    concurrent_eval = StockEvaluation(
        symbol="AAPL",
        verdict="ACHAT",
        score=88,
        comment="Évaluation concurrente préservée.",
        summary="Croissance solide.",
        strengths=["Marges élevées"],
        risks=["Valorisation"],
        model="gemini-test",
    )

    class _ConcurrentMarketDataProvider:
        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            # Simule une analyse IA concurrente écrite pendant la récupération yfinance.
            catalog_store.save_entry(
                CatalogEntry(
                    symbol="AAPL",
                    stock=StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD"),
                    evaluation=concurrent_eval,
                    updated_at=concurrent_eval_dt,
                    market_updated_at=initial_dt,
                    evaluation_updated_at=concurrent_eval_dt,
                )
            )
            return StockData(symbol=symbol, name="Apple Inc.", price=215.0, currency="USD")

    update_calls = 0
    save_calls = 0
    orig_update = catalog_store.update_market_data
    orig_save = catalog_store.save_entry

    def _spy_update(stock: StockData, *, updated_at: datetime | None = None) -> CatalogEntry:
        nonlocal update_calls
        update_calls += 1
        return orig_update(stock, updated_at=updated_at)

    def _spy_save(entry: CatalogEntry) -> None:
        nonlocal save_calls
        save_calls += 1
        orig_save(entry)

    monkeypatch.setattr(catalog_store, "update_market_data", _spy_update)
    monkeypatch.setattr(catalog_store, "save_entry", _spy_save)

    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    quota_store = InMemoryMonthlyQuotaStore()
    quota_store.try_claim_symbols(
        alice.id,
        current_month_utc(datetime.now(UTC)),
        ["AAPL"],
        limit=10,
        now=datetime.now(UTC),
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_ConcurrentMarketDataProvider(),
        monthly_quota_store=quota_store,
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.post("/api/stocks/AAPL/search")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "AAPL"
    assert body["stock"]["price"] == 215.0
    assert body["evaluation"]["score"] == 88
    assert body["evaluation"]["verdict"] == "ACHAT"
    assert datetime.fromisoformat(body["evaluation_updated_at"]) == concurrent_eval_dt

    assert update_calls == 1
    assert save_calls == 2  # 1 écriture concurrente + 1 via update_market_data sous verrou

    persisted = catalog_store.get_entry("AAPL")
    assert persisted is not None
    assert persisted.stock.price == 215.0
    assert persisted.evaluation == concurrent_eval
    assert persisted.evaluation_updated_at == concurrent_eval_dt


def test_api_search_stock_creates_new_catalog_entry_via_atomic_update(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie la création d'une nouvelle entrée catalogue via update_market_data si le symbole est absent."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    market_data = _FakeMarketDataProvider(
        {"NVDA": StockData(symbol="NVDA", name="NVIDIA Corp.", price=135.0, currency="USD")}
    )

    update_calls = 0
    orig_update = catalog_store.update_market_data

    def _spy_update(stock: StockData, *, updated_at: datetime | None = None) -> CatalogEntry:
        nonlocal update_calls
        update_calls += 1
        return orig_update(stock, updated_at=updated_at)

    monkeypatch.setattr(catalog_store, "update_market_data", _spy_update)
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    quota_store = InMemoryMonthlyQuotaStore()
    quota_store.try_claim_symbols(
        alice.id,
        current_month_utc(datetime.now(UTC)),
        ["AAPL"],
        limit=10,
        now=datetime.now(UTC),
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        monthly_quota_store=quota_store,
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    assert catalog_store.get_entry("NVDA") is None
    resp = client.post("/api/stocks/nvda/search")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "NVDA"
    assert body["stock"]["price"] == 135.0
    assert body["evaluation"] is None
    assert body["evaluation_updated_at"] is None
    assert body["market_updated_at"] is not None
    assert update_calls == 1

    persisted = catalog_store.get_entry("NVDA")
    assert persisted is not None
    assert persisted.stock.price == 135.0
    assert persisted.evaluation is None
    assert persisted.evaluation_updated_at is None


def test_api_routes_record_user_usage_telemetry_and_skip_catalog_hits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    alice = PortfolioProfile(
        id="alice",
        name="Alice",
        email="alice@example.com",
        strategy="Croissance",
        snapshot=PortfolioSnapshot(
            positions=[
                PortfolioPosition(symbol="AAPL", shares=2.0),
                PortfolioPosition(symbol="MSFT", shares=0.0),
            ],
            updated_at=now,
        ),
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    aapl_stock = StockData(
        symbol="AAPL",
        name="Apple Inc.",
        price=200.0,
        currency="EUR",
        sector="Technology",
    )
    msft_stock = StockData(
        symbol="MSFT",
        name="Microsoft Corp.",
        price=410.0,
        currency="EUR",
        sector="Technology",
    )
    aapl_eval = StockEvaluation(
        symbol="AAPL",
        score=82,
        verdict="ACHAT",
        comment="Position solide.",
        summary="Solidité financière.",
        strengths=["Marges"],
        risks=["Valorisation"],
        model="gemini-test",
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=aapl_stock,
            evaluation=aapl_eval,
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )

    class _FakeMarketData:
        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            _ = force_refresh
            norm = symbol.strip().upper()
            if norm == "MSFT":
                return msft_stock
            if norm == "NVDA":
                return StockData(
                    symbol="NVDA",
                    name="NVIDIA Corp.",
                    price=135.0,
                    currency="EUR",
                    sector="Technology",
                )
            raise StockNotFoundError(f"{norm} introuvable")

    class _FakeGemini:
        def evaluate(self, stock: StockData) -> StockEvaluation:
            if stock.symbol == "NVDA":
                raise EvaluationError(
                    "HTTP 403 ?key=AIzaSySecretUserEvalKey1234567890"
                )
            return aapl_eval.model_copy(update={"symbol": stock.symbol, "score": 75})

        def suggest_diversification(self, **kwargs: Any) -> DiversificationSuggestions:
            _ = kwargs
            return DiversificationSuggestions(
                model="gemini-test",
                ideas=[
                    DiversificationIdea(
                        symbol="JNJ",
                        name="Johnson & Johnson",
                        sector="Santé",
                        rationale="Défensif.",
                    ),
                    DiversificationIdea(
                        symbol="XOM",
                        name="Exxon Mobil",
                        sector="Énergie",
                        rationale="Couverture inflation.",
                    ),
                    DiversificationIdea(
                        symbol="PG",
                        name="Procter & Gamble",
                        sector="Consommation",
                        rationale="Flux stables.",
                    ),
                ],
            )

        def advise_portfolio(self, **kwargs: Any) -> PortfolioAdvice:
            _ = kwargs
            return PortfolioAdvice(
                model="gemini-test",
                diagnosis="Portefeuille concentré sur la technologie.",
                recommendations=[
                    PortfolioAdviceItem(
                        action="ALLEGER",
                        symbol="AAPL",
                        name="Apple Inc.",
                        sector="Technology",
                        rationale="Réduire la concentration.",
                    ),
                    PortfolioAdviceItem(
                        action="DIVERSIFIER",
                        symbol="JNJ",
                        name="Johnson & Johnson",
                        sector="Santé",
                        rationale="Ajouter un pilier défensif.",
                    ),
                    PortfolioAdviceItem(
                        action="DIVERSIFIER",
                        symbol="XOM",
                        name="Exxon Mobil",
                        sector="Énergie",
                        rationale="Couvrir l'inflation.",
                    ),
                ],
            )

    usage_store = InMemoryApiUsageStore()
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    gemini = _FakeGemini()
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        api_usage_store=usage_store,
        market_data=_FakeMarketData(),
        evaluator=gemini,
        suggester=gemini,
        advisor=gemini,
        google_oauth_client_id="test-client-id",
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # 1. /api/portfolio : AAPL est en catalogue -> 0 appel yfinance
    assert client.get("/api/portfolio").status_code == 200
    assert usage_store.logs == []

    # 2. /api/eval/AAPL : hit catalogue -> 0 appel externe
    assert client.post("/api/eval/AAPL").status_code == 200
    assert usage_store.logs == []

    # 3. /api/stocks/msft/search -> yfinance search success
    assert client.post("/api/stocks/msft/search").status_code == 200
    assert len(usage_store.logs) == 1
    search_log = usage_store.logs[-1]
    assert search_log.provider == "yfinance"
    assert search_log.operation == "search"
    assert search_log.actor_type == "user"
    assert search_log.actor_id == "alice"
    assert search_log.symbols == ["MSFT"]
    assert search_log.status == "success"

    # 4. /api/eval/NVDA -> yfinance quote success + gemini evaluate error (sanitisé)
    eval_resp = client.post("/api/eval/NVDA")
    assert eval_resp.status_code == 503
    assert len(usage_store.logs) == 3
    yf_quote_log, gemini_eval_log = usage_store.logs[1], usage_store.logs[2]
    assert yf_quote_log.provider == "yfinance"
    assert yf_quote_log.operation == "quote"
    assert yf_quote_log.symbols == ["NVDA"]
    assert yf_quote_log.status == "success"
    assert gemini_eval_log.provider == "gemini"
    assert gemini_eval_log.operation == "evaluate"
    assert gemini_eval_log.actor_type == "user"
    assert gemini_eval_log.actor_id == "alice"
    assert gemini_eval_log.symbols == ["NVDA"]
    assert gemini_eval_log.status == "error"
    assert gemini_eval_log.error_type == "EvaluationError"
    assert "AIzaSySecretUserEvalKey1234567890" not in str(gemini_eval_log.error_message)

    # 5. /api/suggest -> gemini suggest success
    assert client.post("/api/suggest").status_code == 200
    suggest_log = usage_store.logs[-1]
    assert suggest_log.provider == "gemini"
    assert suggest_log.operation == "suggest"
    assert suggest_log.actor_type == "user"
    assert suggest_log.actor_id == "alice"
    assert suggest_log.symbols == ["AAPL", "MSFT"]
    assert suggest_log.status == "success"

    # 6. /api/advise -> gemini advise success
    assert client.post("/api/advise").status_code == 200
    advise_log = usage_store.logs[-1]
    assert advise_log.provider == "gemini"
    assert advise_log.operation == "advise"
    assert advise_log.actor_type == "user"
    assert advise_log.actor_id == "alice"
    assert advise_log.symbols == ["AAPL", "MSFT"]
    assert advise_log.status == "success"


def test_api_tickers_index_requires_authentication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie que GET /api/tickers/index exige une session authentifiée et renvoie l'index statique."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    unauth = client.get("/api/tickers/index")
    assert unauth.status_code == 401

    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200
    resp = client.get("/api/tickers/index")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "private, max-age=3600"

    items = resp.json()
    assert isinstance(items, list)
    assert len(items) > 100
    by_symbol = {item["s"]: item for item in items}
    for expected in ("AAPL", "CW8.PA", "MC.PA", "SAP.DE", "SPY", "QQQ"):
        assert expected in by_symbol
        assert set(by_symbol[expected].keys()) == {"s", "n", "e", "t"}


def test_api_tickers_index_merges_catalog_without_duplicates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie la fusion de l'index statique avec le catalogue Firestore sans doublons."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple Duplicate Entry", price=210.0),
            updated_at=now,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="RKLBTEST",
            stock=StockData(symbol="RKLBTEST", name="Rocket Lab Test Inc.", price=22.5),
            updated_at=now,
        )
    )

    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.get("/api/tickers/index")
    assert resp.status_code == 200
    items = resp.json()

    aapl_entries = [item for item in items if item["s"] == "AAPL"]
    assert len(aapl_entries) == 1
    assert aapl_entries[0]["n"] == "Apple Inc."

    rklb_entries = [item for item in items if item["s"] == "RKLBTEST"]
    assert rklb_entries == [
        {"s": "RKLBTEST", "n": "Rocket Lab Test Inc.", "e": "", "t": "EQUITY"}
    ]


def test_api_tickers_index_uses_1h_memory_cache_and_refreshes_after_ttl(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie le cache mémoire serveur TTL 1h (3600s) et le rafraîchissement après expiration."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)

    list_calls = 0
    orig_list_symbols = catalog_store.list_symbols

    def _spy_list_symbols() -> set[str]:
        nonlocal list_calls
        list_calls += 1
        return orig_list_symbols()

    monkeypatch.setattr(catalog_store, "list_symbols", _spy_list_symbols)

    current_time = 1000.0
    monkeypatch.setattr("portfolio_tracker.web.time.monotonic", lambda: current_time)

    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp1 = client.get("/api/tickers/index")
    assert resp1.status_code == 200
    assert resp1.headers.get("Cache-Control") == "private, max-age=3600"
    assert list_calls == 1
    assert all(item["s"] != "ASTSTEST" for item in resp1.json())

    # Ajoute un nouveau titre au catalogue pendant la fenêtre de cache (t = 1500s < 4600s).
    catalog_store.save_entry(
        CatalogEntry(
            symbol="ASTSTEST",
            stock=StockData(symbol="ASTSTEST", name="AST Test Inc.", price=25.0),
            updated_at=now,
        )
    )
    current_time = 1500.0
    resp2 = client.get("/api/tickers/index")
    assert resp2.status_code == 200
    assert resp2.headers.get("Cache-Control") == "private, max-age=3600"
    assert list_calls == 1
    assert all(item["s"] != "ASTSTEST" for item in resp2.json())

    # Après expiration du TTL (3600s), le cache est rechargé avec ASTSTEST.
    current_time = 4600.0
    resp3 = client.get("/api/tickers/index")
    assert resp3.status_code == 200
    assert list_calls == 2
    assert any(
        item == {"s": "ASTSTEST", "n": "AST Test Inc.", "e": "", "t": "EQUITY"}
        for item in resp3.json()
    )


def test_api_tickers_index_uses_list_entries_without_n_plus_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Vérifie que /api/tickers/index utilise list_entries() sans appeler list_symbols() ni get_entry()."""

    class _BatchCatalogStore:
        def __init__(self, entries: list[CatalogEntry]) -> None:
            self._entries = entries
            self.list_entries_calls = 0
            self.list_symbols_calls = 0
            self.get_entry_calls = 0

        def list_entries(self) -> list[CatalogEntry]:
            self.list_entries_calls += 1
            return list(self._entries)

        def list_symbols(self) -> set[str]:
            self.list_symbols_calls += 1
            raise AssertionError("list_symbols() ne doit pas être appelé quand list_entries() existe")

        def get_entry(self, symbol: str) -> CatalogEntry:
            self.get_entry_calls += 1
            raise AssertionError(f"get_entry({symbol!r}) ne doit pas être appelé en mode batch")

    now = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
    catalog_store = _BatchCatalogStore(
        [
            CatalogEntry(
                symbol="AAPL",
                stock=StockData(symbol="AAPL", name="Apple Duplicate Entry", price=210.0),
                updated_at=now,
            ),
            CatalogEntry(
                symbol="RKLBTEST",
                stock=StockData(symbol="RKLBTEST", name="Rocket Lab Test Inc.", price=22.5),
                updated_at=now,
            ),
            CatalogEntry(
                symbol="ZETF.TEST",
                stock=StockData(
                    symbol="ZETF.TEST",
                    name="Test Global ETF",
                    price=125.0,
                    quote_type="ETF",
                ),
                updated_at=now,
            ),
        ]
    )
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,  # type: ignore[arg-type]
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.get("/api/tickers/index")
    assert resp.status_code == 200
    assert catalog_store.list_entries_calls == 1
    assert catalog_store.list_symbols_calls == 0
    assert catalog_store.get_entry_calls == 0

    items = resp.json()
    aapl_entries = [item for item in items if item["s"] == "AAPL"]
    assert len(aapl_entries) == 1
    assert aapl_entries[0]["n"] == "Apple Inc."
    assert {"s": "RKLBTEST", "n": "Rocket Lab Test Inc.", "e": "", "t": "EQUITY"} in items
    assert {"s": "ZETF.TEST", "n": "Test Global ETF", "e": "", "t": "ETF"} in items


def test_api_alerts_list_ack_and_refresh_catalog_inbox(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie GET /api/alerts, POST /api/alerts/ack, validation PATCH /api/profile/alerts et /jobs/refresh-catalog."""
    alice = _make_profile(
        profile_id="alice",
        name="Alice",
        email="alice@example.com",
        positions=[PortfolioPosition(symbol="AAPL", shares=2)],
        cash=600.0,
    )
    bob = _make_profile(
        profile_id="bob",
        name="Bob",
        email="bob@example.com",
        positions=[PortfolioPosition(symbol="NVDA", shares=1)],
        cash=600.0,
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice, bob]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", price=100.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="CONSERVER",
                score=55,
                comment="Neutre.",
                summary="Résumé.",
                strengths=["Écosystème"],
                risks=["Croissance"],
                model="gemini-test",
            ),
            updated_at=now,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="NVDA",
            stock=StockData(symbol="NVDA", name="NVIDIA", price=120.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="NVDA",
                verdict="ACHAT",
                score=82,
                comment="Solide.",
                summary="Résumé.",
                strengths=["IA"],
                risks=["Valorisation"],
                model="gemini-test",
            ),
            updated_at=datetime.now(UTC),
        )
    )

    class _UpgradingEvaluator:
        def evaluate(self, stock: StockData) -> StockEvaluation:
            return StockEvaluation(
                symbol=stock.symbol,
                verdict="ACHAT",
                score=80,
                comment="Point d'entrée.",
                summary="Résumé.",
                strengths=["Marges"],
                risks=["Cycle"],
                model="gemini-test",
            )

    inbox_store = InMemoryAlertInboxStore()
    alert_state_store = JsonAlertStateStore(directory=tmp_path / "alerts")
    secret = "refresh-inbox-secret"
    _mock_google_id_token(
        monkeypatch,
        {
            "alice-token": {"email": "alice@example.com", "email_verified": True},
            "bob-token": {"email": "bob@example.com", "email_verified": True},
        },
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        alert_state_store=alert_state_store,
        alert_inbox_store=inbox_store,
        market_data=_FakeMarketDataProvider(
            {
                "AAPL": StockData(symbol="AAPL", name="Apple", price=170.0, currency="USD"),
                "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0, currency="USD"),
                "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.92, currency="EUR"),
            }
        ),
        evaluator=_UpgradingEvaluator(),
        monthly_job_secret=secret,
        google_oauth_client_id="test-client-id",
    )

    alice_client = TestClient(app, headers={"Origin": "http://testserver"})
    bob_client = TestClient(app, headers={"Origin": "http://testserver"})
    assert alice_client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200
    assert bob_client.post("/api/auth/google", json={"id_token": "bob-token"}).status_code == 200

    # Validation booléens sur PATCH /api/profile/alerts
    bad_patch = alice_client.patch(
        "/api/profile/alerts",
        json={"score_drop_threshold": True},
    )
    assert bad_patch.status_code == 422

    # 1er refresh : déclenche des alertes pour Alice et les enregistre dans l'inbox
    resp1 = alice_client.post("/jobs/refresh-catalog", headers={MONTHLY_JOB_SECRET_HEADER: secret})
    assert resp1.status_code == 200
    triggered_count = resp1.json()["alerts"]["triggered"]
    assert triggered_count >= 1

    # 2e refresh immédiat : cooldown actif -> aucune alerte supplémentaire dans l'inbox
    resp2 = alice_client.post("/jobs/refresh-catalog", headers={MONTHLY_JOB_SECRET_HEADER: secret})
    assert resp2.status_code == 200
    assert resp2.json()["alerts"]["triggered"] == 0

    # GET /api/alerts retourne les alertes d'Alice (isolées de Bob)
    alice_alerts_resp = alice_client.get("/api/alerts")
    assert alice_alerts_resp.status_code == 200
    alice_alerts = alice_alerts_resp.json()["alerts"]
    assert len(alice_alerts) == triggered_count
    assert bob_client.get("/api/alerts").json()["alerts"] == []

    # Ajoute une alerte supplémentaire à Alice pour tester l'acquittement partiel puis global
    sample_kind: AlertKind = get_args(AlertKind)[0]
    extra = inbox_store.append_alerts(
        "alice",
        [StockAlert(symbol="MSFT", kind=sample_kind, title="Test", detail="Détail")],
        now=datetime.now(UTC) + timedelta(seconds=1),
    )
    assert len(alice_client.get("/api/alerts").json()["alerts"]) == triggered_count + 1

    ack_partial = alice_client.post(
        "/api/alerts/ack",
        json={"alert_ids": [extra[0].id]},
    )
    assert ack_partial.status_code == 200
    assert ack_partial.json() == {"acked": 1, "remaining": triggered_count}

    ack_all = alice_client.post("/api/alerts/ack")
    assert ack_all.status_code == 200
    assert ack_all.json() == {"acked": triggered_count, "remaining": 0}
    assert alice_client.get("/api/alerts").json()["alerts"] == []


def test_etf_register_profile_update_quote_type_and_ai_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _mock_google_id_token(
        monkeypatch,
        {
            "default-token": {"email": "default@example.com", "email_verified": True},
            "noetf-token": {"email": "noetf@example.com", "email_verified": True},
        },
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[]))
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    etf_stock = StockData(
        symbol="IWDA.AS",
        name="iShares Core MSCI World UCITS ETF",
        price=100.0,
        currency="EUR",
        quote_type="ETF",
    )
    equity_stock = StockData(
        symbol="AAPL",
        name="Apple Inc.",
        price=200.0,
        currency="USD",
        sector="Technology",
        country="United States",
        quote_type="EQUITY",
    )
    watch_etf = StockData(
        symbol="CW8.PA",
        name="Amundi MSCI World UCITS ETF",
        price=500.0,
        currency="EUR",
        quote_type="ETF",
    )
    now = datetime.now(UTC)
    catalog_store.save_entry(
        CatalogEntry(
            symbol="IWDA.AS",
            stock=etf_stock,
            updated_at=now,
            market_updated_at=now,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=equity_stock,
            updated_at=now,
            market_updated_at=now,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="CW8.PA",
            stock=watch_etf,
            updated_at=now,
            market_updated_at=now,
        )
    )
    market_data = _FakeMarketDataProvider(
        {
            "IWDA.AS": etf_stock,
            "AAPL": equity_stock,
            "CW8.PA": watch_etf,
            "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.9),
        }
    )
    evaluator = _FakeEvaluator()
    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()

    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        suggester=suggester,
        advisor=advisor,
        api_usage_store=InMemoryApiUsageStore(),
        ai_cooldown_seconds=0.0,
    )

    # 1. Inscription par défaut -> include_etfs=True
    client_default = TestClient(app, headers={"Origin": "http://testserver"})
    reg_default = client_default.post(
        "/api/auth/register",
        json={
            "id_token": "default-token",
            "name": "Alice ETF",
            "strategy": "Core-Satellite",
            "max_position_pct": 30.0,
            "base_currency": "EUR",
        },
    )
    assert reg_default.status_code == 201
    assert reg_default.json()["profile"]["include_etfs"] is True
    assert client_default.get("/api/me").json()["include_etfs"] is True

    # 2. Inscription avec include_etfs=False explicite
    client_noetf = TestClient(app, headers={"Origin": "http://testserver"})
    reg_noetf = client_noetf.post(
        "/api/auth/register",
        json={
            "id_token": "noetf-token",
            "name": "Bob Actions",
            "strategy": "Stock picking pur",
            "max_position_pct": 25.0,
            "base_currency": "EUR",
            "include_etfs": False,
        },
    )
    assert reg_noetf.status_code == 201
    assert reg_noetf.json()["profile"]["include_etfs"] is False
    assert client_noetf.get("/api/me").json()["include_etfs"] is False

    # 3. Ajout d'un ETF + une action détenus + un ETF en watchlist pour Alice
    assert client_default.post("/api/positions/buy", json={"symbol": "IWDA.AS", "quantity": 5}).status_code == 200
    assert client_default.post("/api/positions/buy", json={"symbol": "AAPL", "quantity": 2}).status_code == 200
    assert client_default.post("/api/positions/watch", json={"symbol": "CW8.PA"}).status_code == 200

    # 4. GET /api/portfolio expose quote_type sur positions et watchlist
    pf_resp = client_default.get("/api/portfolio")
    assert pf_resp.status_code == 200
    pf = pf_resp.json()
    pos_by_sym = {item["symbol"]: item for item in pf["positions"]}
    assert pos_by_sym["IWDA.AS"]["quote_type"] == "ETF"
    assert pos_by_sym["AAPL"]["quote_type"] == "EQUITY"
    assert pf["watchlist"][0]["symbol"] == "CW8.PA"
    assert pf["watchlist"][0]["quote_type"] == "ETF"

    # 5. POST /api/stocks/{symbol}/search et /api/eval/{symbol} exposent quote_type
    search_resp = client_default.post("/api/stocks/IWDA.AS/search")
    assert search_resp.status_code == 200
    assert search_resp.json()["stock"]["quote_type"] == "ETF"

    eval_resp = client_default.post("/api/eval/IWDA.AS")
    assert eval_resp.status_code == 200
    assert eval_resp.json()["stock"]["quote_type"] == "ETF"

    # 6. POST /api/suggest et /api/advise transmettent include_etfs=True et quote_type
    assert client_default.post("/api/suggest").status_code == 200
    assert len(suggester.detailed_calls) == 1
    suggest_call_1 = suggester.detailed_calls[0]
    assert suggest_call_1["include_etfs"] is True
    held_types = {p.symbol: p.quote_type for p in suggest_call_1["held_positions"]}
    watch_types = {p.symbol: p.quote_type for p in suggest_call_1["watchlist_positions"]}
    assert held_types == {"IWDA.AS": "ETF", "AAPL": "EQUITY"}
    assert watch_types == {"CW8.PA": "ETF"}

    assert client_default.post("/api/advise").status_code == 200
    assert len(advisor.detailed_calls) == 1
    advise_call_1 = advisor.detailed_calls[0]
    assert advise_call_1["include_etfs"] is True
    assert {p.symbol: p.quote_type for p in advise_call_1["held_positions"]} == {
        "IWDA.AS": "ETF",
        "AAPL": "EQUITY",
    }
    assert {p.symbol: p.quote_type for p in advise_call_1["watchlist_positions"]} == {
        "CW8.PA": "ETF",
    }

    # 7. PATCH /api/profile désactive include_etfs et répercute sur /api/suggest & /api/advise
    patch_resp = client_default.patch("/api/profile", json={"include_etfs": False})
    assert patch_resp.status_code == 200
    assert patch_resp.json()["include_etfs"] is False
    assert client_default.get("/api/me").json()["include_etfs"] is False

    assert client_default.post("/api/suggest").status_code == 200
    assert suggester.detailed_calls[-1]["include_etfs"] is False

    assert client_default.post("/api/advise").status_code == 200
    assert advisor.detailed_calls[-1]["include_etfs"] is False


def test_short_pwa_session_secret_fails_closed_with_503(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie qu'un PWA_SESSION_SECRET < 32 caractères provoque HTTP 503 sur auth et /api/me."""
    short_secret = "trop-court"
    monkeypatch.setenv("PWA_SESSION_SECRET", short_secret)

    alice = _make_profile(profile_id="alice", email="alice@example.com")
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {
            "alice-token": {"email": "alice@example.com", "email_verified": True},
            "bob-token": {"email": "bob@example.com", "email_verified": True},
        },
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    google_resp = client.post("/api/auth/google", json={"id_token": "alice-token"})
    assert google_resp.status_code == 503
    assert PWA_SESSION_COOKIE_NAME not in google_resp.cookies
    assert short_secret not in google_resp.json()["detail"]

    register_resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "bob-token",
            "name": "Bob",
            "strategy": "Croissance",
        },
    )
    assert register_resp.status_code == 503
    assert PWA_SESSION_COOKIE_NAME not in register_resp.cookies
    assert short_secret not in register_resp.json()["detail"]

    me_unauth_resp = client.get("/api/me")
    assert me_unauth_resp.status_code == 503
    assert short_secret not in me_unauth_resp.json()["detail"]

    forged_cookie = _sign_session_token(alice.id, short_secret)
    client.cookies.set(PWA_SESSION_COOKIE_NAME, forged_cookie)
    me_signed_resp = client.get("/api/me")
    assert me_signed_resp.status_code == 503
    assert short_secret not in me_signed_resp.json()["detail"]


def test_api_alerts_list_and_ack_return_503_on_store_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie que GET /api/alerts et POST /api/alerts/ack retournent 503 sur erreur du store."""

    class _FailingAlertInboxStore(InMemoryAlertInboxStore):
        def __init__(self) -> None:
            super().__init__()
            self.error: Exception = FirestoreStoreError("Firestore indisponible")

        def list_unread(self, profile_id: str, limit: int = 50) -> list[Any]:
            raise self.error

        def ack_alerts(
            self,
            profile_id: str,
            alert_ids: Sequence[str] | None = None,
        ) -> tuple[int, int]:
            raise self.error

    alice = _make_profile(profile_id="alice", email="alice@example.com")
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    failing_inbox_store = _FailingAlertInboxStore()
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        alert_inbox_store=failing_inbox_store,
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    list_fs_resp = client.get("/api/alerts")
    assert list_fs_resp.status_code == 503
    assert list_fs_resp.json()["detail"] == "Stockage des alertes indisponible."

    ack_fs_resp = client.post("/api/alerts/ack", json={"alert_ids": ["a1"]})
    assert ack_fs_resp.status_code == 503
    assert ack_fs_resp.json()["detail"] == "Stockage des alertes indisponible."

    failing_inbox_store.error = RuntimeError("panne inattendue")

    list_unexpected_resp = client.get("/api/alerts")
    assert list_unexpected_resp.status_code == 503
    assert list_unexpected_resp.json()["detail"] == "Stockage des alertes indisponible."
    assert "panne inattendue" not in list_unexpected_resp.json()["detail"]

    ack_unexpected_resp = client.post("/api/alerts/ack", json={})
    assert ack_unexpected_resp.status_code == 503
    assert ack_unexpected_resp.json()["detail"] == "Stockage des alertes indisponible."
    assert "panne inattendue" not in ack_unexpected_resp.json()["detail"]


def test_api_cache_control_no_store_and_tickers_index_exception(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie Cache-Control: no-store, private sur /api/* sauf /api/tickers/index."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    auth_resp = client.post("/api/auth/google", json={"id_token": "alice-token"})
    assert auth_resp.status_code == 200
    assert auth_resp.headers.get("Cache-Control") == "no-store, private"

    portfolio_resp = client.get("/api/portfolio")
    assert portfolio_resp.status_code == 200
    assert portfolio_resp.headers.get("Cache-Control") == "no-store, private"

    me_resp = client.get("/api/me")
    assert me_resp.status_code == 200
    assert me_resp.headers.get("Cache-Control") == "no-store, private"

    tickers_resp = client.get("/api/tickers/index")
    assert tickers_resp.status_code == 200
    assert tickers_resp.headers.get("Cache-Control") == "private, max-age=3600"


def test_api_hsts_header_on_https_cloud_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie Strict-Transport-Security sur requête HTTPS derrière Cloud Run (K_SERVICE)."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app)

    # Hors Cloud Run : x-forwarded-proto: https seul ne suffit pas pour émettre HSTS
    monkeypatch.delenv("K_SERVICE", raising=False)
    local_resp = client.get("/health", headers={"x-forwarded-proto": "https"})
    assert local_resp.status_code == 200
    assert "Strict-Transport-Security" not in local_resp.headers

    # Sur Cloud Run (K_SERVICE défini) : HSTS émis avec x-forwarded-proto: https
    monkeypatch.setenv("K_SERVICE", "portfolio-tracker")
    https_resp = client.get("/health", headers={"x-forwarded-proto": "https"})
    assert https_resp.status_code == 200
    assert (
        https_resp.headers.get("Strict-Transport-Security")
        == "max-age=31536000; includeSubDomains"
    )


def test_api_portfolio_rate_limiting_returns_429_with_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie le rate limiting (429 + Retry-After) sur GET /api/portfolio."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
        portfolio_rate_limit_max=2,
        portfolio_rate_limit_window_seconds=60.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    for _ in range(2):
        ok_resp = client.get("/api/portfolio")
        assert ok_resp.status_code == 200

    limited_resp = client.get("/api/portfolio")
    assert limited_resp.status_code == 429
    assert "Retry-After" in limited_resp.headers
    assert int(limited_resp.headers["Retry-After"]) >= 1


def test_api_http_exception_does_not_leak_internal_details(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie l'absence de fuite de détails internes (PWA_MAX_PROFILES, str(exc)) dans HTTPException."""
    store = _FakePortfolioStore(PreferencesConfig(profiles=[]))
    _mock_google_id_token(
        monkeypatch,
        {"new-token": {"email": "new@example.com", "email_verified": True}},
    )
    monkeypatch.setenv("PWA_MAX_PROFILES", "not-an-int")

    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    resp = client.post(
        "/api/auth/register",
        json={
            "id_token": "new-token",
            "name": "Alice",
            "strategy": "Croissance",
            "max_position_pct": 25.0,
        },
    )
    assert resp.status_code == 500
    detail = resp.json()["detail"]
    assert detail == "Configuration serveur invalide."
    assert "PWA_MAX_PROFILES" not in detail
    assert "not-an-int" not in detail

    # Vérifie aussi qu'une erreur Firestore sur /api/auth/register ne fuite pas str(exc)
    class _FailingRegisterStore(FirestorePortfolioStore):
        def register_profile(self, **kwargs: Any) -> PortfolioProfile:
            del kwargs
            raise FirestoreStoreError("internal-firestore-secret")

    monkeypatch.delenv("PWA_MAX_PROFILES", raising=False)
    fs_store = _FailingRegisterStore(client=_FakeFirestoreClient())
    fs_app = create_app(
        store=fs_store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog2"),
        market_data=_FakeMarketDataProvider(),
        google_oauth_client_id="test-client-id",
    )
    fs_test_client = TestClient(fs_app, headers={"Origin": "http://testserver"})
    fs_resp = fs_test_client.post(
        "/api/auth/register",
        json={
            "id_token": "new-token",
            "name": "Alice",
            "strategy": "Croissance",
            "max_position_pct": 25.0,
        },
    )
    assert fs_resp.status_code == 503
    fs_detail = fs_resp.json()["detail"]
    assert fs_detail == "Stockage des préférences indisponible."
    assert "internal-firestore-secret" not in fs_detail


def test_api_advise_enriches_items_with_targets_rounded_deltas_and_currency(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie target_weight_pct, estimated_amount_delta arrondi et currency sur POST /api/advise."""

    class _CustomAdvisor:
        def __init__(self, advice: PortfolioAdvice) -> None:
            self._advice = advice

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
            _ = (
                held_positions,
                watchlist_positions,
                strategy,
                max_position_pct,
                budget_amount,
                include_etfs,
                account_type,
            )
            return self._advice

    # Portefeuille total = 10*100 (AAPL) + 10*100 (MSFT) + 5*10 (MSTR) + 0 cash = 2050 EUR
    # Cible AAPL 20% = 410 EUR -> delta = 410 - 1000 = -590 EUR (arrondi dizaine)
    # Cible MSTR 0% (VENDRE) -> delta = -50 EUR (arrondi unité car < 100)
    # Cible JNJ 15% = 307.5 EUR -> arrondi dizaine = 310 EUR
    # Incohérence ALLEGER sur MSFT (cible 80% > 48.78%) -> delta = None
    # Incohérence INITIER sur SAP.DE (target_weight_pct=None) -> delta = None
    advice_no_budget = PortfolioAdvice(
        diagnosis="Rééquilibrage cible en pourcentage.",
        recommendations=[
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="AAPL",
                name="Apple Inc.",
                sector="Technologie",
                target_weight_pct=20.0,
                rationale="Ramener à 20%.",
            ),
            PortfolioAdviceItem(
                action="VENDRE",
                symbol="MSTR",
                name="Strategy Inc.",
                sector="Technologie",
                target_weight_pct=0.0,
                rationale="Sortir de la micro-ligne.",
            ),
            PortfolioAdviceItem(
                action="INITIER",
                symbol="JNJ",
                name="Johnson & Johnson",
                sector="Santé",
                target_weight_pct=15.0,
                rationale="Initier une ligne défensive.",
            ),
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="MSFT",
                name="Microsoft Corp.",
                sector="Technologie",
                target_weight_pct=80.0,
                rationale="Cas incohérent testé pour signe.",
            ),
            PortfolioAdviceItem(
                action="DIVERSIFIER",
                symbol="SAP.DE",
                name="SAP SE",
                sector="Logiciels",
                target_weight_pct=None,
                rationale="Cas sans cible testé pour None.",
            ),
        ],
        model="gemini-test",
    )

    alice = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=10.0, avg_cost=90.0),
            PortfolioPosition(symbol="MSFT", shares=10.0, avg_cost=95.0),
            PortfolioPosition(symbol="MSTR", shares=5.0, avg_cost=12.0),
        ],
        cash=0.0,
    )
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=100.0, currency="EUR"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft Corp.", price=100.0, currency="EUR"),
            "MSTR": StockData(symbol="MSTR", name="Strategy Inc.", price=10.0, currency="EUR"),
        }
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime.now(UTC)
    for sym, name, price in (
        ("AAPL", "Apple Inc.", 100.0),
        ("MSFT", "Microsoft Corp.", 100.0),
        ("MSTR", "Strategy Inc.", 10.0),
    ):
        catalog_store.save_entry(
            CatalogEntry(
                symbol=sym,
                stock=StockData(symbol=sym, name=name, price=price, currency="EUR"),
                evaluation=StockEvaluation(
                    symbol=sym,
                    verdict="ACHAT",
                    score=75,
                    comment=f"Thèse {sym}.",
                    summary=f"Synthèse {sym}.",
                    strengths=["Solide"],
                    risks=["Valorisation"],
                    model="gemini-test",
                ),
                updated_at=now,
                market_updated_at=now,
                evaluation_updated_at=now,
            )
        )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        advisor=_CustomAdvisor(advice_no_budget),
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.post("/api/advise")
    assert resp.status_code == 200
    items = {item["symbol"]: item for item in resp.json()["recommendations"]}

    assert items["AAPL"]["target_weight_pct"] == 20.0
    assert items["AAPL"]["estimated_amount_delta"] == -590.0
    assert items["AAPL"]["currency"] == "EUR"

    assert items["MSTR"]["target_weight_pct"] == 0.0
    assert items["MSTR"]["estimated_amount_delta"] == -50.0
    assert items["MSTR"]["currency"] == "EUR"

    assert items["JNJ"]["target_weight_pct"] == 15.0
    assert items["JNJ"]["estimated_amount_delta"] == 310.0
    assert items["JNJ"]["currency"] == "EUR"

    # Signe incohérent ou cible absente -> None
    assert items["MSFT"]["estimated_amount_delta"] is None
    assert items["SAP.DE"]["estimated_amount_delta"] is None

    # Mode sans valorisation disponible (portefeuille vide) -> delta None, currency fallback
    empty_alice = _make_profile(profile_id="bob", name="Bob", email="bob@example.com", positions=[], cash=0.0)
    empty_app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[empty_alice])),
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog_empty"),
        market_data=_FakeMarketDataProvider({}),
        advisor=_CustomAdvisor(
            PortfolioAdvice(
                diagnosis="Portefeuille vide.",
                recommendations=[
                    PortfolioAdviceItem(
                        action="INITIER",
                        symbol="JNJ",
                        name="Johnson & Johnson",
                        sector="Santé",
                        target_weight_pct=25.0,
                        rationale="Première ligne.",
                    ),
                    PortfolioAdviceItem(
                        action="DIVERSIFIER",
                        symbol="MC.PA",
                        name="LVMH",
                        sector="Luxe",
                        target_weight_pct=20.0,
                        rationale="Deuxième ligne.",
                    ),
                    PortfolioAdviceItem(
                        action="DIVERSIFIER",
                        symbol="SAP.DE",
                        name="SAP SE",
                        sector="Logiciels",
                        target_weight_pct=15.0,
                        rationale="Troisième ligne.",
                    ),
                ],
                model="gemini-test",
            )
        ),
        ai_cooldown_seconds=0.0,
    )
    _mock_google_id_token(
        monkeypatch,
        {"bob-token": {"email": "bob@example.com", "email_verified": True}},
    )
    empty_client = TestClient(empty_app, headers={"Origin": "http://testserver"})
    assert empty_client.post("/api/auth/google", json={"id_token": "bob-token"}).status_code == 200
    empty_resp = empty_client.post("/api/advise")
    assert empty_resp.status_code == 200
    for rec in empty_resp.json()["recommendations"]:
        assert rec["estimated_amount_delta"] is None
        assert rec["currency"] == "EUR"


def test_api_advise_budget_mode_computes_estimated_amount_delta_from_allocation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """En mode budget, estimated_amount_delta repose sur budget_amount * allocation_pct / 100."""
    alice = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=5.0, avg_cost=100.0)],
        cash=0.0,
    )
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="EUR")}
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime.now(UTC)
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="EUR"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=75,
                comment="Thèse AAPL.",
                summary="Synthèse AAPL.",
                strengths=["Solide"],
                risks=["Valorisation"],
                model="gemini-test",
            ),
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        advisor=_FakeAdvisor(),
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # _FakeAdvisor retourne : ALLEGER AAPL (alloc 0), INITIER JNJ (60%), DIVERSIFIER MC.PA (40%)
    resp = client.post("/api/advise", json={"budget_amount": 255.0})
    assert resp.status_code == 200
    items = {item["symbol"]: item for item in resp.json()["recommendations"]}

    assert items["AAPL"]["estimated_amount_delta"] is None
    assert items["AAPL"]["currency"] == "EUR"
    # 255 * 0.60 = 153 -> arrondi dizaine = 150
    assert items["JNJ"]["estimated_amount_delta"] == 150.0
    assert items["JNJ"]["currency"] == "EUR"
    # 255 * 0.40 = 102 -> arrondi dizaine = 100
    assert items["MC.PA"]["estimated_amount_delta"] == 100.0
    assert items["MC.PA"]["currency"] == "EUR"

    # Petit budget (< 100 EUR par ligne) -> arrondi à l'unité
    small_resp = client.post("/api/advise", json={"budget_amount": 105.0})
    assert small_resp.status_code == 200
    small_items = {item["symbol"]: item for item in small_resp.json()["recommendations"]}
    # 105 * 0.60 = 63 -> arrondi unité = 63
    assert small_items["JNJ"]["estimated_amount_delta"] == 63.0
    # 105 * 0.40 = 42 -> arrondi unité = 42
    assert small_items["MC.PA"]["estimated_amount_delta"] == 42.0


def test_api_portfolio_returns_valuation_currency_for_converted_usd_positions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """GET /api/portfolio renvoie valuation.currency (EUR) lorsque les montants sont convertis depuis USD."""
    alice = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=10.0, avg_cost=150.0)],
        cash=0.0,
    )
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(
                symbol="AAPL",
                name="Apple Inc.",
                price=200.0,
                currency="USD",
                sector="Technologie",
            ),
            "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.9),
        }
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=market_data,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.get("/api/portfolio")
    assert resp.status_code == 200
    body = resp.json()
    assert body["currency"] == "EUR"
    assert len(body["positions"]) == 1
    pos = body["positions"][0]
    assert pos["symbol"] == "AAPL"
    assert pos["currency"] == "EUR"
    assert pos["price"] == pytest.approx(180.0)
    assert pos["market_value"] == pytest.approx(1800.0)


def test_api_eval_symbol_uses_update_evaluation_when_supported_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    stale_stock = StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD")
    newer_stock = StockData(symbol="AAPL", name="Apple Inc.", price=225.0, currency="USD")
    newer_market_dt = datetime(2026, 12, 19, 9, 5, tzinfo=UTC)
    market_data = _FakeMarketDataProvider({"AAPL": stale_stock})

    class _AtomicEvalCatalogStore:
        def __init__(self) -> None:
            self.update_eval_calls = 0
            self.save_entry_calls = 0

        def get_entry(self, symbol: str) -> CatalogEntry | None:
            _ = symbol
            return None

        def save_entry(self, entry: CatalogEntry) -> None:
            _ = entry
            self.save_entry_calls += 1

        def delete_entry(self, symbol: str) -> None:
            _ = symbol

        def list_symbols(self) -> set[str]:
            return set()

        def update_evaluation(
            self,
            stock: StockData,
            evaluation: StockEvaluation,
            *,
            market_updated_at: datetime | None = None,
            updated_at: datetime | None = None,
        ) -> CatalogEntry:
            _ = (stock, market_updated_at)
            self.update_eval_calls += 1
            resolved_ts = updated_at or datetime.now(UTC)
            return CatalogEntry(
                symbol="AAPL",
                stock=newer_stock,
                evaluation=evaluation,
                updated_at=resolved_ts,
                market_updated_at=newer_market_dt,
                evaluation_updated_at=resolved_ts,
            )

    atomic_catalog = _AtomicEvalCatalogStore()
    app_atomic = create_app(
        store=store,
        catalog_store=atomic_catalog,  # type: ignore[arg-type]
        market_data=market_data,
        evaluator=_FakeEvaluator(),
    )
    client_atomic = TestClient(app_atomic, headers={"Origin": "http://testserver"})
    assert client_atomic.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200
    resp_atomic = client_atomic.post("/api/eval/AAPL")
    assert resp_atomic.status_code == 200
    assert atomic_catalog.update_eval_calls == 1
    assert atomic_catalog.save_entry_calls == 0
    assert resp_atomic.json()["stock"]["price"] == 225.0

    # Store sans update_evaluation -> repli vers save_entry.
    class _LegacyCatalogStore:
        def __init__(self) -> None:
            self.saved_entries: list[CatalogEntry] = []

        def get_entry(self, symbol: str) -> CatalogEntry | None:
            _ = symbol
            return None

        def save_entry(self, entry: CatalogEntry) -> None:
            self.saved_entries.append(entry)

        def delete_entry(self, symbol: str) -> None:
            _ = symbol

        def list_symbols(self) -> set[str]:
            return set()

    legacy_catalog = _LegacyCatalogStore()
    app_legacy = create_app(
        store=store,
        catalog_store=legacy_catalog,  # type: ignore[arg-type]
        market_data=market_data,
        evaluator=_FakeEvaluator(),
    )
    client_legacy = TestClient(app_legacy, headers={"Origin": "http://testserver"})
    assert client_legacy.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200
    resp_legacy = client_legacy.post("/api/eval/AAPL")
    assert resp_legacy.status_code == 200
    assert len(legacy_catalog.saved_entries) == 1
    assert resp_legacy.json()["stock"]["price"] == 200.0
    _ = tmp_path


def test_session_cookie_secure_flag_ignores_forwarded_proto_outside_cloud_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider({}),
    )

    monkeypatch.delenv("K_SERVICE", raising=False)
    local_client = TestClient(
        app,
        base_url="http://localhost",
        headers={"Origin": "http://localhost", "X-Forwarded-Proto": "https"},
    )
    resp_local = local_client.post("/api/auth/google", json={"id_token": "alice-token"})
    assert resp_local.status_code == 200
    assert "Secure" not in resp_local.headers.get("set-cookie", "")

    monkeypatch.setenv("K_SERVICE", "portfolio-tracker")
    cloud_client = TestClient(
        app,
        base_url="http://localhost",
        headers={"Origin": "https://localhost", "X-Forwarded-Proto": "https"},
    )
    resp_cloud = cloud_client.post("/api/auth/google", json={"id_token": "alice-token"})
    assert resp_cloud.status_code == 200
    assert "Secure" in resp_cloud.headers.get("set-cookie", "")


def test_google_id_token_rejects_missing_or_unauthorized_issuer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))

    def _fake_verify(token: str, request: Any, audience: str | None = None) -> dict[str, Any]:
        _ = (request, audience)
        if token == "missing-iss":
            return {"email": "alice@example.com", "email_verified": True}
        if token == "wrong-iss":
            return {
                "iss": "https://evil.example.com",
                "email": "alice@example.com",
                "email_verified": True,
            }
        raise ValueError("unexpected token")

    monkeypatch.setattr(id_token, "verify_oauth2_token", _fake_verify)
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    resp_missing = client.post("/api/auth/google", json={"id_token": "missing-iss"})
    assert resp_missing.status_code == 401

    resp_wrong = client.post("/api/auth/google", json={"id_token": "wrong-iss"})
    assert resp_wrong.status_code == 401


def test_auth_rate_limiting_ignores_x_forwarded_for_outside_cloud_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Hors Cloud Run (K_SERVICE absent), X-Forwarded-For ne permet pas de contourner la limite."""
    monkeypatch.delenv("K_SERVICE", raising=False)
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        auth_rate_limit_max=2,
        auth_rate_limit_window_seconds=60.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    for ip in ("1.1.1.1", "2.2.2.2"):
        resp = client.post(
            "/api/auth/google",
            json={"id_token": "alice-token"},
            headers={"X-Forwarded-For": ip},
        )
        assert resp.status_code == 200

    blocked = client.post(
        "/api/auth/google",
        json={"id_token": "alice-token"},
        headers={"X-Forwarded-For": "3.3.3.3"},
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_api_input_bounds_return_422(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Vérifie les bornes Pydantic sur les endpoints d'inscription, profil, alertes et conseil."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {
            "alice-token": {"email": "alice@example.com", "email_verified": True},
            "bob-token": {"email": "bob@example.com", "email_verified": True},
        },
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider({}),
        alert_inbox_store=InMemoryAlertInboxStore(),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    # Inscription : bornes base_currency (>10) et invite_code (>128)
    assert (
        client.post(
            "/api/auth/register",
            json={
                "id_token": "bob-token",
                "name": "Bob",
                "strategy": "Croissance",
                "base_currency": "ABCDEFGHIJK",
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/auth/register",
            json={
                "id_token": "bob-token",
                "name": "Bob",
                "strategy": "Croissance",
                "invite_code": "x" * 129,
            },
        ).status_code
        == 422
    )

    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Profil / alertes / conseil / ack
    assert client.patch("/api/profile", json={"base_currency": "ABCDEFGHIJK"}).status_code == 422
    assert client.patch("/api/profile/alerts", json={"score_drop_threshold": 101}).status_code == 422
    assert client.post("/api/advise", json={"budget_amount": 1_000_000_001}).status_code == 422
    assert (
        client.post("/api/alerts/ack", json={"alert_ids": [f"a{i}" for i in range(101)]}).status_code
        == 422
    )


def test_eval_symbol_respects_ai_cooldown_and_search_rate_limit_without_calling_yfinance(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pendant le cooldown IA ou au-delà du rate-limit recherche, yfinance n'est pas appelé."""
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    market_data = _FakeMarketDataProvider(
        {
            "NVDA": StockData(symbol="NVDA", name="NVIDIA Corp", price=120.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft Corp", price=420.0, currency="USD"),
            "AAPL": StockData(symbol="AAPL", name="Apple Inc", price=220.0, currency="USD"),
        }
    )
    evaluator = _FakeEvaluator()
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=market_data,
        evaluator=evaluator,
        ai_cooldown_seconds=60.0,
        search_rate_limit_max=1,
        search_rate_limit_window_seconds=60.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # 1er appel sur symbole non caché : OK, 1 appel yfinance et 1 appel IA
    resp_ok = client.post("/api/eval/NVDA")
    assert resp_ok.status_code == 200
    assert market_data.calls == [("NVDA", False)]
    assert evaluator.calls == ["NVDA"]

    # 2e appel pendant le cooldown IA : 429 sans nouvel appel yfinance
    resp_cooldown = client.post("/api/eval/MSFT")
    assert resp_cooldown.status_code == 429
    assert market_data.calls == [("NVDA", False)]

    # Sans cooldown IA, le rate-limit de recherche bloque avant yfinance
    app_rate = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=market_data,
        evaluator=evaluator,
        ai_cooldown_seconds=0.0,
        search_rate_limit_max=1,
        search_rate_limit_window_seconds=60.0,
    )
    market_data.calls.clear()
    evaluator.calls.clear()
    client_rate = TestClient(app_rate, headers={"Origin": "http://testserver"})
    assert client_rate.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    assert client_rate.post("/api/eval/AAPL").status_code == 200
    assert market_data.calls == [("AAPL", False)]
    resp_rate = client_rate.post("/api/eval/MSFT")
    assert resp_rate.status_code == 429
    assert market_data.calls == [("AAPL", False)]


def test_api_portfolio_uses_list_entries_when_available(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """GET /api/portfolio effectue une lecture groupée via list_entries() sans boucle get_entry()."""
    alice = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0, avg_cost=150.0),
            PortfolioPosition(symbol="MSFT", shares=1.0, avg_cost=300.0),
        ]
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )

    class _SpyCatalogStore(JsonCatalogStore):
        def __init__(self, directory: Path) -> None:
            super().__init__(directory=directory)
            self.list_entries_calls = 0
            self.get_entry_calls = 0

        def list_entries(self) -> list[CatalogEntry]:
            self.list_entries_calls += 1
            entries: list[CatalogEntry] = []
            for symbol in sorted(self.list_symbols()):
                entry = super().get_entry(symbol)
                if entry is not None:
                    entries.append(entry)
            return entries

        def get_entry(self, symbol: str) -> CatalogEntry | None:
            self.get_entry_calls += 1
            return super().get_entry(symbol)

    catalog_store = _SpyCatalogStore(directory=tmp_path / "catalog")
    for sym, price in (("AAPL", 200.0), ("MSFT", 400.0)):
        catalog_store.save_entry(
            CatalogEntry(
                symbol=sym,
                stock=StockData(symbol=sym, name=f"{sym} Corp", price=price, currency="USD"),
                updated_at=datetime.now(UTC),
            )
        )

    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.get("/api/portfolio")
    assert resp.status_code == 200
    assert catalog_store.list_entries_calls == 1
    assert catalog_store.get_entry_calls == 0


def test_api_portfolio_prefers_targeted_get_entries_over_list_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0, avg_cost=150.0),
            PortfolioPosition(symbol="MSFT", shares=1.0, avg_cost=300.0),
        ]
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )

    class _TargetedCatalogStore(JsonCatalogStore):
        def __init__(self, directory: Path) -> None:
            super().__init__(directory=directory)
            self.get_entries_calls: list[list[str]] = []
            self.list_entries_calls = 0

        def get_entries(self, symbols: Sequence[str]) -> dict[str, CatalogEntry]:
            requested = [sym.strip().upper() for sym in symbols]
            self.get_entries_calls.append(requested)
            out: dict[str, CatalogEntry] = {}
            for sym in requested:
                entry = super().get_entry(sym)
                if entry is not None:
                    out[sym] = entry
            return out

        def list_entries(self) -> list[CatalogEntry]:
            self.list_entries_calls += 1
            return []

    catalog_store = _TargetedCatalogStore(directory=tmp_path / "catalog")
    for sym, price in (("AAPL", 200.0), ("MSFT", 400.0), ("NVDA", 130.0)):
        catalog_store.save_entry(
            CatalogEntry(
                symbol=sym,
                stock=StockData(symbol=sym, name=f"{sym} Corp", price=price, currency="USD"),
                updated_at=datetime.now(UTC),
            )
        )

    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.get("/api/portfolio")
    assert resp.status_code == 200
    assert catalog_store.get_entries_calls == [["AAPL", "MSFT"]]
    assert catalog_store.list_entries_calls == 0


def test_api_positions_buy_and_sell_reject_quantity_above_max(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """POST /api/positions/buy et /sell rejettent (422) toute quantité > MAX_POSITION_SHARES."""
    alice = _make_profile(positions=[PortfolioPosition(symbol="AAPL", shares=10.0, avg_cost=150.0)])
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    too_large = MAX_POSITION_SHARES + 1.0
    assert client.post("/api/positions/buy", json={"symbol": "AAPL", "quantity": too_large}).status_code == 422
    assert client.post("/api/positions/sell", json={"symbol": "AAPL", "quantity": too_large}).status_code == 422
    # Le cumul (10 + MAX_POSITION_SHARES) dépasse MAX_POSITION_SHARES -> HTTP 400 (pas 500).
    overflow_resp = client.post("/api/positions/buy", json={"symbol": "AAPL", "quantity": MAX_POSITION_SHARES})
    assert overflow_resp.status_code == 400
    assert store.save_calls == 0


def test_api_positions_buy_and_watch_enforce_max_portfolio_positions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Au plafond MAX_PORTFOLIO_POSITIONS, les nouveaux symboles sont rejetés (400) mais un renforcement reste permis."""
    full_positions = [PortfolioPosition(symbol=f"S{i}", shares=1.0) for i in range(MAX_PORTFOLIO_POSITIONS)]
    alice = _make_profile(positions=full_positions)
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    buy_new = client.post("/api/positions/buy", json={"symbol": "NEWCO", "quantity": 1.0})
    assert buy_new.status_code == 400
    assert str(MAX_PORTFOLIO_POSITIONS) in buy_new.json()["detail"]

    watch_new = client.post("/api/positions/watch", json={"symbol": "NEWCO"})
    assert watch_new.status_code == 400
    assert str(MAX_PORTFOLIO_POSITIONS) in watch_new.json()["detail"]

    # Un achat sur un symbole déjà présent ne crée pas de nouvelle ligne et reste autorisé
    buy_existing = client.post("/api/positions/buy", json={"symbol": "S0", "quantity": 2.0})
    assert buy_existing.status_code == 200
    assert buy_existing.json()["position"]["shares"] == 3.0


def test_api_search_stock_respects_max_catalog_entries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Au plafond PORTFOLIO_MAX_CATALOG_ENTRIES, un nouveau symbole est retourné sans persistance mais un existant est mis à jour."""
    monkeypatch.setenv(MAX_CATALOG_ENTRIES_ENV_VAR, "2")
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )

    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    old_ts = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    for sym, price in (("AAPL", 150.0), ("MSFT", 300.0)):
        catalog_store.save_entry(
            CatalogEntry(
                symbol=sym,
                stock=StockData(symbol=sym, name=f"{sym} Corp", price=price, currency="USD"),
                updated_at=old_ts,
                market_updated_at=old_ts,
            )
        )

    market_data = _FakeMarketDataProvider(
        {
            "NVDA": StockData(symbol="NVDA", name="NVIDIA Corp", price=125.0, currency="USD"),
            "AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=210.0, currency="USD"),
        }
    )
    quota_store = InMemoryMonthlyQuotaStore()
    quota_store.try_claim_symbols(
        alice.id,
        current_month_utc(datetime.now(UTC)),
        ["MSFT"],
        limit=10,
        now=datetime.now(UTC),
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        monthly_quota_store=quota_store,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Nouveau symbole au plafond : retourné en 200 mais non persisté dans le catalogue
    resp_new = client.post("/api/stocks/NVDA/search")
    assert resp_new.status_code == 200
    assert resp_new.json()["stock"]["symbol"] == "NVDA"
    assert resp_new.json()["stock"]["price"] == 125.0
    assert catalog_store.get_entry("NVDA") is None
    assert set(catalog_store.list_symbols()) == {"AAPL", "MSFT"}

    # Symbole déjà présent au plafond : mis à jour dans le catalogue
    resp_existing = client.post("/api/stocks/AAPL/search")
    assert resp_existing.status_code == 200
    assert resp_existing.json()["stock"]["price"] == 210.0
    refreshed = catalog_store.get_entry("AAPL")
    assert refreshed is not None
    assert refreshed.stock.price == 210.0


def test_resolve_max_catalog_entries_default_valid_and_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Vérifie le défaut, une valeur env valide et le rejet de 0, -1 et 'abc'."""
    monkeypatch.delenv(MAX_CATALOG_ENTRIES_ENV_VAR, raising=False)
    assert resolve_max_catalog_entries() == MAX_CATALOG_ENTRIES

    monkeypatch.setenv(MAX_CATALOG_ENTRIES_ENV_VAR, "42")
    assert resolve_max_catalog_entries() == 42

    for bad_value in ("0", "-1", "abc"):
        monkeypatch.setenv(MAX_CATALOG_ENTRIES_ENV_VAR, bad_value)
        with pytest.raises(ValueError):
            resolve_max_catalog_entries()


def test_api_positions_buy_and_watch_fetch_market_and_initial_gemini_when_missing_or_stale(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    fresh_ts = now - timedelta(minutes=5)
    stale_ts = now - timedelta(minutes=45)
    old_eval_ts = now - timedelta(days=2)

    catalog_store = JsonCatalogStore(tmp_path / "catalog-pos-refresh")
    # NVDA : données marché obsolètes (>= 30 min) mais évaluation déjà présente -> yfinance oui, Gemini non.
    catalog_store.save_entry(
        CatalogEntry(
            symbol="NVDA",
            stock=StockData(symbol="NVDA", name="NVIDIA", price=100.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="NVDA",
                verdict="ACHAT",
                score=79,
                comment="Déjà évalué.",
                summary="Synthèse NVDA.",
                strengths=["Leader GPU"],
                risks=["Valorisation"],
                model="gemini-existing",
            ),
            updated_at=stale_ts,
            market_updated_at=stale_ts,
            evaluation_updated_at=old_eval_ts,
        )
    )
    # AAPL : données marché fraîches (< 30 min) et évaluation présente -> ni yfinance ni Gemini.
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", price=195.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=72,
                comment="Déjà évalué.",
                summary="Synthèse AAPL.",
                strengths=["Marges"],
                risks=["Régulation"],
                model="gemini-existing",
            ),
            updated_at=fresh_ts,
            market_updated_at=fresh_ts,
            evaluation_updated_at=old_eval_ts,
        )
    )
    # META : données marché fraîches (< 30 min) mais sans évaluation -> yfinance non, Gemini oui.
    catalog_store.save_entry(
        CatalogEntry(
            symbol="META",
            stock=StockData(symbol="META", name="Meta", price=500.0, currency="USD"),
            evaluation=None,
            updated_at=fresh_ts,
            market_updated_at=fresh_ts,
            evaluation_updated_at=None,
        )
    )

    alice = _make_profile(profile_id="alice", email="alice@example.com", positions=[])
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    market_data = _FakeMarketDataProvider(
        {
            "ASML.AS": StockData(symbol="ASML.AS", name="ASML", price=700.0, currency="EUR"),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=125.0, currency="USD"),
            "AAPL": StockData(symbol="AAPL", name="Apple", price=210.0, currency="USD"),
            "META": StockData(symbol="META", name="Meta", price=520.0, currency="USD"),
        }
    )
    evaluator = _FakeEvaluator()
    usage_store = InMemoryApiUsageStore()
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        api_usage_store=usage_store,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # 1. Achat d'un titre absent du catalogue -> yfinance + Gemini initial.
    buy_asml = client.post("/api/positions/buy", json={"symbol": "ASML.AS", "quantity": 1})
    assert buy_asml.status_code == 200
    body_asml = buy_asml.json()
    assert body_asml["market_refresh_queued"] is True
    assert body_asml["evaluation_queued"] is True
    assert "market_warning" not in body_asml
    assert "evaluation_warning" not in body_asml
    assert market_data.calls == [("ASML.AS", True)]
    assert evaluator.calls == ["ASML.AS"]
    asml_entry = catalog_store.get_entry("ASML.AS")
    assert asml_entry is not None
    assert asml_entry.stock.price == 700.0
    assert asml_entry.evaluation is not None and asml_entry.evaluation.score == 84
    assert asml_entry.market_updated_at is not None
    assert asml_entry.evaluation_updated_at is not None

    # 2. Watchlist d'un titre obsolète mais déjà évalué -> yfinance oui, Gemini non.
    market_data.calls.clear()
    evaluator.calls.clear()
    watch_nvda = client.post("/api/positions/watch", json={"symbol": "NVDA"})
    assert watch_nvda.status_code == 200
    body_nvda = watch_nvda.json()
    assert body_nvda["market_refresh_queued"] is True
    assert body_nvda["evaluation_queued"] is False
    assert "market_warning" not in body_nvda
    assert "evaluation_warning" not in body_nvda
    assert market_data.calls == [("NVDA", True)]
    assert evaluator.calls == []
    nvda_entry = catalog_store.get_entry("NVDA")
    assert nvda_entry is not None
    assert nvda_entry.stock.price == 125.0
    assert nvda_entry.market_updated_at is not None and nvda_entry.market_updated_at > stale_ts
    assert nvda_entry.evaluation is not None and nvda_entry.evaluation.score == 79
    assert nvda_entry.evaluation_updated_at == old_eval_ts

    # 3. Watchlist d'un titre frais et déjà évalué -> 0 appel yfinance et 0 appel Gemini.
    market_data.calls.clear()
    evaluator.calls.clear()
    watch_aapl = client.post("/api/positions/watch", json={"symbol": "AAPL"})
    assert watch_aapl.status_code == 200
    body_aapl = watch_aapl.json()
    assert body_aapl["market_refresh_queued"] is False
    assert body_aapl["evaluation_queued"] is False
    assert market_data.calls == []
    assert evaluator.calls == []

    # 4. Achat d'un titre frais mais sans évaluation -> 0 appel yfinance, Gemini initial appelé.
    market_data.calls.clear()
    evaluator.calls.clear()
    buy_meta = client.post("/api/positions/buy", json={"symbol": "META", "quantity": 1})
    assert buy_meta.status_code == 200
    body_meta = buy_meta.json()
    assert body_meta["market_refresh_queued"] is False
    assert body_meta["evaluation_queued"] is True
    assert market_data.calls == []
    assert evaluator.calls == ["META"]
    meta_entry = catalog_store.get_entry("META")
    assert meta_entry is not None
    assert meta_entry.stock.price == 500.0
    assert meta_entry.market_updated_at == fresh_ts
    assert meta_entry.evaluation is not None and meta_entry.evaluation.score == 84

    gemini_add_logs = [
        log
        for log in usage_store.logs
        if log.provider == "gemini" and log.operation == "position_add"
    ]
    assert [log.symbols for log in gemini_add_logs] == [["ASML.AS"], ["META"]]


def test_api_positions_buy_and_watch_are_best_effort_on_yfinance_and_gemini_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    secret_yf = "YF_SECRET_ADD_123"
    secret_ai = "AIza_SECRET_ADD_456"

    class _FailingMarketProvider:
        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            _ = force_refresh
            if symbol == "FAILYF":
                raise MarketDataError(f"Erreur yfinance {secret_yf}")
            return StockData(symbol=symbol, name=f"{symbol} Corp", price=150.0, currency="USD")

    class _FailingGeminiEvaluator:
        def evaluate(self, stock: StockData) -> StockEvaluation:
            raise EvaluationError(f"Erreur Gemini sur {stock.symbol} ({secret_ai})")

    alice = _make_profile(profile_id="alice", email="alice@example.com", positions=[])
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(tmp_path / "catalog-best-effort")
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_FailingMarketProvider(),
        evaluator=_FailingGeminiEvaluator(),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Échec yfinance sur buy en arrière-plan -> HTTP 200, position enregistrée, sans fuite de secret.
    buy_resp = client.post("/api/positions/buy", json={"symbol": "FAILYF", "quantity": 2})
    assert buy_resp.status_code == 200
    assert secret_yf not in buy_resp.text
    buy_body = buy_resp.json()
    assert buy_body["position"]["symbol"] == "FAILYF"
    assert buy_body["market_refresh_queued"] is True
    assert buy_body["evaluation_queued"] is True
    assert catalog_store.get_entry("FAILYF") is None

    # Succès yfinance + échec Gemini sur watch en arrière-plan -> HTTP 200, watchlist enregistrée, marché persisté.
    watch_resp = client.post("/api/positions/watch", json={"symbol": "FAILAI"})
    assert watch_resp.status_code == 200
    assert secret_ai not in watch_resp.text
    watch_body = watch_resp.json()
    assert watch_body["position"]["symbol"] == "FAILAI"
    assert watch_body["market_refresh_queued"] is True
    assert watch_body["evaluation_queued"] is True

    saved = catalog_store.get_entry("FAILAI")
    assert saved is not None
    assert saved.stock.price == 150.0
    assert saved.evaluation is None


def test_api_positions_watch_enforces_initial_eval_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("PWA_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("PORTFOLIO_POSITION_EVAL_RATE_LIMIT_MAX", "1")
    monkeypatch.setenv("PORTFOLIO_POSITION_EVAL_RATE_LIMIT_WINDOW_SECONDS", "3600")

    market_data = _FakeMarketDataProvider(
        {
            "FIRST": StockData(symbol="FIRST", name="First", price=100.0, currency="USD"),
            "SECOND": StockData(symbol="SECOND", name="Second", price=100.0, currency="USD"),
        }
    )

    class _CountingEvaluator:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def evaluate(self, stock: StockData) -> StockEvaluation:
            self.calls.append(stock.symbol)
            return StockEvaluation(
                symbol=stock.symbol,
                verdict="ACHAT",
                score=80,
                comment="OK",
                summary="Synthèse",
                strengths=["Forces"],
                risks=["Risques"],
                model="gemini-test",
            )

    alice = _make_profile(profile_id="alice", email="alice@example.com", positions=[])
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(tmp_path / "catalog-rate-limit")
    evaluator = _CountingEvaluator()
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    first = client.post("/api/positions/watch", json={"symbol": "FIRST"})
    assert first.status_code == 200
    assert first.json()["evaluation_queued"] is True
    assert evaluator.calls == ["FIRST"]

    second = client.post("/api/positions/watch", json={"symbol": "SECOND"})
    assert second.status_code == 200
    assert second.json()["evaluation_queued"] is False
    assert evaluator.calls == ["FIRST"]


def test_api_positions_watch_enforces_market_refresh_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("PWA_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("PORTFOLIO_SEARCH_RATE_LIMIT_MAX", "1")
    monkeypatch.setenv("PORTFOLIO_SEARCH_RATE_LIMIT_WINDOW_SECONDS", "3600")
    monkeypatch.setenv("PORTFOLIO_POSITION_EVAL_RATE_LIMIT_MAX", "0")

    class _NoopEvaluator:
        def evaluate(self, stock: StockData) -> StockEvaluation:
            raise AssertionError(f"Ne doit pas évaluer {stock.symbol}")

    market_data = _FakeMarketDataProvider(
        {
            "FIRST": StockData(symbol="FIRST", name="First", price=100.0, currency="USD"),
            "SECOND": StockData(symbol="SECOND", name="Second", price=100.0, currency="USD"),
        }
    )

    alice = _make_profile(profile_id="alice", email="alice@example.com", positions=[])
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(tmp_path / "catalog-market-rate-limit")
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=_NoopEvaluator(),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    first = client.post("/api/positions/watch", json={"symbol": "FIRST"})
    assert first.status_code == 200
    assert first.json()["market_refresh_queued"] is True
    assert market_data.calls == [("FIRST", True)]

    second = client.post("/api/positions/watch", json={"symbol": "SECOND"})
    assert second.status_code == 200
    assert second.json()["market_refresh_queued"] is False
    assert market_data.calls == [("FIRST", True)]


def test_api_search_stock_respects_30min_market_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    fresh_ts = now - timedelta(minutes=10)
    stale_ts = now - timedelta(minutes=35)
    old_eval_ts = now - timedelta(days=1)

    catalog_store = JsonCatalogStore(tmp_path / "catalog-search-cd")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", price=195.0, currency="USD"),
            evaluation=None,
            updated_at=fresh_ts,
            market_updated_at=fresh_ts,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="MSFT",
            stock=StockData(symbol="MSFT", name="Microsoft", price=380.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="MSFT",
                verdict="ACHAT",
                score=81,
                comment="Solide.",
                summary="Synthèse MSFT.",
                strengths=["Cloud"],
                risks=["Concurrence"],
                model="gemini-existing",
            ),
            updated_at=stale_ts,
            market_updated_at=stale_ts,
            evaluation_updated_at=old_eval_ts,
        )
    )

    alice = _make_profile(profile_id="alice", email="alice@example.com", positions=[])
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=222.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
        }
    )
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    quota_store = InMemoryMonthlyQuotaStore()
    quota_store.try_claim_symbols(
        alice.id,
        current_month_utc(datetime.now(UTC)),
        ["MSFT"],
        limit=10,
        now=datetime.now(UTC),
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        monthly_quota_store=quota_store,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Entrée fraîche (< 30 min) -> aucun appel yfinance, prix caché renvoyé.
    resp_fresh = client.post("/api/stocks/AAPL/search")
    assert resp_fresh.status_code == 200
    body_fresh = resp_fresh.json()
    assert body_fresh["market_refreshed"] is False
    assert body_fresh["stock"]["price"] == 195.0
    assert market_data.calls == []

    # Entrée obsolète (>= 30 min) -> yfinance appelé, évaluation préservée.
    resp_stale = client.post("/api/stocks/MSFT/search")
    assert resp_stale.status_code == 200
    body_stale = resp_stale.json()
    assert body_stale["market_refreshed"] is True
    assert body_stale["stock"]["price"] == 400.0
    assert body_stale["evaluation"]["score"] == 81
    assert market_data.calls == [("MSFT", True)]

    msft_entry = catalog_store.get_entry("MSFT")
    assert msft_entry is not None
    assert msft_entry.stock.price == 400.0
    assert msft_entry.market_updated_at is not None and msft_entry.market_updated_at > stale_ts
    assert msft_entry.evaluation_updated_at == old_eval_ts


def test_api_search_stock_defer_refresh_returns_cached_and_queues_background_refresh(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    fresh_ts = now - timedelta(minutes=5)
    stale_ts = now - timedelta(minutes=45)

    catalog_store = JsonCatalogStore(tmp_path / "catalog-search-defer")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", price=195.0, currency="USD"),
            evaluation=None,
            updated_at=fresh_ts,
            market_updated_at=fresh_ts,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="MSFT",
            stock=StockData(symbol="MSFT", name="Microsoft", price=380.0, currency="USD"),
            evaluation=None,
            updated_at=stale_ts,
            market_updated_at=stale_ts,
        )
    )

    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=205.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
        }
    )
    alice = _make_profile(profile_id="alice", email="alice@example.com", positions=[])
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Entrée fraîche : réponse immédiate, aucun appel yfinance ni tâche de fond.
    resp_fresh = client.post("/api/stocks/AAPL/search?defer_refresh=true")
    assert resp_fresh.status_code == 200
    body_fresh = resp_fresh.json()
    assert body_fresh["stock"]["price"] == 195.0
    assert body_fresh["market_refreshed"] is False
    assert body_fresh["market_refresh_queued"] is False
    assert market_data.calls == []

    # Entrée obsolète : renvoie immédiatement le cours en cache et rafraîchit en tâche de fond.
    resp_stale = client.post("/api/stocks/MSFT/search?defer_refresh=true")
    assert resp_stale.status_code == 200
    body_stale = resp_stale.json()
    assert body_stale["stock"]["price"] == 380.0
    assert body_stale["market_refreshed"] is False
    assert body_stale["market_refresh_queued"] is True
    assert market_data.calls == [("MSFT", True)]
    msft_after = catalog_store.get_entry("MSFT")
    assert msft_after is not None
    assert msft_after.stock.price == 400.0


def test_monthly_quota_blocks_search_eval_leak_and_watch_gemini_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile(
        profile_id="alice",
        email="alice@example.com",
        positions=[],
    ).model_copy(update={"monthly_ai_quota_limit": 0})
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(tmp_path / "catalog-quota-block")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=85,
                comment="Solide.",
                summary="Synthèse AAPL.",
                strengths=["Marges"],
                risks=["Valorisation"],
                model="gemini-existing",
            ),
            updated_at=datetime.now(UTC),
            market_updated_at=datetime.now(UTC),
            evaluation_updated_at=datetime.now(UTC),
        )
    )
    market_data = _FakeMarketDataProvider(
        {"NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0, currency="USD")}
    )
    evaluator = _FakeEvaluator()
    quota_store = InMemoryMonthlyQuotaStore()
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_quota_store=quota_store,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp_search = client.post("/api/stocks/AAPL/search")
    assert resp_search.status_code == 200
    assert resp_search.json()["evaluation"] is None
    assert resp_search.json()["evaluation_updated_at"] is None

    resp_watch = client.post("/api/positions/watch", json={"symbol": "NVDA"})
    assert resp_watch.status_code == 200
    assert resp_watch.json()["evaluation_queued"] is False
    assert evaluator.calls == []


def test_api_portfolio_does_not_claim_quota_for_unevaluated_symbols(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile(
        profile_id="alice",
        email="alice@example.com",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="NOEVAL", shares=10.0),
        ],
    ).model_copy(update={"monthly_ai_quota_limit": 1})
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    catalog_store = JsonCatalogStore(tmp_path / "catalog-portfolio-claim")
    now = datetime.now(UTC)
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", price=100.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=82,
                comment="Solide.",
                summary="Synthèse AAPL.",
                strengths=["Marges"],
                risks=["Valorisation"],
                model="gemini-existing",
            ),
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="NOEVAL",
            stock=StockData(symbol="NOEVAL", name="NoEval Corp", price=50.0, currency="USD"),
            evaluation=None,
            updated_at=now,
            market_updated_at=now,
        )
    )
    quota_store = InMemoryMonthlyQuotaStore()
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_FakeMarketDataProvider({}),
        monthly_quota_store=quota_store,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.get("/api/portfolio")
    assert resp.status_code == 200
    assert client.get("/api/quota").json()["symbols"] == ["AAPL"]


def test_api_suggest_and_advise_blocked_until_portfolio_evaluated(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """POST /api/suggest et /api/advise renvoient 409 tant qu'une position détenue n'est pas évaluée."""
    alice = _make_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0, avg_cost=180.0),
            PortfolioPosition(symbol="MSFT", shares=1.0, avg_cost=390.0),
        ],
        cash=0.0,
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime.now(UTC)
    # AAPL est évaluée, MSFT est uniquement en marché (evaluation=None).
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=75,
                comment="Thèse AAPL.",
                summary="Synthèse AAPL.",
                strengths=["Solide"],
                risks=["Valorisation"],
                model="gemini-test",
            ),
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="MSFT",
            stock=StockData(symbol="MSFT", name="Microsoft Corp.", price=400.0, currency="USD"),
            evaluation=None,
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=None,
        )
    )

    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=_FakeMarketDataProvider({}),
        suggester=suggester,
        advisor=advisor,
        ai_cooldown_seconds=60.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Bloqué en 409 sans appeler Gemini ni consommer le cooldown IA.
    resp_suggest_blocked = client.post("/api/suggest")
    assert resp_suggest_blocked.status_code == 409
    assert "MSFT" in resp_suggest_blocked.json()["detail"]

    resp_advise_blocked = client.post("/api/advise")
    assert resp_advise_blocked.status_code == 409
    assert "MSFT" in resp_advise_blocked.json()["detail"]

    # Une fois MSFT évaluée, l'appel passe immédiatement (cooldown non consommé par les 409).
    catalog_store.save_entry(
        CatalogEntry(
            symbol="MSFT",
            stock=StockData(symbol="MSFT", name="Microsoft Corp.", price=400.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="MSFT",
                verdict="ACHAT",
                score=80,
                comment="Thèse MSFT.",
                summary="Synthèse MSFT.",
                strengths=["Solide"],
                risks=["Valorisation"],
                model="gemini-test",
            ),
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )
    assert client.post("/api/suggest").status_code == 200


def test_api_advisory_persists_latest_results_and_enforces_in_progress_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from portfolio_tracker.firestore_store import InMemoryAdvisoryStateStore

    now = datetime.now(UTC)
    alice = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
        cash=0.0,
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=82,
                comment="Thèse AAPL.",
                summary="Synthèse AAPL.",
                strengths=["Marges"],
                risks=["Cycle"],
                model="gemini-test",
            ),
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )
    advisory_store = InMemoryAdvisoryStateStore()
    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        advisory_state_store=advisory_store,
        market_data=_FakeMarketDataProvider({}),
        suggester=suggester,
        advisor=advisor,
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.get("/api/advisory").status_code == 401
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # État initial vide.
    initial = client.get("/api/advisory")
    assert initial.status_code == 200
    assert initial.json()["suggestions"] is None
    assert initial.json()["advice"] is None
    assert initial.json()["suggest_in_progress"] is False
    assert initial.json()["advise_in_progress"] is False

    # Un appel POST /api/suggest et POST /api/advise sauvegarde le résultat dans le store.
    assert client.post("/api/suggest").status_code == 200
    assert client.post("/api/advise").status_code == 200
    synced = client.get("/api/advisory")
    assert synced.status_code == 200
    body = synced.json()
    assert body["suggestions"] is not None
    assert body["suggestions_updated_at"] is not None
    assert body["advice"] is not None
    assert body["advice_updated_at"] is not None
    assert body["suggest_in_progress"] is False
    assert body["advise_in_progress"] is False

    # Verrou actif depuis un autre appareil -> HTTP 409 Conflict + flag in_progress à True.
    assert advisory_store.try_acquire_lock("alice", "suggest", now=datetime.now(UTC)) is True
    assert advisory_store.try_acquire_lock("alice", "advise", now=datetime.now(UTC)) is True
    assert client.get("/api/advisory").json()["suggest_in_progress"] is True
    assert client.get("/api/advisory").json()["advise_in_progress"] is True

    resp_s = client.post("/api/suggest")
    assert resp_s.status_code == 409
    assert "en cours" in resp_s.json()["detail"].lower()

    resp_a = client.post("/api/advise")
    assert resp_a.status_code == 409
    assert "en cours" in resp_a.json()["detail"].lower()

    # Libération du verrou -> nouvel appel autorisé.
    advisory_store.release_lock("alice", "suggest")
    assert client.post("/api/suggest").status_code == 200


def test_api_advisory_releases_lock_when_gemini_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from portfolio_tracker.firestore_store import InMemoryAdvisoryStateStore

    now = datetime.now(UTC)
    alice = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
        cash=0.0,
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=82,
                comment="Thèse AAPL.",
                summary="Synthèse AAPL.",
                strengths=["Marges"],
                risks=["Cycle"],
                model="gemini-test",
            ),
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )

    class _FailingSuggester:
        def suggest_diversification(self, **_kwargs: Any) -> Any:
            raise RuntimeError("Gemini outage")

    advisory_store = InMemoryAdvisoryStateStore()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        advisory_state_store=advisory_store,
        market_data=_FakeMarketDataProvider({}),
        suggester=_FailingSuggester(),
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.post("/api/suggest")
    assert resp.status_code == 502
    assert advisory_store.get_state("alice").suggest_in_progress_since is None
    assert client.get("/api/advisory").json()["suggest_in_progress"] is False


def test_api_advisory_fails_closed_when_lock_acquire_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from portfolio_tracker.firestore_store import InMemoryAdvisoryStateStore

    now = datetime.now(UTC)
    alice = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
        cash=0.0,
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=82,
                comment="Thèse AAPL.",
                summary="Synthèse AAPL.",
                strengths=["Marges"],
                risks=["Cycle"],
                model="gemini-test",
            ),
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )

    class _BrokenLockStore(InMemoryAdvisoryStateStore):
        def try_acquire_lock(self, *_args: Any, **_kwargs: Any) -> bool:
            raise RuntimeError("Firestore unavailable")

    called = False

    class _SpySuggester:
        def suggest_diversification(self, **_kwargs: Any) -> Any:
            nonlocal called
            called = True
            raise AssertionError("Ne doit pas appeler Gemini si le verrou échoue")

    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=catalog_store,
        advisory_state_store=_BrokenLockStore(),
        market_data=_FakeMarketDataProvider({}),
        suggester=_SpySuggester(),
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.post("/api/suggest")
    assert resp.status_code == 503
    assert called is False


def test_verify_session_token_rejects_non_ascii_without_error() -> None:
    from portfolio_tracker._web_security import _verify_session_token

    secret = "a" * 32
    assert _verify_session_token("é.abc", secret) is None
    assert _verify_session_token("abc.é", secret) is None


def test_web_redacts_secrets_in_logged_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from portfolio_tracker.firestore_store import InMemoryAdvisoryStateStore

    secret_key = "AIzaSySecretKey1234567890abcdefghijklmnop"
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )

    class _SecretLeakingAdvisoryStore(InMemoryAdvisoryStateStore):
        def get_state(self, _profile_id: str) -> Any:
            raise FirestoreStoreError(f"Upstream error with key={secret_key}")

    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        advisory_state_store=_SecretLeakingAdvisoryStore(),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    with caplog.at_level("ERROR"):
        resp = client.get("/api/advisory")
    assert resp.status_code == 503
    assert secret_key not in caplog.text
    assert "[REDACTED_KEY]" in caplog.text


def test_api_rejects_oversized_body_and_id_token(
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    oversized_body = b'{"id_token":"' + (b"a" * (260 * 1024)) + b'"}'
    resp_413 = client.post(
        "/api/auth/google",
        content=oversized_body,
        headers={"Content-Type": "application/json"},
    )
    assert resp_413.status_code == 413

    resp_422 = client.post(
        "/api/auth/google",
        json={"id_token": "x" * 9000},
    )
    assert resp_422.status_code == 422


def test_api_alerts_test_creates_unread_alert_and_supports_ack(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    inbox = InMemoryAlertInboxStore()
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        alert_inbox_store=inbox,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    # Non authentifié -> 401.
    assert client.post("/api/alerts/test").status_code == 401

    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200
    resp = client.post("/api/alerts/test")
    assert resp.status_code == 200
    created = resp.json()["alert"]
    assert created["symbol"] == "TEST"
    assert created["kind"] == "REBALANCE"
    assert created["title"] == "Alerte de test"

    listed = client.get("/api/alerts")
    assert listed.status_code == 200
    assert len(listed.json()["alerts"]) == 1
    assert listed.json()["alerts"][0]["id"] == created["id"]

    acked = client.post("/api/alerts/ack", json={"alert_ids": [created["id"]]})
    assert acked.status_code == 200
    assert acked.json() == {"acked": 1, "remaining": 0}


def test_api_push_endpoints_and_test_alert_send_push(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from portfolio_tracker.web_push import InMemoryPushSubscriptionStore

    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    inbox = InMemoryAlertInboxStore()
    push_store = InMemoryPushSubscriptionStore()
    sent_calls: list[dict[str, Any]] = []

    def fake_push_sender(**kwargs: Any) -> None:
        sent_calls.append(kwargs)

    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("VAPID_SUBJECT", raising=False)

    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        alert_inbox_store=inbox,
        push_subscription_store=push_store,
        push_sender=fake_push_sender,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    # Sans clés VAPID : enabled=False mais l'alerte in-app reste créée.
    assert client.get("/api/push/public-key").json() == {"enabled": False, "public_key": None}
    no_vapid_test = client.post("/api/alerts/test")
    assert no_vapid_test.status_code == 200
    assert no_vapid_test.json()["push"] == {"enabled": False, "sent": 0, "removed": 0}

    # Avec clés VAPID configurées : subscribe -> test alert envoie un push -> unsubscribe.
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub-key-123")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv-key-456")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:alice@example.com")

    assert client.get("/api/push/public-key").json() == {
        "enabled": True,
        "public_key": "pub-key-123",
    }

    bad_sub = client.post(
        "/api/push/subscribe",
        json={"endpoint": "http://insecure.example.com/push", "keys": {"p256dh": "k", "auth": "a"}},
    )
    assert bad_sub.status_code == 422

    sub = client.post(
        "/api/push/subscribe",
        json={
            "endpoint": "https://fcm.googleapis.com/fcm/send/device-1",
            "keys": {"p256dh": "p256dh-1", "auth": "auth-1"},
        },
    )
    assert sub.status_code == 200
    assert sub.json()["subscribed"] is True

    test_with_push = client.post("/api/alerts/test")
    assert test_with_push.status_code == 200
    assert test_with_push.json()["push"] == {"enabled": True, "sent": 1, "removed": 0}
    assert len(sent_calls) == 1
    assert sent_calls[0]["subscription_info"]["endpoint"] == "https://fcm.googleapis.com/fcm/send/device-1"

    unsub = client.post(
        "/api/push/unsubscribe",
        json={"endpoint": "https://fcm.googleapis.com/fcm/send/device-1"},
    )
    assert unsub.status_code == 200
    assert unsub.json() == {"removed": True}


def test_api_alerts_test_and_push_subscribe_rate_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from portfolio_tracker.web_push import InMemoryPushSubscriptionStore

    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        alert_inbox_store=InMemoryAlertInboxStore(),
        push_subscription_store=InMemoryPushSubscriptionStore(),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})

    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    for _ in range(5):
        assert client.post("/api/alerts/test").status_code == 200
    rate_limited_test = client.post("/api/alerts/test")
    assert rate_limited_test.status_code == 429
    assert "Retry-After" in rate_limited_test.headers

    valid_sub = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/device-rate-limit",
        "keys": {"p256dh": "p256dh-1", "auth": "auth-1"},
    }
    for _ in range(15):
        assert client.post("/api/push/subscribe", json=valid_sub).status_code == 200
    rate_limited_sub = client.post("/api/push/subscribe", json=valid_sub)
    assert rate_limited_sub.status_code == 429
    assert "Retry-After" in rate_limited_sub.headers


def test_api_portfolio_exposes_health_upcoming_earnings_and_watchlist_52w(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from portfolio_tracker.alerts import JsonAlertStateStore

    now = datetime.now(UTC)
    alice = PortfolioProfile(
        id="alice",
        name="Alice",
        email="alice@example.com",
        strategy="Croissance",
        base_currency="EUR",
        snapshot=PortfolioSnapshot(
            updated_at=now,
            cash=100.0,
            positions=[
                PortfolioPosition(symbol="AAPL", shares=2.0),
                PortfolioPosition(symbol="MSFT", shares=0.0),
            ],
        ),
    )
    catalog = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(
                symbol="AAPL",
                name="Apple Inc.",
                currency="EUR",
                price=100.0,
                earnings_date=now + timedelta(days=3),
            ),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=80,
                comment="Solide.",
                summary="Résumé.",
                strengths=["Marges"],
                risks=["Cycle"],
                model="gemini-test",
            ),
            updated_at=now,
        )
    )
    catalog.save_entry(
        CatalogEntry(
            symbol="MSFT",
            stock=StockData(
                symbol="MSFT",
                name="Microsoft Corp.",
                currency="EUR",
                price=200.0,
                fifty_two_week_low=180.0,
                fifty_two_week_high=300.0,
                earnings_date=now + timedelta(days=12),
            ),
            evaluation=StockEvaluation(
                symbol="MSFT",
                verdict="ACHAT",
                score=75,
                comment="Solide.",
                summary="Résumé.",
                strengths=["Cloud"],
                risks=["Valorisation"],
                model="gemini-test",
            ),
            updated_at=now,
        )
    )
    alert_store = JsonAlertStateStore(directory=tmp_path / "alerts")
    alert_store.save_weekly_digest_state("alice", 76, now=now - timedelta(days=7))

    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[alice])),
        catalog_store=catalog,
        alert_state_store=alert_store,
        market_data=_FakeMarketDataProvider({}),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.get("/api/portfolio")
    assert resp.status_code == 200
    body = resp.json()

    assert body["health"] == {
        "score": 80,
        "weekly_delta": 4,
        "evaluated_weight_pct": 100.0,
        "buy_count": 1,
        "hold_count": 0,
        "sell_count": 0,
    }
    assert len(body["upcoming_earnings"]) == 2
    assert [e["symbol"] for e in body["upcoming_earnings"]] == ["AAPL", "MSFT"]
    assert body["upcoming_earnings"][0]["is_held"] is True
    assert body["upcoming_earnings"][1]["is_held"] is False

    assert len(body["watchlist"]) == 1
    assert body["watchlist"][0]["fifty_two_week_low"] == 180.0
    assert body["watchlist"][0]["fifty_two_week_high"] == 300.0


def test_weekly_digest_job_auth_push_and_state_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from portfolio_tracker.alerts import JsonAlertStateStore
    from portfolio_tracker.contracts import (
        AlertSettings,
        PushSubscriptionKeys,
        PushSubscriptionRecord,
    )
    from portfolio_tracker.web_push import InMemoryPushSubscriptionStore

    now = datetime.now(UTC)
    alice = PortfolioProfile(
        id="alice",
        name="Alice",
        email="alice@example.com",
        strategy="Croissance",
        base_currency="EUR",
        alerts=AlertSettings(weekly_digest_enabled=True),
        snapshot=PortfolioSnapshot(
            updated_at=now,
            cash=0.0,
            positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
        ),
    )
    bob = PortfolioProfile(
        id="bob",
        name="Bob",
        email="bob@example.com",
        strategy="Valeur",
        base_currency="EUR",
        alerts=AlertSettings(weekly_digest_enabled=False),
        snapshot=PortfolioSnapshot(
            updated_at=now,
            cash=0.0,
            positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
        ),
    )
    catalog = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", currency="EUR", price=100.0),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=74,
                comment="OK",
                summary="Résumé",
                strengths=["S"],
                risks=["R"],
                model="gemini-test",
            ),
            updated_at=now,
        )
    )
    alert_store = JsonAlertStateStore(directory=tmp_path / "alerts")
    push_store = InMemoryPushSubscriptionStore()
    push_store.upsert(
        "alice",
        PushSubscriptionRecord(
            id="sub-alice",
            endpoint="https://fcm.googleapis.com/fcm/send/alice-1",
            keys=PushSubscriptionKeys(p256dh="p256dh-a", auth="auth-a"),
        ),
    )
    push_store.upsert(
        "bob",
        PushSubscriptionRecord(
            id="sub-bob",
            endpoint="https://fcm.googleapis.com/fcm/send/bob-1",
            keys=PushSubscriptionKeys(p256dh="p256dh-b", auth="auth-b"),
        ),
    )

    sent_calls: list[dict[str, object]] = []

    def _fake_sender(**kwargs: object) -> None:
        sent_calls.append(kwargs)

    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub-key")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv-key")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:ops@example.com")
    monkeypatch.setenv("CATALOG_REFRESH_OIDC_AUDIENCE", "https://api.example.com")
    monkeypatch.setenv("MONTHLY_JOB_OIDC_EMAIL", "scheduler@example.iam.gserviceaccount.com")

    def _fake_oidc(token: str, audience: str) -> dict[str, object]:
        assert audience == "https://api.example.com"
        if token != "valid-oidc":
            raise ValueError("bad token")
        return {
            "iss": "https://accounts.google.com",
            "email": "scheduler@example.iam.gserviceaccount.com",
            "email_verified": True,
        }

    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[alice, bob])),
        catalog_store=catalog,
        alert_state_store=alert_store,
        push_subscription_store=push_store,
        push_sender=_fake_sender,
        oidc_verifier=_fake_oidc,
    )
    client = TestClient(app)

    # Sans OIDC -> 403
    assert client.post("/jobs/weekly-digest").status_code == 403

    # Premier envoi calme : toujours envoyé à Alice, ignoré pour Bob
    resp1 = client.post(
        "/jobs/weekly-digest",
        headers={"Authorization": "Bearer valid-oidc"},
    )
    assert resp1.status_code == 200
    assert resp1.json() == {
        "status": "ok",
        "profiles_checked": 2,
        "profiles_sent": 1,
        "push_sent": 1,
        "push_removed": 0,
        "skipped_disabled": 1,
        "skipped_no_subscription": 0,
    }
    assert len(sent_calls) == 1
    payload1 = json.loads(str(sent_calls[0]["data"]))
    assert payload1["title"] == "Bilan hebdo · Santé 74/100"
    assert payload1["body"] == "Tout est calme cette semaine."
    assert payload1["url"] == "/"
    assert "quota" not in payload1["body"].lower()
    assert alert_store.get_weekly_digest_state("alice")[0] == 74
    assert alert_store.get_weekly_digest_state("bob") == (None, None)

    # Deuxième envoi après baisse du score à 70 -> delta -4
    catalog.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", currency="EUR", price=100.0),
            evaluation=StockEvaluation(
                symbol="AAPL",
                verdict="ACHAT",
                score=70,
                comment="OK",
                summary="Résumé",
                strengths=["S"],
                risks=["R"],
                model="gemini-test",
            ),
            updated_at=now,
        )
    )
    resp2 = client.post(
        "/jobs/weekly-digest",
        headers={"Authorization": "Bearer valid-oidc"},
    )
    assert resp2.status_code == 200
    payload2 = json.loads(str(sent_calls[1]["data"]))
    assert payload2["title"] == "Bilan hebdo · Santé 70/100 (-4)"
    assert alert_store.get_weekly_digest_state("alice")[0] == 70


def test_api_profile_alerts_patch_weekly_digest_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[alice]))
    _mock_google_id_token(
        monkeypatch,
        {"alice-token": {"email": "alice@example.com", "email_verified": True}},
    )
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp = client.patch("/api/profile/alerts", json={"weekly_digest_enabled": False})
    assert resp.status_code == 200
    assert resp.json()["weekly_digest_enabled"] is False





