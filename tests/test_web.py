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
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from portfolio_tracker.alerts import JsonAlertStateStore
from portfolio_tracker.contracts import (
    CatalogEntry,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PortfolioValuation,
    PreferencesConfig,
    StockData,
    StockEvaluation,
)
from portfolio_tracker.evaluator import EvaluationError
from portfolio_tracker.gcs_catalog import CATALOG_DIR_ENV_VAR, JsonCatalogStore
from portfolio_tracker.market_data import MarketDataError, StockNotFoundError
from portfolio_tracker.telegram_bot import TelegramError
from portfolio_tracker.web import (
    _GOOGLE_OIDC_REQUEST,
    AI_COOLDOWN_SECONDS_ENV_VAR,
    CATALOG_GEMINI_MAX_AGE_DAYS,
    CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR,
    CATALOG_GEMINI_PRICE_DELTA_PCT,
    CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR,
    CATALOG_REFRESH_IN_PROGRESS_MESSAGE,
    CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR,
    CLOUD_RUN_SERVICE_ENV_VAR,
    DEFAULT_AI_COOLDOWN_SECONDS,
    ENABLE_DOCS_ENV_VAR,
    LOG_LEVEL_ENV_VAR,
    MONTHLY_DEPENDENCIES_ERROR_MESSAGE,
    MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR,
    MONTHLY_JOB_OIDC_EMAIL_ENV_VAR,
    MONTHLY_JOB_SECRET_ENV_VAR,
    MONTHLY_JOB_SECRET_HEADER,
    MONTHLY_RUN_IN_PROGRESS_MESSAGE,
    OIDC_CERTS_MAX_CACHE_ENTRIES,
    PROFILE_PROCESSING_ERROR_MESSAGE,
    SYMBOL_EVALUATION_ERROR_MESSAGE,
    TELEGRAM_SECRET_HEADER,
    WEBHOOK_BACKGROUND_EVAL_ENV_VAR,
    WEBHOOK_INTERNAL_ERROR_MESSAGE,
    _CachedGoogleAuthRequest,
    _verify_google_oidc_token,
    _WebStreamHandler,
    configure_web_logging,
    create_app,
    resolve_ai_cooldown_seconds,
    resolve_catalog_gemini_max_age_days,
    resolve_catalog_gemini_price_delta_pct,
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


class _FakeTelegramClient:
    def __init__(self, *, fail_send: bool = False) -> None:
        self._fail_send = fail_send
        self.sent_messages: list[tuple[str, str]] = []
        self.sent_actions: list[tuple[str, str]] = []
        self.sent_reports: list[
            tuple[str, PortfolioProfile | None, PortfolioValuation, list[StockEvaluation]]
        ] = []

    def send_chat_action(self, chat_id: str, action: str = "typing") -> bool:
        if self._fail_send:
            raise TelegramError("Échec sendChatAction simulé")
        self.sent_actions.append((chat_id, action))
        return True

    def send_message(self, chat_id: str, text: str) -> list[dict[str, Any]]:
        if self._fail_send:
            raise TelegramError("Échec réseau Telegram simulé")
        self.sent_messages.append((chat_id, text))
        return [{"ok": True, "chat_id": chat_id}]

    def send_portfolio_report(
        self,
        chat_id: str,
        profile: PortfolioProfile | None,
        valuation: PortfolioValuation,
        evaluations: Sequence[StockEvaluation],
    ) -> list[dict[str, Any]]:
        if self._fail_send:
            raise TelegramError("Échec envoi bilan Telegram simulé")
        self.sent_reports.append((chat_id, profile, valuation, list(evaluations)))
        return [{"ok": True, "chat_id": chat_id}]


def _sample_profile(
    *,
    profile_id: str = "alice",
    name: str = "Alice",
    chat_id: str = "1001",
    strategy: str = "Croissance long terme",
    max_position_pct: float = 25.0,
    positions: list[PortfolioPosition] | None = None,
    cash: float = 200.0,
) -> PortfolioProfile:
    return PortfolioProfile(
        id=profile_id,
        name=name,
        telegram_chat_id=chat_id,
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


def _telegram_update(chat_id: str, text: str, *, update_id: int = 42) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 10,
            "chat": {"id": int(chat_id)},
            "text": text,
        },
    }


def test_health_endpoint_returns_ok() -> None:
    app = create_app()
    client = TestClient(app)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_create_app_does_not_require_secrets_at_import_or_instantiation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv(MONTHLY_JOB_SECRET_ENV_VAR, raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    app = create_app()
    client = TestClient(app)

    assert client.get("/health").status_code == 200


def test_webhook_rejects_missing_header_with_403() -> None:
    secret = "super-secret-token"
    app = create_app(webhook_secret=secret)
    client = TestClient(app)

    response = client.post("/telegram/webhook", json=_telegram_update("1001", "display"))

    assert response.status_code == 403
    assert secret not in response.text


def test_webhook_rejects_invalid_secret_with_403() -> None:
    secret = "super-secret-token"
    app = create_app(webhook_secret=secret)
    client = TestClient(app)

    response = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: "wrong-secret"},
        json=_telegram_update("1001", "display"),
    )

    assert response.status_code == 403
    assert secret not in response.text


def test_webhook_rejects_when_secret_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    app = create_app()
    client = TestClient(app)

    response = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: "any-token"},
        json=_telegram_update("1001", "display"),
    )

    assert response.status_code == 403


def test_webhook_handles_display_buy_sell_commands() -> None:
    profile = _sample_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    telegram = _FakeTelegramClient()
    secret = "webhook-secret-123"
    app = create_app(
        store=store,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)
    headers = {TELEGRAM_SECRET_HEADER: secret}

    # display
    resp_display = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "display", update_id=101),
    )
    assert resp_display.status_code == 200
    assert resp_display.json() == {"ok": True}
    assert len(telegram.sent_messages) == 1
    assert telegram.sent_messages[0][0] == "1001"
    assert "AAPL" in telegram.sent_messages[0][1]

    # buy
    resp_buy = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "buy NVDA 2", update_id=102),
    )
    assert resp_buy.status_code == 200
    assert resp_buy.json() == {"ok": True}
    assert len(telegram.sent_messages) == 2
    assert telegram.sent_messages[1][0] == "1001"
    assert "NVDA" in telegram.sent_messages[1][1]
    assert len(store.save_calls) == 1

    # sell
    resp_sell = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "sell NVDA 1", update_id=103),
    )
    assert resp_sell.status_code == 200
    assert resp_sell.json() == {"ok": True}
    assert len(telegram.sent_messages) == 3
    assert telegram.sent_messages[2][0] == "1001"
    assert "Vente enregistrée" in telegram.sent_messages[2][1]
    assert len(store.save_calls) == 2


def test_webhook_handles_eval_command_and_sends_reply() -> None:
    class _FakeEvalHandler:
        def __init__(self) -> None:
            self.received_updates: list[dict[str, Any]] = []

        def handle_update(self, update: dict[str, Any]) -> str | None:
            self.received_updates.append(update)
            return "🧠 NVDA — ACHAT (85/100)\nCroissance IA soutenue."

    handler = _FakeEvalHandler()
    telegram = _FakeTelegramClient()
    secret = "webhook-secret-eval"
    app = create_app(
        command_handler=handler,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)

    update = _telegram_update("1001", "eval NVDA")
    response = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: secret},
        json=update,
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert handler.received_updates == [update]
    assert telegram.sent_messages == [
        ("1001", "🧠 NVDA — ACHAT (85/100)\nCroissance IA soutenue.")
    ]


def test_webhook_eval_sends_immediate_ack_typing_and_background_report() -> None:
    profile = _sample_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        stocks={
            "AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=200.0),
            "MSFT": StockData(symbol="MSFT", name="Microsoft Corp.", price=400.0),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA Corp.", price=120.0),
        }
    )
    evaluator = _FakeContextEvaluator()
    telegram = _FakeTelegramClient()
    secret = "webhook-secret-ack"

    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: secret},
        json=_telegram_update("1001", "eval NVDA"),
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert telegram.sent_actions == [("1001", "typing")]
    assert len(telegram.sent_messages) == 2
    assert telegram.sent_messages[0] == ("1001", "⏳ Évaluation en cours pour NVDA...")
    assert telegram.sent_messages[1][0] == "1001"
    assert "NVDA" in telegram.sent_messages[1][1]
    assert "🟢" in telegram.sent_messages[1][1]


