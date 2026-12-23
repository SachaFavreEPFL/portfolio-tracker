from __future__ import annotations

import json
import logging
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from portfolio_tracker.alerts import JsonAlertStateStore
from portfolio_tracker.catalog_store import CATALOG_DIR_ENV_VAR, JsonCatalogStore
from portfolio_tracker.contracts import (
    CatalogEntry,
    EvaluationBaseline,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
    StockData,
    StockEvaluation,
)
from portfolio_tracker.evaluator import EvaluationError
from portfolio_tracker.firestore_store import InMemoryAlertInboxStore, InMemoryApiUsageStore
from portfolio_tracker.market_data import (
    MarketDataError,
    StockNotFoundError,
    YFinanceMarketDataProvider,
)
from portfolio_tracker.web import (
    _GOOGLE_OIDC_REQUEST,
    AI_COOLDOWN_SECONDS_ENV_VAR,
    CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT,
    CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT_ENV_VAR,
    CATALOG_GEMINI_ETF_MAX_AGE_DAYS,
    CATALOG_GEMINI_ETF_MAX_AGE_DAYS_ENV_VAR,
    CATALOG_GEMINI_FORWARD_PE_DELTA_PCT,
    CATALOG_GEMINI_FORWARD_PE_DELTA_PCT_ENV_VAR,
    CATALOG_GEMINI_GROWTH_DELTA_PTS,
    CATALOG_GEMINI_GROWTH_DELTA_PTS_ENV_VAR,
    CATALOG_GEMINI_MAX_AGE_DAYS,
    CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR,
    CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS,
    CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS_ENV_VAR,
    CATALOG_GEMINI_PRICE_DELTA_PCT,
    CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR,
    CATALOG_REFRESH_IN_PROGRESS_MESSAGE,
    CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR,
    CLOUD_RUN_SERVICE_ENV_VAR,
    DEFAULT_AI_COOLDOWN_SECONDS,
    DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS,
    ENABLE_DOCS_ENV_VAR,
    LOG_LEVEL_ENV_VAR,
    MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR,
    MONTHLY_DEPENDENCIES_ERROR_MESSAGE,
    MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR,
    MONTHLY_JOB_OIDC_EMAIL_ENV_VAR,
    MONTHLY_JOB_SECRET_ENV_VAR,
    MONTHLY_JOB_SECRET_HEADER,
    MONTHLY_RUN_IN_PROGRESS_MESSAGE,
    OIDC_CERTS_MAX_CACHE_ENTRIES,
    PROFILE_PROCESSING_ERROR_MESSAGE,
    PWA_SESSION_COOKIE_NAME,
    SYMBOL_EVALUATION_ERROR_MESSAGE,
    _CachedGoogleAuthRequest,
    _sign_session_token,
    _verify_google_oidc_token,
    _WebStreamHandler,
    configure_web_logging,
    create_app,
    resolve_ai_cooldown_seconds,
    resolve_catalog_gemini_crash_price_delta_pct,
    resolve_catalog_gemini_etf_max_age_days,
    resolve_catalog_gemini_forward_pe_delta_pct,
    resolve_catalog_gemini_growth_delta_pts,
    resolve_catalog_gemini_max_age_days,
    resolve_catalog_gemini_min_eval_interval_hours,
    resolve_catalog_gemini_price_delta_pct,
    resolve_market_refresh_cooldown_seconds,
    should_refresh_gemini,
)


