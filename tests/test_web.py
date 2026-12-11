from __future__ import annotations

import json
import logging
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from portfolio_tracker.contracts import (
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PortfolioValuation,
    PreferencesConfig,
    StockData,
    StockEvaluation,
)
from portfolio_tracker.evaluator import EvaluationError
from portfolio_tracker.telegram_bot import TelegramError
from portfolio_tracker.web import (
    _GOOGLE_OIDC_REQUEST,
    CLOUD_RUN_SERVICE_ENV_VAR,
    ENABLE_DOCS_ENV_VAR,
    LOG_LEVEL_ENV_VAR,
    MONTHLY_DEPENDENCIES_ERROR_MESSAGE,
    MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR,
    MONTHLY_JOB_OIDC_EMAIL_ENV_VAR,
    MONTHLY_JOB_SECRET_ENV_VAR,
    MONTHLY_JOB_SECRET_HEADER,
    MONTHLY_RUN_IN_PROGRESS_MESSAGE,
    PROFILE_PROCESSING_ERROR_MESSAGE,
    SYMBOL_EVALUATION_ERROR_MESSAGE,
    TELEGRAM_SECRET_HEADER,
    WEBHOOK_BACKGROUND_EVAL_ENV_VAR,
    _CachedGoogleAuthRequest,
    _verify_google_oidc_token,
    _WebStreamHandler,
    configure_web_logging,
    create_app,
)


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
    def __init__(self, stocks: dict[str, StockData]) -> None:
        self._stocks = stocks
        self.requested_symbols: list[str] = []

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        self.requested_symbols.append(symbol)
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

    # Vérifie que le contexte portefeuille inclut stratégie, poids actuel et plafond.
    aapl_context = next(ctx for sym, ctx in evaluator.calls if sym == "AAPL")
    assert aapl_context is not None
    assert "Croissance tech" in aapl_context
    assert "50.0%" in aapl_context
    assert "40.0%" in aapl_context

    nvda_context = next(ctx for sym, ctx in evaluator.calls if sym == "NVDA")
    assert nvda_context is not None
    assert "0.0% (action suivie, position non détenue)" in nvda_context

    # Vérifie l'envoi Telegram pour les deux profils.
    assert len(telegram.sent_reports) == 2
    assert telegram.sent_reports[0][0] == "1001"
    assert telegram.sent_reports[0][2].total_value == pytest.approx(1600.0)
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

    def _build_client(
        *,
        webhook_background_eval: bool | None = None,
    ) -> tuple[TestClient, _FakeTelegramClient]:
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

    def _dynamic_evaluator() -> Any:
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