def test_webhook_ignores_non_text_update_and_handles_send_error() -> None:
    profile = _sample_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    telegram = _FakeTelegramClient(fail_send=True)
    secret = "webhook-secret-err"
    app = create_app(
        store=store,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)
    headers = {TELEGRAM_SECRET_HEADER: secret}

    # Update sans texte -> aucune erreur, aucun envoi.
    resp_empty = client.post(
        "/telegram/webhook",
        headers=headers,
        json={"update_id": 99, "edited_message": {"text": "ignored"}},
    )
    assert resp_empty.status_code == 200
    assert resp_empty.json() == {"ok": True}

    # Échec send_message -> capturé sans faire échouer le webhook (200 OK).
    resp_send_err = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "display"),
    )
    assert resp_send_err.status_code == 200
    assert resp_send_err.json() == {"ok": True}


def test_monthly_run_processes_multiple_profiles_with_context() -> None:
    profile_alice = _sample_profile(
        profile_id="alice",
        name="Alice",
        chat_id="1001",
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
        chat_id="2002",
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
    telegram = _FakeTelegramClient()

    secret = "monthly-job-secret-123"
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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

    # Vérifie l'envoi Telegram et la valorisation propre à chaque profil (poids et dépassement).
    assert len(telegram.sent_reports) == 2
    assert telegram.sent_reports[0][0] == "1001"
    alice_valuation = telegram.sent_reports[0][2]
    assert alice_valuation.total_value == pytest.approx(1600.0)
    aapl_line = next(line for line in alice_valuation.lines if line.symbol == "AAPL")
    assert aapl_line.weight_pct == pytest.approx(50.0)
    assert aapl_line.exceeds_max_weight is True
    nvda_line = next(line for line in alice_valuation.lines if line.symbol == "NVDA")
    assert nvda_line.weight_pct == pytest.approx(0.0)
    assert [e.symbol for e in telegram.sent_reports[0][3]] == ["AAPL", "MSFT", "NVDA"]
    assert telegram.sent_reports[1][0] == "2002"
    assert telegram.sent_reports[1][2].total_value == pytest.approx(400.0)
    assert [e.symbol for e in telegram.sent_reports[1][3]] == ["JNJ"]


def test_monthly_run_supports_evaluator_without_portfolio_context() -> None:
    profile = _sample_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=150.0)}
    )
    evaluator = _SimpleStockEvaluator()
    telegram = _FakeTelegramClient()

    secret = "monthly-job-secret-simple"
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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
    assert len(telegram.sent_reports) == 1


def test_monthly_run_handles_partial_symbol_and_profile_errors() -> None:
    # Profil 1 : cours invalide pour BAD -> échec de valorisation (erreur au niveau profil).
    profile_broken = _sample_profile(
        profile_id="broken",
        name="Broken",
        chat_id="3001",
        positions=[PortfolioPosition(symbol="BAD", shares=1.0)],
    )
    # Profil 2 : valorisation OK, échec Gemini sur NVDA uniquement -> bilan envoyé pour AAPL.
    profile_partial = _sample_profile(
        profile_id="partial",
        name="Partial",
        chat_id="3002",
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
    telegram = _FakeTelegramClient()

    secret = "monthly-job-secret-partial"
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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

    assert len(telegram.sent_reports) == 1
    assert telegram.sent_reports[0][0] == "3002"
    assert [e.symbol for e in telegram.sent_reports[0][3]] == ["AAPL"]


def test_monthly_run_returns_500_when_store_fails() -> None:
    secret = "monthly-job-secret-store-err"
    app = create_app(
        store=_FailingStore(),
        market_data=_FakeMarketDataProvider({}),
        evaluator=_FakeContextEvaluator(),
        telegram_client=_FakeTelegramClient(),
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
    telegram = _FakeTelegramClient()
    app = create_app(
        store=store,
        market_data=_FakeMarketDataProvider({}),
        evaluator=evaluator,
        telegram_client=telegram,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post("/jobs/monthly-run")

    assert response.status_code == 403
    assert secret not in response.text
    assert store.load_calls == 0
    assert evaluator.calls == []
    assert telegram.sent_reports == []


def test_monthly_run_rejects_invalid_secret_with_403() -> None:
    secret = "super-monthly-job-secret"
    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    evaluator = _FakeContextEvaluator()
    telegram = _FakeTelegramClient()
    app = create_app(
        store=store,
        market_data=_FakeMarketDataProvider({}),
        evaluator=evaluator,
        telegram_client=telegram,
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
    assert telegram.sent_reports == []


def test_monthly_run_rejects_when_secret_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MONTHLY_JOB_SECRET_ENV_VAR, raising=False)
    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    market_data = _FakeMarketDataProvider(
        {"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}
    )
    evaluator = _FakeContextEvaluator()
    telegram = _FakeTelegramClient()
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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
    assert telegram.sent_reports == []
    assert telegram.sent_messages == []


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
    telegram = _FakeTelegramClient()
    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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
    assert len(telegram.sent_reports) == 1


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


def test_webhook_eval_runs_synchronously_by_default_and_uses_background_tasks_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    original_add_task = BackgroundTasks.add_task
    scheduled_tasks: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []

    def _spy_add_task(
        self: BackgroundTasks,
        func: Any,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        scheduled_tasks.append((func, args, kwargs))
        original_add_task(self, func, *args, **kwargs)

    monkeypatch.setattr(BackgroundTasks, "add_task", _spy_add_task)
    monkeypatch.delenv(WEBHOOK_BACKGROUND_EVAL_ENV_VAR, raising=False)

    client_counter = 0

    def _build_client(
        *,
        webhook_background_eval: bool | None = None,
    ) -> tuple[TestClient, _FakeTelegramClient]:
        nonlocal client_counter
        client_counter += 1
        profile = _sample_profile()
        store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
        market_data = _FakeMarketDataProvider(
            stocks={
                "AAPL": StockData(symbol="AAPL", name="Apple Inc.", price=200.0),
                "MSFT": StockData(symbol="MSFT", name="Microsoft Corp.", price=400.0),
                "NVDA": StockData(symbol="NVDA", name="NVIDIA Corp.", price=120.0),
            }
        )
        telegram = _FakeTelegramClient()
        app = create_app(
            store=store,
            catalog_store=JsonCatalogStore(tmp_path / f"catalog-bg-{client_counter}"),
            market_data=market_data,
            evaluator=_FakeContextEvaluator(),
            telegram_client=telegram,
            webhook_secret="webhook-secret-sync-bg",
            webhook_background_eval=webhook_background_eval,
        )
        return TestClient(app), telegram

    headers = {TELEGRAM_SECRET_HEADER: "webhook-secret-sync-bg"}

    # Par défaut : exécution synchrone dans le cycle de la requête, sans BackgroundTasks.
    sync_client, sync_telegram = _build_client()
    resp_sync = sync_client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "eval NVDA"),
    )
    assert resp_sync.status_code == 200
    assert resp_sync.json() == {"ok": True}
    assert scheduled_tasks == []
    assert sync_telegram.sent_actions == [("1001", "typing")]
    assert len(sync_telegram.sent_messages) == 2

    # Activation via variable d'environnement : délégation via BackgroundTasks.add_task.
    monkeypatch.setenv(WEBHOOK_BACKGROUND_EVAL_ENV_VAR, "true")
    bg_env_client, bg_env_telegram = _build_client()
    resp_bg_env = bg_env_client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "eval NVDA"),
    )
    assert resp_bg_env.status_code == 200
    assert resp_bg_env.json() == {"ok": True}
    assert len(scheduled_tasks) == 1
    assert len(bg_env_telegram.sent_messages) == 2

    # Surcharge explicite False prioritaire sur la variable d'environnement.
    scheduled_tasks.clear()
    override_sync_client, _ = _build_client(webhook_background_eval=False)
    resp_override = override_sync_client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "eval NVDA"),
    )
    assert resp_override.status_code == 200
    assert scheduled_tasks == []

    # Activation via argument explicite True même si env var absente.
    monkeypatch.delenv(WEBHOOK_BACKGROUND_EVAL_ENV_VAR, raising=False)
    bg_arg_client, bg_arg_telegram = _build_client(webhook_background_eval=True)
    resp_bg_arg = bg_arg_client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "eval NVDA"),
    )
    assert resp_bg_arg.status_code == 200
    assert len(scheduled_tasks) == 1
    assert len(bg_arg_telegram.sent_messages) == 2