@pytest.fixture(autouse=True)
def _isolate_catalog_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isole le catalogue local par défaut dans tmp_path pour éviter tout effet de bord."""
    monkeypatch.setenv(CATALOG_DIR_ENV_VAR, str(tmp_path / "catalog"))


class _FakePortfolioStore:
    def __init__(self, config: PreferencesConfig, version: int = 1) -> None:
        self.config = config
        self.version = version
        self.load_calls: int = 0
        self.save_calls: list[tuple[PreferencesConfig, str | int | None]] = []

    def load_preferences(self) -> tuple[PreferencesConfig, int]:
        self.load_calls += 1
        return self.config, self.version

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        self.save_calls.append((config, version_token))
        self.config = config
        self.version += 1


class _FailingStore:
    def load_preferences(self) -> tuple[PreferencesConfig, int]:
        raise RuntimeError("GCS indisponible")

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        raise RuntimeError("GCS indisponible")


class _FakeMarketDataProvider:
    def __init__(
        self,
        stocks: dict[str, StockData],
        *,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self._stocks = stocks
        self._errors = errors or {}
        self.requested_symbols: list[str] = []
        self.requested_calls: list[tuple[str, bool]] = []

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        self.requested_symbols.append(symbol)
        self.requested_calls.append((symbol, force_refresh))
        if symbol in self._errors:
            raise self._errors[symbol]
        if symbol not in self._stocks:
            raise RuntimeError(f"Symbole introuvable : {symbol}")
        return self._stocks[symbol]


class _FakeContextEvaluator:
    def __init__(self, failing_symbols: set[str] | None = None) -> None:
        self._failing_symbols = failing_symbols or set()
        self.calls: list[tuple[str, str | None]] = []

    def evaluate(
        self,
        stock: StockData,
        *,
        portfolio_context: str | None = None,
    ) -> StockEvaluation:
        self.calls.append((stock.symbol, portfolio_context))
        if stock.symbol in self._failing_symbols:
            raise RuntimeError(f"Erreur Gemini simulée pour {stock.symbol}")
        return StockEvaluation(
            symbol=stock.symbol,
            verdict="ACHAT",
            score=82,
            comment=f"Thèse solide sur {stock.symbol}.",
            summary=f"Synthèse pour {stock.symbol}.",
            strengths=["Croissance rentable"],
            risks=["Valorisation exigeante"],
            model="gemini-test",
        )


class _SimpleStockEvaluator:
    """Implémentation minimale de StockEvaluator sans paramètre portfolio_context."""

    def __init__(self) -> None:
        self.symbols: list[str] = []

    def evaluate(self, stock: StockData) -> StockEvaluation:
        self.symbols.append(stock.symbol)
        return StockEvaluation(
            symbol=stock.symbol,
            verdict="CONSERVER",
            score=55,
            comment=f"Position équilibrée sur {stock.symbol}.",
            summary=f"Synthèse neutre pour {stock.symbol}.",
            strengths=["Bilan sain"],
            risks=["Croissance modérée"],
            model="simple-test",
        )


def _sample_profile(
    *,
    profile_id: str = "alice",
    name: str = "Alice",
    email: str | None = None,
    strategy: str = "Croissance long terme",
    max_position_pct: float = 25.0,
    positions: list[PortfolioPosition] | None = None,
    cash: float = 200.0,
) -> PortfolioProfile:
    return PortfolioProfile(
        id=profile_id,
        name=name,
        email=email or f"{profile_id}@example.com",
        strategy=strategy,
        max_position_pct=max_position_pct,
        snapshot=PortfolioSnapshot(
            updated_at=datetime(2026, 4, 1, 9, 0, tzinfo=UTC),
            positions=(
                positions
                if positions is not None
                else [
                    PortfolioPosition(symbol="AAPL", shares=4.0, avg_cost=180.0),
                    PortfolioPosition(symbol="MSFT", shares=1.0, avg_cost=400.0),
                ]
            ),
            cash=cash,
        ),
    )


def test_health_endpoint_returns_ok() -> None:
    app = create_app()
    client = TestClient(app)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_create_app_does_not_require_secrets_at_import_or_instantiation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MONTHLY_JOB_SECRET_ENV_VAR, raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    app = create_app()
    client = TestClient(app)

    assert client.get("/health").status_code == 200


def test_monthly_run_processes_multiple_profiles_with_context() -> None:
    profile_alice = _sample_profile(
        profile_id="alice",
        name="Alice",
        strategy="Croissance tech",
        max_position_pct=40.0,
        positions=[
            PortfolioPosition(symbol="AAPL", shares=4.0),  # 4 * 200 = 800 (50% > 40%)
            PortfolioPosition(symbol="MSFT", shares=1.0),  # 1 * 400 = 400 (25%)
            PortfolioPosition(symbol="NVDA", shares=0.0),  # action suivie (0%)
        ],
        cash=400.0,  # total = 1600
    )
    profile_bob = _sample_profile(
        profile_id="bob",
        name="Bob",
        strategy="Dividendes défensifs",
        max_position_pct=20.0,
        positions=[PortfolioPosition(symbol="JNJ", shares=2.0)],
        cash=100.0,
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile_alice, profile_bob]))
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0),
            "JNJ": StockData(symbol="JNJ", name="Johnson & Johnson", price=150.0),
        }
    )
    evaluator = _FakeContextEvaluator()

    secret = "monthly-job-secret-123"
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["profiles_total"] == 2
    assert body["profiles_succeeded"] == 2
    assert body["profiles_failed"] == 0
    assert body["errors"] == []
    assert [item["evaluated_symbols"] for item in body["results"]] == [
        ["AAPL", "MSFT", "NVDA"],
        ["JNJ"],
    ]

    # Vérifie que l'évaluation est intrinsèque (sans contexte personnel) pour alimenter le catalogue.
    assert [sym for sym, _ in evaluator.calls] == ["AAPL", "MSFT", "NVDA", "JNJ"]
    assert all(ctx is None for _, ctx in evaluator.calls)


def test_monthly_run_supports_evaluator_without_portfolio_context() -> None:
    profile = _sample_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=150.0)}
    )
    evaluator = _SimpleStockEvaluator()

    secret = "monthly-job-secret-simple"
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert evaluator.symbols == ["AAPL"]


def test_monthly_run_handles_partial_symbol_and_profile_errors() -> None:
    # Profil 1 : cours invalide pour BAD -> échec de valorisation (erreur au niveau profil).
    profile_broken = _sample_profile(
        profile_id="broken",
        name="Broken",
        positions=[PortfolioPosition(symbol="BAD", shares=1.0)],
    )
    # Profil 2 : valorisation OK, échec Gemini sur NVDA uniquement -> bilan partiel pour AAPL.
    profile_partial = _sample_profile(
        profile_id="partial",
        name="Partial",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="NVDA", shares=0.0),
        ],
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile_broken, profile_partial]))
    market_data = _FakeMarketDataProvider(
        {
            "BAD": StockData(symbol="BAD", name="Bad Corp", price=None),
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0),
        }
    )
    evaluator = _FakeContextEvaluator(failing_symbols={"NVDA"})

    secret = "monthly-job-secret-partial"
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "partial_error"
    assert body["profiles_total"] == 2
    assert body["profiles_succeeded"] == 1
    assert body["profiles_failed"] == 1

    broken_result = body["results"][0]
    assert broken_result["profile_id"] == "broken"
    assert broken_result["status"] == "error"
    assert broken_result["error"] is not None

    partial_result = body["results"][1]
    assert partial_result["profile_id"] == "partial"
    assert partial_result["status"] == "ok"
    assert partial_result["evaluated_symbols"] == ["AAPL"]
    assert "NVDA" in partial_result["symbol_errors"]


def test_monthly_run_returns_500_when_store_fails() -> None:
    secret = "monthly-job-secret-store-err"
    app = create_app(
        store=_FailingStore(),
        market_data=_FakeMarketDataProvider({}),
        evaluator=_FakeContextEvaluator(),
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 500


def test_monthly_run_rejects_missing_header_with_403() -> None:
    secret = "super-monthly-job-secret"
    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    evaluator = _FakeContextEvaluator()
    app = create_app(
        store=store,
        market_data=_FakeMarketDataProvider({}),
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post("/jobs/monthly-run")

    assert response.status_code == 403
    assert secret not in response.text
    assert store.load_calls == 0
    assert evaluator.calls == []


def test_monthly_run_rejects_invalid_secret_with_403() -> None:
    secret = "super-monthly-job-secret"
    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    evaluator = _FakeContextEvaluator()
    app = create_app(
        store=store,
        market_data=_FakeMarketDataProvider({}),
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: "wrong-secret"},
    )

    assert response.status_code == 403
    assert secret not in response.text
    assert store.load_calls == 0
    assert evaluator.calls == []


def test_monthly_run_rejects_when_secret_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MONTHLY_JOB_SECRET_ENV_VAR, raising=False)
    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}
    )
    evaluator = _FakeContextEvaluator()
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: "any-token"},
    )

    assert response.status_code == 403
    assert store.load_calls == 0
    assert market_data.requested_symbols == []
    assert evaluator.calls == []


def test_monthly_run_reads_secret_from_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_secret = "env-monthly-secret-456"
    monkeypatch.setenv(MONTHLY_JOB_SECRET_ENV_VAR, env_secret)
    profile = _sample_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=150.0)}
    )
    evaluator = _FakeContextEvaluator()
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
    )
    client = TestClient(app)

    rejected = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: "wrong-env-secret"},
    )
    assert rejected.status_code == 403
    assert store.load_calls == 0

    accepted = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: env_secret},
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "ok"
    assert store.load_calls == 1
    assert [sym for sym, _ in evaluator.calls] == ["AAPL"]


def test_docs_endpoints_disabled_by_default_and_enabled_via_env_or_arg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENABLE_DOCS_ENV_VAR, raising=False)
    default_client = TestClient(create_app())
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert default_client.get(path).status_code == 404

    monkeypatch.setenv(ENABLE_DOCS_ENV_VAR, "true")
    env_enabled_client = TestClient(create_app())
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert env_enabled_client.get(path).status_code == 200

    # Surcharge explicite prioritaire sur la variable d'environnement.
    explicit_disabled_client = TestClient(create_app(enable_docs=False))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert explicit_disabled_client.get(path).status_code == 404

    monkeypatch.setenv(ENABLE_DOCS_ENV_VAR, "false")
    explicit_enabled_client = TestClient(create_app(enable_docs=True))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert explicit_enabled_client.get(path).status_code == 200


def test_monthly_run_sanitizes_exception_details_and_never_leaks_secrets() -> None:
    secret_eval = "AIza_SUPER_SECRET_GEMINI_TOKEN_12345"
    secret_market = "YF_SECRET_KEY_XYZ"

    class _SecretLeakingEvaluator:
        def evaluate(
            self,
            stock: StockData,
            *,
            portfolio_context: str | None = None,
        ) -> StockEvaluation:
            _ = portfolio_context
            if stock.symbol == "NVDA":
                raise EvaluationError(f"Erreur interne Gemini avec clé {secret_eval}")
            return StockEvaluation(
                symbol=stock.symbol,
                verdict="ACHAT",
                score=80,
                comment="OK",
                summary="OK",
                strengths=["OK"],
                risks=["OK"],
                model="gemini-test",
            )

    class _SecretLeakingMarketData(_FakeMarketDataProvider):
        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            if symbol == "BAD":
                raise RuntimeError(f"Échec marché secret {secret_market}")
            return super().get(symbol, force_refresh=force_refresh)

    profile_fail_val = _sample_profile(
        profile_id="broken",
        name="Broken",
        positions=[PortfolioPosition(symbol="BAD", shares=1.0)],
    )
    profile_fail_symbol = _sample_profile(
        profile_id="partial",
        name="Partial",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="NVDA", shares=0.0),
        ],
    )
    store = _FakePortfolioStore(
        PreferencesConfig(profiles=[profile_fail_val, profile_fail_symbol])
    )
    market_data = _SecretLeakingMarketData(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0),
        }
    )
    secret = "monthly-job-secret-sanitize"
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=_SecretLeakingEvaluator(),
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    assert secret_eval not in response.text
    assert secret_market not in response.text

    body = response.json()
    assert body["status"] == "partial_error"
    assert body["results"][0]["error"] == PROFILE_PROCESSING_ERROR_MESSAGE
    assert body["results"][1]["symbol_errors"] == {"NVDA": SYMBOL_EVALUATION_ERROR_MESSAGE}
    assert body["errors"] == [
        f"broken/BAD: {SYMBOL_EVALUATION_ERROR_MESSAGE}",
        f"broken: {PROFILE_PROCESSING_ERROR_MESSAGE}",
        f"partial/NVDA: {SYMBOL_EVALUATION_ERROR_MESSAGE}",
    ]


@pytest.mark.parametrize(
    ("failing_target", "leaked_secret"),
    [
        ("portfolio_tracker.web.GeminiStockEvaluator", "AIza_SECRET_KEY_INIT"),
    ],
)
def test_monthly_run_returns_generic_500_when_dependencies_fail(
    monkeypatch: pytest.MonkeyPatch,
    failing_target: str,
    leaked_secret: str,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"Configuration invalide : {leaked_secret}")

    monkeypatch.setattr(failing_target, _boom)

    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    secret = "monthly-job-secret-deps"
    app = create_app(
        store=store,
        market_data=_FakeMarketDataProvider({}),
        evaluator=None,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 500
    assert response.json() == {"detail": MONTHLY_DEPENDENCIES_ERROR_MESSAGE}
    assert leaked_secret not in response.text


def test_monthly_run_accepts_valid_oidc_token_and_rejects_invalid_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MONTHLY_JOB_SECRET_ENV_VAR, raising=False)
    monkeypatch.delenv(MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR, raising=False)
    monkeypatch.delenv(CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR, raising=False)
    monkeypatch.delenv(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, raising=False)

    expected_audience = "https://portfolio.example.run.app/jobs/monthly-run"
    expected_email = "scheduler@my-project.iam.gserviceaccount.com"

    def _verifier(token: str, audience: str) -> dict[str, Any]:
        assert audience == expected_audience
        if token == "valid-token":
            return {
                "iss": "https://accounts.google.com",
                "email": expected_email,
                "email_verified": True,
            }
        if token == "wrong-email":
            return {
                "iss": "https://accounts.google.com",
                "email": "attacker@other.iam.gserviceaccount.com",
                "email_verified": True,
            }
        if token == "unverified-email":
            return {
                "iss": "https://accounts.google.com",
                "email": expected_email,
                "email_verified": False,
            }
        if token == "wrong-issuer":
            return {
                "iss": "https://evil.example.com",
                "email": expected_email,
                "email_verified": True,
            }
        raise ValueError("Signature invalide")

    profile = _sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        market_data=_FakeMarketDataProvider({"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}),
        evaluator=_FakeContextEvaluator(),
        monthly_job_oidc_audience=expected_audience,
        monthly_job_oidc_email=expected_email,
        oidc_verifier=_verifier,
    )
    client = TestClient(app)

    assert client.post("/jobs/monthly-run").status_code == 403
    for bad_token in ("bad-sig", "wrong-email", "unverified-email", "wrong-issuer"):
        resp = client.post(
            "/jobs/monthly-run",
            headers={"Authorization": f"Bearer {bad_token}"},
        )
        assert resp.status_code == 403

    ok_resp = client.post(
        "/jobs/monthly-run",
        headers={"Authorization": "Bearer valid-token"},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "ok"


def test_monthly_run_returns_500_when_all_profiles_fail() -> None:
    profile = _sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        market_data=_FakeMarketDataProvider({"AAPL": StockData(symbol="AAPL", name="Apple", price=None)}),
        evaluator=_FakeContextEvaluator(),
        monthly_job_secret="job-secret-all-fail",
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: "job-secret-all-fail"},
    )

    assert response.status_code == 500
    body = response.json()
    assert body["status"] == "error"
    assert body["profiles_total"] == 1
    assert body["profiles_succeeded"] == 0
    assert body["profiles_failed"] == 1


def test_monthly_run_short_circuits_on_gemini_auth_error() -> None:
    class _AuthFailingEvaluator:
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
            raise EvaluationError("Erreur HTTP 401 : API key not valid.")

    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MSFT", shares=1.0),
        ]
    )
    evaluator = _AuthFailingEvaluator()
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        market_data=_FakeMarketDataProvider(
            {
                "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
                "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0),
            }
        ),
        evaluator=evaluator,
        monthly_job_secret="job-secret-auth-short-circuit",
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: "job-secret-auth-short-circuit"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "partial_error"
    # Court-circuit dès le premier titre : MSFT ne doit pas être appelé.
    assert evaluator.calls == ["AAPL"]


def test_configure_web_logging_is_idempotent_and_uses_json_on_cloud_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(CLOUD_RUN_SERVICE_ENV_VAR, raising=False)
    monkeypatch.setenv(LOG_LEVEL_ENV_VAR, "DEBUG")

    configure_web_logging()
    configure_web_logging()

    pkg_logger = logging.getLogger("portfolio_tracker")
    web_handlers = [h for h in pkg_logger.handlers if isinstance(h, _WebStreamHandler)]
    assert len(web_handlers) == 1
    assert pkg_logger.level == logging.DEBUG

    # Niveau invalide -> repli sur INFO.
    monkeypatch.setenv(LOG_LEVEL_ENV_VAR, "NOT_A_LEVEL")
    configure_web_logging()
    assert pkg_logger.level == logging.INFO

    # Sur Cloud Run (K_SERVICE défini) -> format JSON structuré avec severity/logger/message.
    monkeypatch.setenv(CLOUD_RUN_SERVICE_ENV_VAR, "portfolio-tracker")
    configure_web_logging()
    record = logging.LogRecord(
        name="portfolio_tracker.web",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Alerte %s",
        args=("test",),
        exc_info=None,
    )
    formatter = web_handlers[0].formatter
    assert formatter is not None
    parsed = json.loads(formatter.format(record))
    assert parsed == {
        "severity": "WARNING",
        "logger": "portfolio_tracker.web",
        "message": "Alerte test",
    }


def test_monthly_run_rejects_concurrent_execution_with_409() -> None:
    started = threading.Event()
    release = threading.Event()

    class _BlockingEvaluator(_FakeContextEvaluator):
        def evaluate(
            self,
            stock: StockData,
            *,
            portfolio_context: str | None = None,
        ) -> StockEvaluation:
            started.set()
            assert release.wait(timeout=5.0)
            return super().evaluate(stock, portfolio_context=portfolio_context)

    profile = _sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])
    secret = "monthly-job-secret-lock"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        market_data=_FakeMarketDataProvider(
            {"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}
        ),
        evaluator=_BlockingEvaluator(),
        monthly_job_secret=secret,
    )
    headers = {MONTHLY_JOB_SECRET_HEADER: secret}
    first_result: list[int] = []

    def _run_first() -> None:
        with TestClient(app) as client_one:
            resp = client_one.post("/jobs/monthly-run", headers=headers)
            first_result.append(resp.status_code)

    worker = threading.Thread(target=_run_first)
    worker.start()
    try:
        assert started.wait(timeout=5.0)
        with TestClient(app) as client_two:
            conflict = client_two.post("/jobs/monthly-run", headers=headers)
        assert conflict.status_code == 409
        assert conflict.json() == {"detail": MONTHLY_RUN_IN_PROGRESS_MESSAGE}
    finally:
        release.set()
        worker.join(timeout=5.0)

    assert first_result == [200]

    # Une fois le verrou libéré, une nouvelle exécution aboutit normalement.
    with TestClient(app) as client_three:
        after = client_three.post("/jobs/monthly-run", headers=headers)
    assert after.status_code == 200


def test_lazy_singletons_are_initialized_once_under_concurrent_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.oauth2 import id_token

    profile = _sample_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    init_count = 0
    init_count_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def _slow_create_store() -> Any:
        nonlocal init_count
        with init_count_lock:
            init_count += 1
        return store

    monkeypatch.setenv("PWA_SESSION_SECRET", "test-pwa-session-secret-0123456789")
    monkeypatch.setattr("portfolio_tracker.web.create_portfolio_store", _slow_create_store)
    monkeypatch.setattr(
        id_token,
        "verify_oauth2_token",
        lambda *_args, **_kwargs: {
            "iss": "https://accounts.google.com",
            "email": "alice@example.com",
            "email_verified": True,
        },
    )

    app = create_app(
        market_data=_FakeMarketDataProvider({}),
        evaluator=_FakeContextEvaluator(),
        google_oauth_client_id="test-client-id",
    )
    statuses: list[int] = []
    statuses_lock = threading.Lock()

    def _worker() -> None:
        with TestClient(app, headers={"Origin": "http://testserver"}) as client:
            barrier.wait(timeout=5.0)
            resp = client.post("/api/auth/google", json={"id_token": "alice-token"})
        with statuses_lock:
            statuses.append(resp.status_code)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)

    assert statuses == [200, 200, 200, 200]
    assert init_count == 1


def test_non_ascii_auth_headers_and_oidc_email_return_403_instead_of_500() -> None:
    profile = _sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])
    expected_audience = "https://portfolio.example.run.app/jobs/monthly-run"
    expected_email = "scheduler@my-project.iam.gserviceaccount.com"

    def _non_ascii_email_verifier(_token: str, _audience: str) -> dict[str, Any]:
        return {
            "iss": "https://accounts.google.com",
            "email": "é@evil.example.com",
            "email_verified": True,
        }

    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        market_data=_FakeMarketDataProvider(
            {"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}
        ),
        evaluator=_FakeContextEvaluator(),
        monthly_job_secret="ascii-job-secret",
        monthly_job_oidc_audience=expected_audience,
        monthly_job_oidc_email=expected_email,
        oidc_verifier=_non_ascii_email_verifier,
    )
    client = TestClient(app)

    job_secret_resp = client.post(
        "/jobs/monthly-run",
        headers=httpx.Headers(
            [
                (MONTHLY_JOB_SECRET_HEADER.encode("ascii"), b"job-\xe9-invalide"),
                (b"Authorization", b"Bearer dummy-token"),
            ]
        ),
    )
    assert job_secret_resp.status_code == 403

    oidc_email_resp = client.post(
        "/jobs/monthly-run",
        headers={
            MONTHLY_JOB_SECRET_HEADER: "ascii-job-secret",
            "Authorization": "Bearer dummy-token",
        },
    )
    assert oidc_email_resp.status_code == 403


def test_cached_google_auth_request_caches_certs_with_bounded_ttl() -> None:
    class _FakeResponse:
        def __init__(self, status_code: int, headers: dict[str, str], data: bytes) -> None:
            self.status = status_code
            self.headers = headers
            self.data = data

    now = [1000.0]
    calls: list[tuple[str, str, float | None]] = []

    def _transport(
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Any = None,
        timeout: float | None = None,
        **_kwargs: Any,
    ) -> _FakeResponse:
        _ = (body, headers)
        calls.append((url, method, timeout))
        return _FakeResponse(
            200,
            {"Cache-Control": "public, max-age=18000"},
            b'{"kid": "cert"}',
        )

    cached_request = _CachedGoogleAuthRequest(
        transport=_transport,
        clock=lambda: now[0],
        default_ttl_seconds=300.0,
        max_ttl_seconds=600.0,
        timeout_seconds=12.0,
    )

    certs_url = "https://www.googleapis.com/oauth2/v1/certs"
    first = cached_request(certs_url, method="GET")
    second = cached_request(certs_url, method="GET")
    assert first is second
    assert len(calls) == 1
    assert calls[0] == (certs_url, "GET", 12.0)

    # Le max-age serveur (18000s) est plafonné à max_ttl_seconds (600s).
    now[0] += 601.0
    third = cached_request(certs_url, method="GET")
    assert third is not first
    assert len(calls) == 2


def test_cached_google_auth_request_skips_cache_on_no_store_and_errors() -> None:
    class _FakeResponse:
        def __init__(self, status_code: int, headers: dict[str, str]) -> None:
            self.status = status_code
            self.headers = headers
            self.data = b"{}"

    responses = [
        _FakeResponse(200, {"Cache-Control": "no-store"}),
        _FakeResponse(503, {"Cache-Control": "max-age=600"}),
        _FakeResponse(200, {}),
    ]
    call_count = 0

    def _transport(*_args: Any, **_kwargs: Any) -> _FakeResponse:
        nonlocal call_count
        resp = responses[call_count]
        call_count += 1
        return resp

    cached_request = _CachedGoogleAuthRequest(
        transport=_transport,
        clock=lambda: 100.0,
        default_ttl_seconds=300.0,
    )

    url = "https://www.googleapis.com/oauth2/v1/certs"
    cached_request(url, method="GET")
    cached_request(url, method="GET")
    cached_request(url, method="GET")
    cached_request(url, method="GET")
    # Les deux premiers appels ne sont pas mis en cache (no-store, puis 503) ; le 3e l'est.
    assert call_count == 3


def test_verify_google_oidc_token_reuses_shared_cached_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.oauth2 import id_token

    seen_requests: list[Any] = []

    def _fake_verify(token: str, request: Any, audience: str | None = None) -> dict[str, Any]:
        assert token == "jwt-token"
        assert audience == "https://portfolio.example.run.app/jobs/monthly-run"
        seen_requests.append(request)
        return {"iss": "https://accounts.google.com", "email_verified": True}

    monkeypatch.setattr(id_token, "verify_oauth2_token", _fake_verify)

    claims_1 = _verify_google_oidc_token(
        "jwt-token",
        "https://portfolio.example.run.app/jobs/monthly-run",
    )
    claims_2 = _verify_google_oidc_token(
        "jwt-token",
        "https://portfolio.example.run.app/jobs/monthly-run",
    )

    assert claims_1["iss"] == "https://accounts.google.com"
    assert claims_2["iss"] == "https://accounts.google.com"
    assert seen_requests == [_GOOGLE_OIDC_REQUEST, _GOOGLE_OIDC_REQUEST]


def _sample_catalog_entry(
    symbol: str,
    *,
    price: float = 200.0,
    score: int = 80,
    verdict: str = "ACHAT",
    updated_at: datetime | None = None,
) -> CatalogEntry:
    return CatalogEntry(
        symbol=symbol,
        stock=StockData(symbol=symbol, name=f"{symbol} Corp.", price=price, currency="USD"),
        evaluation=StockEvaluation(
            symbol=symbol,
            verdict=verdict,  # type: ignore[arg-type]
            score=score,
            comment=f"Entrée catalogue pour {symbol}.",
            summary=f"Synthèse catalogue {symbol}.",
            strengths=["Fondamentaux solides"],
            risks=["Volatilité"],
            model="gemini-catalog",
        ),
        updated_at=(
            updated_at if updated_at is not None else datetime.now(UTC) - timedelta(hours=1)
        ),
    )


def test_refresh_catalog_rejects_unauthenticated_with_403_and_accepts_oidc(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(MONTHLY_JOB_SECRET_ENV_VAR, raising=False)
    monkeypatch.delenv(MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR, raising=False)
    monkeypatch.delenv(CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR, raising=False)
    monkeypatch.delenv(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, raising=False)

    catalog_store = JsonCatalogStore(tmp_path / "catalog-auth")
    store = _FakePortfolioStore(
        PreferencesConfig(
            profiles=[_sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])]
        )
    )
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}
    )
    evaluator = _FakeContextEvaluator()

    # Aucune méthode d'auth configurée -> 403.
    unconfigured_app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
    )
    assert TestClient(unconfigured_app).post("/jobs/refresh-catalog").status_code == 403

    # Auth par secret partagé -> 403 sans ou avec mauvais secret.
    secret = "refresh-secret-123"
    secret_app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    secret_client = TestClient(secret_app)
    assert secret_client.post("/jobs/refresh-catalog").status_code == 403
    wrong = secret_client.post(
        "/jobs/refresh-catalog",
        headers={MONTHLY_JOB_SECRET_HEADER: "wrong"},
    )
    assert wrong.status_code == 403
    assert secret not in wrong.text
    assert store.load_calls == 0

    # Auth OIDC Google -> 403 si invalide, 200 si valide.
    expected_audience = "https://portfolio.example.run.app/jobs/refresh-catalog"
    expected_email = "scheduler@my-project.iam.gserviceaccount.com"

    def _verifier(token: str, audience: str) -> dict[str, Any]:
        assert audience == expected_audience
        if token == "valid-oidc":
            return {
                "iss": "https://accounts.google.com",
                "email": expected_email,
                "email_verified": True,
            }
        raise ValueError("Token OIDC invalide")

    oidc_app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_refresh_oidc_audience=expected_audience,
        monthly_job_oidc_email=expected_email,
        oidc_verifier=_verifier,
    )
    oidc_client = TestClient(oidc_app)
    assert (
        oidc_client.post(
            "/jobs/refresh-catalog",
            headers={"Authorization": "Bearer bad-oidc"},
        ).status_code
        == 403
    )
    ok_resp = oidc_client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={"Authorization": "Bearer valid-oidc"},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["updated"] == ["AAPL"]


def test_refresh_catalog_rejects_concurrent_execution_with_409(tmp_path: Path) -> None:
    started = threading.Event()
    release = threading.Event()

    class _BlockingEvaluator(_FakeContextEvaluator):
        def evaluate(
            self,
            stock: StockData,
            *,
            portfolio_context: str | None = None,
        ) -> StockEvaluation:
            started.set()
            assert release.wait(timeout=5.0)
            return super().evaluate(stock, portfolio_context=portfolio_context)

    profile = _sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])
    secret = "refresh-secret-lock"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=JsonCatalogStore(tmp_path / "catalog-lock"),
        market_data=_FakeMarketDataProvider(
            {"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}
        ),
        evaluator=_BlockingEvaluator(),
        monthly_job_secret=secret,
    )
    headers = {MONTHLY_JOB_SECRET_HEADER: secret}
    first_result: list[int] = []

    def _run_first() -> None:
        with TestClient(app) as client_one:
            resp = client_one.post("/jobs/refresh-catalog?include_gemini=true", headers=headers)
            first_result.append(resp.status_code)

    worker = threading.Thread(target=_run_first)
    worker.start()
    try:
        assert started.wait(timeout=5.0)
        with TestClient(app) as client_two:
            conflict = client_two.post("/jobs/refresh-catalog", headers=headers)
        assert conflict.status_code == 409
        assert conflict.json() == {"detail": CATALOG_REFRESH_IN_PROGRESS_MESSAGE}
    finally:
        release.set()
        worker.join(timeout=5.0)

    assert first_result == [200]
    with TestClient(app) as client_three:
        after = client_three.post("/jobs/refresh-catalog", headers=headers)
    assert after.status_code == 200


def test_refresh_catalog_unions_profiles_and_purges_only_true_orphans(tmp_path: Path) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-union")
    # Pré-remplit le catalogue avec un vrai orphelin (ORPHAN) et un titre conservé chez Bob (SHARED).
    catalog_store.save_entry(_sample_catalog_entry("ORPHAN", price=50.0))
    catalog_store.save_entry(
        _sample_catalog_entry(
            "SHARED",
            price=100.0,
            updated_at=datetime.now(UTC) - timedelta(days=1),
        )
    )

    # Alice a retiré ORPHAN et SHARED ; elle détient AAPL et suit NVDA (shares=0).
    profile_alice = _sample_profile(
        profile_id="alice",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=3.0),
            PortfolioPosition(symbol="NVDA", shares=0.0),
        ],
    )
    # Bob détient encore SHARED et suit également NVDA (dédupliqué).
    profile_bob = _sample_profile(
        profile_id="bob",
        positions=[
            PortfolioPosition(symbol="SHARED", shares=2.0),
            PortfolioPosition(symbol="NVDA", shares=0.0),
        ],
    )
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=210.0),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=130.0),
            "SHARED": StockData(symbol="SHARED", name="Shared Corp", price=105.0),
        }
    )
    evaluator = _FakeContextEvaluator()
    secret = "refresh-secret-union"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile_alice, profile_bob])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["include_gemini"] is True
    assert body["active_count"] == 3
    assert body["updated"] == ["AAPL", "NVDA", "SHARED"]
    assert body["market_updated"] == ["AAPL", "NVDA", "SHARED"]
    assert body["market_skipped_cooldown"] == 0
    assert body["deleted"] == ["ORPHAN"]
    assert body["errors"] == []

    # Vérifie que force_refresh=True a été utilisé et que chaque symbole n'a été évalué qu'une fois.
    assert market_data.requested_calls == [
        ("AAPL", True),
        ("NVDA", True),
        ("SHARED", True),
    ]
    assert evaluator.calls == [("AAPL", None), ("NVDA", None), ("SHARED", None)]

    # Vérifie l'état exact du catalogue sur disque.
    assert catalog_store.list_symbols() == {"AAPL", "NVDA", "SHARED"}
    assert catalog_store.get_entry("ORPHAN") is None
    shared_entry = catalog_store.get_entry("SHARED")
    assert shared_entry is not None
    assert shared_entry.stock.price == 105.0


def test_refresh_catalog_zero_pollution_on_yfinance_errors_and_sanitizes_secrets(
    tmp_path: Path,
) -> None:
    secret_yfinance = "YF_INTERNAL_SECRET_999"
    secret_gemini = "AIza_GEMINI_SECRET_888"
    catalog_store = JsonCatalogStore(tmp_path / "catalog-zero-pollution")

    class _SecretLeakingEvaluator(_FakeContextEvaluator):
        def evaluate(
            self,
            stock: StockData,
            *,
            portfolio_context: str | None = None,
        ) -> StockEvaluation:
            if stock.symbol == "FAILAI":
                self.calls.append((stock.symbol, portfolio_context))
                raise EvaluationError(f"Erreur Gemini interne avec {secret_gemini}")
            return super().evaluate(stock, portfolio_context=portfolio_context)

    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="BADTICK", shares=0.0),
            PortfolioPosition(symbol="DOWNYF", shares=0.0),
            PortfolioPosition(symbol="FAILAI", shares=0.0),
        ]
    )
    market_data = _FakeMarketDataProvider(
        stocks={
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
            "FAILAI": StockData(symbol="FAILAI", name="Fail AI", price=50.0),
        },
        errors={
            "BADTICK": StockNotFoundError(f"Ticker introuvable {secret_yfinance}"),
            "DOWNYF": MarketDataError(f"Yahoo Finance KO {secret_yfinance}"),
        },
    )
    evaluator = _SecretLeakingEvaluator()
    secret = "refresh-secret-pollution"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    assert secret_yfinance not in response.text
    assert secret_gemini not in response.text

    body = response.json()
    assert body["status"] == "partial_error"
    assert body["active_count"] == 4
    assert body["updated"] == ["AAPL"]
    assert body["deleted"] == []
    assert len(body["errors"]) == 3

    # Aucun appel Gemini pour BADTICK ni DOWNYF ; uniquement AAPL et FAILAI.
    assert [sym for sym, _ in evaluator.calls] == ["AAPL", "FAILAI"]
    # Zéro pollution : seul AAPL est présent dans le catalogue.
    assert catalog_store.list_symbols() == {"AAPL"}


def test_refresh_catalog_rejects_invalid_or_missing_stock_price_without_gemini_or_catalog_write(
    tmp_path: Path,
) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-invalid-price")
    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="NOPRICE", shares=0.0),
            PortfolioPosition(symbol="NEGPRICE", shares=0.0),
            PortfolioPosition(symbol="NANPRICE", shares=0.0),
        ]
    )
    market_data = _FakeMarketDataProvider(
        stocks={
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
            "NOPRICE": StockData(symbol="NOPRICE", name="NoPrice Corp", price=None),
            "NEGPRICE": StockData(symbol="NEGPRICE", name="NegPrice Corp", price=-12.5),
            "NANPRICE": StockData.model_construct(
                symbol="NANPRICE",
                name="NaN Corp",
                price=float("nan"),
            ),
        }
    )
    evaluator = _FakeContextEvaluator()
    secret = "refresh-secret-invalid-price"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    assert "-12.5" not in response.text
    assert "Cours indisponible" not in response.text

    body = response.json()
    assert body["status"] == "partial_error"
    assert body["active_count"] == 4
    assert body["updated"] == ["AAPL"]
    assert body["deleted"] == []
    assert body["errors"] == [
        "NANPRICE: données marché indisponibles",
        "NEGPRICE: données marché indisponibles",
        "NOPRICE: données marché indisponibles",
    ]

    # Aucun appel Gemini ni écriture catalogue pour les titres au cours absent ou invalide.
    assert evaluator.calls == [("AAPL", None)]
    assert catalog_store.list_symbols() == {"AAPL"}


def test_refresh_catalog_short_circuits_on_gemini_auth_error_and_returns_500_if_none_updated(
    tmp_path: Path,
) -> None:
    class _AuthFailingEvaluator:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def evaluate(self, stock: StockData) -> StockEvaluation:
            self.calls.append(stock.symbol)
            raise EvaluationError("Erreur HTTP 401 : API key not valid (AIza_LEAKED_KEY).")

    catalog_store = JsonCatalogStore(tmp_path / "catalog-auth-err")
    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MSFT", shares=1.0),
            PortfolioPosition(symbol="NVDA", shares=0.0),
        ]
    )
    evaluator = _AuthFailingEvaluator()
    secret = "refresh-secret-auth-err"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=_FakeMarketDataProvider(
            {
                "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
                "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0),
                "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0),
            }
        ),
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 500
    assert "AIza_LEAKED_KEY" not in response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["active_count"] == 3
    assert body["updated"] == []
    # Court-circuit dès le premier titre (AAPL) : MSFT et NVDA ne sont pas évalués.
    assert evaluator.calls == ["AAPL"]
    assert catalog_store.list_symbols() == set()


def test_resolve_catalog_gemini_env_params_valid_and_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR, raising=False)
    monkeypatch.delenv(CATALOG_GEMINI_ETF_MAX_AGE_DAYS_ENV_VAR, raising=False)
    monkeypatch.delenv(CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR, raising=False)
    monkeypatch.delenv(CATALOG_GEMINI_FORWARD_PE_DELTA_PCT_ENV_VAR, raising=False)
    monkeypatch.delenv(CATALOG_GEMINI_GROWTH_DELTA_PTS_ENV_VAR, raising=False)
    assert resolve_catalog_gemini_max_age_days() == CATALOG_GEMINI_MAX_AGE_DAYS == 15
    assert resolve_catalog_gemini_etf_max_age_days() == CATALOG_GEMINI_ETF_MAX_AGE_DAYS == 60
    assert resolve_catalog_gemini_price_delta_pct() == CATALOG_GEMINI_PRICE_DELTA_PCT == 5.0
    assert resolve_catalog_gemini_forward_pe_delta_pct() == CATALOG_GEMINI_FORWARD_PE_DELTA_PCT == 15.0
    assert resolve_catalog_gemini_growth_delta_pts() == CATALOG_GEMINI_GROWTH_DELTA_PTS == 5.0
    assert (
        resolve_catalog_gemini_min_eval_interval_hours()
        == CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS
        == 24.0
    )
    assert (
        resolve_catalog_gemini_crash_price_delta_pct()
        == CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT
        == 15.0
    )

    monkeypatch.setenv(CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR, " 14 ")
    monkeypatch.setenv(CATALOG_GEMINI_ETF_MAX_AGE_DAYS_ENV_VAR, " 45 ")
    monkeypatch.setenv(CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR, " 3.5 ")
    monkeypatch.setenv(CATALOG_GEMINI_FORWARD_PE_DELTA_PCT_ENV_VAR, " 20 ")
    monkeypatch.setenv(CATALOG_GEMINI_GROWTH_DELTA_PTS_ENV_VAR, " 7.5 ")
    assert resolve_catalog_gemini_max_age_days() == 14
    assert resolve_catalog_gemini_etf_max_age_days() == 45
    assert resolve_catalog_gemini_price_delta_pct() == 3.5
    assert resolve_catalog_gemini_forward_pe_delta_pct() == 20.0
    assert resolve_catalog_gemini_growth_delta_pts() == 7.5

    monkeypatch.setenv(CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR, "0")
    assert resolve_catalog_gemini_price_delta_pct() == 0.0

    for invalid_days in ("0", "-3", "abc", "7.5", "true", "999999999999"):
        monkeypatch.setenv(CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR, invalid_days)
        with pytest.raises(ValueError, match=CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR):
            resolve_catalog_gemini_max_age_days()

    for invalid_bool_or_days in (True, False, 0, -1, 10**12):
        with pytest.raises(ValueError, match=CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR):
            resolve_catalog_gemini_max_age_days(invalid_bool_or_days)

    for invalid_delta in ("-0.1", "abc", "nan", "inf", "-inf", "false"):
        monkeypatch.setenv(CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR, invalid_delta)
        with pytest.raises(ValueError, match=CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR):
            resolve_catalog_gemini_price_delta_pct()

    for invalid_arg in (True, False, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match=CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR):
            resolve_catalog_gemini_price_delta_pct(invalid_arg)

    for invalid_days in ("0", "-2", "abc"):
        monkeypatch.setenv(CATALOG_GEMINI_ETF_MAX_AGE_DAYS_ENV_VAR, invalid_days)
        with pytest.raises(ValueError, match=CATALOG_GEMINI_ETF_MAX_AGE_DAYS_ENV_VAR):
            resolve_catalog_gemini_etf_max_age_days()

    for invalid_val in ("-1", "nan", "inf"):
        monkeypatch.setenv(CATALOG_GEMINI_FORWARD_PE_DELTA_PCT_ENV_VAR, invalid_val)
        with pytest.raises(ValueError, match=CATALOG_GEMINI_FORWARD_PE_DELTA_PCT_ENV_VAR):
            resolve_catalog_gemini_forward_pe_delta_pct()
        monkeypatch.setenv(CATALOG_GEMINI_GROWTH_DELTA_PTS_ENV_VAR, invalid_val)
        with pytest.raises(ValueError, match=CATALOG_GEMINI_GROWTH_DELTA_PTS_ENV_VAR):
            resolve_catalog_gemini_growth_delta_pts()
        monkeypatch.setenv(CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS_ENV_VAR, invalid_val)
        with pytest.raises(ValueError, match=CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS_ENV_VAR):
            resolve_catalog_gemini_min_eval_interval_hours()
        monkeypatch.setenv(CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT_ENV_VAR, invalid_val)
        with pytest.raises(ValueError, match=CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT_ENV_VAR):
            resolve_catalog_gemini_crash_price_delta_pct()


@pytest.mark.parametrize(
    ("age", "old_price", "new_price", "expected_needs", "expected_reason"),
    [
        # TTL expiré exactement à 15 jours et au-delà, même sans variation de cours.
        (timedelta(days=15), 100.0, 100.0, True, "ttl_expired"),
        (timedelta(days=16), 100.0, 101.0, True, "ttl_expired"),
        # Variation de cours >= 5.0% à la hausse et à la baisse (borne exacte incluse).
        (timedelta(days=1), 100.0, 105.0, True, "price_delta"),
        (timedelta(days=1), 100.0, 95.0, True, "price_delta"),
        (timedelta(days=2), 100.0, 112.0, True, "price_delta"),
        (timedelta(days=2), 100.0, 88.0, True, "price_delta"),
        # Titre calme (< 15 jours et < 5 %).
        (timedelta(days=14, hours=23, minutes=59), 100.0, 104.99, False, "fresh"),
        (timedelta(days=10), 100.0, 101.0, False, "fresh"),
        (timedelta(days=1), 100.0, 95.01, False, "fresh"),
    ],
)
def test_should_refresh_gemini_cases(
    age: timedelta,
    old_price: float,
    new_price: float,
    expected_needs: bool,
    expected_reason: str,
) -> None:
    now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    existing = _sample_catalog_entry("AAPL", price=old_price, updated_at=now - age)
    fresh_stock = StockData(symbol="AAPL", name="Apple", price=new_price, currency="USD")

    needs_gemini, reason = should_refresh_gemini(existing, fresh_stock, now=now)
    assert (needs_gemini, reason) == (expected_needs, expected_reason)


def test_should_refresh_gemini_missing_and_non_positive_existing_price() -> None:
    now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    fresh_stock = StockData(symbol="AAPL", name="Apple", price=120.0, currency="USD")

    assert should_refresh_gemini(None, fresh_stock, now=now) == (True, "missing")

    # Prix existant <= 0 : aucune division par zéro ni déclenchement price_delta.
    for bad_price in (0.0, -5.0):
        existing_fresh = _sample_catalog_entry(
            "AAPL",
            price=bad_price,
            updated_at=now - timedelta(days=2),
        )
        assert should_refresh_gemini(existing_fresh, fresh_stock, now=now) == (False, "fresh")

        existing_expired = _sample_catalog_entry(
            "AAPL",
            price=bad_price,
            updated_at=now - timedelta(days=15),
        )
        assert should_refresh_gemini(existing_expired, fresh_stock, now=now) == (
            True,
            "ttl_expired",
        )


def test_should_refresh_gemini_etf_ttl_and_price_only() -> None:
    now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    etf_base_stock = StockData(
        symbol="CW8.PA",
        name="Amundi MSCI World",
        price=500.0,
        currency="EUR",
        quote_type="ETF",
        forward_pe=20.0,
        revenue_growth=0.05,
        earnings_date=now - timedelta(days=2),
    )
    etf_entry = CatalogEntry(
        symbol="CW8.PA",
        stock=etf_base_stock,
        evaluation=_sample_catalog_entry("CW8.PA", price=500.0).evaluation,
        evaluation_baseline=EvaluationBaseline.from_stock(etf_base_stock),
        updated_at=now - timedelta(days=45),
        evaluation_updated_at=now - timedelta(days=45),
    )
    fresh_etf = etf_base_stock.model_copy(
        update={"price": 510.0, "forward_pe": 30.0, "revenue_growth": 0.25}
    )
    # À J+45 (< 60j), ni earnings_date ni PER ni croissance ne déclenchent sur un ETF.
    assert should_refresh_gemini(etf_entry, fresh_etf, now=now) == (False, "fresh")
    # Un choc de prix >= 5% déclenche même sur un ETF.
    shocked_etf = etf_base_stock.model_copy(update={"price": 470.0})
    assert should_refresh_gemini(etf_entry, shocked_etf, now=now) == (True, "price_delta")
    # À J+60, le TTL ETF expire.
    expired_etf_entry = etf_entry.model_copy(
        update={"updated_at": now - timedelta(days=60), "evaluation_updated_at": now - timedelta(days=60)}
    )
    assert should_refresh_gemini(expired_etf_entry, etf_base_stock, now=now) == (True, "ttl_expired")


def test_should_refresh_gemini_baseline_drift_earnings_pe_and_growth() -> None:
    now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    eval_ts = now - timedelta(days=5)
    baseline_stock = StockData(
        symbol="AAPL",
        name="Apple",
        price=100.0,
        currency="USD",
        quote_type="EQUITY",
        forward_pe=20.0,
        revenue_growth=0.10,
        earnings_growth=0.12,
    )
    # Le stock courant a déjà dérivé à 103 (+3%) sans déclencher de réévaluation.
    drifted_current = baseline_stock.model_copy(update={"price": 103.0})
    entry = CatalogEntry(
        symbol="AAPL",
        stock=drifted_current,
        evaluation=_sample_catalog_entry("AAPL", price=100.0).evaluation,
        evaluation_baseline=EvaluationBaseline.from_stock(baseline_stock),
        updated_at=now - timedelta(days=1),
        evaluation_updated_at=eval_ts,
    )

    # Dérive cumulée 100 -> 105.5 (+5.5% vs baseline, +2.4% vs existing.stock).
    assert should_refresh_gemini(
        entry, drifted_current.model_copy(update={"price": 105.5}), now=now
    ) == (True, "price_delta")

    # Passage d'une date de résultats entre eval_ts et now.
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"earnings_date": now - timedelta(days=1)}),
        now=now,
    ) == (True, "earnings_passed")
    # Date de résultats antérieure à eval_ts ou future -> ignorée.
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"earnings_date": eval_ts - timedelta(days=1)}),
        now=now,
    ) == (False, "fresh")
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"earnings_date": now + timedelta(days=10)}),
        now=now,
    ) == (False, "fresh")

    # Écart relatif de PER fwd >= 15%.
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"forward_pe": 23.0}),
        now=now,
    ) == (True, "forward_pe_delta")
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"forward_pe": 22.9}),
        now=now,
    ) == (False, "fresh")
    # PER négatif ou None -> ignoré.
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"forward_pe": -5.0}),
        now=now,
    ) == (False, "fresh")

    # Écart absolu de croissance >= 5 points (0.05 en ratio yfinance).
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"revenue_growth": 0.15}),
        now=now,
    ) == (True, "growth_delta")
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"earnings_growth": 0.069}),
        now=now,
    ) == (True, "growth_delta")
    assert should_refresh_gemini(
        entry,
        baseline_stock.model_copy(update={"revenue_growth": 0.149, "earnings_growth": 0.169}),
        now=now,
    ) == (False, "fresh")


def test_should_refresh_gemini_24h_cooldown_and_crash_bypass() -> None:
    now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    recent_eval_ts = now - timedelta(hours=6)
    base_stock = StockData(
        symbol="NVDA",
        name="NVIDIA",
        price=100.0,
        currency="USD",
        quote_type="EQUITY",
        forward_pe=20.0,
        revenue_growth=0.20,
        earnings_growth=0.25,
    )
    entry = CatalogEntry(
        symbol="NVDA",
        stock=base_stock,
        evaluation=_sample_catalog_entry("NVDA", price=100.0).evaluation,
        evaluation_baseline=EvaluationBaseline.from_stock(base_stock),
        updated_at=recent_eval_ts,
        evaluation_updated_at=recent_eval_ts,
    )

    # Yo-yo intraday (< 24h) : +6% prix, PER et croissance bloqués par le cooldown.
    assert should_refresh_gemini(
        entry, base_stock.model_copy(update={"price": 106.0}), now=now
    ) == (False, "fresh")
    assert should_refresh_gemini(
        entry, base_stock.model_copy(update={"forward_pe": 25.0}), now=now
    ) == (False, "fresh")
    assert should_refresh_gemini(
        entry, base_stock.model_copy(update={"revenue_growth": 0.30}), now=now
    ) == (False, "fresh")

    # Krach (-15% ou +15%) : passe-droit immédiat malgré le cooldown de 24h.
    assert should_refresh_gemini(
        entry, base_stock.model_copy(update={"price": 85.0}), now=now
    ) == (True, "price_delta")
    assert should_refresh_gemini(
        entry, base_stock.model_copy(update={"price": 115.0}), now=now
    ) == (True, "price_delta")

    # Publication de résultats : passe-droit immédiat malgré le cooldown de 24h.
    assert should_refresh_gemini(
        entry,
        base_stock.model_copy(update={"earnings_date": now - timedelta(hours=1)}),
        now=now,
    ) == (True, "earnings_passed")


def test_refresh_catalog_skips_gemini_and_writes_when_all_fresh_returns_200(
    tmp_path: Path,
) -> None:
    class _SpyCatalogStore(JsonCatalogStore):
        def __init__(self, directory: Path) -> None:
            super().__init__(directory)
            self.save_calls: list[str] = []

        def save_entry(self, entry: CatalogEntry) -> None:
            self.save_calls.append(entry.symbol)
            super().save_entry(entry)

    catalog_store = _SpyCatalogStore(tmp_path / "catalog-all-fresh")
    original_aapl_dt = datetime.now(UTC) - timedelta(days=2)
    original_msft_dt = datetime.now(UTC) - timedelta(days=6, hours=12)
    catalog_store.save_entry(
        _sample_catalog_entry("AAPL", price=200.0, score=81, updated_at=original_aapl_dt)
    )
    catalog_store.save_entry(
        _sample_catalog_entry("MSFT", price=400.0, score=74, updated_at=original_msft_dt)
    )
    catalog_store.save_calls.clear()

    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="MSFT", shares=1.0),
        ]
    )
    market_data = _FakeMarketDataProvider(
        {
            # Variations < 5 % (AAPL +2.5 %, MSFT -4.0 %).
            "AAPL": StockData(symbol="AAPL", name="Apple", price=205.0),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=384.0),
        }
    )
    evaluator = _FakeContextEvaluator()
    alert_store = JsonAlertStateStore(directory=tmp_path / "alerts")
    secret = "refresh-secret-all-fresh"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        alert_state_store=alert_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "status": "ok",
        "include_gemini": True,
        "active_count": 2,
        "updated": [],
        "market_updated": ["AAPL", "MSFT"],
        "market_skipped_cooldown": 0,
        "gemini_updated": {
            "missing": 0,
            "ttl_expired": 0,
            "earnings_passed": 0,
            "price_delta": 0,
            "forward_pe_delta": 0,
            "growth_delta": 0,
        },
        "gemini_skipped": 2,
        "deleted": [],
        "errors": [],
        "alerts": {"sent": 0, "triggered": 0, "skipped": 0, "errors": []},
    }
    assert evaluator.calls == []
    assert catalog_store.save_calls == ["AAPL", "MSFT"]

    # Les cours frais sont persistés mais l'évaluation et son horodatage restent intacts.
    aapl_entry = catalog_store.get_entry("AAPL")
    msft_entry = catalog_store.get_entry("MSFT")
    assert aapl_entry is not None and aapl_entry.stock.price == 205.0
    assert aapl_entry.market_updated_at is not None and aapl_entry.market_updated_at > original_aapl_dt
    assert aapl_entry.evaluation_updated_at == original_aapl_dt
    assert aapl_entry.evaluation is not None and aapl_entry.evaluation.score == 81
    assert msft_entry is not None and msft_entry.stock.price == 384.0
    assert msft_entry.market_updated_at is not None and msft_entry.market_updated_at > original_msft_dt
    assert msft_entry.evaluation_updated_at == original_msft_dt
    assert msft_entry.evaluation is not None and msft_entry.evaluation.score == 74


def test_refresh_catalog_triggers_gemini_on_price_delta_and_ttl_expired(
    tmp_path: Path,
) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-smart-triggers")
    recent_dt = datetime.now(UTC) - timedelta(days=1)
    expired_dt = datetime.now(UTC) - timedelta(days=15, minutes=5)
    catalog_store.save_entry(
        _sample_catalog_entry("UP5", price=100.0, score=70, updated_at=recent_dt)
    )
    catalog_store.save_entry(
        _sample_catalog_entry("DOWN6", price=100.0, score=75, updated_at=recent_dt)
    )
    catalog_store.save_entry(
        _sample_catalog_entry(
            "STALE",
            price=50.0,
            score=65,
            verdict="CONSERVER",
            updated_at=expired_dt,
        )
    )
    catalog_store.save_entry(
        _sample_catalog_entry("CALM", price=100.0, score=88, updated_at=recent_dt)
    )

    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="UP5", shares=1.0),
            PortfolioPosition(symbol="DOWN6", shares=1.0),
            PortfolioPosition(symbol="STALE", shares=1.0),
            PortfolioPosition(symbol="CALM", shares=1.0),
        ]
    )
    market_data = _FakeMarketDataProvider(
        {
            "UP5": StockData(symbol="UP5", name="Up5 Corp", price=105.0),
            "DOWN6": StockData(symbol="DOWN6", name="Down6 Corp", price=94.0),
            "STALE": StockData(symbol="STALE", name="Stale Corp", price=50.0),
            "CALM": StockData(symbol="CALM", name="Calm Corp", price=102.0),
        }
    )
    evaluator = _FakeContextEvaluator()
    secret = "refresh-secret-smart-triggers"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["include_gemini"] is True
    assert body["active_count"] == 4
    assert body["updated"] == ["DOWN6", "STALE", "UP5"]
    assert body["market_updated"] == ["CALM", "DOWN6", "STALE", "UP5"]
    assert body["market_skipped_cooldown"] == 0
    assert body["gemini_updated"] == {
        "missing": 0,
        "ttl_expired": 1,
        "earnings_passed": 0,
        "price_delta": 2,
        "forward_pe_delta": 0,
        "growth_delta": 0,
    }
    assert body["gemini_skipped"] == 1
    assert body["deleted"] == []
    assert body["errors"] == []

    assert evaluator.calls == [("DOWN6", None), ("STALE", None), ("UP5", None)]

    up5_entry = catalog_store.get_entry("UP5")
    down6_entry = catalog_store.get_entry("DOWN6")
    stale_entry = catalog_store.get_entry("STALE")
    calm_entry = catalog_store.get_entry("CALM")
    assert up5_entry is not None and up5_entry.stock.price == 105.0
    assert up5_entry.evaluation is not None and up5_entry.evaluation.model == "gemini-test"
    assert down6_entry is not None and down6_entry.stock.price == 94.0
    assert down6_entry.evaluation is not None and down6_entry.evaluation.model == "gemini-test"
    assert stale_entry is not None and stale_entry.stock.price == 50.0
    assert stale_entry.updated_at > expired_dt
    assert calm_entry is not None and calm_entry.stock.price == 102.0
    assert calm_entry.market_updated_at is not None and calm_entry.market_updated_at > recent_dt
    assert calm_entry.evaluation_updated_at == recent_dt
    assert calm_entry.evaluation is not None and calm_entry.evaluation.score == 88


def test_refresh_catalog_counts_earnings_forward_pe_and_growth_reasons(
    tmp_path: Path,
) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-fundamental-triggers")
    now = datetime.now(UTC)
    recent_dt = now - timedelta(days=2)
    earnings_passed_dt = now - timedelta(hours=6)

    base_eval = _sample_catalog_entry("EARN", price=100.0, score=72, updated_at=recent_dt).evaluation
    catalog_store.save_entry(
        CatalogEntry(
            symbol="EARN",
            stock=StockData(
                symbol="EARN",
                name="Earn Corp",
                price=100.0,
                earnings_date=earnings_passed_dt,
            ),
            evaluation=base_eval,
            updated_at=recent_dt,
            market_updated_at=recent_dt,
            evaluation_updated_at=recent_dt,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="PEJUMP",
            stock=StockData(
                symbol="PEJUMP",
                name="PE Jump Corp",
                price=100.0,
                forward_pe=20.0,
            ),
            evaluation=base_eval,
            updated_at=recent_dt,
            market_updated_at=recent_dt,
            evaluation_updated_at=recent_dt,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="GROW",
            stock=StockData(
                symbol="GROW",
                name="Grow Corp",
                price=100.0,
                revenue_growth=0.10,
            ),
            evaluation=base_eval,
            updated_at=recent_dt,
            market_updated_at=recent_dt,
            evaluation_updated_at=recent_dt,
        )
    )

    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="EARN", shares=1.0),
            PortfolioPosition(symbol="PEJUMP", shares=1.0),
            PortfolioPosition(symbol="GROW", shares=1.0),
        ]
    )
    market_data = _FakeMarketDataProvider(
        {
            "EARN": StockData(
                symbol="EARN",
                name="Earn Corp",
                price=100.0,
                earnings_date=earnings_passed_dt,
            ),
            "PEJUMP": StockData(
                symbol="PEJUMP",
                name="PE Jump Corp",
                price=100.0,
                forward_pe=30.0,
            ),
            "GROW": StockData(
                symbol="GROW",
                name="Grow Corp",
                price=100.0,
                revenue_growth=0.25,
            ),
        }
    )
    evaluator = _FakeContextEvaluator()
    secret = "refresh-secret-fundamental-triggers"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["updated"] == ["EARN", "GROW", "PEJUMP"]
    assert body["gemini_updated"] == {
        "missing": 0,
        "ttl_expired": 0,
        "earnings_passed": 1,
        "price_delta": 0,
        "forward_pe_delta": 1,
        "growth_delta": 1,
    }
    assert body["gemini_skipped"] == 0
    assert body["errors"] == []


def test_monthly_run_uses_catalog_cache_hit_with_zero_market_and_gemini_calls(
    tmp_path: Path,
) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-monthly-hit")
    catalog_store.save_entry(_sample_catalog_entry("AAPL", price=200.0, score=85))
    catalog_store.save_entry(_sample_catalog_entry("MSFT", price=400.0, score=72))

    profile_alice = _sample_profile(
        profile_id="alice",
        max_position_pct=45.0,
        positions=[
            PortfolioPosition(symbol="AAPL", shares=3.0),  # 600 (60% > 45%)
            PortfolioPosition(symbol="MSFT", shares=0.5),  # 200 (20%)
        ],
        cash=200.0,  # total = 1000
    )
    profile_bob = _sample_profile(
        profile_id="bob",
        max_position_pct=60.0,
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],  # 200 (50% <= 60%)
        cash=200.0,  # total = 400
    )
    market_data = _FakeMarketDataProvider({})
    evaluator = _FakeContextEvaluator()
    secret = "monthly-secret-cache-hit"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile_alice, profile_bob])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    # Cache hit complet : 0 appel yfinance et 0 appel Gemini.
    assert market_data.requested_symbols == []
    assert evaluator.calls == []


def test_monthly_run_cache_miss_populates_shared_catalog_and_never_pollutes_on_yfinance_error(
    tmp_path: Path,
) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-monthly-miss")

    # Alice et Bob détiennent tous les deux AAPL (cache miss initial) ; Charlie a un ticker invalide.
    profile_alice = _sample_profile(
        profile_id="alice",
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
        cash=100.0,
    )
    profile_bob = _sample_profile(
        profile_id="bob",
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
        cash=50.0,
    )
    profile_charlie = _sample_profile(
        profile_id="charlie",
        positions=[PortfolioPosition(symbol="UNKNOWN", shares=1.0)],
        cash=0.0,
    )
    market_data = _FakeMarketDataProvider(
        stocks={"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)},
        errors={"UNKNOWN": StockNotFoundError("Ticker inconnu")},
    )
    evaluator = _FakeContextEvaluator()
    secret = "monthly-secret-cache-miss"
    app = create_app(
        store=_FakePortfolioStore(
            PreferencesConfig(profiles=[profile_alice, profile_bob, profile_charlie])
        ),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "partial_error"
    assert body["profiles_succeeded"] == 2
    assert body["profiles_failed"] == 1

    # AAPL n'est récupéré et évalué qu'une seule fois puis réutilisé pour Bob ;
    # UNKNOWN échoue sur yfinance -> 0 appel Gemini et 0 écriture au catalogue.
    assert market_data.requested_symbols == ["AAPL", "UNKNOWN"]
    assert evaluator.calls == [("AAPL", None)]
    assert catalog_store.list_symbols() == {"AAPL"}


def test_monthly_run_partial_yfinance_error_without_catalog_pollution(
    tmp_path: Path,
) -> None:
    secret_not_found = "YF_SECRET_NOT_FOUND_111"
    secret_market_err = "YF_SECRET_MARKET_ERR_222"
    catalog_store = JsonCatalogStore(tmp_path / "catalog-partial-yf")

    profile = _sample_profile(
        profile_id="alice",
        name="Alice",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),  # 2 * 200 = 400
            PortfolioPosition(symbol="BADTICK", shares=3.0),  # StockNotFoundError
            PortfolioPosition(symbol="MSFT", shares=1.0),  # 1 * 400 = 400
            PortfolioPosition(symbol="DOWNYF", shares=1.0),  # MarketDataError
        ],
        cash=200.0,  # total valorisé = 400 + 400 + 200 = 1000
    )
    market_data = _FakeMarketDataProvider(
        stocks={
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0),
        },
        errors={
            "BADTICK": StockNotFoundError(f"Ticker introuvable {secret_not_found}"),
            "DOWNYF": MarketDataError(f"Yahoo Finance indisponible {secret_market_err}"),
        },
    )
    evaluator = _FakeContextEvaluator()
    secret = "monthly-secret-partial-yf"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    assert secret_not_found not in response.text
    assert secret_market_err not in response.text

    body = response.json()
    assert body["status"] == "partial_error"
    assert body["profiles_total"] == 1
    assert body["profiles_succeeded"] == 1
    assert body["profiles_failed"] == 0
    assert len(body["errors"]) == 2
    assert any(err.startswith("alice/BADTICK:") for err in body["errors"])
    assert any(err.startswith("alice/DOWNYF:") for err in body["errors"])

    profile_result = body["results"][0]
    assert profile_result["profile_id"] == "alice"
    assert profile_result["status"] == "ok"
    assert profile_result["evaluated_symbols"] == ["AAPL", "MSFT"]
    assert set(profile_result["symbol_errors"]) == {"BADTICK", "DOWNYF"}
    assert profile_result["error"] is None

    # Aucun appel Gemini ni écriture catalogue pour les tickers en échec yfinance.
    assert evaluator.calls == [("AAPL", None), ("MSFT", None)]
    assert catalog_store.list_symbols() == {"AAPL", "MSFT"}


def test_cached_google_auth_request_isolates_default_transport_per_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.auth.transport import requests as google_auth_requests

    class _FakeResponse:
        status = 200
        headers = {"Cache-Control": "no-store"}
        data = b"{}"

    created_transports: list[_FakeThreadTransport] = []
    creation_lock = threading.Lock()

    class _FakeThreadTransport:
        def __init__(self) -> None:
            self.calling_thread_ids: list[int] = []
            with creation_lock:
                created_transports.append(self)

        def __call__(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
            self.calling_thread_ids.append(threading.get_ident())
            return _FakeResponse()

    monkeypatch.setattr(google_auth_requests, "Request", _FakeThreadTransport)

    cached_request = _CachedGoogleAuthRequest(clock=lambda: 100.0)
    worker_count = 3
    barrier = threading.Barrier(worker_count)
    thread_transports: dict[int, list[int]] = {}
    results_lock = threading.Lock()
    thread_errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            tid = threading.get_ident()
            barrier.wait(timeout=5.0)
            cached_request(f"https://example.test/certs/{idx}/a", method="GET")
            first_transport = cached_request._get_transport()
            cached_request(f"https://example.test/certs/{idx}/b", method="GET")
            second_transport = cached_request._get_transport()
            with results_lock:
                thread_transports[tid] = [id(first_transport), id(second_transport)]
        except BaseException as exc:  # pragma: no cover - remonte l'échec du thread
            with results_lock:
                thread_errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(worker_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)

    assert thread_errors == []
    assert len(created_transports) == worker_count
    assert len(thread_transports) == worker_count

    # Chaque thread réutilise son propre transport sans jamais le partager avec un autre thread.
    unique_transport_ids: set[int] = set()
    for tid, ids in thread_transports.items():
        assert ids[0] == ids[1]
        unique_transport_ids.add(ids[0])
    assert len(unique_transport_ids) == worker_count
    for transport in created_transports:
        assert len(transport.calling_thread_ids) == 2
        assert len(set(transport.calling_thread_ids)) == 1


def test_cached_google_auth_request_bounds_cache_size_and_purges_expired_entries() -> None:
    class _FakeResponse:
        def __init__(self, max_age: int, body: bytes) -> None:
            self.status = 200
            self.headers = {"Cache-Control": f"public, max-age={max_age}"}
            self.data = body

    assert OIDC_CERTS_MAX_CACHE_ENTRIES >= 1

    # 1. Éviction LRU au-delà du plafond max_cache_entries.
    now = [100.0]
    calls: list[str] = []

    def _lru_transport(url: str, **_kwargs: Any) -> _FakeResponse:
        calls.append(url)
        return _FakeResponse(max_age=300, body=url.encode("ascii"))

    lru_cache = _CachedGoogleAuthRequest(
        transport=_lru_transport,
        clock=lambda: now[0],
        max_cache_entries=2,
    )
    url_1 = "https://example.test/certs/1"
    url_2 = "https://example.test/certs/2"
    url_3 = "https://example.test/certs/3"

    r1 = lru_cache(url_1)
    lru_cache(url_2)
    # Lecture sur url_1 : la rend la plus récemment utilisée ; url_2 devient la cible d'éviction.
    assert lru_cache(url_1) is r1
    assert calls == [url_1, url_2]

    r3 = lru_cache(url_3)
    assert len(lru_cache._cache) == 2
    assert list(lru_cache._cache.keys()) == [url_1, url_3]

    # url_1 et url_3 restent en cache ; url_2 a été évincée et déclenche un nouvel appel réseau.
    assert lru_cache(url_1) is r1
    assert lru_cache(url_3) is r3
    assert calls == [url_1, url_2, url_3]

    lru_cache(url_2)
    assert calls == [url_1, url_2, url_3, url_2]
    assert len(lru_cache._cache) == 2

    # 2. Purge des entrées expirées lors d'une nouvelle écriture.
    purge_now = [500.0]
    ttls = {
        "https://example.test/certs/short-a": 10,
        "https://example.test/certs/short-b": 10,
        "https://example.test/certs/fresh": 300,
    }

    def _purge_transport(url: str, **_kwargs: Any) -> _FakeResponse:
        return _FakeResponse(max_age=ttls[url], body=url.encode("ascii"))

    purge_cache = _CachedGoogleAuthRequest(
        transport=_purge_transport,
        clock=lambda: purge_now[0],
        max_cache_entries=4,
    )
    purge_cache("https://example.test/certs/short-a")
    purge_cache("https://example.test/certs/short-b")
    assert len(purge_cache._cache) == 2

    purge_now[0] += 15.0
    purge_cache("https://example.test/certs/fresh")
    assert list(purge_cache._cache.keys()) == ["https://example.test/certs/fresh"]


def test_refresh_catalog_uses_dedicated_oidc_audience_and_logs_actual_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv(MONTHLY_JOB_SECRET_ENV_VAR, raising=False)
    monkeypatch.delenv(MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR, raising=False)
    monkeypatch.delenv(CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR, raising=False)
    monkeypatch.delenv(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, raising=False)

    monthly_audience = "https://portfolio.example.run.app/jobs/monthly-run"
    refresh_audience = "https://portfolio.example.run.app/jobs/refresh-catalog"
    expected_email = "scheduler@my-project.iam.gserviceaccount.com"
    seen_audiences: list[str] = []

    def _verifier(token: str, audience: str) -> dict[str, Any]:
        seen_audiences.append(audience)
        if token == "token-for-refresh" and audience == refresh_audience:
            return {
                "iss": "https://accounts.google.com",
                "email": expected_email,
                "email_verified": True,
            }
        if token == "token-wrong-email" and audience == refresh_audience:
            return {
                "iss": "https://accounts.google.com",
                "email": "attacker@evil.example.com",
                "email_verified": True,
            }
        raise ValueError(f"Audience invalide : {audience}")

    store = _FakePortfolioStore(
        PreferencesConfig(
            profiles=[_sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])]
        )
    )
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}
    )

    # 1. Via argument explicite catalog_refresh_oidc_audience.
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(tmp_path / "catalog-dedicated-arg"),
        market_data=market_data,
        evaluator=_FakeContextEvaluator(),
        monthly_job_oidc_audience=monthly_audience,
        catalog_refresh_oidc_audience=refresh_audience,
        monthly_job_oidc_email=expected_email,
        oidc_verifier=_verifier,
    )
    client = TestClient(app)

    # Rejet 403 si le jeton porte l'audience de /jobs/monthly-run + log mentionnant /jobs/refresh-catalog.
    with caplog.at_level(logging.WARNING, logger="portfolio_tracker.web"):
        caplog.clear()
        rejected = client.post(
            "/jobs/refresh-catalog",
            headers={"Authorization": "Bearer token-for-monthly"},
        )
    assert rejected.status_code == 403
    assert seen_audiences[-1] == refresh_audience
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any("/jobs/refresh-catalog" in msg for msg in warning_messages)
    assert all("/jobs/monthly-run" not in msg for msg in warning_messages)

    # Rejet 403 sur claims non autorisés + log mentionnant /jobs/refresh-catalog.
    with caplog.at_level(logging.WARNING, logger="portfolio_tracker.web"):
        caplog.clear()
        unauthorized = client.post(
            "/jobs/refresh-catalog",
            headers={"Authorization": "Bearer token-wrong-email"},
        )
    assert unauthorized.status_code == 403
    claims_warnings = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any("/jobs/refresh-catalog" in msg for msg in claims_warnings)
    assert all("/jobs/monthly-run" not in msg for msg in claims_warnings)

    # Acceptation 200 avec un jeton valide pour l'audience dédiée.
    accepted = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={"Authorization": "Bearer token-for-refresh"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["updated"] == ["AAPL"]

    # 2. Via variable d'environnement CATALOG_REFRESH_OIDC_AUDIENCE.
    monkeypatch.setenv(MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR, monthly_audience)
    monkeypatch.setenv(CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR, refresh_audience)
    monkeypatch.setenv(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, expected_email)
    env_app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(tmp_path / "catalog-dedicated-env"),
        market_data=market_data,
        evaluator=_FakeContextEvaluator(),
        oidc_verifier=_verifier,
    )
    env_client = TestClient(env_app)
    assert (
        env_client.post(
            "/jobs/refresh-catalog",
            headers={"Authorization": "Bearer token-for-monthly"},
        ).status_code
        == 403
    )
    env_ok = env_client.post(
        "/jobs/refresh-catalog",
        headers={"Authorization": "Bearer token-for-refresh"},
    )
    assert env_ok.status_code == 200
    assert seen_audiences[-1] == refresh_audience


def test_refresh_catalog_does_not_fallback_to_monthly_oidc_audience_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv(MONTHLY_JOB_SECRET_ENV_VAR, raising=False)
    monkeypatch.delenv(CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR, raising=False)
    monkeypatch.delenv(MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR, raising=False)
    monkeypatch.delenv(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, raising=False)

    monthly_audience = "https://portfolio.example.run.app/jobs/monthly-run"
    expected_email = "scheduler@my-project.iam.gserviceaccount.com"
    seen_audiences: list[str] = []

    def _verifier(token: str, audience: str) -> dict[str, Any]:
        seen_audiences.append(audience)
        if token == "valid-monthly-token" and audience == monthly_audience:
            return {
                "iss": "https://accounts.google.com",
                "email": expected_email,
                "email_verified": True,
            }
        raise ValueError("Token invalide")

    store = _FakePortfolioStore(
        PreferencesConfig(
            profiles=[_sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])]
        )
    )
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}
    )

    # Aucun repli vers MONTHLY_JOB_OIDC_AUDIENCE si CATALOG_REFRESH_OIDC_AUDIENCE est absent/blanc :
    # l'endpoint reste fail-closed (403) et un jeton mensuel ne débloque pas /jobs/refresh-catalog.
    monkeypatch.setenv(CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR, "   ")
    monkeypatch.setenv(MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR, monthly_audience)
    monkeypatch.setenv(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, expected_email)
    isolated_app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(tmp_path / "catalog-isolated"),
        market_data=market_data,
        evaluator=_FakeContextEvaluator(),
        oidc_verifier=_verifier,
    )
    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        caplog.clear()
        denied_without_refresh_aud = TestClient(isolated_app).post(
            "/jobs/refresh-catalog",
            headers={"Authorization": "Bearer valid-monthly-token"},
        )
    assert denied_without_refresh_aud.status_code == 403
    assert seen_audiences == []
    assert any(
        CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR in rec.getMessage()
        and MONTHLY_JOB_OIDC_EMAIL_ENV_VAR in rec.getMessage()
        for rec in caplog.records
    )

    # Fail-closed (403) si CATALOG_REFRESH_OIDC_AUDIENCE est défini sans MONTHLY_JOB_OIDC_EMAIL.
    monkeypatch.delenv(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, raising=False)
    monkeypatch.setenv(
        CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR,
        "https://portfolio.example.run.app/jobs/refresh-catalog",
    )
    fail_closed_app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(tmp_path / "catalog-fail-closed"),
        market_data=market_data,
        evaluator=_FakeContextEvaluator(),
        oidc_verifier=_verifier,
    )
    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        caplog.clear()
        denied = TestClient(fail_closed_app).post(
            "/jobs/refresh-catalog",
            headers={"Authorization": "Bearer valid-monthly-token"},
        )
    assert denied.status_code == 403
    assert any(
        CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR in rec.getMessage()
        and MONTHLY_JOB_OIDC_EMAIL_ENV_VAR in rec.getMessage()
        for rec in caplog.records
    )


def test_monthly_run_ignores_expired_catalog_entry_and_recomputes_on_the_fly(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    catalog_store = JsonCatalogStore(tmp_path / "catalog-monthly-ttl")
    # AAPL est expiré (> 7 jours) : doit être ignoré et recalculé à la volée.
    catalog_store.save_entry(
        _sample_catalog_entry(
            "AAPL",
            price=100.0,
            score=35,
            verdict="VENDRE",
            updated_at=now - timedelta(days=10),
        )
    )
    # MSFT est frais (< 7 jours) : doit être servi depuis le catalogue sans appel externe.
    catalog_store.save_entry(
        _sample_catalog_entry(
            "MSFT",
            price=400.0,
            score=82,
            verdict="ACHAT",
            updated_at=now - timedelta(hours=2),
        )
    )

    profile = _sample_profile(
        profile_id="alice",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),  # 2 * 250 = 500 (recalculé)
            PortfolioPosition(symbol="MSFT", shares=1.0),  # 1 * 400 = 400 (cache frais)
        ],
        cash=100.0,  # total = 1000
    )
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=250.0, currency="USD")}
    )
    evaluator = _FakeContextEvaluator()
    secret = "monthly-secret-ttl"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
        catalog_max_age=timedelta(days=7),
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    # Seul AAPL (expiré) déclenche market_data + Gemini ; MSFT reste sur cache hit.
    assert market_data.requested_symbols == ["AAPL"]
    assert evaluator.calls == [("AAPL", None)]

    # L'entrée AAPL du catalogue a été réécrite avec le nouveau cours et une date fraîche.
    refreshed_aapl = catalog_store.get_entry("AAPL")
    assert refreshed_aapl is not None
    assert refreshed_aapl.stock.price == 250.0
    assert refreshed_aapl.updated_at >= now


def test_lazy_gemini_evaluator_receives_market_data_provider(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from portfolio_tracker.contracts import DiversificationIdea, DiversificationSuggestions

    class _FakeGeminiEvaluatorAndSuggester(_FakeContextEvaluator):
        def __init__(self, *, market_data: Any = None) -> None:
            super().__init__()
            self.market_data = market_data
            self.suggest_calls: int = 0

        def suggest_diversification(
            self,
            *,
            held_positions: Sequence[Any],
            watchlist_positions: Sequence[Any],
            strategy: str,
            max_position_pct: float,
            include_etfs: bool = True,
        ) -> DiversificationSuggestions:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct, include_etfs)
            self.suggest_calls += 1
            return DiversificationSuggestions(
                ideas=[
                    DiversificationIdea(
                        symbol="JNJ",
                        name="Johnson & Johnson",
                        sector="Santé",
                        rationale="Exposition défensive.",
                    ),
                    DiversificationIdea(
                        symbol="ASML.AS",
                        name="ASML",
                        sector="Tech EU",
                        rationale="Leader lithographie.",
                    ),
                    DiversificationIdea(
                        symbol="MC.PA",
                        name="LVMH",
                        sector="Luxe",
                        rationale="Luxe mondial.",
                    ),
                ],
                model="gemini-test",
            )

    init_kwargs: list[dict[str, Any]] = []
    created_instances: list[_FakeGeminiEvaluatorAndSuggester] = []

    def _fake_gemini_factory(*args: Any, **kwargs: Any) -> _FakeGeminiEvaluatorAndSuggester:
        assert args == ()
        init_kwargs.append(kwargs)
        instance = _FakeGeminiEvaluatorAndSuggester(market_data=kwargs.get("market_data"))
        created_instances.append(instance)
        return instance

    from google.oauth2 import id_token

    monkeypatch.setenv("PWA_SESSION_SECRET", "test-pwa-session-secret-0123456789")
    monkeypatch.setattr("portfolio_tracker.web.GeminiStockEvaluator", _fake_gemini_factory)
    monkeypatch.setattr(
        id_token,
        "verify_oauth2_token",
        lambda *_args, **_kwargs: {
            "iss": "https://accounts.google.com",
            "email": "alice@example.com",
            "email_verified": True,
        },
    )

    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    fake_market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0, currency="USD"),
        }
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime.now(UTC)
    for sym, price in (("AAPL", 200.0), ("MSFT", 400.0)):
        catalog_store.save_entry(
            CatalogEntry(
                symbol=sym,
                stock=StockData(symbol=sym, name=sym, price=price, currency="USD"),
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
        market_data=fake_market_data,
        google_oauth_client_id="test-client-id",
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp_eval = client.post("/api/eval/NVDA")
    assert resp_eval.status_code == 200
    assert len(init_kwargs) == 1
    assert init_kwargs[0].get("market_data") is fake_market_data
    assert created_instances[0].market_data is fake_market_data
    assert [sym for sym, _ in created_instances[0].calls] == ["NVDA"]

    # L'instance exposant suggest_diversification doit être réutilisée sans nouvelle instanciation.
    resp_suggest = client.post("/api/suggest")
    assert resp_suggest.status_code == 200
    assert len(init_kwargs) == 1
    assert created_instances[0].suggest_calls == 1
    assert any(idea["symbol"] == "JNJ" for idea in resp_suggest.json()["ideas"])


def test_lazy_suggester_receives_market_data_when_custom_evaluator_lacks_suggest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from portfolio_tracker.contracts import DiversificationIdea, DiversificationSuggestions

    class _FakeGeminiSuggester:
        def __init__(self, *, market_data: Any = None) -> None:
            self.market_data = market_data
            self.suggest_calls: int = 0

        def suggest_diversification(
            self,
            *,
            held_positions: Sequence[Any],
            watchlist_positions: Sequence[Any],
            strategy: str,
            max_position_pct: float,
            include_etfs: bool = True,
        ) -> DiversificationSuggestions:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct, include_etfs)
            self.suggest_calls += 1
            return DiversificationSuggestions(
                ideas=[
                    DiversificationIdea(
                        symbol="ASML.AS",
                        name="ASML",
                        sector="Tech EU",
                        rationale="Leader lithographie.",
                    ),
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
                        rationale="Luxe mondial.",
                    ),
                ],
                model="gemini-test",
            )

    init_kwargs: list[dict[str, Any]] = []
    created_instances: list[_FakeGeminiSuggester] = []

    def _fake_gemini_factory(*args: Any, **kwargs: Any) -> _FakeGeminiSuggester:
        assert args == ()
        init_kwargs.append(kwargs)
        instance = _FakeGeminiSuggester(market_data=kwargs.get("market_data"))
        created_instances.append(instance)
        return instance

    from google.oauth2 import id_token

    monkeypatch.setenv("PWA_SESSION_SECRET", "test-pwa-session-secret-0123456789")
    monkeypatch.setattr("portfolio_tracker.web.GeminiStockEvaluator", _fake_gemini_factory)
    monkeypatch.setattr(
        id_token,
        "verify_oauth2_token",
        lambda *_args, **_kwargs: {
            "iss": "https://accounts.google.com",
            "email": "alice@example.com",
            "email_verified": True,
        },
    )

    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    fake_market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
        }
    )
    # _FakeContextEvaluator n'expose pas suggest_diversification : _get_suggester() doit
    # instancier GeminiStockEvaluator(market_data=fake_market_data).
    custom_evaluator = _FakeContextEvaluator()
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime.now(UTC)
    for sym, price in (("AAPL", 200.0), ("MSFT", 400.0)):
        catalog_store.save_entry(
            CatalogEntry(
                symbol=sym,
                stock=StockData(symbol=sym, name=sym, price=price, currency="USD"),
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
        market_data=fake_market_data,
        evaluator=custom_evaluator,
        google_oauth_client_id="test-client-id",
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    response = client.post("/api/suggest")
    assert response.status_code == 200
    assert len(init_kwargs) == 1
    assert init_kwargs[0].get("market_data") is fake_market_data
    assert created_instances[0].market_data is fake_market_data
    assert created_instances[0].suggest_calls == 1
    assert any(idea["symbol"] == "ASML.AS" for idea in response.json()["ideas"])


def test_lazy_gemini_evaluator_reuses_single_instance_for_advise(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

    class _FakeGeminiAllInOne(_FakeContextEvaluator):
        def __init__(self, *, market_data: Any = None) -> None:
            super().__init__()
            self.market_data = market_data
            self.advise_calls: int = 0

        def advise_portfolio(
            self,
            *,
            held_positions: Sequence[Any],
            watchlist_positions: Sequence[Any],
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
            self.advise_calls += 1
            return PortfolioAdvice(
                diagnosis="Portefeuille équilibré à diversifier en Santé.",
                recommendations=[
                    PortfolioAdviceItem(
                        action="ALLEGER",
                        symbol="AAPL",
                        name="Apple",
                        sector="Technology",
                        rationale="Alléger légèrement.",
                    ),
                    PortfolioAdviceItem(
                        action="RENFORCER",
                        symbol="MSFT",
                        name="Microsoft",
                        sector="Technology",
                        rationale="Renforcer MSFT.",
                    ),
                    PortfolioAdviceItem(
                        action="DIVERSIFIER",
                        symbol="JNJ",
                        name="Johnson & Johnson",
                        sector="Healthcare",
                        rationale="Ajouter Santé.",
                    ),
                ],
                model="gemini-test",
            )

    init_kwargs: list[dict[str, Any]] = []
    created_instances: list[_FakeGeminiAllInOne] = []

    def _fake_gemini_factory(*args: Any, **kwargs: Any) -> _FakeGeminiAllInOne:
        assert args == ()
        init_kwargs.append(kwargs)
        instance = _FakeGeminiAllInOne(market_data=kwargs.get("market_data"))
        created_instances.append(instance)
        return instance

    from google.oauth2 import id_token

    monkeypatch.setenv("PWA_SESSION_SECRET", "test-pwa-session-secret-0123456789")
    monkeypatch.setattr("portfolio_tracker.web.GeminiStockEvaluator", _fake_gemini_factory)
    monkeypatch.setattr(
        id_token,
        "verify_oauth2_token",
        lambda *_args, **_kwargs: {
            "iss": "https://accounts.google.com",
            "email": "alice@example.com",
            "email_verified": True,
        },
    )

    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    fake_market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0, currency="USD"),
        }
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = datetime.now(UTC)
    for sym, price in (("AAPL", 200.0), ("MSFT", 400.0)):
        catalog_store.save_entry(
            CatalogEntry(
                symbol=sym,
                stock=StockData(symbol=sym, name=sym, price=price, currency="USD"),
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
        market_data=fake_market_data,
        google_oauth_client_id="test-client-id",
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    assert client.post("/api/auth/google", json={"id_token": "alice-token"}).status_code == 200

    resp_eval = client.post("/api/eval/NVDA")
    assert resp_eval.status_code == 200
    assert len(init_kwargs) == 1

    resp_advise = client.post("/api/advise")
    assert resp_advise.status_code == 200
    assert len(init_kwargs) == 1
    assert created_instances[0].advise_calls == 1
    assert "Portefeuille équilibré" in resp_advise.json()["diagnosis"]


def test_resolve_ai_cooldown_seconds_valid_and_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AI_COOLDOWN_SECONDS_ENV_VAR, raising=False)
    assert DEFAULT_AI_COOLDOWN_SECONDS == 30.0
    assert resolve_ai_cooldown_seconds() == 30.0

    # Surcharge par argument explicite (prioritaire sur l'environnement).
    monkeypatch.setenv(AI_COOLDOWN_SECONDS_ENV_VAR, "60")
    assert resolve_ai_cooldown_seconds(12.5) == 12.5
    assert resolve_ai_cooldown_seconds(0) == 0.0

    # Surcharge par variable d'environnement.
    monkeypatch.setenv(AI_COOLDOWN_SECONDS_ENV_VAR, " 45.5 ")
    assert resolve_ai_cooldown_seconds() == 45.5

    monkeypatch.setenv(AI_COOLDOWN_SECONDS_ENV_VAR, "0")
    assert resolve_ai_cooldown_seconds() == 0.0

    for invalid_env in ("-0.1", "-10", "nan", "inf", "-inf", "abc", "true", "false"):
        monkeypatch.setenv(AI_COOLDOWN_SECONDS_ENV_VAR, invalid_env)
        with pytest.raises(ValueError, match=AI_COOLDOWN_SECONDS_ENV_VAR):
            resolve_ai_cooldown_seconds()

    for invalid_arg in (True, False, -0.1, -30.0, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match=AI_COOLDOWN_SECONDS_ENV_VAR):
            resolve_ai_cooldown_seconds(invalid_arg)


def test_refresh_catalog_evaluates_passive_alerts_with_cooldown(
    tmp_path: Path,
) -> None:
    profile = PortfolioProfile(
        id="alice",
        name="Alice",
        email="alice@example.com",
        strategy="Croissance",
        max_position_pct=25.0,
        snapshot=PortfolioSnapshot(
            updated_at=datetime(2026, 12, 16, 8, 0, tzinfo=UTC),
            positions=[PortfolioPosition(symbol="AAPL", shares=2)],
            cash=1000.0,
        ),
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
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
            updated_at=datetime(2026, 12, 16, 7, 0, tzinfo=UTC),
        )
    )
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=170.0, currency="USD")}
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

    alert_store = JsonAlertStateStore(directory=tmp_path / "alerts")
    inbox_store = InMemoryAlertInboxStore()
    secret = "refresh-alerts-secret"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        alert_state_store=alert_store,
        alert_inbox_store=inbox_store,
        market_data=market_data,
        evaluator=_UpgradingEvaluator(),
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    # 1er run : alerte REBALANCE (surpondération > 25 %) évaluée et persistée dans l'inbox
    resp1 = client.post("/jobs/refresh-catalog", headers={MONTHLY_JOB_SECRET_HEADER: secret})
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["alerts"]["triggered"] == 1
    assert body1["alerts"]["sent"] == 0
    assert body1["alerts"]["errors"] == []
    unread = inbox_store.list_unread("alice")
    assert len(unread) == 1
    assert unread[0].kind == "REBALANCE"
    assert unread[0].symbol == "AAPL"

    # 2e run immédiat : pas de nouveau franchissement de seuil -> aucune nouvelle alerte déclenchée
    resp2 = client.post("/jobs/refresh-catalog", headers={MONTHLY_JOB_SECRET_HEADER: secret})
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["alerts"]["triggered"] == 0
    assert body2["alerts"]["sent"] == 0
    assert len(inbox_store.list_unread("alice")) == 1


def test_spa_frontend_not_mounted_when_directory_absent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("PORTFOLIO_FRONTEND_DIR", str(tmp_path / "missing-dist"))
    app = create_app(store=_FakePortfolioStore(PreferencesConfig(profiles=[])))
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert client.get("/").status_code == 404


def test_spa_frontend_mounts_assets_and_fallback_without_shadowing_backend_routes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dist_dir = tmp_path / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html><body>PWA Shell</body></html>", encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('pwa');", encoding="utf-8")

    monkeypatch.setenv("PORTFOLIO_FRONTEND_DIR", str(dist_dir))
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[])),
        monthly_job_secret="job-secret",
    )
    client = TestClient(app)

    # Racine et routes SPA inconnues -> index.html
    root = client.get("/")
    assert root.status_code == 200
    assert "PWA Shell" in root.text

    spa_route = client.get("/actions/AAPL")
    assert spa_route.status_code == 200
    assert "PWA Shell" in spa_route.text

    # Assets statiques servis
    asset = client.get("/assets/app.js")
    assert asset.status_code == 200
    assert "console.log('pwa')" in asset.text

    # Routes backend jamais interceptées par le fallback SPA
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/unknown-endpoint").status_code in (401, 404)
    assert client.post("/jobs/monthly-run").status_code in (401, 403)


def test_spa_serves_security_headers_and_no_cache_on_pwa_shell_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dist_dir = tmp_path / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html><body>PWA Shell</body></html>", encoding="utf-8")
    (dist_dir / "sw.js").write_text("self.addEventListener('fetch', () => {});", encoding="utf-8")
    (dist_dir / "manifest.webmanifest").write_text('{"name":"Portfolio"}', encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('pwa');", encoding="utf-8")

    monkeypatch.setenv("PORTFOLIO_FRONTEND_DIR", str(dist_dir))
    app = create_app(store=_FakePortfolioStore(PreferencesConfig(profiles=[])))
    client = TestClient(app)

    for path in ("/", "/actions/AAPL", "/sw.js", "/manifest.webmanifest"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "no-cache, no-store, must-revalidate"
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("X-Frame-Options") == "DENY"
        assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
        assert resp.headers.get("Content-Security-Policy")

    asset_resp = client.get("/assets/app.js")
    assert asset_resp.status_code == 200
    assert asset_resp.headers.get("Cache-Control") != "no-cache, no-store, must-revalidate"
    assert asset_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert asset_resp.headers.get("X-Frame-Options") == "DENY"
    assert asset_resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert asset_resp.headers.get("Content-Security-Policy")

    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    assert health_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert health_resp.headers.get("X-Frame-Options") == "DENY"
    assert health_resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert health_resp.headers.get("Content-Security-Policy")


def test_refresh_catalog_records_job_usage_telemetry_and_skips_fresh_gemini(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    aapl_stock = StockData(
        symbol="AAPL",
        name="Apple Inc.",
        price=200.0,
        currency="USD",
        sector="Technology",
    )
    msft_stock = StockData(
        symbol="MSFT",
        name="Microsoft Corp.",
        price=410.0,
        currency="USD",
        sector="Technology",
    )
    fresh_eval = StockEvaluation(
        symbol="AAPL",
        score=80,
        verdict="ACHAT",
        comment="Position solide.",
        summary="Solidité financière.",
        strengths=["Marges"],
        risks=["Valorisation"],
        model="gemini-test",
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=aapl_stock,
            evaluation=fresh_eval,
            updated_at=now - timedelta(hours=1),
            market_updated_at=now - timedelta(hours=1),
            evaluation_updated_at=now - timedelta(hours=1),
        )
    )

    store = _FakePortfolioStore(
        PreferencesConfig(
            profiles=[
                PortfolioProfile(
                    id="alice",
                    name="Alice",
                    email="alice@example.com",
                    strategy="Croissance",
                    snapshot=PortfolioSnapshot(
                        positions=[
                            PortfolioPosition(symbol="AAPL", shares=1.0),
                            PortfolioPosition(symbol="MSFT", shares=1.0),
                            PortfolioPosition(symbol="BAD", shares=1.0),
                        ],
                        updated_at=now,
                    ),
                )
            ]
        )
    )
    usage_store = InMemoryApiUsageStore()
    market_data = _FakeMarketDataProvider(
        stocks={"AAPL": aapl_stock, "MSFT": msft_stock},
        errors={"BAD": StockNotFoundError("BAD introuvable")},
    )
    evaluator = _SimpleStockEvaluator()

    app = create_app(
        store=store,
        catalog_store=catalog_store,
        api_usage_store=usage_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret="job-secret",
    )
    client = TestClient(app)
    resp = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: "job-secret"},
    )
    assert resp.status_code == 200

    logs = usage_store.logs
    assert all(log.actor_type == "job" for log in logs)
    assert all(log.actor_id == "job:refresh-catalog" for log in logs)
    assert all(log.operation == "catalog_refresh" for log in logs)

    yf_logs = [log for log in logs if log.provider == "yfinance"]
    assert {(tuple(log.symbols), log.status) for log in yf_logs} == {
        (("AAPL",), "success"),
        (("MSFT",), "success"),
        (("BAD",), "error"),
    }
    bad_log = next(log for log in yf_logs if log.symbols == ["BAD"])
    assert bad_log.error_type == "StockNotFoundError"

    # AAPL a un verdict frais -> 0 appel Gemini ; BAD a échoué sur yfinance -> 0 appel Gemini.
    gemini_logs = [log for log in logs if log.provider == "gemini"]
    assert len(gemini_logs) == 1
    assert gemini_logs[0].symbols == ["MSFT"]
    assert gemini_logs[0].status == "success"


def test_monthly_run_records_job_usage_telemetry_and_skips_catalog_hits(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    aapl_stock = StockData(
        symbol="AAPL",
        name="Apple Inc.",
        price=200.0,
        currency="EUR",
        sector="Technology",
    )
    nvda_stock = StockData(
        symbol="NVDA",
        name="NVIDIA Corp.",
        price=135.0,
        currency="EUR",
        sector="Technology",
    )
    aapl_eval = StockEvaluation(
        symbol="AAPL",
        score=80,
        verdict="ACHAT",
        comment="Position solide.",
        summary="Solidité financière.",
        strengths=["Marges"],
        risks=["Valorisation"],
        model="gemini-test",
    )
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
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

    store = _FakePortfolioStore(
        PreferencesConfig(
            profiles=[
                PortfolioProfile(
                    id="alice",
                    name="Alice",
                    email="alice@example.com",
                    strategy="Croissance",
                    snapshot=PortfolioSnapshot(
                        positions=[
                            PortfolioPosition(symbol="AAPL", shares=1.0),
                            PortfolioPosition(symbol="NVDA", shares=2.0),
                        ],
                        updated_at=now,
                    ),
                )
            ]
        )
    )
    usage_store = InMemoryApiUsageStore()
    market_data = _FakeMarketDataProvider(stocks={"NVDA": nvda_stock})
    class _FailingUsageEvaluator:
        def evaluate(self, stock: StockData) -> StockEvaluation:
            raise EvaluationError(
                f"HTTP 503 pour {stock.symbol} ?key=AIzaSySecretMonthlyKey1234567890"
            )

    evaluator = _FailingUsageEvaluator()

    app = create_app(
        store=store,
        catalog_store=catalog_store,
        api_usage_store=usage_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret="job-secret",
    )
    client = TestClient(app)
    resp = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: "job-secret"},
    )
    assert resp.status_code == 200

    logs = usage_store.logs
    assert all(log.actor_type == "job" for log in logs)
    assert all(log.actor_id == "job:monthly-run" for log in logs)
    assert all(log.operation == "monthly_run" for log in logs)

    # AAPL était frais dans le catalogue : ni yfinance ni Gemini ne doivent être tracés pour AAPL.
    yf_logs = [log for log in logs if log.provider == "yfinance"]
    assert [(log.symbols, log.status) for log in yf_logs] == [(["NVDA"], "success")]

    gemini_logs = [log for log in logs if log.provider == "gemini"]
    assert len(gemini_logs) == 1
    assert gemini_logs[0].symbols == ["NVDA"]
    assert gemini_logs[0].status == "error"
    assert gemini_logs[0].error_type == "EvaluationError"
    assert "AIzaSySecretMonthlyKey1234567890" not in str(gemini_logs[0].error_message)


def test_yfinance_local_cache_hit_does_not_emit_usage_log(tmp_path: Path) -> None:
    calls = 0

    class _FakeTicker:
        def __init__(self, symbol: str) -> None:
            nonlocal calls
            calls += 1
            self.info = {
                "shortName": f"{symbol} Inc.",
                "regularMarketPrice": 150.0,
                "currency": "USD",
                "sector": "Technology",
            }
            self.fast_info: dict[str, Any] = {}

    now = datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    provider = YFinanceMarketDataProvider(
        cache_path=tmp_path / "yf_cache.json",
        ticker_factory=_FakeTicker,
        clock=lambda: now,
    )

    store = _FakePortfolioStore(
        PreferencesConfig(
            profiles=[
                PortfolioProfile(
                    id="alice",
                    name="Alice",
                    email="alice@example.com",
                    strategy="Croissance",
                )
            ]
        )
    )
    usage_store = InMemoryApiUsageStore()
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        api_usage_store=usage_store,
        market_data=provider,
        monthly_job_secret="job-secret",
    )
    assert app is not None
    # Premier appel : réel -> non caché
    provider.get("AAPL")
    assert provider.last_call_was_cache_hit() is False
    # Deuxième appel : cache JSON local -> caché
    provider.get("AAPL")
    assert provider.last_call_was_cache_hit() is True
    assert calls == 1


def test_resolve_market_refresh_cooldown_seconds_default_valid_and_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR, raising=False)
    assert resolve_market_refresh_cooldown_seconds() == DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS
    assert DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS == 1800

    monkeypatch.setenv(MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR, " 600 ")
    assert resolve_market_refresh_cooldown_seconds() == 600

    monkeypatch.setenv(MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR, "0")
    assert resolve_market_refresh_cooldown_seconds() == 0

    for invalid in ("-1", "abc", "12.5", "true"):
        monkeypatch.setenv(MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR, invalid)
        with pytest.raises(ValueError, match=MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR):
            resolve_market_refresh_cooldown_seconds()

    for invalid_arg in (True, False, -5):
        with pytest.raises(ValueError, match=MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR):
            resolve_market_refresh_cooldown_seconds(invalid_arg)


def test_refresh_catalog_default_flex_update_skips_gemini_persists_market_and_respects_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import portfolio_tracker.web as web_module

    def _forbid_gemini(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Gemini ne doit pas être initialisé par défaut sur /jobs/refresh-catalog")

    monkeypatch.setattr(web_module, "GeminiStockEvaluator", _forbid_gemini)

    now = datetime.now(UTC)
    fresh_ts = now - timedelta(minutes=10)
    stale_ts = now - timedelta(minutes=45)
    old_eval_ts = now - timedelta(days=2)

    catalog_store = JsonCatalogStore(tmp_path / "catalog-flex-update")
    # FRESH : market_updated_at < 30 min -> aucun appel yfinance.
    catalog_store.save_entry(
        CatalogEntry(
            symbol="FRESH",
            stock=StockData(symbol="FRESH", name="Fresh Corp", price=100.0, currency="USD"),
            evaluation=_sample_catalog_entry("FRESH", price=100.0, score=90).evaluation,
            updated_at=fresh_ts,
            market_updated_at=fresh_ts,
            evaluation_updated_at=old_eval_ts,
        )
    )
    # STALE : market_updated_at >= 30 min -> yfinance appelé, evaluation préservée.
    catalog_store.save_entry(
        CatalogEntry(
            symbol="STALE",
            stock=StockData(symbol="STALE", name="Stale Corp", price=50.0, currency="USD"),
            evaluation=_sample_catalog_entry("STALE", price=50.0, score=77).evaluation,
            updated_at=stale_ts,
            market_updated_at=stale_ts,
            evaluation_updated_at=old_eval_ts,
        )
    )

    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="FRESH", shares=1.0),
            PortfolioPosition(symbol="STALE", shares=1.0),
            PortfolioPosition(symbol="NEW", shares=0.0),
        ]
    )
    market_data = _FakeMarketDataProvider(
        {
            "FRESH": StockData(symbol="FRESH", name="Fresh Corp", price=111.0, currency="USD"),
            "STALE": StockData(symbol="STALE", name="Stale Corp", price=55.0, currency="USD"),
            "NEW": StockData(symbol="NEW", name="New Corp", price=80.0, currency="USD"),
        }
    )

    secret = "refresh-secret-flex"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=None,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    resp = client.post(
        "/jobs/refresh-catalog",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["include_gemini"] is False
    assert body["active_count"] == 3
    assert body["updated"] == []
    assert body["market_updated"] == ["NEW", "STALE"]
    assert body["market_skipped_cooldown"] == 1
    assert body["gemini_updated"] == {
        "missing": 0,
        "ttl_expired": 0,
        "earnings_passed": 0,
        "price_delta": 0,
        "forward_pe_delta": 0,
        "growth_delta": 0,
    }
    assert body["gemini_skipped"] == 0
    assert body["errors"] == []

    # Seuls NEW et STALE ont déclenché yfinance.
    assert market_data.requested_calls == [("NEW", True), ("STALE", True)]

    fresh_entry = catalog_store.get_entry("FRESH")
    assert fresh_entry is not None
    assert fresh_entry.stock.price == 100.0
    assert fresh_entry.market_updated_at == fresh_ts
    assert fresh_entry.evaluation is not None and fresh_entry.evaluation.score == 90

    stale_entry = catalog_store.get_entry("STALE")
    assert stale_entry is not None
    assert stale_entry.stock.price == 55.0
    assert stale_entry.market_updated_at is not None and stale_entry.market_updated_at > stale_ts
    assert stale_entry.evaluation is not None and stale_entry.evaluation.score == 77
    assert stale_entry.evaluation_updated_at == old_eval_ts

    new_entry = catalog_store.get_entry("NEW")
    assert new_entry is not None
    assert new_entry.stock.price == 80.0
    assert new_entry.evaluation is None

    # Second run immédiat : les 3 actions sont en cooldown -> HTTP 200 et 0 appel yfinance.
    market_data.requested_calls.clear()
    second_resp = client.post(
        "/jobs/refresh-catalog",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )
    assert second_resp.status_code == 200
    second_body = second_resp.json()
    assert second_body["status"] == "ok"
    assert second_body["market_skipped_cooldown"] == 3
    assert second_body["market_updated"] == []
    assert market_data.requested_calls == []


def test_refresh_catalog_include_gemini_true_respects_market_cooldown(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    fresh_market_ts = now - timedelta(minutes=5)
    expired_eval_ts = now - timedelta(days=16)

    catalog_store = JsonCatalogStore(tmp_path / "catalog-include-gemini-cd")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(symbol="AAPL", name="Apple", price=190.0, currency="USD"),
            evaluation=_sample_catalog_entry("AAPL", price=190.0, score=70).evaluation,
            updated_at=expired_eval_ts,
            market_updated_at=fresh_market_ts,
            evaluation_updated_at=expired_eval_ts,
        )
    )
    profile = _sample_profile(positions=[PortfolioPosition(symbol="AAPL", shares=1.0)])
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=220.0, currency="USD")}
    )
    evaluator = _FakeContextEvaluator()
    secret = "refresh-secret-gemini-cd"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    resp = client.post(
        "/jobs/refresh-catalog?include_gemini=true",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["include_gemini"] is True
    assert body["market_skipped_cooldown"] == 1
    assert body["market_updated"] == []
    assert body["updated"] == ["AAPL"]
    assert body["gemini_updated"] == {
        "missing": 0,
        "ttl_expired": 1,
        "earnings_passed": 0,
        "price_delta": 0,
        "forward_pe_delta": 0,
        "growth_delta": 0,
    }
    assert market_data.requested_calls == []
    assert evaluator.calls == [("AAPL", None)]

    entry = catalog_store.get_entry("AAPL")
    assert entry is not None
    assert entry.stock.price == 190.0
    assert entry.market_updated_at == fresh_market_ts
    assert entry.evaluation_updated_at is not None and entry.evaluation_updated_at > expired_eval_ts


def test_api_portfolio_exposes_country_and_native_currency(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    aapl_stock = StockData(
        symbol="AAPL",
        name="Apple Inc.",
        price=200.0,
        currency="USD",
        sector="Technology",
        country="United States",
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=aapl_stock,
            updated_at=now,
            market_updated_at=now,
        )
    )
    profile = PortfolioProfile(
        id="alice",
        name="Alice",
        email="alice@example.com",
        strategy="Croissance",
        base_currency="EUR",
        snapshot=PortfolioSnapshot(
            positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
            cash=100.0,
            updated_at=now,
        ),
    )

    class _FxMarketData:
        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            if symbol == "USDEUR=X":
                return StockData(symbol="USDEUR=X", name="USD/EUR", price=0.9)
            return aapl_stock

    session_secret = "test-session-secret-0123456789abcdef-very-strong"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=_FxMarketData(),
        pwa_session_secret=session_secret,
    )
    client = TestClient(app)
    client.cookies.set(PWA_SESSION_COOKIE_NAME, _sign_session_token(profile.id, session_secret))

    resp = client.get("/api/portfolio")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["positions"]) == 1
    pos = body["positions"][0]
    assert pos["symbol"] == "AAPL"
    assert pos["country"] == "United States"
    assert pos["native_currency"] == "USD"
    assert pos["currency"] == "EUR"