def test_monthly_run_sanitizes_exception_details_and_never_leaks_secrets() -> None:
    secret_eval = "AIza_SUPER_SECRET_GEMINI_TOKEN_12345"
    secret_profile = "987654:SECRET_TELEGRAM_BOT_TOKEN_XYZ"

    class _SecretLeakingEvaluator:
        def evaluate(
            self,
            stock: StockData,
            *,
            portfolio_context: str | None = None,
        ) -> StockEvaluation:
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

    class _SecretLeakingTelegram(_FakeTelegramClient):
        def send_portfolio_report(
            self,
            chat_id: str,
            profile: PortfolioProfile | None,
            valuation: PortfolioValuation,
            evaluations: Sequence[StockEvaluation],
        ) -> list[dict[str, Any]]:
            if chat_id == "3001":
                raise TelegramError(f"Échec API Telegram pour token {secret_profile}")
            return super().send_portfolio_report(chat_id, profile, valuation, evaluations)

    profile_fail_send = _sample_profile(
        profile_id="broken",
        name="Broken",
        chat_id="3001",
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
    )
    profile_fail_symbol = _sample_profile(
        profile_id="partial",
        name="Partial",
        chat_id="3002",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="NVDA", shares=0.0),
        ],
    )
    store = _FakePortfolioStore(
        PreferencesConfig(profiles=[profile_fail_send, profile_fail_symbol])
    )
    market_data = _FakeMarketDataProvider(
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
        telegram_client=_SecretLeakingTelegram(),
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/monthly-run",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    assert secret_eval not in response.text
    assert secret_profile not in response.text

    body = response.json()
    assert body["status"] == "partial_error"
    assert body["results"][0]["error"] == PROFILE_PROCESSING_ERROR_MESSAGE
    assert body["results"][1]["symbol_errors"] == {"NVDA": SYMBOL_EVALUATION_ERROR_MESSAGE}
    assert body["errors"] == [
        f"broken: {PROFILE_PROCESSING_ERROR_MESSAGE}",
        f"partial/NVDA: {SYMBOL_EVALUATION_ERROR_MESSAGE}",
    ]


@pytest.mark.parametrize(
    ("failing_target", "leaked_secret"),
    [
        ("portfolio_tracker.web.GeminiStockEvaluator", "AIza_SECRET_KEY_INIT"),
        ("portfolio_tracker.web.TelegramClient", "123456:SECRET_BOT_TOKEN_INIT"),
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
        evaluator=None if failing_target.endswith("GeminiStockEvaluator") else _FakeContextEvaluator(),
        telegram_client=None if failing_target.endswith("TelegramClient") else _FakeTelegramClient(),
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


def test_webhook_rejects_unauthenticated_before_body_size_and_enforces_413() -> None:
    secret = "webhook-secret-bounded"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()])),
        telegram_client=_FakeTelegramClient(),
        webhook_secret=secret,
        max_webhook_body_bytes=64,
    )
    client = TestClient(app)
    oversized_body = b"{" + b"a" * 200 + b"}"

    # Sans secret valide, le rejet 403 intervient avant même la lecture du corps surdimensionné.
    unauth_resp = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: "wrong"},
        content=oversized_body,
    )
    assert unauth_resp.status_code == 403

    # Avec secret valide, un payload au-delà du plafond retourne 413.
    too_large_resp = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: secret},
        content=oversized_body,
    )
    assert too_large_resp.status_code == 413


def test_webhook_deduplicates_repeated_update_id_to_prevent_double_trade() -> None:
    profile = _sample_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    telegram = _FakeTelegramClient()
    secret = "webhook-secret-idempotent"
    app = create_app(
        store=store,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)
    headers = {TELEGRAM_SECRET_HEADER: secret}
    duplicate_update = _telegram_update("1001", "buy NVDA 2", update_id=777)

    first = client.post("/telegram/webhook", headers=headers, json=duplicate_update)
    second = client.post("/telegram/webhook", headers=headers, json=duplicate_update)

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(store.save_calls) == 1
    assert len(telegram.sent_messages) == 1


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
        telegram_client=_FakeTelegramClient(),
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
        market_data=_FakeMarketDataProvider({"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)}),
        evaluator=_FakeContextEvaluator(),
        telegram_client=_FakeTelegramClient(fail_send=True),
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


def test_monthly_run_short_circuits_on_gemini_auth_error_and_reports_errors_to_telegram() -> None:
    class _AuthFailingEvaluator:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def evaluate(
            self,
            stock: StockData,
            *,
            portfolio_context: str | None = None,
        ) -> StockEvaluation:
            self.calls.append(stock.symbol)
            raise EvaluationError("Erreur HTTP 401 : API key not valid.")

    class _ErrorAwareTelegram(_FakeTelegramClient):
        def __init__(self) -> None:
            super().__init__()
            self.report_kwargs: list[dict[str, Any]] = []

        def send_portfolio_report(
            self,
            chat_id: str,
            profile: PortfolioProfile | None,
            valuation: PortfolioValuation,
            evaluations: Sequence[StockEvaluation],
            *,
            errors: Sequence[tuple[str, str]] = (),
            fatal_error: str | None = None,
        ) -> list[dict[str, Any]]:
            self.report_kwargs.append({"errors": list(errors), "fatal_error": fatal_error})
            return super().send_portfolio_report(chat_id, profile, valuation, evaluations)

    profile = _sample_profile(
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MSFT", shares=1.0),
        ]
    )
    evaluator = _AuthFailingEvaluator()
    telegram = _ErrorAwareTelegram()
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        market_data=_FakeMarketDataProvider(
            {
                "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
                "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0),
            }
        ),
        evaluator=evaluator,
        telegram_client=telegram,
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
    assert len(telegram.report_kwargs) == 1
    assert telegram.report_kwargs[0]["fatal_error"] is not None
    assert "GEMINI_API_KEY" in telegram.report_kwargs[0]["fatal_error"]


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


def test_webhook_does_not_burn_update_id_when_handler_init_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = _sample_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    calls = 0

    def _flaky_create_store() -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("GCS temporairement indisponible")
        return store

    monkeypatch.setattr("portfolio_tracker.web.create_portfolio_store", _flaky_create_store)

    telegram = _FakeTelegramClient()
    secret = "webhook-secret-retry-init"
    app = create_app(
        market_data=_FakeMarketDataProvider({}),
        evaluator=_FakeContextEvaluator(),
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app, raise_server_exceptions=False)
    headers = {TELEGRAM_SECRET_HEADER: secret}
    update = _telegram_update("1001", "display", update_id=909)

    first = client.post("/telegram/webhook", headers=headers, json=update)
    assert first.status_code == 500
    assert telegram.sent_messages == []

    # Le retry Telegram avec le même update_id doit être traité après rétablissement.
    second = client.post("/telegram/webhook", headers=headers, json=update)
    assert second.status_code == 200
    assert len(telegram.sent_messages) == 1
    assert "AAPL" in telegram.sent_messages[0][1]


def test_webhook_recovers_evaluator_after_initial_degraded_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = _sample_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0),
        }
    )
    fake_evaluator = _FakeContextEvaluator()
    evaluator_available = False

    def _dynamic_evaluator(*args: Any, **kwargs: Any) -> Any:
        _ = (args, kwargs)
        if not evaluator_available:
            raise EvaluationError("Clé API Gemini absente")
        return fake_evaluator

    monkeypatch.setattr("portfolio_tracker.web.GeminiStockEvaluator", _dynamic_evaluator)

    telegram = _FakeTelegramClient()
    secret = "webhook-secret-recover-eval"
    app = create_app(
        store=store,
        market_data=market_data,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)
    headers = {TELEGRAM_SECRET_HEADER: secret}

    # 1er appel sans clé Gemini : display fonctionne en mode dégradé.
    resp_display = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "display", update_id=501),
    )
    assert resp_display.status_code == 200
    assert len(telegram.sent_messages) == 1

    # 2e appel une fois l'évaluateur disponible : eval doit réussir sans redémarrage.
    evaluator_available = True
    resp_eval = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "eval NVDA", update_id=502),
    )
    assert resp_eval.status_code == 200
    assert [sym for sym, _ in fake_evaluator.calls] == ["NVDA"]
    assert any("NVDA" in msg and "🟢" in msg for _, msg in telegram.sent_messages)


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
        telegram_client=_FakeTelegramClient(),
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

    monkeypatch.setattr("portfolio_tracker.web.create_portfolio_store", _slow_create_store)

    secret = "webhook-secret-threadsafe"
    app = create_app(
        market_data=_FakeMarketDataProvider({}),
        evaluator=_FakeContextEvaluator(),
        telegram_client=_FakeTelegramClient(),
        webhook_secret=secret,
    )
    headers = {TELEGRAM_SECRET_HEADER: secret}
    statuses: list[int] = []
    statuses_lock = threading.Lock()

    def _worker(update_id: int) -> None:
        with TestClient(app) as client:
            barrier.wait(timeout=5.0)
            resp = client.post(
                "/telegram/webhook",
                headers=headers,
                json=_telegram_update("1001", "display", update_id=update_id),
            )
        with statuses_lock:
            statuses.append(resp.status_code)

    threads = [threading.Thread(target=_worker, args=(800 + idx,)) for idx in range(4)]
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
        telegram_client=_FakeTelegramClient(),
        webhook_secret="ascii-webhook-secret",
        monthly_job_secret="ascii-job-secret",
        monthly_job_oidc_audience=expected_audience,
        monthly_job_oidc_email=expected_email,
        oidc_verifier=_non_ascii_email_verifier,
    )
    client = TestClient(app)

    webhook_resp = client.post(
        "/telegram/webhook",
        headers=httpx.Headers([(TELEGRAM_SECRET_HEADER.encode("ascii"), b"secret-\xe9-invalide")]),
        json=_telegram_update("1001", "display"),
    )
    assert webhook_resp.status_code == 403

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
        "/jobs/refresh-catalog",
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
            resp = client_one.post("/jobs/refresh-catalog", headers=headers)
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
    catalog_store.save_entry(_sample_catalog_entry("SHARED", price=100.0))

    # Alice a retiré ORPHAN et SHARED ; elle détient AAPL et suit NVDA (shares=0).
    profile_alice = _sample_profile(
        profile_id="alice",
        chat_id="1001",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=3.0),
            PortfolioPosition(symbol="NVDA", shares=0.0),
        ],
    )
    # Bob détient encore SHARED et suit également NVDA (dédupliqué).
    profile_bob = _sample_profile(
        profile_id="bob",
        chat_id="2002",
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
        "/jobs/refresh-catalog",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["active_count"] == 3
    assert body["updated"] == ["AAPL", "NVDA", "SHARED"]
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
        "/jobs/refresh-catalog",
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
        "/jobs/refresh-catalog",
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
        "/jobs/refresh-catalog",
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
    monkeypatch.delenv(CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR, raising=False)
    assert resolve_catalog_gemini_max_age_days() == CATALOG_GEMINI_MAX_AGE_DAYS
    assert resolve_catalog_gemini_price_delta_pct() == CATALOG_GEMINI_PRICE_DELTA_PCT

    monkeypatch.setenv(CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR, " 14 ")
    monkeypatch.setenv(CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR, " 3.5 ")
    assert resolve_catalog_gemini_max_age_days() == 14
    assert resolve_catalog_gemini_price_delta_pct() == 3.5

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


@pytest.mark.parametrize(
    ("age", "old_price", "new_price", "expected_needs", "expected_reason"),
    [
        # TTL expiré exactement à 7 jours et au-delà, même sans variation de cours.
        (timedelta(days=7), 100.0, 100.0, True, "ttl_expired"),
        (timedelta(days=8), 100.0, 101.0, True, "ttl_expired"),
        # Variation de cours >= 5.0% à la hausse et à la baisse (borne exacte incluse).
        (timedelta(days=1), 100.0, 105.0, True, "price_delta"),
        (timedelta(days=1), 100.0, 95.0, True, "price_delta"),
        (timedelta(days=2), 100.0, 112.0, True, "price_delta"),
        (timedelta(days=2), 100.0, 88.0, True, "price_delta"),
        # Titre calme (< 7 jours et < 5 %).
        (timedelta(days=6, hours=23, minutes=59), 100.0, 104.99, False, "fresh"),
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
            updated_at=now - timedelta(days=7),
        )
        assert should_refresh_gemini(existing_expired, fresh_stock, now=now) == (
            True,
            "ttl_expired",
        )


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
    telegram = _FakeTelegramClient()
    alert_store = JsonAlertStateStore(directory=tmp_path / "alerts")
    secret = "refresh-secret-all-fresh"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        alert_state_store=alert_store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/jobs/refresh-catalog",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "status": "ok",
        "active_count": 2,
        "updated": [],
        "gemini_updated": {"missing": 0, "ttl_expired": 0, "price_delta": 0},
        "gemini_skipped": 2,
        "deleted": [],
        "errors": [],
        "alerts": {"sent": 2, "skipped": 0, "errors": []},
    }
    assert evaluator.calls == []
    assert catalog_store.save_calls == []

    # L'updated_at et l'évaluation d'origine restent intacts sur disque.
    aapl_entry = catalog_store.get_entry("AAPL")
    msft_entry = catalog_store.get_entry("MSFT")
    assert aapl_entry is not None and aapl_entry.updated_at == original_aapl_dt
    assert aapl_entry.evaluation.score == 81
    assert msft_entry is not None and msft_entry.updated_at == original_msft_dt
    assert msft_entry.evaluation.score == 74


def test_refresh_catalog_triggers_gemini_on_price_delta_and_ttl_expired(
    tmp_path: Path,
) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-smart-triggers")
    recent_dt = datetime.now(UTC) - timedelta(days=1)
    expired_dt = datetime.now(UTC) - timedelta(days=7, minutes=5)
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
        "/jobs/refresh-catalog",
        headers={MONTHLY_JOB_SECRET_HEADER: secret},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["active_count"] == 4
    assert body["updated"] == ["DOWN6", "STALE", "UP5"]
    assert body["gemini_updated"] == {"missing": 0, "ttl_expired": 1, "price_delta": 2}
    assert body["gemini_skipped"] == 1
    assert body["deleted"] == []
    assert body["errors"] == []

    assert evaluator.calls == [("DOWN6", None), ("STALE", None), ("UP5", None)]

    up5_entry = catalog_store.get_entry("UP5")
    down6_entry = catalog_store.get_entry("DOWN6")
    stale_entry = catalog_store.get_entry("STALE")
    calm_entry = catalog_store.get_entry("CALM")
    assert up5_entry is not None and up5_entry.stock.price == 105.0
    assert up5_entry.evaluation.model == "gemini-test"
    assert down6_entry is not None and down6_entry.stock.price == 94.0
    assert down6_entry.evaluation.model == "gemini-test"
    assert stale_entry is not None and stale_entry.stock.price == 50.0
    assert stale_entry.updated_at > expired_dt
    assert calm_entry is not None and calm_entry.updated_at == recent_dt
    assert calm_entry.evaluation.score == 88


def test_monthly_run_uses_catalog_cache_hit_with_zero_market_and_gemini_calls(
    tmp_path: Path,
) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-monthly-hit")
    catalog_store.save_entry(_sample_catalog_entry("AAPL", price=200.0, score=85))
    catalog_store.save_entry(_sample_catalog_entry("MSFT", price=400.0, score=72))

    profile_alice = _sample_profile(
        profile_id="alice",
        chat_id="1001",
        max_position_pct=45.0,
        positions=[
            PortfolioPosition(symbol="AAPL", shares=3.0),  # 600 (60% > 45%)
            PortfolioPosition(symbol="MSFT", shares=0.5),  # 200 (20%)
        ],
        cash=200.0,  # total = 1000
    )
    profile_bob = _sample_profile(
        profile_id="bob",
        chat_id="2002",
        max_position_pct=60.0,
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],  # 200 (50% <= 60%)
        cash=200.0,  # total = 400
    )
    market_data = _FakeMarketDataProvider({})
    evaluator = _FakeContextEvaluator()
    telegram = _FakeTelegramClient()
    secret = "monthly-secret-cache-hit"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile_alice, profile_bob])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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

    # Valorisation et poids calculés indépendamment pour chaque profil.
    assert len(telegram.sent_reports) == 2
    alice_val = telegram.sent_reports[0][2]
    assert alice_val.total_value == pytest.approx(1000.0)
    alice_aapl = next(line for line in alice_val.lines if line.symbol == "AAPL")
    assert alice_aapl.weight_pct == pytest.approx(60.0)
    assert alice_aapl.exceeds_max_weight is True

    bob_val = telegram.sent_reports[1][2]
    assert bob_val.total_value == pytest.approx(400.0)
    bob_aapl = next(line for line in bob_val.lines if line.symbol == "AAPL")
    assert bob_aapl.weight_pct == pytest.approx(50.0)
    assert bob_aapl.exceeds_max_weight is False


def test_monthly_run_cache_miss_populates_shared_catalog_and_never_pollutes_on_yfinance_error(
    tmp_path: Path,
) -> None:
    catalog_store = JsonCatalogStore(tmp_path / "catalog-monthly-miss")

    # Alice et Bob détiennent tous les deux AAPL (cache miss initial) ; Charlie a un ticker invalide.
    profile_alice = _sample_profile(
        profile_id="alice",
        chat_id="1001",
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0)],
        cash=100.0,
    )
    profile_bob = _sample_profile(
        profile_id="bob",
        chat_id="2002",
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
        cash=50.0,
    )
    profile_charlie = _sample_profile(
        profile_id="charlie",
        chat_id="3003",
        positions=[PortfolioPosition(symbol="UNKNOWN", shares=1.0)],
        cash=0.0,
    )
    market_data = _FakeMarketDataProvider(
        stocks={"AAPL": StockData(symbol="AAPL", name="Apple", price=200.0)},
        errors={"UNKNOWN": StockNotFoundError("Ticker inconnu")},
    )
    evaluator = _FakeContextEvaluator()
    telegram = _FakeTelegramClient()
    secret = "monthly-secret-cache-miss"
    app = create_app(
        store=_FakePortfolioStore(
            PreferencesConfig(profiles=[profile_alice, profile_bob, profile_charlie])
        ),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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
    assert len(telegram.sent_reports) == 2


def test_monthly_run_partial_yfinance_error_still_sends_report_without_catalog_pollution(
    tmp_path: Path,
) -> None:
    secret_not_found = "YF_SECRET_NOT_FOUND_111"
    secret_market_err = "YF_SECRET_MARKET_ERR_222"
    catalog_store = JsonCatalogStore(tmp_path / "catalog-partial-yf")

    class _ErrorCapturingTelegramClient(_FakeTelegramClient):
        def __init__(self) -> None:
            super().__init__()
            self.sent_report_errors: list[list[tuple[str, str]]] = []

        def send_portfolio_report(
            self,
            chat_id: str,
            profile: PortfolioProfile | None,
            valuation: PortfolioValuation,
            evaluations: Sequence[StockEvaluation],
            *,
            errors: Sequence[tuple[str, str]] = (),
            fatal_error: str | None = None,
        ) -> list[dict[str, Any]]:
            _ = fatal_error
            self.sent_report_errors.append(list(errors))
            return super().send_portfolio_report(chat_id, profile, valuation, evaluations)

    profile = _sample_profile(
        profile_id="alice",
        name="Alice",
        chat_id="1001",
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
    telegram = _ErrorCapturingTelegramClient()
    secret = "monthly-secret-partial-yf"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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

    # Bilan Telegram envoyé avec les positions valides valorisées/évaluées et les erreurs sûres.
    assert len(telegram.sent_reports) == 1
    sent_chat_id, _sent_profile, sent_valuation, sent_evaluations = telegram.sent_reports[0]
    assert sent_chat_id == "1001"
    assert sent_valuation.total_value == pytest.approx(1000.0)
    assert [line.symbol for line in sent_valuation.lines] == ["AAPL", "MSFT"]
    assert [item.symbol for item in sent_evaluations] == ["AAPL", "MSFT"]

    assert len(telegram.sent_report_errors) == 1
    sent_errors = telegram.sent_report_errors[0]
    assert [sym for sym, _ in sent_errors] == ["BADTICK", "DOWNYF"]
    for _sym, msg in sent_errors:
        assert secret_not_found not in msg
        assert secret_market_err not in msg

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
        "/jobs/refresh-catalog",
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
        chat_id="1001",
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
    telegram = _FakeTelegramClient()
    secret = "monthly-secret-ttl"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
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

    # La valorisation envoyée sur Telegram utilise bien le cours recalculé pour AAPL (250) et le cache pour MSFT (400).
    assert len(telegram.sent_reports) == 1
    sent_valuation = telegram.sent_reports[0][2]
    assert sent_valuation.total_value == pytest.approx(1000.0)


def test_webhook_eval_avoids_duplicate_gcs_reads_and_skips_fx_catalog_lookup(
    tmp_path: Path,
) -> None:
    class _CountingCatalogStore(JsonCatalogStore):
        def __init__(self, directory: Path) -> None:
            super().__init__(directory)
            self.get_calls: list[str] = []

        def get_entry(self, symbol: str) -> CatalogEntry | None:
            self.get_calls.append(symbol)
            return super().get_entry(symbol)

    now = datetime.now(UTC)
    catalog_store = _CountingCatalogStore(tmp_path / "catalog-counting")
    catalog_store.save_entry(
        _sample_catalog_entry("AAPL", price=200.0, score=80, verdict="ACHAT", updated_at=now)
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="MC.PA",
            stock=StockData(symbol="MC.PA", name="LVMH", price=500.0, currency="EUR"),
            evaluation=StockEvaluation(
                symbol="MC.PA",
                verdict="CONSERVER",
                score=65,
                comment="Entrée catalogue pour MC.PA.",
                summary="Synthèse catalogue MC.PA.",
                strengths=["Marque forte"],
                risks=["Cycle luxe"],
                model="gemini-catalog",
            ),
            updated_at=now,
        )
    )

    profile = _sample_profile(
        profile_id="alice",
        chat_id="1001",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="MC.PA", shares=1.0),
        ],
        cash=100.0,
    )

    store = _FakePortfolioStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        {
            "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.90, currency="EUR"),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0, currency="USD"),
        }
    )
    evaluator = _FakeContextEvaluator()
    telegram = _FakeTelegramClient()
    secret = "webhook-dedup-gcs"

    app = create_app(
        store=store,
        catalog_store=catalog_store,
        market_data=market_data,
        evaluator=evaluator,
        telegram_client=telegram,
        webhook_secret=secret,
        webhook_background_eval=False,
    )
    client = TestClient(app)

    # 1. eval (cache hit complet) : 1 seule lecture preferences, 1 lecture catalogue par symbole, 0 sur USDEUR=X.
    resp = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: secret},
        json={"update_id": 5001, "message": {"chat": {"id": 1001}, "text": "eval"}},
    )
    assert resp.status_code == 200
    assert store.load_calls == 1
    assert catalog_store.get_calls == ["AAPL", "MC.PA"]
    assert "USDEUR=X" not in catalog_store.get_calls
    assert market_data.requested_symbols == ["USDEUR=X"]
    assert len(telegram.sent_messages) == 1
    assert "AAPL" in telegram.sent_messages[0][1]

    # 2. eval NVDA (cache miss) : accusé + rapport envoyés, mais 1 seule lecture preferences et 1 lecture par symbole.
    store.load_calls = 0
    catalog_store.get_calls.clear()
    market_data.requested_symbols.clear()
    telegram.sent_messages.clear()

    resp_miss = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: secret},
        json={"update_id": 5002, "message": {"chat": {"id": 1001}, "text": "eval NVDA"}},
    )
    assert resp_miss.status_code == 200
    assert store.load_calls == 1
    assert catalog_store.get_calls.count("NVDA") == 1
    assert catalog_store.get_calls.count("AAPL") == 1
    assert catalog_store.get_calls.count("MC.PA") == 1
    assert "USDEUR=X" not in catalog_store.get_calls
    assert market_data.requested_symbols == ["USDEUR=X", "NVDA"]
    assert len(telegram.sent_messages) == 2
    assert telegram.sent_messages[0][1] == "⏳ Évaluation en cours pour NVDA..."
    assert "NVDA" in telegram.sent_messages[1][1]


@pytest.mark.parametrize("background_eval", [False, True])
def test_webhook_suggest_sends_ack_typing_and_suggestions_read_only(
    monkeypatch: pytest.MonkeyPatch,
    background_eval: bool,
) -> None:
    from portfolio_tracker.contracts import DiversificationIdea, DiversificationSuggestions

    class _FakeSuggester:
        def __init__(self) -> None:
            self.calls: int = 0

        def suggest_diversification(
            self,
            *,
            held_positions: Sequence[Any],
            watchlist_positions: Sequence[Any],
            strategy: str,
            max_position_pct: float,
        ) -> DiversificationSuggestions:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct)
            self.calls += 1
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
                model="gemini-2.5-flash",
            )

    monkeypatch.setenv(
        WEBHOOK_BACKGROUND_EVAL_ENV_VAR,
        "true" if background_eval else "false",
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
        }
    )
    suggester = _FakeSuggester()
    telegram = _FakeTelegramClient()
    secret = "suggest-webhook-secret"

    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=_FakeContextEvaluator(),
        suggester=suggester,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: secret},
        json=_telegram_update("1001", "suggest", update_id=7701),
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert suggester.calls == 1
    assert store.save_calls == []
    assert ("1001", "typing") in telegram.sent_actions
    assert len(telegram.sent_messages) == 2
    assert telegram.sent_messages[0] == (
        "1001",
        "⏳ Recherche de 3 idées de diversification en cours...",
    )
    assert "JNJ" in telegram.sent_messages[1][1]
    assert "Pour suivre : watch <SYMBOL> | Pour acheter : buy <SYMBOL> <QTY>" in telegram.sent_messages[1][1]


def test_lazy_gemini_evaluator_receives_market_data_provider(
    monkeypatch: pytest.MonkeyPatch,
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
        ) -> DiversificationSuggestions:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct)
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

    monkeypatch.setattr("portfolio_tracker.web.GeminiStockEvaluator", _fake_gemini_factory)

    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    fake_market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0, currency="USD"),
        }
    )
    telegram = _FakeTelegramClient()
    secret = "lazy-gemini-market-data-secret"

    app = create_app(
        store=store,
        market_data=fake_market_data,
        telegram_client=telegram,
        webhook_secret=secret,
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app)
    headers = {TELEGRAM_SECRET_HEADER: secret}

    resp_eval = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "eval NVDA", update_id=7801),
    )
    assert resp_eval.status_code == 200
    assert len(init_kwargs) == 1
    assert init_kwargs[0].get("market_data") is fake_market_data
    assert created_instances[0].market_data is fake_market_data
    assert [sym for sym, _ in created_instances[0].calls] == ["NVDA"]

    # L'instance exposant suggest_diversification doit être réutilisée sans nouvelle instanciation.
    resp_suggest = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "suggest", update_id=7802),
    )
    assert resp_suggest.status_code == 200
    assert len(init_kwargs) == 1
    assert created_instances[0].suggest_calls == 1
    assert any("JNJ" in msg for _, msg in telegram.sent_messages)


def test_lazy_suggester_receives_market_data_when_custom_evaluator_lacks_suggest(
    monkeypatch: pytest.MonkeyPatch,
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
        ) -> DiversificationSuggestions:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct)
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

    monkeypatch.setattr("portfolio_tracker.web.GeminiStockEvaluator", _fake_gemini_factory)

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
    telegram = _FakeTelegramClient()
    secret = "lazy-suggester-market-data-secret"

    app = create_app(
        store=store,
        market_data=fake_market_data,
        evaluator=custom_evaluator,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: secret},
        json=_telegram_update("1001", "suggest", update_id=7803),
    )
    assert response.status_code == 200
    assert len(init_kwargs) == 1
    assert init_kwargs[0].get("market_data") is fake_market_data
    assert created_instances[0].market_data is fake_market_data
    assert created_instances[0].suggest_calls == 1
    assert any("ASML.AS" in msg for _, msg in telegram.sent_messages)


@pytest.mark.parametrize("background_eval", [False, True])
@pytest.mark.parametrize("command_text", ["advise", "advise 1500"])
def test_webhook_advise_sends_ack_typing_and_advice_read_only(
    monkeypatch: pytest.MonkeyPatch,
    background_eval: bool,
    command_text: str,
) -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

    class _FakeAdvisor:
        def __init__(self) -> None:
            self.calls: list[float | None] = []

        def advise_portfolio(
            self,
            *,
            held_positions: Sequence[Any],
            watchlist_positions: Sequence[Any],
            strategy: str,
            max_position_pct: float,
            budget_amount: float | None = None,
        ) -> PortfolioAdvice:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct)
            self.calls.append(budget_amount)
            is_budget = budget_amount is not None
            return PortfolioAdvice(
                diagnosis="Portefeuille concentré sur la Tech US.",
                recommendations=[
                    PortfolioAdviceItem(
                        action="ALLEGER",
                        symbol="AAPL",
                        name="Apple",
                        sector="Technology",
                        allocation_pct=0.0 if is_budget else None,
                        rationale="Réduire le poids Apple.",
                    ),
                    PortfolioAdviceItem(
                        action="RENFORCER",
                        symbol="MSFT",
                        name="Microsoft",
                        sector="Technology",
                        allocation_pct=60.0 if is_budget else None,
                        rationale="Renforcer Microsoft.",
                    ),
                    PortfolioAdviceItem(
                        action="DIVERSIFIER",
                        symbol="JNJ",
                        name="Johnson & Johnson",
                        sector="Healthcare",
                        allocation_pct=40.0 if is_budget else None,
                        rationale="Exposition Santé défensive.",
                    ),
                ],
                budget_amount=budget_amount,
                model="gemini-2.5-flash",
            )

    monkeypatch.setenv(
        WEBHOOK_BACKGROUND_EVAL_ENV_VAR,
        "true" if background_eval else "false",
    )
    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
            "JNJ": StockData(symbol="JNJ", name="Johnson & Johnson", price=150.0, currency="USD"),
        }
    )
    advisor = _FakeAdvisor()
    telegram = _FakeTelegramClient()
    secret = "advise-webhook-secret"

    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=_FakeContextEvaluator(),
        advisor=advisor,
        telegram_client=telegram,
        webhook_secret=secret,
    )
    client = TestClient(app)

    response = client.post(
        "/telegram/webhook",
        headers={TELEGRAM_SECRET_HEADER: secret},
        json=_telegram_update("1001", command_text, update_id=7901),
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    expected_budget = 1500.0 if command_text == "advise 1500" else None
    assert advisor.calls == [expected_budget]
    assert store.save_calls == []
    assert ("1001", "typing") in telegram.sent_actions
    assert len(telegram.sent_messages) == 2
    assert telegram.sent_messages[0] == (
        "1001",
        "⏳ Analyse globale du portefeuille et préparation des conseils en cours...",
    )
    reply_text = telegram.sent_messages[1][1]
    assert "Diagnostic : Portefeuille concentré sur la Tech US." in reply_text
    assert "JNJ" in reply_text
    if expected_budget is not None:
        assert "Budget à déployer : 1500.00 EUR" in reply_text
        assert "900.00 EUR" in reply_text
        assert "600.00 EUR" in reply_text


def test_lazy_gemini_evaluator_reuses_single_instance_for_advise(
    monkeypatch: pytest.MonkeyPatch,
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
        ) -> PortfolioAdvice:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct, budget_amount)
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

    monkeypatch.setattr("portfolio_tracker.web.GeminiStockEvaluator", _fake_gemini_factory)

    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    fake_market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=120.0, currency="USD"),
        }
    )
    telegram = _FakeTelegramClient()
    secret = "lazy-advisor-single-instance-secret"

    app = create_app(
        store=store,
        market_data=fake_market_data,
        telegram_client=telegram,
        webhook_secret=secret,
        ai_cooldown_seconds=0.0,
    )
    client = TestClient(app)
    headers = {TELEGRAM_SECRET_HEADER: secret}

    resp_eval = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "eval NVDA", update_id=7910),
    )
    assert resp_eval.status_code == 200
    assert len(init_kwargs) == 1

    resp_advise = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "advise", update_id=7911),
    )
    assert resp_advise.status_code == 200
    assert len(init_kwargs) == 1
    assert created_instances[0].advise_calls == 1
    assert any("Diagnostic : Portefeuille équilibré" in msg for _, msg in telegram.sent_messages)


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


def test_webhook_ai_cooldown_blocks_second_suggest_without_ack() -> None:
    from portfolio_tracker.contracts import DiversificationIdea, DiversificationSuggestions

    class _CountingSuggester:
        def __init__(self) -> None:
            self.calls: int = 0

        def suggest_diversification(
            self,
            *,
            held_positions: Sequence[Any],
            watchlist_positions: Sequence[Any],
            strategy: str,
            max_position_pct: float,
        ) -> DiversificationSuggestions:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct)
            self.calls += 1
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

    store = _FakePortfolioStore(PreferencesConfig(profiles=[_sample_profile()]))
    market_data = _FakeMarketDataProvider(
        {
            "AAPL": StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
        }
    )
    suggester = _CountingSuggester()
    telegram = _FakeTelegramClient()
    secret = "cooldown-webhook-secret"

    app = create_app(
        store=store,
        market_data=market_data,
        evaluator=_FakeContextEvaluator(),
        suggester=suggester,
        telegram_client=telegram,
        webhook_secret=secret,
        ai_cooldown_seconds=30.0,
    )
    client = TestClient(app)
    headers = {TELEGRAM_SECRET_HEADER: secret}

    # 1er appel suggest : accusé immédiat + réponse IA.
    resp1 = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "suggest", update_id=8101),
    )
    assert resp1.status_code == 200
    assert resp1.json() == {"ok": True}
    assert suggester.calls == 1
    assert len(telegram.sent_messages) == 2
    assert telegram.sent_messages[0] == (
        "1001",
        "⏳ Recherche de 3 idées de diversification en cours...",
    )
    assert "JNJ" in telegram.sent_messages[1][1]

    # 2e appel suggest rapproché sur le même chat_id : bloqué sans accusé "en cours...".
    resp2 = client.post(
        "/telegram/webhook",
        headers=headers,
        json=_telegram_update("1001", "suggest", update_id=8102),
    )
    assert resp2.status_code == 200
    assert resp2.json() == {"ok": True}
    assert suggester.calls == 1
    assert len(telegram.sent_messages) == 3
    assert telegram.sent_messages[2][0] == "1001"
    assert "Merci de patienter" in telegram.sent_messages[2][1]
    assert "en cours..." not in telegram.sent_messages[2][1]


def test_webhook_sync_handle_update_unexpected_error_returns_200_and_notifies_user(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _ExplodingHandler:
        def handle_update(self, update: dict[str, Any]) -> str | None:
            _ = update
            raise RuntimeError("boom-sync-handle-update")

    telegram = _FakeTelegramClient()
    secret = "super-secret-webhook-sync-1"
    app = create_app(
        command_handler=_ExplodingHandler(),
        telegram_client=telegram,
        webhook_secret=secret,
        webhook_background_eval=False,
    )
    client = TestClient(app)

    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        response = client.post(
            "/telegram/webhook",
            headers={TELEGRAM_SECRET_HEADER: secret},
            json=_telegram_update("1001", "display", update_id=9101),
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert telegram.sent_messages == [("1001", WEBHOOK_INTERNAL_ERROR_MESSAGE)]
    assert any(
        "RuntimeError" in record.getMessage() and "1001" in record.getMessage()
        for record in caplog.records
    )
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_webhook_sync_handle_prepared_update_unexpected_error_returns_200_and_notifies_user(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _ExplodingPreparedHandler:
        def prepare_update(self, update: dict[str, Any]) -> tuple[str | None, Any]:
            _ = update
            return "⏳ Évaluation en cours pour NVDA...", {"prepared": True}

        def handle_prepared_update(
            self,
            update: dict[str, Any],
            prepared_context: Any,
        ) -> str | None:
            _ = (update, prepared_context)
            raise ValueError("boom-sync-prepared")

        def handle_update(self, update: dict[str, Any]) -> str | None:
            _ = update
            raise AssertionError("handle_update ne doit pas être appelé si prepared_context est fourni")

    telegram = _FakeTelegramClient()
    secret = "super-secret-webhook-sync-2"
    app = create_app(
        command_handler=_ExplodingPreparedHandler(),
        telegram_client=telegram,
        webhook_secret=secret,
        webhook_background_eval=False,
    )
    client = TestClient(app)

    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        response = client.post(
            "/telegram/webhook",
            headers={TELEGRAM_SECRET_HEADER: secret},
            json=_telegram_update("1001", "eval NVDA", update_id=9102),
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert telegram.sent_messages == [
        ("1001", "⏳ Évaluation en cours pour NVDA..."),
        ("1001", WEBHOOK_INTERNAL_ERROR_MESSAGE),
    ]
    assert any(
        "ValueError" in record.getMessage() and "1001" in record.getMessage()
        for record in caplog.records
    )
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_webhook_background_eval_unexpected_error_sends_internal_error_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _ExplodingBackgroundHandler:
        def prepare_update(self, update: dict[str, Any]) -> tuple[str | None, Any]:
            _ = update
            return "⏳ Analyse du portefeuille en cours...", {"mode": "bg"}

        def handle_prepared_update(
            self,
            update: dict[str, Any],
            prepared_context: Any,
        ) -> str | None:
            _ = (update, prepared_context)
            raise RuntimeError("boom-background-prepared")

        def handle_update(self, update: dict[str, Any]) -> str | None:
            _ = update
            raise AssertionError("handle_update ne doit pas être appelé si prepared_context est fourni")

    telegram = _FakeTelegramClient()
    secret = "super-secret-webhook-bg-1"
    app = create_app(
        command_handler=_ExplodingBackgroundHandler(),
        telegram_client=telegram,
        webhook_secret=secret,
        webhook_background_eval=True,
    )
    client = TestClient(app)

    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        response = client.post(
            "/telegram/webhook",
            headers={TELEGRAM_SECRET_HEADER: secret},
            json=_telegram_update("1001", "advise 1000", update_id=9103),
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert telegram.sent_actions == [("1001", "typing")]
    assert telegram.sent_messages == [
        ("1001", "⏳ Analyse du portefeuille en cours..."),
        ("1001", WEBHOOK_INTERNAL_ERROR_MESSAGE),
    ]
    assert any(
        "RuntimeError" in record.getMessage() and "1001" in record.getMessage()
        for record in caplog.records
    )
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_webhook_background_ack_only_handle_update_error_sends_internal_error_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _ExplodingAckOnlyBackgroundHandler:
        def get_ack_message(self, update: dict[str, Any]) -> str | None:
            _ = update
            return "⏳ Évaluation en cours pour AAPL..."

        def handle_update(self, update: dict[str, Any]) -> str | None:
            _ = update
            raise RuntimeError("boom-background-handle-update")

    telegram = _FakeTelegramClient()
    secret = "super-secret-webhook-bg-2"
    app = create_app(
        command_handler=_ExplodingAckOnlyBackgroundHandler(),
        telegram_client=telegram,
        webhook_secret=secret,
        webhook_background_eval=True,
    )
    client = TestClient(app)

    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        response = client.post(
            "/telegram/webhook",
            headers={TELEGRAM_SECRET_HEADER: secret},
            json=_telegram_update("1001", "eval AAPL", update_id=9104),
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert telegram.sent_actions == [("1001", "typing")]
    assert telegram.sent_messages == [
        ("1001", "⏳ Évaluation en cours pour AAPL..."),
        ("1001", WEBHOOK_INTERNAL_ERROR_MESSAGE),
    ]
    assert any(
        "RuntimeError" in record.getMessage() and "1001" in record.getMessage()
        for record in caplog.records
    )
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_webhook_prepare_update_error_falls_back_to_handle_update_without_ack(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FailingPrepareHandler:
        def __init__(self, *, fail_handle: bool) -> None:
            self.fail_handle = fail_handle
            self.handle_calls: int = 0
            self.prepared_calls: int = 0

        def prepare_update(self, update: dict[str, Any]) -> tuple[str | None, Any]:
            _ = update
            raise RuntimeError("boom-prepare")

        def handle_prepared_update(
            self,
            update: dict[str, Any],
            prepared_context: Any,
        ) -> str | None:
            _ = (update, prepared_context)
            self.prepared_calls += 1
            return "ne-doit-pas-etre-appele"

        def handle_update(self, update: dict[str, Any]) -> str | None:
            _ = update
            self.handle_calls += 1
            if self.fail_handle:
                raise RuntimeError("boom-handle-after-prepare")
            return "Réponse normale après échec de préparation."

    secret = "super-secret-webhook-prepare"

    # Cas 1 : prepare_update échoue, mais handle_update réussit.
    handler_ok = _FailingPrepareHandler(fail_handle=False)
    telegram_ok = _FakeTelegramClient()
    client_ok = TestClient(
        create_app(
            command_handler=handler_ok,
            telegram_client=telegram_ok,
            webhook_secret=secret,
            webhook_background_eval=True,
        )
    )
    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        resp_ok = client_ok.post(
            "/telegram/webhook",
            headers={TELEGRAM_SECRET_HEADER: secret},
            json=_telegram_update("1001", "eval NVDA", update_id=9105),
        )

    assert resp_ok.status_code == 200
    assert resp_ok.json() == {"ok": True}
    assert handler_ok.handle_calls == 1
    assert handler_ok.prepared_calls == 0
    assert telegram_ok.sent_actions == []
    assert telegram_ok.sent_messages == [
        ("1001", "Réponse normale après échec de préparation."),
    ]
    assert any("préparation" in record.getMessage() for record in caplog.records)
    assert all(secret not in record.getMessage() for record in caplog.records)

    # Cas 2 : prepare_update échoue et handle_update échoue aussi -> message d'erreur interne.
    caplog.clear()
    handler_fail = _FailingPrepareHandler(fail_handle=True)
    telegram_fail = _FakeTelegramClient()
    client_fail = TestClient(
        create_app(
            command_handler=handler_fail,
            telegram_client=telegram_fail,
            webhook_secret=secret,
            webhook_background_eval=False,
        )
    )
    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        resp_fail = client_fail.post(
            "/telegram/webhook",
            headers={TELEGRAM_SECRET_HEADER: secret},
            json=_telegram_update("1001", "eval NVDA", update_id=9106),
        )

    assert resp_fail.status_code == 200
    assert resp_fail.json() == {"ok": True}
    assert handler_fail.handle_calls == 1
    assert handler_fail.prepared_calls == 0
    assert telegram_fail.sent_actions == []
    assert telegram_fail.sent_messages == [("1001", WEBHOOK_INTERNAL_ERROR_MESSAGE)]
    assert len(caplog.records) >= 2
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_webhook_get_ack_message_error_falls_back_to_handle_update_without_ack(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FailingAckHandler:
        def __init__(self) -> None:
            self.handle_calls: int = 0

        def get_ack_message(self, update: dict[str, Any]) -> str | None:
            _ = update
            raise RuntimeError("boom-get-ack")

        def handle_update(self, update: dict[str, Any]) -> str | None:
            _ = update
            self.handle_calls += 1
            return "Réponse normale après échec get_ack_message."

    handler = _FailingAckHandler()
    telegram = _FakeTelegramClient()
    secret = "super-secret-webhook-ack-err"
    client = TestClient(
        create_app(
            command_handler=handler,
            telegram_client=telegram,
            webhook_secret=secret,
            webhook_background_eval=True,
        )
    )

    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        response = client.post(
            "/telegram/webhook",
            headers={TELEGRAM_SECRET_HEADER: secret},
            json=_telegram_update("1001", "eval MSFT", update_id=9107),
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert handler.handle_calls == 1
    assert telegram.sent_actions == []
    assert telegram.sent_messages == [
        ("1001", "Réponse normale après échec get_ack_message."),
    ]
    assert any("préparation" in record.getMessage() for record in caplog.records)
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_webhook_unexpected_error_without_chat_id_does_not_call_send_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _ExplodingHandler:
        def handle_update(self, update: dict[str, Any]) -> str | None:
            _ = update
            raise RuntimeError("boom-no-chat-id")

    telegram = _FakeTelegramClient()
    secret = "super-secret-webhook-no-chat"
    client = TestClient(
        create_app(
            command_handler=_ExplodingHandler(),
            telegram_client=telegram,
            webhook_secret=secret,
            webhook_background_eval=False,
        )
    )

    with caplog.at_level(logging.ERROR, logger="portfolio_tracker.web"):
        response = client.post(
            "/telegram/webhook",
            headers={TELEGRAM_SECRET_HEADER: secret},
            json={"update_id": 9108},
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert telegram.sent_messages == []
    assert telegram.sent_actions == []
    assert any("RuntimeError" in record.getMessage() for record in caplog.records)
    assert all(secret not in record.getMessage() for record in caplog.records)


def test_refresh_catalog_sends_passive_alerts_with_cooldown_and_isolates_telegram_errors(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    profile = PortfolioProfile(
        id="alice",
        name="Alice",
        telegram_chat_id="1001",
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
            stock=StockData(symbol="AAPL", name="Apple", price=200.0, currency="USD"),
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

    telegram = _FakeTelegramClient()
    alert_store = JsonAlertStateStore(directory=tmp_path / "alerts")
    secret = "refresh-alerts-secret"
    app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        alert_state_store=alert_store,
        market_data=market_data,
        evaluator=_UpgradingEvaluator(),
        telegram_client=telegram,
        monthly_job_secret=secret,
    )
    client = TestClient(app)

    # 1er run : alerte groupée envoyée (PRICE_DROP, SCORE_SURGE, VERDICT_UPGRADE)
    resp1 = client.post("/jobs/refresh-catalog", headers={MONTHLY_JOB_SECRET_HEADER: secret})
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["alerts"]["sent"] == 3
    assert body1["alerts"]["errors"] == []
    assert len(telegram.sent_messages) == 1
    assert telegram.sent_messages[0][0] == "1001"
    assert "🔔 Alertes portefeuille — Alice" in telegram.sent_messages[0][1]

    # 2e run immédiat : cooldown actif -> aucun nouveau message envoyé
    resp2 = client.post("/jobs/refresh-catalog", headers={MONTHLY_JOB_SECRET_HEADER: secret})
    assert resp2.status_code == 200
    assert len(telegram.sent_messages) == 1

    # Panne Telegram : isolée (log WARNING + bilan JSON sans faire échouer le job)
    class _FailingTelegramClient(_FakeTelegramClient):
        def send_message(self, chat_id: str, text: str) -> list[dict[str, Any]]:
            _ = (chat_id, text)
            raise TelegramError("Telegram 503")

    failing_app = create_app(
        store=_FakePortfolioStore(PreferencesConfig(profiles=[profile])),
        catalog_store=catalog_store,
        alert_state_store=JsonAlertStateStore(directory=tmp_path / "alerts-fail"),
        market_data=market_data,
        evaluator=_UpgradingEvaluator(),
        telegram_client=_FailingTelegramClient(),
        monthly_job_secret=secret,
    )
    with caplog.at_level(logging.WARNING, logger="portfolio_tracker.web"):
        resp3 = TestClient(failing_app).post(
            "/jobs/refresh-catalog",
            headers={MONTHLY_JOB_SECRET_HEADER: secret},
        )
    assert resp3.status_code == 200
    body3 = resp3.json()
    assert body3["status"] == "ok"
    assert body3["alerts"]["errors"] == ["alice: échec d'envoi des alertes"]
    assert any("Échec d'envoi des alertes passives" in r.getMessage() for r in caplog.records)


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
        webhook_secret="tg-secret",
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
    assert client.post("/telegram/webhook", json={"update_id": 1}).status_code in (401, 403)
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
