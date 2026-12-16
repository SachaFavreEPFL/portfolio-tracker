"""Tests unitaires isolés pour le bot Telegram (routeur, formatage, client HTTP, sécurité)."""

from __future__ import annotations

import io
import logging
import threading
import traceback
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from portfolio_tracker.contracts import (
    AllocationLine,
    CatalogEntry,
    EvaluationBreakdown,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PortfolioValuation,
    PreferencesConfig,
    StockData,
    StockEvaluation,
    expected_verdict_for_score,
)
from portfolio_tracker.evaluator import EvaluationError, GeminiStockEvaluator
from portfolio_tracker.gcs_catalog import CATALOG_DIR_ENV_VAR, JsonCatalogStore
from portfolio_tracker.gcs_store import GcsPreconditionError
from portfolio_tracker.market_data import (
    MarketDataError,
    StockNotFoundError,
    YFinanceMarketDataProvider,
)
from portfolio_tracker.telegram_bot import (
    AI_IN_FLIGHT_MESSAGE,
    INVALID_SYMBOL_MESSAGE,
    TELEGRAM_BOT_TOKEN_ENV_VAR,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    TelegramClient,
    TelegramCommandHandler,
    TelegramError,
    extract_chat_id,
    format_portfolio_display,
    format_portfolio_report,
    format_portfolio_snapshot,
    resolve_telegram_bot_token,
    split_telegram_message,
)
from scripts import run_bot


class _InMemoryStore:
    """Faux PortfolioStore en mémoire pour tester le routeur et le version_token."""

    def __init__(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = "gen-42",
        fail_on_load: Exception | None = None,
        fail_on_save: Exception | None = None,
    ) -> None:
        self.config = config
        self.version_token = version_token
        self.fail_on_load = fail_on_load
        self.fail_on_save = fail_on_save
        self.saved_calls: list[tuple[PreferencesConfig, str | int | None]] = []

    def load_preferences(self) -> tuple[PreferencesConfig, str | int | None]:
        if self.fail_on_load is not None:
            raise self.fail_on_load
        return self.config, self.version_token

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        if self.fail_on_save is not None:
            raise self.fail_on_save
        self.saved_calls.append((config, version_token))
        self.config = config


def _make_profile(
    *,
    profile_id: str = "sacha",
    name: str = "Sacha Tech",
    chat_id: str = "123456",
    max_position_pct: float = 25.0,
    positions: list[PortfolioPosition] | None = None,
    cash: float = 0.0,
    base_currency: str | None = None,
    updated_at: datetime | None = None,
) -> PortfolioProfile:
    return PortfolioProfile(
        id=profile_id,
        name=name,
        telegram_chat_id=chat_id,
        strategy="Croissance tech long terme",
        max_position_pct=max_position_pct,
        base_currency=base_currency,
        snapshot=PortfolioSnapshot(
            updated_at=updated_at or datetime(2026, 3, 1, 10, 0, tzinfo=UTC),
            positions=positions if positions is not None else [],
            cash=cash,
        ),
    )


class _FakeMarketDataProvider:
    """Faux MarketDataProvider déterministe en mémoire pour les tests unitaires."""

    def __init__(
        self,
        stocks: dict[str, StockData] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self._stocks = stocks or {}
        self._errors = errors or {}
        self.calls: list[str] = []

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        _ = force_refresh
        normalized = symbol.strip().upper()
        self.calls.append(normalized)
        if normalized in self._errors:
            raise self._errors[normalized]
        if normalized not in self._stocks:
            raise StockNotFoundError(f"Symbole inconnu : {normalized}")
        return self._stocks[normalized]


class _FakeContextualEvaluator:
    """Faux évaluateur acceptant portfolio_context pour vérifier le contexte transmis."""

    def __init__(
        self,
        evaluations: dict[str, StockEvaluation] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self._evaluations = evaluations or {}
        self._errors = errors or {}
        self.calls: list[tuple[str, str | None]] = []

    def evaluate(
        self,
        stock: StockData,
        *,
        portfolio_context: str | None = None,
    ) -> StockEvaluation:
        self.calls.append((stock.symbol, portfolio_context))
        if stock.symbol in self._errors:
            raise self._errors[stock.symbol]
        if stock.symbol in self._evaluations:
            return self._evaluations[stock.symbol]
        return _make_evaluation(stock.symbol, 75)


class _FakeBasicEvaluator:
    """Faux évaluateur minimal conforme au Protocol StockEvaluator (sans portfolio_context)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def evaluate(self, stock: StockData) -> StockEvaluation:
        self.calls.append(stock.symbol)
        return _make_evaluation(stock.symbol, 78)


def _make_stock(symbol: str, price: float = 100.0) -> StockData:
    return StockData(symbol=symbol, name=f"{symbol} Corp", price=price, currency="USD")


def _make_update(chat_id: int | str, text: str, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 10,
            "chat": {"id": chat_id, "type": "private"},
            "text": text,
        },
    }


def _make_evaluation(symbol: str = "NVDA", score: int = 82) -> StockEvaluation:
    return StockEvaluation(
        symbol=symbol,
        verdict=expected_verdict_for_score(score),
        score=score,
        comment="Croissance solide portée par la demande IA.",
        summary="Fondamentaux très solides.",
        strengths=["Marges élevées"],
        risks=["Valorisation exigeante"],
        model="gemini-4-hydrogen",
    )


# ---------------------------------------------------------------------------
# Résolution du token Telegram
# ---------------------------------------------------------------------------


def test_resolve_telegram_bot_token_priority_and_env_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text('TELEGRAM_BOT_TOKEN="token-from-dotenv"\n', encoding="utf-8")

    monkeypatch.delenv(TELEGRAM_BOT_TOKEN_ENV_VAR, raising=False)
    assert resolve_telegram_bot_token(env_path=env_file) == "token-from-dotenv"

    monkeypatch.setenv(TELEGRAM_BOT_TOKEN_ENV_VAR, "token-from-env")
    assert resolve_telegram_bot_token(env_path=env_file) == "token-from-env"
    assert resolve_telegram_bot_token(token="token-explicit", env_path=env_file) == "token-explicit"


def test_resolve_telegram_bot_token_missing_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(TELEGRAM_BOT_TOKEN_ENV_VAR, raising=False)
    with pytest.raises(TelegramError, match="introuvable"):
        resolve_telegram_bot_token(env_path=tmp_path / "missing.env")


# ---------------------------------------------------------------------------
# Découpage et formatage des messages
# ---------------------------------------------------------------------------


def test_split_telegram_message_respects_limit_and_natural_boundaries() -> None:
    short = "Bonjour"
    assert split_telegram_message(short) == ["Bonjour"]

    # Découpage privilégiant les paragraphes (\n\n)
    paragraphs = "\n\n".join(f"Paragraphe {i} " + ("x" * 900) for i in range(6))
    assert len(paragraphs) > TELEGRAM_MAX_MESSAGE_LENGTH
    chunks = split_telegram_message(paragraphs)
    assert len(chunks) >= 2
    assert all(0 < len(chunk) <= TELEGRAM_MAX_MESSAGE_LENGTH for chunk in chunks)

    # Coupe dure lorsqu'aucun séparateur n'existe
    dense = "A" * 5000
    dense_chunks = split_telegram_message(dense, max_length=1000)
    assert [len(c) for c in dense_chunks] == [1000, 1000, 1000, 1000, 1000]
    assert "".join(dense_chunks) == dense

    # Coupe sur espace
    spaced = " ".join(["mot"] * 20)
    spaced_chunks = split_telegram_message(spaced, max_length=15)
    assert all(len(c) <= 15 for c in spaced_chunks)
    assert " ".join(spaced_chunks) == spaced

    with pytest.raises(ValueError):
        split_telegram_message("abc", max_length=0)


def test_format_portfolio_display_empty_and_valued() -> None:
    empty_profile = _make_profile(positions=[], cash=0.0)
    empty_val = PortfolioValuation(
        profile_id=empty_profile.id,
        total_equity_value=0.0,
        cash=0.0,
        total_value=0.0,
        lines=[],
    )
    empty_text = format_portfolio_display(empty_profile, empty_val)
    assert "Sacha Tech" in empty_text
    assert "Portefeuille vide" in empty_text

    valued_profile = _make_profile(
        positions=[PortfolioPosition(symbol="NVDA", shares=5)],
        cash=200.0,
        max_position_pct=25.0,
    )
    valuation = PortfolioValuation(
        profile_id=valued_profile.id,
        total_equity_value=700.0,
        cash=200.0,
        total_value=900.0,
        lines=[
            AllocationLine(
                symbol="NVDA",
                shares=5.0,
                price=140.0,
                market_value=700.0,
                weight_pct=77.8,
                exceeds_max_weight=True,
            )
        ],
    )
    text = format_portfolio_display(valued_profile, valuation)
    assert "NVDA — 5 actions | 140.00 | 700.00 (77.8%) ⚠️" in text
    assert "Liquidités : 200.00" in text
    assert "Valeur totale : 900.00" in text
    assert "2026-03-01 10:00 UTC" in text


def test_format_portfolio_report_with_and_without_profile() -> None:
    profile = _make_profile(positions=[PortfolioPosition(symbol="NVDA", shares=2)], cash=0.0)
    valuation = PortfolioValuation(
        profile_id=profile.id,
        total_equity_value=280.0,
        cash=0.0,
        total_value=280.0,
        lines=[
            AllocationLine(
                symbol="NVDA",
                shares=2.0,
                price=140.0,
                market_value=280.0,
                weight_pct=100.0,
                exceeds_max_weight=True,
            )
        ],
    )
    report = format_portfolio_report(profile, valuation, [_make_evaluation("NVDA", 82)])
    assert "Sacha Tech" in report
    assert "NVDA — ACHAT (82/100)" in report
    assert "Croissance solide" in report
    assert "🏆 Top 5 priorités" not in report

    report_no_profile = format_portfolio_report(None, valuation, [])
    assert "sacha" in report_no_profile
    assert "Aucune évaluation disponible." in report_no_profile
    assert "🏆 Top 5 priorités" not in report_no_profile


def test_format_portfolio_report_sorts_evaluations_by_score_then_symbol() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="MSFT", shares=1),
            PortfolioPosition(symbol="AAPL", shares=1),
            PortfolioPosition(symbol="NVDA", shares=1),
            PortfolioPosition(symbol="ASML", shares=1),
        ],
    )
    valuation = PortfolioValuation(
        profile_id=profile.id,
        total_equity_value=400.0,
        cash=0.0,
        total_value=400.0,
        lines=[
            AllocationLine(
                symbol="AAPL",
                shares=1.0,
                price=100.0,
                market_value=100.0,
                weight_pct=25.0,
                exceeds_max_weight=False,
            ),
            AllocationLine(
                symbol="ASML",
                shares=1.0,
                price=100.0,
                market_value=100.0,
                weight_pct=25.0,
                exceeds_max_weight=False,
            ),
            AllocationLine(
                symbol="MSFT",
                shares=1.0,
                price=100.0,
                market_value=100.0,
                weight_pct=25.0,
                exceeds_max_weight=False,
            ),
            AllocationLine(
                symbol="NVDA",
                shares=1.0,
                price=100.0,
                market_value=100.0,
                weight_pct=25.0,
                exceeds_max_weight=False,
            ),
        ],
    )
    evaluations = [
        _make_evaluation("MSFT", 65),
        _make_evaluation("NVDA", 85),
        _make_evaluation("AAPL", 85),
        _make_evaluation("ASML", 30),
    ]

    report = format_portfolio_report(profile, valuation, evaluations)
    analyses_section = report.split("🧠 Analyses Gemini :\n", 1)[1].split("\n\n", 1)[0]
    rendered_lines = analyses_section.splitlines()

    assert [line.split(" ", 2)[1] for line in rendered_lines] == [
        "AAPL",
        "NVDA",
        "MSFT",
        "ASML",
    ]
    assert "🏆 Top 5 priorités" not in report


# ---------------------------------------------------------------------------
# Routeur pur TelegramCommandHandler
# ---------------------------------------------------------------------------


def test_handler_ignores_non_text_updates() -> None:
    store = _InMemoryStore(PreferencesConfig(profiles=[_make_profile()]))
    handler = TelegramCommandHandler(store=store)

    assert extract_chat_id({"update_id": 1}) is None
    assert handler.handle_update({"update_id": 1}) is None
    assert handler.handle_update({"update_id": 2, "message": {"chat": {"id": 123456}}}) is None
    assert handler.handle_update({"update_id": 3, "message": {"chat": {"id": True}, "text": "help"}}) is None
    assert handler.handle_update(_make_update(123456, "   ")) is None
    assert store.saved_calls == []


def test_handler_rejects_unknown_chat_id_without_modifying_store() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=10)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    handler = TelegramCommandHandler(store=store)

    reply_display = handler.handle_update(_make_update(999999, "display"))
    reply_buy = handler.handle_update(_make_update(999999, "buy NVDA 5"))

    assert reply_display == "Accès non autorisé."
    assert reply_buy == "Accès non autorisé."
    assert "NVDA" not in reply_display
    assert store.saved_calls == []


def test_handler_help_and_start_without_slash_and_with_slash_fallback() -> None:
    store = _InMemoryStore(PreferencesConfig(profiles=[_make_profile(chat_id="123456")]))
    handler = TelegramCommandHandler(store=store)

    for cmd in ("help", "HELP", "start", "/start", "help@PortfolioTrackerBot"):
        reply = handler.handle_update(_make_update(123456, cmd))
        assert reply is not None
        assert "• display" in reply
        assert "• watch <SYMBOL> — Ajouter une action à la watchlist (ex. watch NVDA)" in reply
        assert "• remove <SYMBOL> — Retirer une action de la watchlist (ex. remove NVDA)" in reply
        assert "• buy <SYMBOL> <QTY>" in reply
        assert "• sell <SYMBOL> <QTY>" in reply
        assert "• eval [SYMBOL]" in reply
        assert "/display" not in reply
        assert "/watch" not in reply
        assert "/remove" not in reply
        assert "/buy" not in reply
        assert "/sell" not in reply
        assert "/eval" not in reply
        assert "seval" not in reply.lower()


def test_handler_display_returns_raw_snapshot_without_market_calls() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=10, avg_cost=120.5),
            PortfolioPosition(symbol="AAPL", shares=2),
        ],
        cash=500.0,
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    handler = TelegramCommandHandler(store=store)

    reply = handler.handle_update(_make_update(123456, "display"))
    assert reply is not None
    assert "Sacha Tech" in reply
    assert "2026-03-01 10:00 UTC" in reply
    assert "AAPL — 2 actions" in reply
    assert "NVDA — 10 actions | PRU : 120.50" in reply
    assert "Liquidités : 500.00" in reply
    assert reply == format_portfolio_snapshot(profile)

    # Portefeuille vide
    empty_store = _InMemoryStore(PreferencesConfig(profiles=[_make_profile(chat_id="123456")]))
    empty_handler = TelegramCommandHandler(store=empty_store)
    empty_reply = empty_handler.handle_update(_make_update(123456, "display"))
    assert empty_reply is not None
    assert "Portefeuille vide" in empty_reply

    # Portefeuille avec liquidités uniquement
    cash_only_profile = _make_profile(chat_id="123456", positions=[], cash=350.0)
    cash_only_text = format_portfolio_snapshot(cash_only_profile)
    assert "Aucune position en actions." in cash_only_text
    assert "Liquidités : 350.00" in cash_only_text


def test_handler_buy_new_and_existing_position_with_version_token_and_comma() -> None:
    fixed_now = datetime(2026, 4, 15, 14, 30, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0, avg_cost=180.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]), version_token="v-101")
    handler = TelegramCommandHandler(
        store=store,
        clock=lambda: fixed_now,
    )

    # Nouvelle position avec minuscule et virgule décimale
    reply1 = handler.handle_update(_make_update(123456, "buy nvda 1,5"))
    assert reply1 == "✅ Achat enregistré : +1.5 NVDA (nouveau total : 1.5 actions)"
    assert len(store.saved_calls) == 1
    saved_cfg1, token1 = store.saved_calls[0]
    assert token1 == "v-101"
    saved_profile1 = saved_cfg1.profiles[0]
    assert saved_profile1.snapshot.updated_at == fixed_now
    assert {p.symbol: p.shares for p in saved_profile1.snapshot.positions} == {
        "AAPL": 2.0,
        "NVDA": 1.5,
    }

    # Ajout sur position existante (préserve avg_cost)
    reply2 = handler.handle_update(_make_update(123456, "buy AAPL 3"))
    assert reply2 == "✅ Achat enregistré : +3 AAPL (nouveau total : 5 actions)"
    saved_profile2 = store.config.profiles[0]
    aapl_pos = next(p for p in saved_profile2.snapshot.positions if p.symbol == "AAPL")
    assert aapl_pos.shares == 5.0
    assert aapl_pos.avg_cost == 180.0


@pytest.mark.parametrize(
    "bad_command",
    [
        "buy",
        "buy NVDA",
        "buy NVDA 2 extra",
        "buy NVDA 0",
        "buy NVDA -2",
        "buy NVDA nan",
        "buy NVDA inf",
        "buy NVDA -inf",
        "buy NVDA abc",
    ],
)
def test_handler_buy_invalid_inputs_do_not_save(bad_command: str) -> None:
    store = _InMemoryStore(PreferencesConfig(profiles=[_make_profile(chat_id="123456")]))
    handler = TelegramCommandHandler(store=store)

    reply = handler.handle_update(_make_update(123456, bad_command))
    assert reply is not None
    assert not reply.startswith("✅")
    assert store.saved_calls == []


def test_handler_sell_partial_and_full_deletion_and_errors() -> None:
    fixed_now = datetime(2026, 4, 15, 16, 0, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=120.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]), version_token="v-202")
    handler = TelegramCommandHandler(
        store=store,
        clock=lambda: fixed_now,
    )

    # Symbole absent
    reply_absent = handler.handle_update(_make_update(123456, "sell MSFT 1"))
    assert reply_absent is not None
    assert "absente" in reply_absent
    assert store.saved_calls == []

    # Quantité insuffisante
    reply_too_much = handler.handle_update(_make_update(123456, "sell NVDA 6"))
    assert reply_too_much is not None
    assert "Quantité insuffisante" in reply_too_much
    assert store.saved_calls == []

    # Vente partielle
    reply_partial = handler.handle_update(_make_update(123456, "sell nvda 2,5"))
    assert reply_partial == "✅ Vente enregistrée : -2.5 NVDA (restant : 2.5 actions)"
    assert len(store.saved_calls) == 1
    assert store.saved_calls[0][1] == "v-202"
    assert store.config.profiles[0].snapshot.positions[0].shares == 2.5
    assert store.config.profiles[0].snapshot.updated_at == fixed_now

    # Vente totale -> conservation en watchlist (shares=0.0, avg_cost=None)
    reply_full = handler.handle_update(_make_update(123456, "sell NVDA 2.5"))
    assert reply_full == (
        "✅ Vente enregistrée : -2.5 NVDA "
        "(position soldée, conservée en watchlist — remove NVDA pour la retirer)."
    )
    assert len(store.config.profiles[0].snapshot.positions) == 1
    sold_pos = store.config.profiles[0].snapshot.positions[0]
    assert sold_pos.symbol == "NVDA"
    assert sold_pos.shares == 0.0
    assert sold_pos.avg_cost is None

    # Refus de vente sur un titre uniquement en watchlist (shares == 0)
    saved_count_before = len(store.saved_calls)
    reply_watchlist = handler.handle_update(_make_update(123456, "sell NVDA 1"))
    assert reply_watchlist == (
        "Impossible de vendre NVDA : aucune action détenue (en watchlist). "
        "Utilisez remove NVDA pour le retirer."
    )
    assert len(store.saved_calls) == saved_count_before


@pytest.mark.parametrize(
    "bad_command",
    [
        "sell",
        "sell NVDA",
        "sell NVDA 1 extra",
        "sell NVDA 0",
        "sell NVDA -1",
        "sell NVDA nan",
        "sell NVDA inf",
    ],
)
def test_handler_sell_invalid_inputs_do_not_save(bad_command: str) -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=5.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    handler = TelegramCommandHandler(store=store)

    reply = handler.handle_update(_make_update(123456, bad_command))
    assert reply is not None
    assert not reply.startswith("✅")
    assert store.saved_calls == []


def test_handler_handles_store_errors_gracefully() -> None:
    store_load_fail = _InMemoryStore(
        PreferencesConfig(profiles=[]),
        fail_on_load=RuntimeError("disque inaccessible"),
    )
    handler1 = TelegramCommandHandler(store=store_load_fail)
    reply1 = handler1.handle_update(_make_update(123456, "display"))
    assert reply1 is not None
    assert "Erreur interne" in reply1

    store_save_fail = _InMemoryStore(
        PreferencesConfig(profiles=[_make_profile(chat_id="123456")]),
        fail_on_save=RuntimeError("conflit de génération"),
    )
    handler2 = TelegramCommandHandler(store=store_save_fail)
    reply2 = handler2.handle_update(_make_update(123456, "buy NVDA 1"))
    assert reply2 is not None
    assert "Impossible d'enregistrer l'achat" in reply2


# ---------------------------------------------------------------------------
# Client HTTP TelegramClient & Sécurité (aucune fuite de token)
# ---------------------------------------------------------------------------


def test_telegram_client_send_message_splits_long_messages() -> None:
    calls: list[tuple[str, dict[str, Any] | None, int]] = []

    def fake_http(url: str, payload: dict[str, Any] | None, timeout: int) -> dict[str, Any]:
        calls.append((url, payload, timeout))
        return {"ok": True, "result": {"message_id": len(calls)}}

    client = TelegramClient(token="12345:SECRET_TOKEN", http_client=fake_http)
    long_text = "\n\n".join(f"Section {i}: " + ("a" * 1200) for i in range(5))
    assert len(long_text) > TELEGRAM_MAX_MESSAGE_LENGTH

    responses = client.send_message("123456", long_text)

    assert len(responses) >= 2
    assert len(calls) == len(responses)
    for url, payload, _ in calls:
        assert url.endswith("/bot12345:SECRET_TOKEN/sendMessage")
        assert payload is not None
        assert payload["chat_id"] == "123456"
        assert len(payload["text"]) <= TELEGRAM_MAX_MESSAGE_LENGTH


def test_telegram_client_get_updates_and_send_portfolio_report() -> None:
    recorded: list[tuple[str, dict[str, Any] | None, int]] = []

    def fake_http(url: str, payload: dict[str, Any] | None, timeout: int) -> dict[str, Any]:
        recorded.append((url, payload, timeout))
        if url.endswith("/getUpdates"):
            return {"ok": True, "result": [_make_update(123456, "/help", update_id=77)]}
        return {"ok": True, "result": {"message_id": 99}}

    client = TelegramClient(token="999:TOP_SECRET", http_client=fake_http)
    updates = client.get_updates(offset=70, timeout=25)
    assert len(updates) == 1
    assert updates[0]["update_id"] == 77
    assert recorded[0][1] == {"timeout": 25, "offset": 70}
    assert recorded[0][2] >= 35

    profile = _make_profile(positions=[PortfolioPosition(symbol="NVDA", shares=2)])
    valuation = PortfolioValuation(
        profile_id=profile.id,
        total_equity_value=280.0,
        cash=0.0,
        total_value=280.0,
        lines=[
            AllocationLine(
                symbol="NVDA",
                shares=2.0,
                price=140.0,
                market_value=280.0,
                weight_pct=100.0,
                exceeds_max_weight=True,
            )
        ],
    )
    sent = client.send_portfolio_report("123456", profile, valuation, [_make_evaluation()])
    assert sent == [{"message_id": 99}]
    assert recorded[1][1] is not None
    assert "NVDA — ACHAT (82/100)" in recorded[1][1]["text"]


def test_telegram_token_never_leaks_in_http_error_or_traceback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "987654321:AAH_SUPER_SECRET_BOT_TOKEN_XYZ"

    def fake_urlopen(req: Any, timeout: int = 30) -> Any:
        _ = timeout
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=401,
            msg=f"Unauthorized for {req.full_url}",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(f'{{"ok": false, "description": "Bad token {secret_token}"}}'.encode()),
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = TelegramClient(token=secret_token, max_retries=0)

    with caplog.at_level(logging.DEBUG, logger="portfolio_tracker"):
        with pytest.raises(TelegramError) as exc_info:
            client.send_message("123456", "test")
        formatted_tb = traceback.format_exc()

    assert secret_token not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert secret_token not in formatted_tb
    assert secret_token not in caplog.text


def test_telegram_token_never_leaks_in_retry_logs_or_url_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_token = "555555:BB_RETRY_SECRET_TOKEN_999"

    def fake_urlopen(req: Any, timeout: int = 30) -> Any:
        _ = timeout
        raise urllib.error.URLError(
            reason=f"Connection refused for https://api.telegram.org/bot{secret_token}/getUpdates"
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = TelegramClient(
        token=secret_token,
        max_retries=1,
        backoff_seconds=0.0,
        sleep=lambda _: None,
    )

    with caplog.at_level(logging.DEBUG, logger="portfolio_tracker"):
        with pytest.raises(TelegramError) as exc_info:
            client.get_updates(timeout=1)
        formatted_tb = traceback.format_exc()

    assert secret_token not in str(exc_info.value)
    assert "***" in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert secret_token not in formatted_tb
    assert secret_token not in caplog.text
    assert "***" in caplog.text


def test_telegram_token_never_leaks_in_api_error_description_or_injected_transport() -> None:
    secret_token = "777777:CC_INJECTED_SECRET_TOKEN"

    # Cas 1 : l'API renvoie ok=False avec le token dans description
    client_api_err = TelegramClient(
        token=secret_token,
        http_client=lambda _u, _p, _t: {
            "ok": False,
            "description": f"Rejected request for bot{secret_token}",
        },
    )
    with pytest.raises(TelegramError) as exc1:
        client_api_err.send_message("123456", "hello")
    assert secret_token not in str(exc1.value)
    assert "***" in str(exc1.value)

    # Cas 2 : le transport injecté lève une exception contenant le token
    def failing_http(url: str, _p: Any, _t: int) -> dict[str, Any]:
        raise RuntimeError(f"Transport failed on {url}")

    client_transport_err = TelegramClient(token=secret_token, http_client=failing_http)
    with pytest.raises(TelegramError) as exc2:
        client_transport_err.get_updates()
    assert secret_token not in str(exc2.value)
    assert exc2.value.__cause__ is None


# ---------------------------------------------------------------------------
# Commande eval [SYMBOL] & câblage dégradé run_bot.py
# ---------------------------------------------------------------------------


def test_handler_eval_all_positions_and_watchlist_with_portfolio_context() -> None:
    profile = _make_profile(
        chat_id="123456",
        max_position_pct=25.0,
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0),
            PortfolioPosition(symbol="MSFT", shares=2.0),
            PortfolioPosition(symbol="AAPL", shares=0.0),
        ],
        cash=100.0,
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        stocks={
            "NVDA": _make_stock("NVDA", price=100.0),  # 500 -> 50.0%
            "MSFT": _make_stock("MSFT", price=200.0),  # 400 -> 40.0%
            "AAPL": _make_stock("AAPL", price=150.0),  # action suivie (shares=0) -> 0.0%
        }
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={
            "NVDA": _make_evaluation("NVDA", 85),
            "MSFT": _make_evaluation("MSFT", 65),
            "AAPL": _make_evaluation("AAPL", 50),
        }
    )
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    reply = handler.handle_update(_make_update(123456, "eval"))
    assert reply is not None
    assert "Sacha Tech" in reply
    assert "Valeur totale : 1000.00" in reply
    assert "NVDA — ACHAT (85/100)" in reply
    assert "MSFT — CONSERVER (65/100)" in reply
    assert "AAPL — CONSERVER (50/100)" in reply

    # Tous les symboles de snapshot.positions sont évalués dans l'ordre déclaré.
    assert [symbol for symbol, _ in evaluator.calls] == ["NVDA", "MSFT", "AAPL"]

    contexts = {symbol: ctx for symbol, ctx in evaluator.calls}
    assert contexts["NVDA"] is not None
    assert "Croissance tech long terme" in contexts["NVDA"]
    assert "50.0%" in contexts["NVDA"]
    assert "25.0%" in contexts["NVDA"]

    assert contexts["AAPL"] is not None
    assert "Croissance tech long terme" in contexts["AAPL"]
    assert "0.0% (action suivie, position non détenue)" in contexts["AAPL"]
    assert "25.0%" in contexts["AAPL"]


def test_handler_eval_single_symbol_normalizes_case_and_passes_context() -> None:
    profile = _make_profile(
        chat_id="123456",
        max_position_pct=30.0,
        positions=[
            PortfolioPosition(symbol="NVDA", shares=4.0),
            PortfolioPosition(symbol="AAPL", shares=0.0),
        ],
        cash=600.0,
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        stocks={
            "NVDA": _make_stock("NVDA", price=100.0),  # 400 / 1000 = 40.0%
            "AAPL": _make_stock("AAPL", price=150.0),  # 0 / 1000 = 0.0%
            "TSLA": _make_stock("TSLA", price=250.0),  # non détenu = 0.0%
        }
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={
            "NVDA": _make_evaluation("NVDA", 82),
            "TSLA": _make_evaluation("TSLA", 35),
        }
    )
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    reply_held = handler.handle_update(_make_update(123456, "eval nvda"))
    assert reply_held is not None
    assert "NVDA — ACHAT (82/100)" in reply_held
    analyses_section = reply_held.split("🧠 Analyses Gemini :", 1)[1]
    assert "AAPL —" not in analyses_section
    assert len(evaluator.calls) == 1
    assert evaluator.calls[0][0] == "NVDA"
    assert evaluator.calls[0][1] is not None
    assert "40.0%" in evaluator.calls[0][1]
    assert "30.0%" in evaluator.calls[0][1]

    reply_external = handler.handle_update(_make_update(123456, "eval tsla"))
    assert reply_external is not None
    assert "TSLA — VENDRE (35/100)" in reply_external
    assert evaluator.calls[1][0] == "TSLA"
    assert evaluator.calls[1][1] is not None
    assert "0.0% (action suivie, position non détenue)" in evaluator.calls[1][1]


def test_handler_eval_supports_basic_evaluator_without_portfolio_context() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(stocks={"NVDA": _make_stock("NVDA", price=120.0)})
    basic_evaluator = _FakeBasicEvaluator()
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=basic_evaluator,
    )

    reply = handler.handle_update(_make_update(123456, "eval NVDA"))
    assert reply is not None
    assert "NVDA — ACHAT (78/100)" in reply
    assert basic_evaluator.calls == ["NVDA"]


def test_handler_eval_invalid_arguments_returns_syntax_help_without_calls() -> None:
    store = _InMemoryStore(PreferencesConfig(profiles=[_make_profile(chat_id="123456")]))
    market_data = _FakeMarketDataProvider()
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    reply = handler.handle_update(_make_update(123456, "eval NVDA AAPL"))
    assert reply is not None
    assert "eval [SYMBOL]" in reply
    assert market_data.calls == []
    assert evaluator.calls == []


def test_handler_eval_unconfigured_dependencies_return_explicit_messages() -> None:
    store = _InMemoryStore(PreferencesConfig(profiles=[_make_profile(chat_id="123456")]))
    market_data = _FakeMarketDataProvider(stocks={"NVDA": _make_stock("NVDA")})
    evaluator = _FakeContextualEvaluator()

    handler_no_market = TelegramCommandHandler(store=store, market_data=None, evaluator=evaluator)
    reply_no_market = handler_no_market.handle_update(_make_update(123456, "eval NVDA"))
    assert reply_no_market is not None
    assert "données marché" in reply_no_market

    handler_no_eval = TelegramCommandHandler(store=store, market_data=market_data, evaluator=None)
    reply_no_eval = handler_no_eval.handle_update(_make_update(123456, "eval NVDA"))
    assert reply_no_eval is not None
    assert "Gemini" in reply_no_eval
    assert market_data.calls == []


def test_handler_eval_empty_portfolio_and_watchlist_returns_clear_message() -> None:
    profile = _make_profile(chat_id="123456", positions=[])
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider()
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    reply = handler.handle_update(_make_update(123456, "eval"))
    assert reply is not None
    assert "Aucun symbole à évaluer" in reply
    assert market_data.calls == []
    assert evaluator.calls == []


def test_handler_eval_partial_symbol_error_reports_failures_without_leaking_secrets() -> None:
    leaked_secret = "AIza_SUPER_SECRET_KEY_SHOULD_NOT_LEAK"
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2.0),
            PortfolioPosition(symbol="FAIL-EVAL", shares=0.0),
            PortfolioPosition(symbol="CRASH", shares=0.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        stocks={
            "NVDA": _make_stock("NVDA", price=140.0),
            "FAIL-EVAL": _make_stock("FAIL-EVAL", price=50.0),
            "CRASH": _make_stock("CRASH", price=80.0),
        },
        errors={"BAD": StockNotFoundError("Symbole BAD introuvable")},
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={"NVDA": _make_evaluation("NVDA", 84)},
        errors={
            "FAIL-EVAL": EvaluationError(f"Erreur Gemini avec {leaked_secret}"),
            "CRASH": RuntimeError(f"Unexpected failure containing {leaked_secret}"),
        },
    )
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    reply = handler.handle_update(_make_update(123456, "eval"))
    assert reply is not None
    assert "NVDA — ACHAT (84/100)" in reply
    assert "⚠️ Symboles en erreur :" in reply
    assert "• FAIL-EVAL — évaluation Gemini indisponible" in reply
    assert "• CRASH — erreur interne lors de l'évaluation" in reply
    assert leaked_secret not in reply

    reply_bad = handler.handle_update(_make_update(123456, "eval BAD"))
    assert reply_bad is not None
    assert "⚠️ Symboles en erreur :" in reply_bad
    assert "• BAD — symbole introuvable" in reply_bad


def test_handler_eval_valuation_failure_handled_gracefully() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        errors={"NVDA": MarketDataError("Yahoo Finance timeout")},
    )
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    reply = handler.handle_update(_make_update(123456, "eval"))
    assert reply is not None
    assert "Impossible de valoriser le portefeuille" in reply
    assert evaluator.calls == []


def test_non_eval_commands_make_no_market_or_evaluator_calls() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider()
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    assert handler.handle_update(_make_update(123456, "help")) is not None
    assert handler.handle_update(_make_update(123456, "display")) is not None
    assert handler.handle_update(_make_update(123456, "buy NVDA 1")) is not None
    assert handler.handle_update(_make_update(123456, "sell NVDA 1")) is not None
    assert market_data.calls == []
    assert evaluator.calls == []


def test_run_bot_degraded_mode_when_gemini_key_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=12345:TEST_TOKEN\n", encoding="utf-8")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv(TELEGRAM_BOT_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv("PORTFOLIO_GCS_BUCKET", raising=False)
    monkeypatch.setenv(CATALOG_DIR_ENV_VAR, str(tmp_path / "catalog"))

    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=3.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))

    with caplog.at_level(logging.WARNING, logger="portfolio_tracker"):
        handler = run_bot.create_command_handler(store, env_path=env_file)

    assert "Gemini" in caplog.text
    assert isinstance(handler._market_data, YFinanceMarketDataProvider)
    assert isinstance(handler._catalog_store, JsonCatalogStore)
    assert handler._evaluator is None

    # display et help fonctionnent normalement sans appel réseau ; eval retourne un message explicite.
    display_reply = handler.handle_update(_make_update(123456, "display"))
    assert display_reply is not None
    assert "NVDA — 3 actions" in display_reply

    eval_reply = handler.handle_update(_make_update(123456, "eval NVDA"))
    assert eval_reply is not None
    assert "Gemini" in eval_reply


def test_run_bot_main_starts_in_degraded_mode_and_wires_evaluator_when_key_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=12345:TEST_TOKEN\n", encoding="utf-8")
    json_path = tmp_path / "preferences.json"
    json_path.write_text(
        PreferencesConfig(profiles=[_make_profile(chat_id="123456")]).model_dump_json(),
        encoding="utf-8",
    )
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv(TELEGRAM_BOT_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv("PORTFOLIO_GCS_BUCKET", raising=False)
    monkeypatch.setenv(CATALOG_DIR_ENV_VAR, str(tmp_path / "catalog"))

    captured_handlers: list[TelegramCommandHandler] = []

    def fake_polling_loop(
        _client: TelegramClient,
        handler: TelegramCommandHandler,
        *,
        poll_timeout: int = 30,
    ) -> None:
        _ = poll_timeout
        captured_handlers.append(handler)

    monkeypatch.setattr(run_bot, "run_polling_loop", fake_polling_loop)

    with caplog.at_level(logging.WARNING, logger="portfolio_tracker"):
        exit_code = run_bot.main(
            ["--json-path", str(json_path), "--env-file", str(env_file)]
        )

    assert exit_code == 0
    assert len(captured_handlers) == 1
    assert isinstance(captured_handlers[0]._market_data, YFinanceMarketDataProvider)
    assert isinstance(captured_handlers[0]._catalog_store, JsonCatalogStore)
    assert captured_handlers[0]._evaluator is None
    assert "Gemini" in caplog.text

    # Avec GEMINI_API_KEY présente, l'évaluateur est bien câblé.
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key-for-init")
    exit_code_ok = run_bot.main(
        ["--json-path", str(json_path), "--env-file", str(env_file)]
    )
    assert exit_code_ok == 0
    assert len(captured_handlers) == 2
    assert isinstance(captured_handlers[1]._evaluator, GeminiStockEvaluator)


def test_handler_get_ack_message_for_eval_and_non_eval_commands() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2.0),
            PortfolioPosition(symbol="AAPL", shares=0.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    handler = TelegramCommandHandler(
        store,
        market_data=_FakeMarketDataProvider(),
        evaluator=_FakeContextualEvaluator(),
    )

    assert (
        handler.get_ack_message(_make_update("123456", "eval"))
        == "⏳ Évaluation en cours (2 titres)..."
    )
    assert (
        handler.get_ack_message(_make_update("123456", "eval nvda"))
        == "⏳ Évaluation en cours pour NVDA..."
    )
    assert handler.get_ack_message(_make_update("123456", "display")) is None
    assert handler.get_ack_message(_make_update("123456", "buy NVDA 1")) is None
    assert handler.get_ack_message(_make_update("999999", "eval")) is None
    assert handler.get_ack_message(_make_update("123456", "eval NVDA extra")) is None

    # Sans évaluateur configuré : aucun accusé d'attente.
    degraded = TelegramCommandHandler(store, market_data=_FakeMarketDataProvider(), evaluator=None)
    assert degraded.get_ack_message(_make_update("123456", "eval")) is None


def test_handler_eval_valuation_not_found_gives_actionable_symbol_message() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2.0),
            PortfolioPosition(symbol="APPL", shares=5.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        stocks={"NVDA": _make_stock("NVDA", 120.0)},
        errors={"APPL": StockNotFoundError("Aucune donnée trouvée pour le symbole APPL.")},
    )
    handler = TelegramCommandHandler(
        store,
        market_data=market_data,
        evaluator=_FakeContextualEvaluator(),
    )

    reply = handler.handle_update(_make_update("123456", "eval"))

    assert reply is not None
    assert "APPL" in reply
    assert "Yahoo Finance" in reply
    assert "sell APPL 5" in reply


def test_handler_eval_fails_fast_on_gemini_auth_error() -> None:
    profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2.0),
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MSFT", shares=1.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        stocks={
            "NVDA": _make_stock("NVDA", 120.0),
            "AAPL": _make_stock("AAPL", 200.0),
            "MSFT": _make_stock("MSFT", 400.0),
        }
    )
    evaluator = _FakeContextualEvaluator(
        errors={
            "NVDA": EvaluationError(
                "Erreur HTTP 400 (API key not valid. Please pass a valid API key.)."
            ),
            "AAPL": EvaluationError("Should not be called"),
            "MSFT": EvaluationError("Should not be called"),
        }
    )
    handler = TelegramCommandHandler(store, market_data=market_data, evaluator=evaluator)

    reply = handler.handle_update(_make_update("123456", "eval"))

    assert reply is not None
    assert "clé API Gemini invalide" in reply
    assert "GEMINI_API_KEY" in reply
    # Fail-fast : un seul appel Gemini tenté au lieu des 3 symboles.
    assert len(evaluator.calls) == 1


def test_telegram_client_send_chat_action() -> None:
    captured: list[tuple[str, dict[str, Any] | None]] = []

    def fake_http(
        url: str,
        payload: dict[str, Any] | None,
        timeout: int,
    ) -> dict[str, Any]:
        _ = timeout
        captured.append((url, payload))
        return {"ok": True, "result": True}

    client = TelegramClient(token="123:TEST", http_client=fake_http)
    assert client.send_chat_action("123456", "typing") is True
    assert len(captured) == 1
    assert captured[0][0].endswith("/sendChatAction")
    assert captured[0][1] == {"chat_id": "123456", "action": "typing"}


def test_run_polling_loop_sends_ack_and_typing_before_eval_reply() -> None:
    profile = _make_profile(positions=[PortfolioPosition(symbol="NVDA", shares=2.0)])
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(stocks={"NVDA": _make_stock("NVDA", 120.0)})
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(store, market_data=market_data, evaluator=evaluator)

    events: list[tuple[str, str, str]] = []

    class _FakePollingClient:
        def __init__(self) -> None:
            self._calls = 0

        def get_updates(
            self,
            *,
            offset: int | None = None,
            timeout: int = 30,
        ) -> list[dict[str, Any]]:
            _ = (offset, timeout)
            self._calls += 1
            if self._calls == 1:
                return [_make_update("123456", "eval NVDA")]
            raise KeyboardInterrupt

        def send_message(self, chat_id: str, text: str) -> list[dict[str, Any]]:
            events.append(("message", chat_id, text))
            return [{"ok": True}]

        def send_chat_action(self, chat_id: str, action: str = "typing") -> bool:
            events.append(("action", chat_id, action))
            return True

    with pytest.raises(KeyboardInterrupt):
        run_bot.run_polling_loop(
            _FakePollingClient(),  # type: ignore[arg-type]
            handler,
        )

    assert len(events) == 3
    assert events[0] == ("message", "123456", "⏳ Évaluation en cours pour NVDA...")
    assert events[1] == ("action", "123456", "typing")
    assert events[2][0] == "message"
    assert events[2][1] == "123456"
    assert "NVDA" in events[2][2]
    assert "🟢" in events[2][2]


@pytest.mark.parametrize(
    "bad_symbol",
    [
        "A" * 17,
        "FAIL_EVAL",
        "NVDA/AAPL",
        "../etc/passwd",
        "NVDA;DROP",
        "<script>",
        "NVDA$1",
    ],
)
def test_handler_rejects_invalid_symbols_for_buy_sell_eval_and_ack(bad_symbol: str) -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(stocks={"NVDA": _make_stock("NVDA", 120.0)})
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    assert handler.handle_update(_make_update(123456, f"watch {bad_symbol}")) == INVALID_SYMBOL_MESSAGE
    assert handler.handle_update(_make_update(123456, f"remove {bad_symbol}")) == INVALID_SYMBOL_MESSAGE
    assert handler.handle_update(_make_update(123456, f"buy {bad_symbol} 1")) == INVALID_SYMBOL_MESSAGE
    assert handler.handle_update(_make_update(123456, f"sell {bad_symbol} 1")) == INVALID_SYMBOL_MESSAGE
    assert handler.handle_update(_make_update(123456, f"eval {bad_symbol}")) == INVALID_SYMBOL_MESSAGE
    assert handler.get_ack_message(_make_update(123456, f"eval {bad_symbol}")) is None

    assert store.saved_calls == []
    assert market_data.calls == []
    assert evaluator.calls == []


# ---------------------------------------------------------------------------
# Catalogue partagé (Étape 7) : eval sur cache hit/miss, zéro pollution
# ---------------------------------------------------------------------------


class _InMemoryCatalogStore:
    """Faux StockCatalogStore en mémoire avec traçabilité complète des appels."""

    def __init__(self, entries: dict[str, CatalogEntry] | None = None) -> None:
        self.entries: dict[str, CatalogEntry] = dict(entries or {})
        self.get_calls: list[str] = []
        self.save_calls: list[CatalogEntry] = []
        self.delete_calls: list[str] = []
        self.list_calls: int = 0

    def get_entry(self, symbol: str) -> CatalogEntry | None:
        normalized = symbol.strip().upper()
        self.get_calls.append(normalized)
        return self.entries.get(normalized)

    def save_entry(self, entry: CatalogEntry) -> None:
        self.save_calls.append(entry)
        self.entries[entry.symbol] = entry

    def delete_entry(self, symbol: str) -> None:
        normalized = symbol.strip().upper()
        self.delete_calls.append(normalized)
        self.entries.pop(normalized, None)

    def list_symbols(self) -> set[str]:
        self.list_calls += 1
        return set(self.entries.keys())


def _make_catalog_entry(
    symbol: str,
    *,
    price: float = 100.0,
    score: int = 80,
    currency: str = "USD",
    updated_at: datetime | None = None,
) -> CatalogEntry:
    return CatalogEntry(
        symbol=symbol,
        stock=StockData(symbol=symbol, name=f"{symbol} Corp", price=price, currency=currency),
        evaluation=_make_evaluation(symbol, score),
        updated_at=(
            updated_at if updated_at is not None else datetime.now(UTC) - timedelta(hours=1)
        ),
    )


def test_handler_eval_catalog_hit_full_portfolio_and_single_symbol_zero_gemini_zero_stock_market_calls() -> None:
    profile = _make_profile(
        chat_id="123456",
        max_position_pct=25.0,
        positions=[
            PortfolioPosition(symbol="NVDA", shares=4.0),  # 400 / 1000 = 40.0% (> 25% -> ⚠️)
            PortfolioPosition(symbol="MSFT", shares=1.0),  # 100 / 1000 = 10.0%
            PortfolioPosition(symbol="AAPL", shares=0.0),  # 0.0% (watchlist, ACHAT 85 -> #1)
        ],
        cash=500.0,
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={
            "NVDA": _make_catalog_entry("NVDA", price=100.0, score=90),
            "MSFT": _make_catalog_entry("MSFT", price=100.0, score=80),
            "AAPL": _make_catalog_entry("AAPL", price=150.0, score=85),
        }
    )
    market_data = _FakeMarketDataProvider()
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
    )

    # Pas d'accusé de réception quand tous les symboles sont déjà dans le catalogue.
    assert handler.get_ack_message(_make_update("123456", "eval")) is None
    assert handler.get_ack_message(_make_update("123456", "eval nvda")) is None

    reply = handler.handle_update(_make_update("123456", "eval"))
    assert reply is not None
    assert "Valeur totale : 1000.00" in reply
    assert "NVDA — 4 actions | 100.00 | 400.00 (40.0%) ⚠️" in reply
    assert "NVDA — ACHAT (90/100)" in reply
    assert "AAPL — ACHAT (85/100)" in reply
    assert "MSFT — ACHAT (80/100)" in reply
    assert "🏆 Top 5 priorités" not in reply
    assert evaluator.calls == []
    assert market_data.calls == []
    assert catalog.save_calls == []

    # eval <SYMBOL> sur cache hit : 0 appel Gemini, 0 appel market_data.
    reply_single = handler.handle_update(_make_update("123456", "eval NVDA"))
    assert reply_single is not None
    assert "NVDA — ACHAT (90/100)" in reply_single
    analyses_section = reply_single.split("🧠 Analyses Gemini :", 1)[1]
    assert "MSFT —" not in analyses_section
    assert evaluator.calls == []
    assert market_data.calls == []


def test_handler_eval_catalog_hit_multi_currency_only_fetches_fx_from_market_data() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2.0),  # 2 * 100 USD = 200 USD
            PortfolioPosition(symbol="MC.PA", shares=1.0),  # 1 * 500 EUR = 500 EUR
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={
            "NVDA": _make_catalog_entry("NVDA", price=100.0, score=85, currency="USD"),
            "MC.PA": _make_catalog_entry("MC.PA", price=500.0, score=75, currency="EUR"),
        }
    )
    market_data = _FakeMarketDataProvider(
        stocks={"USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.9, currency="EUR")}
    )
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
    )

    reply = handler.handle_update(_make_update("123456", "eval"))
    assert reply is not None
    assert "Valeur totale : 680.00" in reply
    assert evaluator.calls == []
    assert market_data.calls == ["USDEUR=X"]


def test_handler_eval_catalog_cache_miss_evaluates_intrinsically_saves_and_reuses_cache() -> None:
    fixed_now = datetime(2026, 4, 20, 12, 0, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={
            "NVDA": _make_catalog_entry(
                "NVDA",
                price=120.0,
                score=82,
                updated_at=fixed_now - timedelta(hours=1),
            )
        }
    )
    market_data = _FakeMarketDataProvider(
        stocks={"TSLA": _make_stock("TSLA", price=250.0)}
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={"TSLA": _make_evaluation("TSLA", 76)}
    )
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
        clock=lambda: fixed_now,
    )

    # Cache miss sur TSLA : get_ack_message retourne bien l'accusé d'attente.
    assert (
        handler.get_ack_message(_make_update("123456", "eval TSLA"))
        == "⏳ Évaluation en cours pour TSLA..."
    )

    reply_first = handler.handle_update(_make_update("123456", "eval tsla"))
    assert reply_first is not None
    assert "TSLA — ACHAT (76/100)" in reply_first
    # Évaluation strictement intrinsèque (portfolio_context=None).
    assert evaluator.calls == [("TSLA", None)]
    assert market_data.calls == ["TSLA"]
    assert len(catalog.save_calls) == 1
    saved = catalog.save_calls[0]
    assert saved.symbol == "TSLA"
    assert saved.stock.price == 250.0
    assert saved.evaluation.score == 76
    assert saved.updated_at == fixed_now

    # Second eval sur TSLA : cache hit, 0 nouvel appel Gemini ni yfinance, pas d'accusé.
    assert handler.get_ack_message(_make_update("123456", "eval TSLA")) is None
    reply_second = handler.handle_update(_make_update("123456", "eval TSLA"))
    assert reply_second is not None
    assert "TSLA — ACHAT (76/100)" in reply_second
    assert len(evaluator.calls) == 1
    assert market_data.calls == ["TSLA"]
    assert len(catalog.save_calls) == 1


@pytest.mark.parametrize(
    ("symbol", "error", "expected_fragment"),
    [
        ("BADSYM", StockNotFoundError("Symbole introuvable"), "symbole introuvable"),
        ("ERRSYM", MarketDataError("Timeout Yahoo Finance"), "données marché indisponibles"),
    ],
)
def test_handler_eval_catalog_zero_pollution_on_market_errors(
    symbol: str,
    error: Exception,
    expected_fragment: str,
) -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={"NVDA": _make_catalog_entry("NVDA", price=120.0, score=82)}
    )
    market_data = _FakeMarketDataProvider(errors={symbol: error})
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
    )

    reply = handler.handle_update(_make_update("123456", f"eval {symbol}"))
    assert reply is not None
    assert "⚠️ Symboles en erreur :" in reply
    assert f"• {symbol} — {expected_fragment}" in reply
    assert evaluator.calls == []
    assert catalog.save_calls == []
    assert symbol not in catalog.entries


def test_handler_seval_is_rejected_as_unknown_command() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={"NVDA": _make_catalog_entry("NVDA", price=100.0, score=85)}
    )
    market_data = _FakeMarketDataProvider(stocks={"NVDA": _make_stock("NVDA", price=100.0)})
    evaluator = _FakeContextualEvaluator(evaluations={"NVDA": _make_evaluation("NVDA", 85)})
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
    )

    help_reply = handler.handle_update(_make_update("123456", "help"))
    assert help_reply is not None
    assert "seval" not in help_reply.lower()

    for raw_command in ("seval", "/seval", "seval NVDA", "/seval NVDA"):
        update = _make_update("123456", raw_command)
        assert handler.prepare_update(update) == (None, None)
        assert handler.get_ack_message(update) is None
        reply = handler.handle_update(update)
        assert reply == "Commande inconnue. Envoyez help pour afficher les commandes disponibles."

    assert market_data.calls == []
    assert evaluator.calls == []
    assert catalog.get_calls == []
    assert catalog.save_calls == []


@pytest.mark.parametrize(
    ("symbol", "stock"),
    [
        ("NOPRICE", StockData(symbol="NOPRICE", name="NoPrice Corp", price=None, currency="USD")),
        ("NEGPRICE", StockData(symbol="NEGPRICE", name="NegPrice Corp", price=-5.0, currency="USD")),
    ],
)
def test_handler_eval_catalog_cache_miss_invalid_price_skips_gemini_and_catalog(
    symbol: str,
    stock: StockData,
) -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={"NVDA": _make_catalog_entry("NVDA", price=120.0, score=82)}
    )
    market_data = _FakeMarketDataProvider(stocks={symbol: stock})
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
    )

    reply = handler.handle_update(_make_update("123456", f"eval {symbol}"))
    assert reply is not None
    assert "⚠️ Symboles en erreur :" in reply
    assert f"• {symbol} — données marché indisponibles" in reply
    assert reply.count(f"• {symbol} —") == 1
    assert evaluator.calls == []
    assert catalog.save_calls == []
    assert symbol not in catalog.entries


def test_handler_eval_catalog_partial_market_data_error_preserves_valid_positions_without_duplicates() -> None:
    profile = _make_profile(
        chat_id="123456",
        max_position_pct=50.0,
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2.0),  # 2 * 100 = 200 (catalogue)
            PortfolioPosition(symbol="AAPL", shares=1.0),  # 1 * 200 = 200 (cache miss valide)
            PortfolioPosition(symbol="BADTICK", shares=3.0),  # StockNotFoundError
            PortfolioPosition(symbol="DOWNYF", shares=2.0),  # MarketDataError
            PortfolioPosition(symbol="NOPRICE", shares=1.0),  # price=None
        ],
        cash=100.0,  # total valorisé = 200 + 200 + 100 = 500
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={"NVDA": _make_catalog_entry("NVDA", price=100.0, score=85)}
    )
    market_data = _FakeMarketDataProvider(
        stocks={
            "AAPL": _make_stock("AAPL", price=200.0),
            "NOPRICE": StockData(symbol="NOPRICE", name="NoPrice Corp", price=None, currency="USD"),
        },
        errors={
            "BADTICK": StockNotFoundError("Ticker inconnu : BADTICK"),
            "DOWNYF": MarketDataError("Timeout Yahoo Finance"),
        },
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={"AAPL": _make_evaluation("AAPL", 78)}
    )
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
    )

    reply = handler.handle_update(_make_update("123456", "eval"))
    assert reply is not None
    assert "Valeur totale : 500.00" in reply
    assert "NVDA — ACHAT (85/100)" in reply
    assert "AAPL — ACHAT (78/100)" in reply
    assert "⚠️ Symboles en erreur :" in reply
    assert "• BADTICK — symbole introuvable" in reply
    assert "• DOWNYF — données marché indisponibles" in reply
    assert "• NOPRICE — données marché indisponibles" in reply
    # Aucun doublon d'erreur entre la pré-résolution de valorisation et la boucle target_symbols.
    assert reply.count("• BADTICK —") == 1
    assert reply.count("• DOWNYF —") == 1
    assert reply.count("• NOPRICE —") == 1

    # Seul AAPL (cache miss valide) déclenche Gemini et une écriture catalogue.
    assert evaluator.calls == [("AAPL", None)]
    assert [entry.symbol for entry in catalog.save_calls] == ["AAPL"]
    assert "BADTICK" not in catalog.entries
    assert "DOWNYF" not in catalog.entries
    assert "NOPRICE" not in catalog.entries


def test_handler_eval_catalog_all_positions_fail_market_data_returns_clean_valuation_error() -> None:
    # Cas 1 : plusieurs positions, toutes en échec sur market_data.
    multi_profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="BADTICK", shares=2.0),
            PortfolioPosition(symbol="NOPRICE", shares=1.0),
        ],
    )
    multi_catalog = _InMemoryCatalogStore()
    multi_evaluator = _FakeContextualEvaluator()
    multi_handler = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[multi_profile])),
        market_data=_FakeMarketDataProvider(
            stocks={
                "NOPRICE": StockData(
                    symbol="NOPRICE", name="NoPrice Corp", price=None, currency="USD"
                )
            },
            errors={"BADTICK": StockNotFoundError("Ticker introuvable : BADTICK")},
        ),
        evaluator=multi_evaluator,
        catalog_store=multi_catalog,
    )

    multi_reply = multi_handler.handle_update(_make_update("123456", "eval"))
    assert multi_reply is not None
    assert "❌ Impossible de valoriser le portefeuille" in multi_reply
    assert multi_evaluator.calls == []
    assert multi_catalog.save_calls == []
    assert multi_catalog.entries == {}

    # Cas 2 : une seule position en échec StockNotFoundError -> message actionnable avec commande sell.
    single_profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="BADTICK", shares=2.0)],
    )
    single_catalog = _InMemoryCatalogStore()
    single_evaluator = _FakeContextualEvaluator()
    single_handler = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[single_profile])),
        market_data=_FakeMarketDataProvider(
            errors={"BADTICK": StockNotFoundError("Ticker introuvable : BADTICK")}
        ),
        evaluator=single_evaluator,
        catalog_store=single_catalog,
    )

    single_reply = single_handler.handle_update(_make_update("123456", "eval"))
    assert single_reply is not None
    assert "❌ Impossible de valoriser le portefeuille" in single_reply
    assert "BADTICK" in single_reply
    assert "sell BADTICK 2" in single_reply
    assert single_evaluator.calls == []
    assert single_catalog.save_calls == []
    assert single_catalog.entries == {}


def test_handler_eval_and_ack_treat_expired_catalog_entry_as_cache_miss_and_serve_fresh() -> None:
    fixed_now = datetime(2026, 4, 20, 12, 0, tzinfo=UTC)
    max_age = timedelta(days=7)
    profile = _make_profile(
        chat_id="123456",
        max_position_pct=50.0,
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2.0),  # expirée -> recalculée à 150.0 (300)
            PortfolioPosition(symbol="AAPL", shares=1.0),  # fraîche -> servie à 200.0 (200)
        ],
        cash=100.0,
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={
            # Borne exacte (age == max_age) : expirée -> cache-miss.
            "NVDA": _make_catalog_entry(
                "NVDA",
                price=90.0,
                score=45,
                updated_at=fixed_now - max_age,
            ),
            # Fraîche (age < max_age) : servie sans appel Gemini ni market_data.
            "AAPL": _make_catalog_entry(
                "AAPL",
                price=200.0,
                score=85,
                updated_at=fixed_now - timedelta(hours=6),
            ),
        }
    )
    market_data = _FakeMarketDataProvider(
        stocks={"NVDA": _make_stock("NVDA", price=150.0)}
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={"NVDA": _make_evaluation("NVDA", 88)}
    )
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
        clock=lambda: fixed_now,
        catalog_max_age=max_age,
    )

    # Entrée fraîche : aucun accusé ; entrée expirée : accusé d'attente.
    assert handler.get_ack_message(_make_update("123456", "eval AAPL")) is None
    assert (
        handler.get_ack_message(_make_update("123456", "eval NVDA"))
        == "⏳ Évaluation en cours pour NVDA..."
    )
    assert (
        handler.get_ack_message(_make_update("123456", "eval"))
        == "⏳ Évaluation en cours (2 titres)..."
    )

    # eval portefeuille : seul NVDA (expiré) est recalculé et réécrit dans le catalogue.
    reply = handler.handle_update(_make_update("123456", "eval"))
    assert reply is not None
    assert "Valeur totale : 600.00" in reply  # 2*150 + 1*200 + 100
    assert "NVDA — ACHAT (88/100)" in reply
    assert "AAPL — ACHAT (85/100)" in reply
    assert market_data.calls == ["NVDA"]
    assert evaluator.calls == [("NVDA", None)]
    assert len(catalog.save_calls) == 1
    refreshed = catalog.save_calls[0]
    assert refreshed.symbol == "NVDA"
    assert refreshed.stock.price == 150.0
    assert refreshed.evaluation.score == 88
    assert refreshed.updated_at == fixed_now

    # Après réécriture : NVDA est désormais frais -> pas d'accusé ni de nouvel appel Gemini.
    assert handler.get_ack_message(_make_update("123456", "eval NVDA")) is None
    assert handler.get_ack_message(_make_update("123456", "eval")) is None
    reply_second = handler.handle_update(_make_update("123456", "eval NVDA"))
    assert reply_second is not None
    assert "NVDA — ACHAT (88/100)" in reply_second
    assert market_data.calls == ["NVDA"]
    assert evaluator.calls == [("NVDA", None)]
    assert len(catalog.save_calls) == 1


def test_handler_eval_single_symbol_recomputes_future_entry_and_valuation_ignores_expired_peer() -> None:
    fixed_now = datetime(2026, 4, 20, 12, 0, tzinfo=UTC)
    max_age = timedelta(hours=24)
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="MSFT", shares=2.0),  # expirée -> valorisée via fallback
            PortfolioPosition(symbol="AAPL", shares=1.0),  # date future -> recalculée
        ],
        cash=0.0,
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={
            "MSFT": _make_catalog_entry(
                "MSFT",
                price=100.0,
                score=70,
                updated_at=fixed_now - timedelta(days=3),
            ),
            "AAPL": _make_catalog_entry(
                "AAPL",
                price=50.0,
                score=40,
                updated_at=fixed_now + timedelta(minutes=10),
            ),
        }
    )
    market_data = _FakeMarketDataProvider(
        stocks={
            "MSFT": _make_stock("MSFT", price=300.0),
            "AAPL": _make_stock("AAPL", price=200.0),
        }
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={"AAPL": _make_evaluation("AAPL", 81)}
    )
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
        clock=lambda: fixed_now,
        catalog_max_age=max_age,
    )

    assert (
        handler.get_ack_message(_make_update("123456", "eval AAPL"))
        == "⏳ Évaluation en cours pour AAPL..."
    )
    reply = handler.handle_update(_make_update("123456", "eval AAPL"))
    assert reply is not None
    # Valorisation : 2*300 (MSFT rafraîchi via fallback) + 1*200 (AAPL recalculé) = 800.00.
    assert "Valeur totale : 800.00" in reply
    assert "AAPL — ACHAT (81/100)" in reply
    assert set(market_data.calls) == {"AAPL", "MSFT"}
    assert evaluator.calls == [("AAPL", None)]
    assert len(catalog.save_calls) == 1
    assert catalog.save_calls[0].symbol == "AAPL"
    assert catalog.save_calls[0].updated_at == fixed_now


# ---------------------------------------------------------------------------
# Fiche détaillée sur eval <SYMBOL> vs vue compacte sur eval global
# ---------------------------------------------------------------------------


def test_eval_global_stays_compact_while_eval_symbol_shows_detailed_card() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=2.0),
            PortfolioPosition(symbol="MSFT", shares=1.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        stocks={
            "NVDA": _make_stock("NVDA", price=140.0),
            "MSFT": _make_stock("MSFT", price=400.0),
        }
    )
    nvda_eval = StockEvaluation(
        symbol="NVDA",
        verdict="ACHAT",
        score=82,
        breakdown=EvaluationBreakdown(
            fundamentals=22,
            valuation=18,
            catalysts_news=23,
            risks_news=19,
        ),
        comment="Leadership IA intact malgré un PER fwd exigeant.",
        summary="Demande Blackwell très forte et marges record.",
        strengths=["Moat CUDA solide", "Visibilité carnet de commandes"],
        risks=["Concentration clients cloud", "Restrictions export"],
        model="gemini-4-hydrogen",
        sources=[],
    )
    msft_eval = StockEvaluation(
        symbol="MSFT",
        verdict="CONSERVER",
        score=64,
        breakdown=EvaluationBreakdown(
            fundamentals=21,
            valuation=13,
            catalysts_news=16,
            risks_news=14,
        ),
        comment="Qualité élevée mais valorisation tendue.",
        summary="Azure progresse, CapEx élevés à digérer.",
        strengths=["Revenus récurrents"],
        risks=["Pression CapEx"],
        model="gemini-4-hydrogen",
        sources=["Reuters (https://reuters.com/msft)"],
    )
    evaluator = _FakeContextualEvaluator(evaluations={"NVDA": nvda_eval, "MSFT": msft_eval})
    handler = TelegramCommandHandler(store=store, market_data=market_data, evaluator=evaluator)

    # 1. eval global : compact (1 ligne/action, pas de fiche détaillée, pas de Top 5).
    reply_global = handler.handle_update(_make_update("123456", "eval"))
    assert reply_global is not None
    assert "🏆 Top 5 priorités" not in reply_global
    assert "📊 Détail :" not in reply_global
    assert "📝 Synthèse :" not in reply_global
    assert "✅ Points forts :" not in reply_global
    assert "⚠️ Risques :" not in reply_global
    assert "ℹ️ Aucune source web récente citée." not in reply_global
    analyses_lines = reply_global.split("🧠 Analyses Gemini :\n", 1)[1].splitlines()
    assert len(analyses_lines) == 2

    # 2. eval NVDA (sources == []) : fiche détaillée complète + mention d'absence de sources.
    reply_nvda = handler.handle_update(_make_update("123456", "eval NVDA"))
    assert reply_nvda is not None
    assert "🟢 NVDA — ACHAT (82/100) : Leadership IA intact malgré un PER fwd exigeant." in reply_nvda
    assert (
        "📊 Détail : Fondamentaux 22/25 | Valorisation 18/25 | Actualité 23/25 | Risques 19/25"
        in reply_nvda
    )
    assert "📝 Synthèse : Demande Blackwell très forte et marges record." in reply_nvda
    assert "✅ Points forts :\n• Moat CUDA solide\n• Visibilité carnet de commandes" in reply_nvda
    assert "⚠️ Risques :\n• Concentration clients cloud\n• Restrictions export" in reply_nvda
    assert "ℹ️ Aucune source web récente citée." in reply_nvda

    # 3. eval MSFT (sources non vide) : pas de mention d'absence de sources.
    reply_msft = handler.handle_update(_make_update("123456", "eval MSFT"))
    assert reply_msft is not None
    assert (
        "📊 Détail : Fondamentaux 21/25 | Valorisation 13/25 | Actualité 16/25 | Risques 14/25"
        in reply_msft
    )
    assert "📝 Synthèse : Azure progresse, CapEx élevés à digérer." in reply_msft
    assert "ℹ️ Aucune source web récente citée." not in reply_msft


def test_eval_symbol_is_backward_compatible_when_breakdown_is_none() -> None:
    fixed_now = datetime(2026, 4, 20, 12, 0, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    legacy_eval = StockEvaluation(
        symbol="AAPL",
        verdict="CONSERVER",
        score=62,
        breakdown=None,
        comment="Croissance modérée et multiple exigeant.",
        summary="Services solides, cycle iPhone mature.",
        strengths=["Écosystème fidèle"],
        risks=["Croissance matérielle modérée"],
        model="gemini-4-hydrogen",
        sources=[],
    )
    catalog = _InMemoryCatalogStore(
        entries={
            "AAPL": CatalogEntry(
                symbol="AAPL",
                stock=_make_stock("AAPL", price=200.0),
                evaluation=legacy_eval,
                updated_at=fixed_now,
            )
        }
    )
    handler = TelegramCommandHandler(
        store=store,
        catalog_store=catalog,
        clock=lambda: fixed_now,
    )

    reply = handler.handle_update(_make_update("123456", "eval AAPL"))
    assert reply is not None
    assert "🟡 AAPL — CONSERVER (62/100) : Croissance modérée et multiple exigeant." in reply
    assert "📊 Détail :" not in reply
    assert "📝 Synthèse : Services solides, cycle iPhone mature." in reply
    assert "✅ Points forts :\n• Écosystème fidèle" in reply
    assert "⚠️ Risques :\n• Croissance matérielle modérée" in reply
    assert "ℹ️ Aucune source web récente citée." in reply


def test_catalog_eval_skips_catalog_lookup_for_fx_pairs() -> None:
    fixed_now = datetime(2026, 4, 20, 12, 0, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),  # 2 * 200 USD * 0.90 = 360 EUR
            PortfolioPosition(symbol="MC.PA", shares=1.0),  # 1 * 500 EUR = 500 EUR
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={
            "AAPL": _make_catalog_entry(
                "AAPL", price=200.0, score=80, currency="USD", updated_at=fixed_now
            ),
            "MC.PA": _make_catalog_entry(
                "MC.PA", price=500.0, score=75, currency="EUR", updated_at=fixed_now
            ),
        }
    )
    market_data = _FakeMarketDataProvider(
        stocks={
            "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.90, currency="EUR"),
        }
    )
    evaluator = _FakeContextualEvaluator()
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
        clock=lambda: fixed_now,
    )

    reply = handler.handle_update(_make_update("123456", "eval"))
    assert reply is not None
    # 360 EUR (AAPL) + 500 EUR (MC.PA) = 860.00 EUR.
    assert "Valeur totale : 860.00" in reply
    assert catalog.get_calls == ["AAPL", "MC.PA"]
    assert "USDEUR=X" not in catalog.get_calls
    assert market_data.calls == ["USDEUR=X"]


def test_prepare_and_handle_prepared_update_avoids_duplicate_reads() -> None:
    class _CountingStore(_InMemoryStore):
        def __init__(self, config: PreferencesConfig) -> None:
            super().__init__(config)
            self.load_calls = 0

        def load_preferences(self) -> tuple[PreferencesConfig, str | int | None]:
            self.load_calls += 1
            return super().load_preferences()

    fixed_now = datetime(2026, 4, 20, 12, 0, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=1.0),
            PortfolioPosition(symbol="MSFT", shares=2.0),
        ],
    )
    store = _CountingStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={
            "AAPL": _make_catalog_entry("AAPL", price=200.0, score=80, updated_at=fixed_now),
            "MSFT": _make_catalog_entry("MSFT", price=400.0, score=75, updated_at=fixed_now),
        }
    )
    market_data = _FakeMarketDataProvider(
        stocks={"NVDA": _make_stock("NVDA", price=150.0)}
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={"NVDA": _make_evaluation("NVDA", 88)}
    )
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
        clock=lambda: fixed_now,
    )

    # 1. Cache hit complet : 1 seule lecture preferences et 1 lecture catalogue par symbole.
    update_hit = _make_update("123456", "eval")
    ack_hit, ctx_hit = handler.prepare_update(update_hit)
    assert ack_hit is None
    assert ctx_hit is not None
    reply_hit = handler.handle_prepared_update(update_hit, ctx_hit)
    assert reply_hit is not None
    assert store.load_calls == 1
    assert catalog.get_calls == ["AAPL", "MSFT"]

    # 2. Cache miss (eval NVDA) : 1 seule lecture preferences et 1 lecture catalogue par symbole.
    store.load_calls = 0
    catalog.get_calls.clear()
    update_miss = _make_update("123456", "eval NVDA")
    ack_miss, ctx_miss = handler.prepare_update(update_miss)
    assert ack_miss == "⏳ Évaluation en cours pour NVDA..."
    assert ctx_miss is not None
    reply_miss = handler.handle_prepared_update(update_miss, ctx_miss)
    assert reply_miss is not None
    assert "NVDA" in reply_miss
    assert store.load_calls == 1
    assert catalog.get_calls.count("NVDA") == 1
    assert catalog.get_calls.count("AAPL") == 1
    assert catalog.get_calls.count("MSFT") == 1



# ---------------------------------------------------------------------------
# Gestion de la watchlist (Étape 9) : watch, remove, buy/sell/display/erreur
# ---------------------------------------------------------------------------


def test_handler_watch_nominal_idempotent_and_already_held() -> None:
    fixed_now = datetime(2026, 4, 21, 9, 30, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=3.0, avg_cost=180.0),
            PortfolioPosition(symbol="MSFT", shares=0.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]), version_token="v-watch")
    handler = TelegramCommandHandler(store=store, clock=lambda: fixed_now)

    # Ajout nominal avec normalisation de casse et suffixe
    reply_add = handler.handle_update(_make_update(123456, "watch mc.pa"))
    assert reply_add == "👀 MC.PA ajouté à la watchlist."
    assert len(store.saved_calls) == 1
    saved_cfg, token = store.saved_calls[0]
    assert token == "v-watch"
    saved_profile = saved_cfg.profiles[0]
    assert saved_profile.snapshot.updated_at == fixed_now
    mc_pos = next(p for p in saved_profile.snapshot.positions if p.symbol == "MC.PA")
    assert mc_pos.shares == 0.0
    assert mc_pos.avg_cost is None

    # Idempotence si déjà en watchlist (shares == 0) : aucune sauvegarde
    reply_dup = handler.handle_update(_make_update(123456, "watch msft"))
    assert reply_dup == "ℹ️ MSFT est déjà dans votre watchlist."
    assert len(store.saved_calls) == 1

    # Conservation intacte si déjà détenu (shares > 0) : aucune sauvegarde
    reply_held = handler.handle_update(_make_update(123456, "watch AAPL"))
    assert reply_held == "ℹ️ AAPL est déjà en portefeuille (3 actions) et suivi automatiquement."
    assert len(store.saved_calls) == 1
    aapl_pos = next(p for p in store.config.profiles[0].snapshot.positions if p.symbol == "AAPL")
    assert aapl_pos.shares == 3.0
    assert aapl_pos.avg_cost == 180.0


@pytest.mark.parametrize(
    "bad_command",
    [
        "watch",
        "watch NVDA extra",
        "watch NVDA AAPL",
    ],
)
def test_handler_watch_invalid_syntax_does_not_save(bad_command: str) -> None:
    store = _InMemoryStore(PreferencesConfig(profiles=[_make_profile(chat_id="123456")]))
    handler = TelegramCommandHandler(store=store)

    reply = handler.handle_update(_make_update(123456, bad_command))
    assert reply == "Syntaxe attendue : watch <SYMBOL> (ex. watch NVDA)"
    assert store.saved_calls == []


def test_handler_remove_nominal_held_refusal_and_absent() -> None:
    fixed_now = datetime(2026, 4, 21, 10, 15, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=4.0, avg_cost=175.0),
            PortfolioPosition(symbol="NVDA", shares=0.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]), version_token="v-remove")
    handler = TelegramCommandHandler(store=store, clock=lambda: fixed_now)

    # Refus si le titre est encore détenu (shares > 0)
    reply_held = handler.handle_update(_make_update(123456, "remove aapl"))
    assert reply_held == (
        "Impossible de retirer AAPL : vous détenez encore 4 actions. "
        "Vendez d'abord avec : sell AAPL 4"
    )
    assert store.saved_calls == []

    # Erreur si le symbole est absent du snapshot
    reply_absent = handler.handle_update(_make_update(123456, "remove TSLA"))
    assert reply_absent == "Impossible de retirer TSLA : absent du portefeuille et de la watchlist."
    assert store.saved_calls == []

    # Suppression nominale d'un titre en watchlist (shares == 0)
    reply_ok = handler.handle_update(_make_update(123456, "remove nvda"))
    assert reply_ok == "🗑️ NVDA retiré de la watchlist."
    assert len(store.saved_calls) == 1
    saved_cfg, token = store.saved_calls[0]
    assert token == "v-remove"
    saved_profile = saved_cfg.profiles[0]
    assert saved_profile.snapshot.updated_at == fixed_now
    assert [p.symbol for p in saved_profile.snapshot.positions] == ["AAPL"]


@pytest.mark.parametrize(
    "bad_command",
    [
        "remove",
        "remove NVDA extra",
        "remove NVDA AAPL",
    ],
)
def test_handler_remove_invalid_syntax_does_not_save(bad_command: str) -> None:
    store = _InMemoryStore(PreferencesConfig(profiles=[_make_profile(chat_id="123456")]))
    handler = TelegramCommandHandler(store=store)

    reply = handler.handle_update(_make_update(123456, bad_command))
    assert reply == "Syntaxe attendue : remove <SYMBOL> (ex. remove NVDA)"
    assert store.saved_calls == []


def test_handler_buy_on_watchlist_position_upgrades_without_duplicate() -> None:
    fixed_now = datetime(2026, 4, 21, 11, 0, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=0.0),
            PortfolioPosition(symbol="AAPL", shares=2.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]), version_token="v-buy-wl")
    handler = TelegramCommandHandler(store=store, clock=lambda: fixed_now)

    reply = handler.handle_update(_make_update(123456, "buy nvda 3"))
    assert reply == "✅ Achat enregistré : +3 NVDA (nouveau total : 3 actions)"
    assert len(store.saved_calls) == 1
    assert store.saved_calls[0][1] == "v-buy-wl"
    positions = store.config.profiles[0].snapshot.positions
    nvda_positions = [p for p in positions if p.symbol == "NVDA"]
    assert len(nvda_positions) == 1
    assert nvda_positions[0].shares == 3.0


def test_format_portfolio_snapshot_separates_held_and_watchlist_sections() -> None:
    # 1. Portefeuille mixte : détenus + watchlist + liquidités
    mixed_profile = _make_profile(
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=120.0),
            PortfolioPosition(symbol="AAPL", shares=0.0),
            PortfolioPosition(symbol="MC.PA", shares=0.0),
        ],
        cash=250.0,
    )
    mixed_text = format_portfolio_snapshot(mixed_profile)
    assert "NVDA — 5 actions | PRU : 120.00" in mixed_text
    assert "👀 Watchlist :" in mixed_text
    held_idx = mixed_text.index("NVDA — 5 actions")
    wl_idx = mixed_text.index("👀 Watchlist :")
    cash_idx = mixed_text.index("Liquidités : 250.00")
    assert held_idx < wl_idx < cash_idx
    assert "AAPL" in mixed_text[wl_idx:cash_idx]
    assert "MC.PA" in mixed_text[wl_idx:cash_idx]

    # 2. Portefeuille uniquement en watchlist (sans liquidités)
    wl_only_profile = _make_profile(
        positions=[PortfolioPosition(symbol="TSLA", shares=0.0)],
        cash=0.0,
    )
    wl_only_text = format_portfolio_snapshot(wl_only_profile)
    assert "Portefeuille vide" not in wl_only_text
    assert "👀 Watchlist :" in wl_only_text
    assert "TSLA" in wl_only_text
    assert "Liquidités" not in wl_only_text

    # 3. Portefeuille uniquement en watchlist avec liquidités
    wl_cash_profile = _make_profile(
        positions=[PortfolioPosition(symbol="TSLA", shares=0.0)],
        cash=150.0,
    )
    wl_cash_text = format_portfolio_snapshot(wl_cash_profile)
    assert "👀 Watchlist :" in wl_cash_text
    assert "TSLA" in wl_cash_text
    assert "Liquidités : 150.00" in wl_cash_text

    # 4. Portefeuille uniquement en liquidités (aucune watchlist)
    cash_only_profile = _make_profile(positions=[], cash=400.0)
    cash_only_text = format_portfolio_snapshot(cash_only_profile)
    assert "Aucune position en actions." in cash_only_text
    assert "👀 Watchlist :" not in cash_only_text
    assert "Liquidités : 400.00" in cash_only_text


def test_handler_eval_valuation_not_found_suggests_remove_for_watchlist_symbol() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="BADWL", shares=0.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        errors={"BADWL": StockNotFoundError("Ticker introuvable : BADWL")}
    )
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=_FakeContextualEvaluator(),
    )

    reply = handler.handle_update(_make_update("123456", "eval"))
    assert reply is not None
    assert "❌ Impossible de valoriser le portefeuille" in reply
    assert "BADWL" in reply
    assert "remove BADWL" in reply
    assert "sell BADWL" not in reply


# ---------------------------------------------------------------------------
# Commande suggest (propositions de diversification via Gemini)
# ---------------------------------------------------------------------------


class _FakeSuggester:
    """Faux StockSuggester enregistrant exactement les arguments reçus."""

    def __init__(
        self,
        suggestions: Any = None,
        *,
        error: Exception | None = None,
    ) -> None:
        from portfolio_tracker.contracts import DiversificationIdea, DiversificationSuggestions

        self.calls: list[dict[str, Any]] = []
        self._error = error
        self._suggestions = suggestions or DiversificationSuggestions(
            ideas=[
                DiversificationIdea(
                    symbol="JNJ",
                    name="Johnson & Johnson",
                    sector="Santé",
                    rationale="Exposition défensive peu corrélée aux semi-conducteurs.",
                ),
                DiversificationIdea(
                    symbol="ASML.AS",
                    name="ASML Holding",
                    sector="Équipement semi-conducteurs",
                    rationale="Leader européen sur la lithographie EUV.",
                ),
                DiversificationIdea(
                    symbol="MC.PA",
                    name="LVMH",
                    sector="Consommation discrétionnaire",
                    rationale="Diversification européenne sur le luxe mondial.",
                ),
            ],
            model="gemini-2.5-flash",
            sources=["Reuters (https://reuters.com/markets)"],
        )

    def suggest_diversification(
        self,
        *,
        held_positions: Any,
        watchlist_positions: Any,
        strategy: str,
        max_position_pct: float,
    ) -> Any:
        self.calls.append(
            {
                "held_positions": list(held_positions),
                "watchlist_positions": list(watchlist_positions),
                "strategy": strategy,
                "max_position_pct": max_position_pct,
            }
        )
        if self._error is not None:
            raise self._error
        return self._suggestions


def test_handler_help_includes_suggest_and_rejects_suggest_arguments() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    suggester = _FakeSuggester()
    handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=suggester,
    )

    help_reply = handler.handle_update(_make_update("123456", "help"))
    assert help_reply is not None
    assert "• suggest — Proposer 3 nouvelles actions pour diversifier le portefeuille" in help_reply

    bad_reply = handler.handle_update(_make_update("123456", "suggest NVDA"))
    assert bad_reply == "Syntaxe attendue : suggest"
    assert handler.get_ack_message(_make_update("123456", "suggest NVDA")) is None
    assert suggester.calls == []
    assert store.saved_calls == []


def test_handler_suggest_unconfigured_and_ack_message() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))

    handler_without = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=None,
    )
    assert handler_without.get_ack_message(_make_update("123456", "suggest")) is None
    reply_without = handler_without.handle_update(_make_update("123456", "suggest"))
    assert reply_without is not None
    assert "GEMINI_API_KEY" in reply_without

    handler_with = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=_FakeSuggester(),
    )
    assert (
        handler_with.get_ack_message(_make_update("123456", "suggest"))
        == "⏳ Recherche de 3 idées de diversification en cours..."
    )
    assert (
        handler_with.get_ack_message(_make_update("123456", "/suggest"))
        == "⏳ Recherche de 3 idées de diversification en cours..."
    )


def test_handler_suggest_is_read_only_enriches_from_catalog_and_protects_privacy(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="NVDA",
            stock=StockData(
                symbol="NVDA",
                name="NVIDIA",
                price=150.0,
                currency="USD",
                sector="Technology",
                country="United States",
            ),
            evaluation=_make_evaluation("NVDA", 85),
            updated_at=now,
        )
    )
    catalog_store.save_entry(
        CatalogEntry(
            symbol="AAPL",
            stock=StockData(
                symbol="AAPL",
                name="Apple",
                price=200.0,
                currency="USD",
                sector="Consumer Electronics",
                country="United States",
            ),
            evaluation=_make_evaluation("AAPL", 72),
            updated_at=now,
        )
    )

    profile = _make_profile(
        name="Confidentiel Dupont",
        chat_id="998877",
        cash=12345.67,
        positions=[
            PortfolioPosition(symbol="NVDA", shares=17.25, avg_cost=91.43),
            PortfolioPosition(symbol="AAPL", shares=0.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider()

    captured_prompt: list[str] = []

    def fake_gemini_http(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        captured_prompt.append(payload["contents"][0]["parts"][0]["text"])
        return {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "text": (
                                    '{"ideas": ['
                                    '{"symbol": "JNJ", "name": "Johnson & Johnson", "sector": "Santé", "rationale": "Santé défensive."},'
                                    '{"symbol": "ASML.AS", "name": "ASML", "sector": "Tech EU", "rationale": "Lithographie."},'
                                    '{"symbol": "MC.PA", "name": "LVMH", "sector": "Luxe", "rationale": "Luxe mondial."}'
                                    "]}"
                                )
                            }
                        ],
                    }
                }
            ]
        }

    suggester = GeminiStockEvaluator(
        api_key="AIza_FAKE_TEST_KEY",
        http_client=fake_gemini_http,
    )
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        suggester=suggester,
        catalog_store=catalog_store,
        clock=lambda: now,
    )

    reply = handler.handle_update(_make_update("998877", "/suggest"))
    assert reply is not None
    assert "JNJ" in reply
    assert "ASML.AS" in reply
    assert "MC.PA" in reply
    assert "Pour suivre : watch <SYMBOL> | Pour acheter : buy <SYMBOL> <QTY>" in reply

    # Lecture seule stricte : aucune écriture dans preferences.json
    assert store.saved_calls == []
    # Utilisation du catalogue GCS : aucun appel yfinance requis pour NVDA
    assert market_data.calls == []

    # Confidentialité stricte du prompt envoyé à Gemini
    assert len(captured_prompt) == 1
    prompt = captured_prompt[0]
    for forbidden in ("17.25", "91.43", "12345.67", "Confidentiel Dupont", "998877"):
        assert forbidden not in prompt
    assert "NVDA (poids=17.3%" in prompt
    assert "Technology" in prompt
    assert "United States" in prompt
    assert "note=85/100" in prompt
    assert "AAPL" in prompt


def test_handler_suggest_degrades_gracefully_when_market_data_fails_and_supports_empty_portfolio() -> None:
    # 1. Erreur marché sur les poids -> weight_pct=None sans bloquer
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=100.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    failing_market = _FakeMarketDataProvider(
        errors={"NVDA": MarketDataError("Yahoo Finance indisponible")}
    )
    suggester = _FakeSuggester()
    handler = TelegramCommandHandler(
        store=store,
        market_data=failing_market,
        suggester=suggester,
    )

    reply = handler.handle_update(_make_update("123456", "suggest"))
    assert reply is not None
    assert "JNJ" in reply
    assert len(suggester.calls) == 1
    assert suggester.calls[0]["held_positions"][0].weight_pct is None
    assert store.saved_calls == []

    # 2. Portefeuille vide -> propositions basées sur strategy
    empty_profile = _make_profile(chat_id="123456", positions=[])
    empty_store = _InMemoryStore(PreferencesConfig(profiles=[empty_profile]))
    empty_suggester = _FakeSuggester()
    empty_handler = TelegramCommandHandler(
        store=empty_store,
        market_data=_FakeMarketDataProvider(),
        suggester=empty_suggester,
    )
    empty_reply = empty_handler.handle_update(_make_update("123456", "suggest"))
    assert empty_reply is not None
    assert "JNJ" in empty_reply
    assert empty_suggester.calls[0]["held_positions"] == []
    assert empty_suggester.calls[0]["watchlist_positions"] == []
    assert empty_suggester.calls[0]["strategy"] == "Croissance tech long terme"


def test_handler_suggest_handles_gemini_auth_and_generic_errors() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))

    auth_handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=_FakeSuggester(
            error=EvaluationError("Erreur HTTP 403 lors de l'appel à l'API Gemini")
        ),
    )
    auth_reply = auth_handler.handle_update(_make_update("123456", "suggest"))
    assert auth_reply is not None
    assert "clé API Gemini invalide ou non autorisée" in auth_reply

    generic_handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=_FakeSuggester(error=EvaluationError("Timeout réseau")),
    )
    generic_reply = generic_handler.handle_update(_make_update("123456", "suggest"))
    assert generic_reply is not None
    assert (
        generic_reply
        == "❌ Impossible de générer des suggestions : délai d'attente Gemini dépassé, réessayez plus tard."
    )


# ---------------------------------------------------------------------------
# Commande advise (conseil global d'amélioration du portefeuille)
# ---------------------------------------------------------------------------


class _FakeAdvisor:
    """Faux StockAdvisor enregistrant exactement les arguments reçus."""

    def __init__(
        self,
        advice: Any = None,
        *,
        error: Exception | None = None,
    ) -> None:
        from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

        self.calls: list[dict[str, Any]] = []
        self._error = error
        self._custom_advice = advice
        self._default_items = [
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="NVDA",
                name="NVIDIA",
                sector="Technology",
                allocation_pct=None,
                rationale="Poids supérieur à la limite cible.",
            ),
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="ASML.AS",
                name="ASML Holding",
                sector="Semiconductors",
                allocation_pct=60.0,
                rationale="Valorisation attractive en Europe.",
            ),
            PortfolioAdviceItem(
                action="DIVERSIFIER",
                symbol="JNJ",
                name="Johnson & Johnson",
                sector="Healthcare",
                allocation_pct=40.0,
                rationale="Exposition défensive hors Tech.",
            ),
        ]
        self._PortfolioAdvice = PortfolioAdvice
        self._PortfolioAdviceItem = PortfolioAdviceItem

    def advise_portfolio(
        self,
        *,
        held_positions: Any,
        watchlist_positions: Any,
        strategy: str,
        max_position_pct: float,
        budget_amount: float | None = None,
    ) -> Any:
        self.calls.append(
            {
                "held_positions": list(held_positions),
                "watchlist_positions": list(watchlist_positions),
                "strategy": strategy,
                "max_position_pct": max_position_pct,
                "budget_amount": budget_amount,
            }
        )
        if self._error is not None:
            raise self._error
        if self._custom_advice is not None:
            return self._custom_advice
        if budget_amount is None:
            items = [
                item.model_copy(update={"allocation_pct": None})
                for item in self._default_items
            ]
        else:
            items = list(self._default_items)
        return self._PortfolioAdvice(
            diagnosis="Trop exposé à la Tech US, il faut rééquilibrer vers la Santé.",
            recommendations=items,
            budget_amount=budget_amount,
            model="gemini-2.5-flash",
            sources=["Reuters (https://reuters.com/markets)"],
        )


def test_handler_help_includes_advise_and_rejects_invalid_syntax() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    advisor = _FakeAdvisor()
    handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        advisor=advisor,
    )

    help_reply = handler.handle_update(_make_update("123456", "help"))
    assert help_reply is not None
    assert "advise [MONTANT]" in help_reply

    for bad_cmd in ("advise 0", "advise -10", "advise abc", "advise 100 200", "/advise 0"):
        bad_reply = handler.handle_update(_make_update("123456", bad_cmd))
        assert bad_reply == "Syntaxe attendue : advise [MONTANT]"
        ack, ctx = handler.prepare_update(_make_update("123456", bad_cmd))
        assert ack is None
        assert ctx is None

    assert advisor.calls == []
    assert store.saved_calls == []


def test_handler_advise_ack_and_unconfigured() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))

    handler_without = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        advisor=None,
    )
    assert handler_without.get_ack_message(_make_update("123456", "advise")) is None
    ack_none, ctx_none = handler_without.prepare_update(_make_update("123456", "advise 2000"))
    assert ack_none is None
    assert ctx_none is None
    reply_without = handler_without.handle_update(_make_update("123456", "advise"))
    assert reply_without is not None
    assert "GEMINI_API_KEY" in reply_without

    handler_with = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        advisor=_FakeAdvisor(),
    )
    expected_ack = "⏳ Analyse globale du portefeuille et préparation des conseils en cours..."
    for cmd in ("advise", "/advise", "advise 2000", "/advise 1500,50"):
        ack, ctx = handler_with.prepare_update(_make_update("123456", cmd))
        assert ack == expected_ack
        assert ctx is not None
        assert handler_with.get_ack_message(_make_update("123456", cmd)) == expected_ack


def test_handler_advise_without_budget_and_with_decimal_or_comma_budget() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=100.0),
            PortfolioPosition(symbol="ASML.AS", shares=1.0, avg_cost=700.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(
        stocks={
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=150.0, currency="USD"),
            "ASML.AS": StockData(symbol="ASML.AS", name="ASML", price=600.0, currency="EUR"),
            "JNJ": StockData(symbol="JNJ", name="Johnson & Johnson", price=160.0, currency="USD"),
            "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.8, currency="EUR"),
        }
    )
    advisor = _FakeAdvisor()
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        advisor=advisor,
    )

    # 1. Sans budget
    reply_no_budget = handler.handle_update(_make_update("123456", "/advise"))
    assert reply_no_budget is not None
    assert "Diagnostic : Trop exposé à la Tech US" in reply_no_budget
    assert "➖ ALLÉGER — NVDA" in reply_no_budget
    assert "➕ RENFORCER — ASML.AS" in reply_no_budget
    assert "🆕 DIVERSIFIER — JNJ" in reply_no_budget
    assert "Budget à déployer" not in reply_no_budget
    assert advisor.calls[-1]["budget_amount"] is None

    # 2. Avec budget entier (2000) : calcul EUR + estimation actions convertie via USDEUR=X
    # JNJ = 160 USD * 0.8 = 128 EUR -> 800 EUR / 128 EUR = 6.25 actions
    reply_budget = handler.handle_update(_make_update("123456", "advise 2000"))
    assert reply_budget is not None
    assert "Budget à déployer : 2000.00 EUR" in reply_budget
    assert "Diagnostic : Trop exposé à la Tech US" in reply_budget
    assert "Allocation : 0 % (hors budget)" in reply_budget
    assert "Allocation : 60.0% -> 1200.00 EUR (~2.00 actions)" in reply_budget
    assert "Allocation : 40.0% -> 800.00 EUR (~6.25 actions)" in reply_budget
    assert advisor.calls[-1]["budget_amount"] == 2000.0

    # 3. Avec virgule décimale (1500,50)
    reply_comma = handler.handle_update(_make_update("123456", "advise 1500,50"))
    assert reply_comma is not None
    assert "Budget à déployer : 1500.50 EUR" in reply_comma
    assert advisor.calls[-1]["budget_amount"] == 1500.5

    # Lecture seule stricte
    assert store.saved_calls == []


def test_handler_advise_budget_degrades_gracefully_when_price_lookup_fails() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=100.0),
            PortfolioPosition(symbol="ASML.AS", shares=1.0, avg_cost=700.0),
        ],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    failing_market = _FakeMarketDataProvider(
        errors={
            "NVDA": MarketDataError("Yahoo Finance indisponible"),
            "ASML.AS": MarketDataError("Yahoo Finance indisponible"),
            "JNJ": MarketDataError("Yahoo Finance indisponible"),
        }
    )
    advisor = _FakeAdvisor()
    handler = TelegramCommandHandler(
        store=store,
        market_data=failing_market,
        advisor=advisor,
    )

    reply = handler.handle_update(_make_update("123456", "advise 2000"))
    assert reply is not None
    assert "Budget à déployer : 2000.00 EUR" in reply
    assert "Allocation : 60.0% -> 1200.00 EUR" in reply
    assert "Allocation : 40.0% -> 800.00 EUR" in reply
    assert "actions)" not in reply
    assert store.saved_calls == []


def test_handler_advise_uses_profile_base_currency_and_defaults_to_eur() -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

    # 1. base_currency explicite "USD" : affichage USD + conversion EUR->USD pour ASML.AS
    profile_usd = _make_profile(
        chat_id="123456",
        base_currency="USD",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=100.0),
            PortfolioPosition(symbol="ASML.AS", shares=1.0, avg_cost=700.0),
        ],
    )
    market_usd = _FakeMarketDataProvider(
        stocks={
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=150.0, currency="USD"),
            "ASML.AS": StockData(symbol="ASML.AS", name="ASML", price=600.0, currency="EUR"),
            "JNJ": StockData(symbol="JNJ", name="Johnson & Johnson", price=160.0, currency="USD"),
            "EURUSD=X": StockData(symbol="EURUSD=X", name="EUR/USD", price=1.25, currency="USD"),
        }
    )
    handler_usd = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile_usd])),
        market_data=market_usd,
        advisor=_FakeAdvisor(),
    )
    reply_usd = handler_usd.handle_update(_make_update("123456", "advise 2000"))
    assert reply_usd is not None
    assert "Budget à déployer : 2000.00 USD" in reply_usd
    # ASML.AS : 600 EUR * 1.25 = 750 USD -> 1200 / 750 = 1.60 actions
    assert "Allocation : 60.0% -> 1200.00 USD (~1.60 actions)" in reply_usd
    # JNJ : 160 USD (même devise que le budget) -> 800 / 160 = 5.00 actions
    assert "Allocation : 40.0% -> 800.00 USD (~5.00 actions)" in reply_usd
    assert "EUR" not in reply_usd

    # 2. base_currency explicite " chf " (normalisation casse/espaces)
    chf_advice = PortfolioAdvice(
        diagnosis="Portefeuille suisse équilibré.",
        recommendations=[
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="NVDA",
                name="NVIDIA",
                sector="Technology",
                allocation_pct=None,
                rationale="Réduire la concentration tech.",
            ),
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="NOVN.SW",
                name="Novartis",
                sector="Healthcare",
                allocation_pct=None,
                rationale="Cœur défensif.",
            ),
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="NESN.SW",
                name="Nestlé",
                sector="Consumer Defensive",
                allocation_pct=100.0,
                rationale="Défensive de qualité en CHF.",
            ),
        ],
        budget_amount=1000.0,
        model="gemini-2.5-flash",
    )
    profile_chf = _make_profile(chat_id="123456", base_currency=" chf ")
    handler_chf = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile_chf])),
        market_data=_FakeMarketDataProvider(
            stocks={"NESN.SW": StockData(symbol="NESN.SW", name="Nestlé", price=250.0, currency="CHF")}
        ),
        advisor=_FakeAdvisor(advice=chf_advice),
    )
    reply_chf = handler_chf.handle_update(_make_update("123456", "advise 1000"))
    assert reply_chf is not None
    assert "Budget à déployer : 1000.00 CHF" in reply_chf
    assert "Allocation : 100.0% -> 1000.00 CHF (~4.00 actions)" in reply_chf

    # 3. Repli sur "EUR" quand base_currency est None
    eur_advice = PortfolioAdvice(
        diagnosis="Exposition européenne.",
        recommendations=[
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="NVDA",
                name="NVIDIA",
                sector="Technology",
                allocation_pct=None,
                rationale="Prendre des profits.",
            ),
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="MC.PA",
                name="LVMH",
                sector="Consumer Cyclical",
                allocation_pct=None,
                rationale="Position équilibrée.",
            ),
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="ASML.AS",
                name="ASML Holding",
                sector="Semiconductors",
                allocation_pct=100.0,
                rationale="Leader européen.",
            ),
        ],
        budget_amount=1200.0,
        model="gemini-2.5-flash",
    )
    profile_none = _make_profile(chat_id="123456", base_currency=None)
    handler_none = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile_none])),
        market_data=_FakeMarketDataProvider(
            stocks={"ASML.AS": StockData(symbol="ASML.AS", name="ASML", price=600.0, currency="EUR")}
        ),
        advisor=_FakeAdvisor(advice=eur_advice),
    )
    reply_none = handler_none.handle_update(_make_update("123456", "advise 1200"))
    assert reply_none is not None
    assert "Budget à déployer : 1200.00 EUR" in reply_none
    assert "Allocation : 100.0% -> 1200.00 EUR (~2.00 actions)" in reply_none


def test_handler_advise_fx_direct_and_inverse_pairs() -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

    usd_two_items_advice = PortfolioAdvice(
        diagnosis="Rééquilibrage vers deux titres US.",
        recommendations=[
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="NVDA",
                name="NVIDIA",
                sector="Technology",
                allocation_pct=None,
                rationale="Poids élevé.",
            ),
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="MSFT",
                name="Microsoft",
                sector="Technology",
                allocation_pct=60.0,
                rationale="Croissance cloud.",
            ),
            PortfolioAdviceItem(
                action="DIVERSIFIER",
                symbol="JNJ",
                name="Johnson & Johnson",
                sector="Healthcare",
                allocation_pct=40.0,
                rationale="Santé défensive.",
            ),
        ],
        budget_amount=2000.0,
        model="gemini-2.5-flash",
    )
    profile = _make_profile(chat_id="123456", base_currency="EUR")

    # 1. Paire directe USDEUR=X (avec cache FX sur les 2 titres USD)
    direct_market = _FakeMarketDataProvider(
        stocks={
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
            "JNJ": StockData(symbol="JNJ", name="Johnson & Johnson", price=160.0, currency="USD"),
            "USDEUR=X": StockData(symbol="USDEUR=X", name="USD/EUR", price=0.8, currency="EUR"),
        }
    )
    direct_handler = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile])),
        market_data=direct_market,
        advisor=_FakeAdvisor(advice=usd_two_items_advice),
    )
    direct_reply = direct_handler.handle_update(_make_update("123456", "advise 2000"))
    assert direct_reply is not None
    # MSFT : 400 USD * 0.8 = 320 EUR -> 1200 / 320 = 3.75 actions
    assert "Allocation : 60.0% -> 1200.00 EUR (~3.75 actions)" in direct_reply
    # JNJ : 160 USD * 0.8 = 128 EUR -> 800 / 128 = 6.25 actions
    assert "Allocation : 40.0% -> 800.00 EUR (~6.25 actions)" in direct_reply
    assert direct_market.calls.count("USDEUR=X") == 1

    # 2. Paire inverse EURUSD=X uniquement (1 / 1.25 = 0.8)
    inverse_market = _FakeMarketDataProvider(
        stocks={
            "MSFT": StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
            "JNJ": StockData(symbol="JNJ", name="Johnson & Johnson", price=160.0, currency="USD"),
            "EURUSD=X": StockData(symbol="EURUSD=X", name="EUR/USD", price=1.25, currency="USD"),
        }
    )
    inverse_handler = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile])),
        market_data=inverse_market,
        advisor=_FakeAdvisor(advice=usd_two_items_advice),
    )
    inverse_reply = inverse_handler.handle_update(_make_update("123456", "advise 2000"))
    assert inverse_reply is not None
    assert "Allocation : 60.0% -> 1200.00 EUR (~3.75 actions)" in inverse_reply
    assert "Allocation : 40.0% -> 800.00 EUR (~6.25 actions)" in inverse_reply
    assert inverse_market.calls.count("EURUSD=X") == 1


def test_handler_advise_same_currency_skips_fx_lookup() -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

    eur_advice = PortfolioAdvice(
        diagnosis="Allocation 100% zone euro.",
        recommendations=[
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="AI.PA",
                name="Air Liquide",
                sector="Basic Materials",
                allocation_pct=None,
                rationale="Cœur industriel stable.",
            ),
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="ASML.AS",
                name="ASML Holding",
                sector="Semiconductors",
                allocation_pct=60.0,
                rationale="Semi-conducteurs.",
            ),
            PortfolioAdviceItem(
                action="DIVERSIFIER",
                symbol="MC.PA",
                name="LVMH",
                sector="Consumer Cyclical",
                allocation_pct=40.0,
                rationale="Luxe européen.",
            ),
        ],
        budget_amount=2000.0,
        model="gemini-2.5-flash",
    )
    profile = _make_profile(chat_id="123456", base_currency="EUR")
    market_data = _FakeMarketDataProvider(
        stocks={
            "ASML.AS": StockData(symbol="ASML.AS", name="ASML", price=600.0, currency="EUR"),
            "MC.PA": StockData(symbol="MC.PA", name="LVMH", price=400.0, currency="EUR"),
        }
    )
    handler = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile])),
        market_data=market_data,
        advisor=_FakeAdvisor(advice=eur_advice),
    )

    reply = handler.handle_update(_make_update("123456", "advise 2000"))
    assert reply is not None
    assert "Allocation : 60.0% -> 1200.00 EUR (~2.00 actions)" in reply
    assert "Allocation : 40.0% -> 800.00 EUR (~2.00 actions)" in reply
    assert not any(sym.endswith("=X") for sym in market_data.calls)


def test_handler_advise_normalizes_gbp_pence_before_fx_conversion() -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

    uk_advice = PortfolioAdvice(
        diagnosis="Diversification Londres (pence GBp et GBX).",
        recommendations=[
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="ASML.AS",
                name="ASML Holding",
                sector="Semiconductors",
                allocation_pct=None,
                rationale="Base européenne.",
            ),
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="AZN.L",
                name="AstraZeneca",
                sector="Healthcare",
                allocation_pct=50.0,
                rationale="Pharma UK.",
            ),
            PortfolioAdviceItem(
                action="DIVERSIFIER",
                symbol="SHEL.L",
                name="Shell",
                sector="Energy",
                allocation_pct=50.0,
                rationale="Énergie UK.",
            ),
        ],
        budget_amount=1000.0,
        model="gemini-2.5-flash",
    )
    profile = _make_profile(chat_id="123456", base_currency="EUR")
    market_data = _FakeMarketDataProvider(
        stocks={
            # 10000 GBp = 100 GBP -> * 1.25 = 125 EUR -> 500 / 125 = 4.00 actions
            "AZN.L": StockData(symbol="AZN.L", name="AstraZeneca", price=10000.0, currency="GBp"),
            # 2500 GBX = 25 GBP -> * 1.25 = 31.25 EUR -> 500 / 31.25 = 16.00 actions
            "SHEL.L": StockData(symbol="SHEL.L", name="Shell", price=2500.0, currency="GBX"),
            "GBPEUR=X": StockData(symbol="GBPEUR=X", name="GBP/EUR", price=1.25, currency="EUR"),
        }
    )
    handler = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile])),
        market_data=market_data,
        advisor=_FakeAdvisor(advice=uk_advice),
    )

    reply = handler.handle_update(_make_update("123456", "advise 1000"))
    assert reply is not None
    assert "Budget à déployer : 1000.00 EUR" in reply
    assert "Allocation : 50.0% -> 500.00 EUR (~4.00 actions)" in reply
    assert "Allocation : 50.0% -> 500.00 EUR (~16.00 actions)" in reply
    assert market_data.calls.count("GBPEUR=X") == 1


def test_handler_advise_degrades_gracefully_when_fx_unavailable_or_market_data_none() -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

    # 1. Taux FX indisponible pour JNJ (USD -> EUR) : ASML.AS garde son estimation, JNJ l'omet
    profile = _make_profile(
        chat_id="123456",
        base_currency="EUR",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=100.0),
            PortfolioPosition(symbol="ASML.AS", shares=1.0, avg_cost=700.0),
        ],
    )
    market_without_fx = _FakeMarketDataProvider(
        stocks={
            "NVDA": StockData(symbol="NVDA", name="NVIDIA", price=150.0, currency="USD"),
            "ASML.AS": StockData(symbol="ASML.AS", name="ASML", price=600.0, currency="EUR"),
            "JNJ": StockData(symbol="JNJ", name="Johnson & Johnson", price=160.0, currency="USD"),
        }
    )
    handler_no_fx = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile])),
        market_data=market_without_fx,
        advisor=_FakeAdvisor(),
    )
    reply_no_fx = handler_no_fx.handle_update(_make_update("123456", "advise 2000"))
    assert reply_no_fx is not None
    assert "Budget à déployer : 2000.00 EUR" in reply_no_fx
    assert "Allocation : 60.0% -> 1200.00 EUR (~2.00 actions)" in reply_no_fx
    assert "Allocation : 40.0% -> 800.00 EUR\n" in reply_no_fx
    assert "800.00 EUR (~" not in reply_no_fx

    # 2. market_data is None : un titre en devise différente (USD vs EUR) est exclu
    advice = PortfolioAdvice(
        diagnosis="Test sans fournisseur marché.",
        recommendations=[
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="NVDA",
                name="NVIDIA",
                sector="Technology",
                allocation_pct=None,
                rationale="Réduction.",
            ),
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="ASML.AS",
                name="ASML Holding",
                sector="Semiconductors",
                allocation_pct=60.0,
                rationale="Euro.",
            ),
            PortfolioAdviceItem(
                action="DIVERSIFIER",
                symbol="JNJ",
                name="Johnson & Johnson",
                sector="Healthcare",
                allocation_pct=40.0,
                rationale="US.",
            ),
        ],
        budget_amount=2000.0,
        model="gemini-2.5-flash",
    )
    handler_none_market = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile])),
        market_data=None,
        advisor=_FakeAdvisor(advice=advice),
    )
    resolved = handler_none_market._resolve_advice_prices(
        advice,
        cached_stocks={
            "ASML.AS": StockData(symbol="ASML.AS", name="ASML", price=600.0, currency="EUR"),
            "JNJ": StockData(symbol="JNJ", name="Johnson & Johnson", price=160.0, currency="USD"),
        },
        target_currency="EUR",
    )
    assert resolved == {"ASML.AS": 600.0}


def test_handler_advise_preserves_estimate_when_stock_currency_is_none() -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, PortfolioAdviceItem

    advice = PortfolioAdvice(
        diagnosis="Compatibilité devise absente.",
        recommendations=[
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="NVDA",
                name="NVIDIA",
                sector="Technology",
                allocation_pct=None,
                rationale="Réduction.",
            ),
            PortfolioAdviceItem(
                action="ALLEGER",
                symbol="ASML.AS",
                name="ASML Holding",
                sector="Semiconductors",
                allocation_pct=None,
                rationale="Maintien.",
            ),
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="CUSTOM",
                name="Custom Asset",
                sector="Diversified",
                allocation_pct=100.0,
                rationale="Cours sans devise renseignée.",
            ),
        ],
        budget_amount=1000.0,
        model="gemini-2.5-flash",
    )
    profile = _make_profile(chat_id="123456", base_currency="EUR")
    market_data = _FakeMarketDataProvider(
        stocks={"CUSTOM": StockData(symbol="CUSTOM", name="Custom Asset", price=200.0, currency=None)}
    )
    handler = TelegramCommandHandler(
        store=_InMemoryStore(PreferencesConfig(profiles=[profile])),
        market_data=market_data,
        advisor=_FakeAdvisor(advice=advice),
    )

    reply = handler.handle_update(_make_update("123456", "advise 1000"))
    assert reply is not None
    assert "Budget à déployer : 1000.00 EUR" in reply
    assert "Allocation : 100.0% -> 1000.00 EUR (~5.00 actions)" in reply
    assert not any(sym.endswith("=X") for sym in market_data.calls)


def test_handler_advise_handles_gemini_auth_and_generic_errors() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))

    auth_handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        advisor=_FakeAdvisor(error=EvaluationError("Erreur HTTP 403 lors de l'appel à l'API Gemini")),
    )
    auth_reply = auth_handler.handle_update(_make_update("123456", "advise"))
    assert auth_reply is not None
    assert "clé API Gemini invalide ou non autorisée" in auth_reply

    generic_handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        advisor=_FakeAdvisor(error=EvaluationError("Timeout réseau")),
    )
    generic_reply = generic_handler.handle_update(_make_update("123456", "advise 500"))
    assert generic_reply is not None
    assert (
        generic_reply
        == "❌ Impossible de générer des conseils : délai d'attente Gemini dépassé, réessayez plus tard."
    )
    assert store.saved_calls == []


# ---------------------------------------------------------------------------
# Retry optimiste GCS (GcsPreconditionError) sur buy / sell / watch / remove
# ---------------------------------------------------------------------------


class _ConflictStore:
    """Faux PortfolioStore simulant des conflits de version GCS (GcsPreconditionError)."""

    def __init__(
        self,
        initial_config: PreferencesConfig,
        *,
        initial_token: str = "gen-1",
        fail_times: int = 1,
        concurrent_config: PreferencesConfig | None = None,
        concurrent_token: str = "gen-2",
    ) -> None:
        self.config = initial_config
        self.version_token: str | int | None = initial_token
        self._remaining_failures = fail_times
        self._concurrent_config = concurrent_config
        self._concurrent_token = concurrent_token
        self.load_calls: int = 0
        self.save_attempts: list[tuple[PreferencesConfig, str | int | None]] = []

    def load_preferences(self) -> tuple[PreferencesConfig, str | int | None]:
        self.load_calls += 1
        return self.config, self.version_token

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        self.save_attempts.append((config, version_token))
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            if self._concurrent_config is not None:
                self.config = self._concurrent_config
            self.version_token = self._concurrent_token
            raise GcsPreconditionError("Conflit de génération GCS simulé")
        self.config = config
        self.version_token = f"gen-saved-{len(self.save_attempts)}"


@pytest.mark.parametrize(
    ("command", "expected_snippet", "expected_symbol", "expected_shares"),
    [
        ("buy NVDA 3", "✅ Achat enregistré : +3 NVDA (nouveau total : 8 actions)", "NVDA", 8.0),
        ("sell NVDA 2", "✅ Vente enregistrée : -2 NVDA (restant : 3 actions)", "NVDA", 3.0),
        ("watch ASML.AS", "👀 ASML.AS ajouté à la watchlist.", "ASML.AS", 0.0),
        ("remove MSFT", "🗑️ MSFT retiré de la watchlist.", "MSFT", None),
    ],
)
def test_handler_retries_gcs_precondition_error_and_preserves_concurrent_changes(
    command: str,
    expected_snippet: str,
    expected_symbol: str,
    expected_shares: float | None,
) -> None:
    initial_sacha = _make_profile(
        profile_id="sacha",
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=100.0),
            PortfolioPosition(symbol="MSFT", shares=0.0),
        ],
    )
    initial_alex = _make_profile(
        profile_id="alex",
        name="Alex",
        chat_id="999999",
        positions=[PortfolioPosition(symbol="AAPL", shares=1.0)],
    )
    # Modification concurrente survenue avant le 1er save : autre profil modifié + nouvelle position sur sacha.
    concurrent_sacha = _make_profile(
        profile_id="sacha",
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0, avg_cost=100.0),
            PortfolioPosition(symbol="MSFT", shares=0.0),
            PortfolioPosition(symbol="GOOGL", shares=2.0),
        ],
    )
    concurrent_alex = _make_profile(
        profile_id="alex",
        name="Alex",
        chat_id="999999",
        positions=[PortfolioPosition(symbol="AAPL", shares=4.0)],
    )

    store = _ConflictStore(
        PreferencesConfig(profiles=[initial_sacha, initial_alex]),
        initial_token="gen-1",
        fail_times=1,
        concurrent_config=PreferencesConfig(profiles=[concurrent_sacha, concurrent_alex]),
        concurrent_token="gen-2",
    )
    handler = TelegramCommandHandler(store=store)

    reply = handler.handle_update(_make_update("123456", command))

    assert reply == expected_snippet
    assert store.load_calls == 2
    assert [token for _, token in store.save_attempts] == ["gen-1", "gen-2"]

    saved_sacha = next(p for p in store.config.profiles if p.id == "sacha")
    saved_alex = next(p for p in store.config.profiles if p.id == "alex")
    # Préservation des modifications concurrentes (autre profil + autre position).
    assert [(p.symbol, p.shares) for p in saved_alex.snapshot.positions] == [("AAPL", 4.0)]
    positions_map = {p.symbol: p.shares for p in saved_sacha.snapshot.positions}
    assert positions_map["GOOGL"] == 2.0
    if expected_shares is None:
        assert expected_symbol not in positions_map
    else:
        assert positions_map[expected_symbol] == expected_shares


def test_handler_reevaluates_business_logic_after_gcs_precondition_reload() -> None:
    initial_profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=5.0)],
    )
    # Entre-temps, une vente concurrente a ramené NVDA à 2 actions.
    reloaded_profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _ConflictStore(
        PreferencesConfig(profiles=[initial_profile]),
        initial_token="gen-10",
        fail_times=1,
        concurrent_config=PreferencesConfig(profiles=[reloaded_profile]),
        concurrent_token="gen-11",
    )
    handler = TelegramCommandHandler(store=store)

    reply = handler.handle_update(_make_update("123456", "sell NVDA 5"))

    assert reply == "Quantité insuffisante pour NVDA : vous détenez 2 actions."
    # Une seule tentative d'écriture (échouée), puis abandon propre après réévaluation.
    assert len(store.save_attempts) == 1
    assert store.load_calls == 2

    # Cas où le profil disparaît après rechargement.
    removed_store = _ConflictStore(
        PreferencesConfig(profiles=[initial_profile]),
        initial_token="gen-20",
        fail_times=1,
        concurrent_config=PreferencesConfig(profiles=[]),
        concurrent_token="gen-21",
    )
    removed_handler = TelegramCommandHandler(store=removed_store)
    assert removed_handler.handle_update(_make_update("123456", "buy NVDA 1")) == "Accès non autorisé."
    assert len(removed_store.save_attempts) == 1


@pytest.mark.parametrize(
    ("command", "expected_error"),
    [
        ("buy NVDA 1", "Impossible d'enregistrer l'achat pour le moment. Réessayez."),
        ("sell NVDA 1", "Impossible d'enregistrer la vente pour le moment. Réessayez."),
        ("watch AAPL", "Impossible d'enregistrer l'ajout à la watchlist pour le moment. Réessayez."),
        ("remove MSFT", "Impossible de retirer le titre de la watchlist pour le moment. Réessayez."),
    ],
)
def test_handler_returns_error_when_gcs_precondition_retries_exhausted(
    command: str,
    expected_error: str,
) -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0),
            PortfolioPosition(symbol="MSFT", shares=0.0),
        ],
    )
    store = _ConflictStore(
        PreferencesConfig(profiles=[profile]),
        fail_times=10,
    )
    handler = TelegramCommandHandler(store=store, max_save_retries=2)

    reply = handler.handle_update(_make_update("123456", command))

    assert reply == expected_error
    # 1 tentative initiale + 2 retries = 3 tentatives au total.
    assert len(store.save_attempts) == 3


def test_handler_validates_max_save_retries() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))

    for invalid_retries in (-1, -5, True, False):
        with pytest.raises(ValueError, match="max_save_retries"):
            TelegramCommandHandler(store=store, max_save_retries=invalid_retries)

    # 0 est autorisé : exactement 1 tentative sans retry.
    conflict_store = _ConflictStore(PreferencesConfig(profiles=[profile]), fail_times=5)
    handler = TelegramCommandHandler(store=conflict_store, max_save_retries=0)
    reply = handler.handle_update(_make_update("123456", "buy NVDA 1"))
    assert reply == "Impossible d'enregistrer l'achat pour le moment. Réessayez."
    assert len(conflict_store.save_attempts) == 1


# ---------------------------------------------------------------------------
# Rate limiting IA par utilisateur (ai_cooldown_seconds + garde-fou en cours)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "expected_snippet"),
    [
        ("suggest", "💡 Idées de diversification"),
        ("advise", "🧭 Conseil global"),
        ("eval NVDA", "NVDA — ACHAT"),
    ],
)
def test_handler_ai_cooldown_blocks_ai_commands_until_elapsed(
    tmp_path: Path,
    command: str,
    expected_snippet: str,
) -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(stocks={"NVDA": _make_stock("NVDA", 120.0)})
    evaluator = _FakeContextualEvaluator()
    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = [100.0]

    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        suggester=suggester,
        advisor=advisor,
        catalog_store=catalog_store,
        ai_cooldown_seconds=30.0,
        monotonic_clock=lambda: now[0],
    )

    # 1er appel à t=100s : autorisé.
    first_reply = handler.handle_update(_make_update("123456", command))
    assert first_reply is not None
    assert expected_snippet in first_reply

    # Pour eval NVDA, on vide le catalogue afin que le 2e appel soit aussi un cache miss.
    if command == "eval NVDA":
        catalog_store.delete_entry("NVDA")

    # 2e appel à t=110s (20s restantes) : bloqué par le cooldown.
    now[0] = 110.0
    blocked_reply = handler.handle_update(_make_update("123456", command))
    assert blocked_reply == "⏳ Merci de patienter 20s avant de relancer une analyse IA."

    # Vérifie que le backend IA n'a pas été rappelé pendant le cooldown.
    if command == "suggest":
        assert len(suggester.calls) == 1
    elif command == "advise":
        assert len(advisor.calls) == 1
    else:
        assert len(evaluator.calls) == 1

    # 3e appel à t=130s (délai écoulé) : autorisé à nouveau.
    now[0] = 130.0
    third_reply = handler.handle_update(_make_update("123456", command))
    assert third_reply is not None
    assert expected_snippet in third_reply
    if command == "suggest":
        assert len(suggester.calls) == 2
    elif command == "advise":
        assert len(advisor.calls) == 2
    else:
        assert len(evaluator.calls) == 2


def test_handler_catalog_eval_cache_hit_bypasses_and_does_not_consume_cooldown(
    tmp_path: Path,
) -> None:
    fixed_utc = datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(stocks={"NVDA": _make_stock("NVDA", 120.0)})
    evaluator = _FakeContextualEvaluator()
    suggester = _FakeSuggester()
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="NVDA",
            stock=_make_stock("NVDA", 120.0),
            evaluation=_make_evaluation("NVDA", 84),
            updated_at=fixed_utc,
        )
    )
    now = [200.0]

    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        suggester=suggester,
        catalog_store=catalog_store,
        clock=lambda: fixed_utc,
        ai_cooldown_seconds=30.0,
        monotonic_clock=lambda: now[0],
    )

    # 1. Un eval 100 % cache hit ne consomme pas le cooldown.
    hit_reply = handler.handle_update(_make_update("123456", "eval NVDA"))
    assert hit_reply is not None
    assert "NVDA — ACHAT (84/100)" in hit_reply
    assert evaluator.calls == []

    now[0] = 201.0
    suggest_reply = handler.handle_update(_make_update("123456", "suggest"))
    assert suggest_reply is not None
    assert "💡 Idées de diversification" in suggest_reply
    assert len(suggester.calls) == 1

    # 2. Pendant le cooldown actif, un eval 100 % cache hit reste autorisé sans blocage.
    now[0] = 205.0
    hit_during_cooldown = handler.handle_update(_make_update("123456", "eval NVDA"))
    assert hit_during_cooldown is not None
    assert "NVDA — ACHAT (84/100)" in hit_during_cooldown
    assert evaluator.calls == []


def test_handler_non_ai_commands_never_blocked_by_cooldown() -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    suggester = _FakeSuggester()
    now = [50.0]

    handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=suggester,
        ai_cooldown_seconds=60.0,
        monotonic_clock=lambda: now[0],
    )

    # Active le cooldown via suggest.
    first_reply = handler.handle_update(_make_update("123456", "suggest"))
    assert first_reply is not None
    assert "💡 Idées de diversification" in first_reply

    # Toutes les commandes sans IA passent immédiatement pendant le cooldown.
    now[0] = 51.0
    display_reply = handler.handle_update(_make_update("123456", "display"))
    assert display_reply is not None and "Portefeuille" in display_reply

    buy_reply = handler.handle_update(_make_update("123456", "buy MSFT 2"))
    assert buy_reply is not None and "Achat enregistré" in buy_reply

    sell_reply = handler.handle_update(_make_update("123456", "sell MSFT 1"))
    assert sell_reply is not None and "Vente enregistrée" in sell_reply

    watch_reply = handler.handle_update(_make_update("123456", "watch AAPL"))
    assert watch_reply is not None and "ajouté à la watchlist" in watch_reply

    remove_reply = handler.handle_update(_make_update("123456", "remove AAPL"))
    assert remove_reply is not None and "retiré de la watchlist" in remove_reply

    help_reply = handler.handle_update(_make_update("123456", "help"))
    assert help_reply is not None and "Commandes disponibles" in help_reply


def test_handler_ai_cooldown_is_independent_per_chat_id() -> None:
    profile_a = _make_profile(profile_id="alice", name="Alice", chat_id="1001")
    profile_b = _make_profile(profile_id="bob", name="Bob", chat_id="2002")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile_a, profile_b]))
    suggester = _FakeSuggester()
    now = [100.0]

    handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=suggester,
        ai_cooldown_seconds=30.0,
        monotonic_clock=lambda: now[0],
    )

    reply_a1 = handler.handle_update(_make_update("1001", "suggest"))
    assert reply_a1 is not None and "Alice" in reply_a1

    now[0] = 105.0
    reply_a2 = handler.handle_update(_make_update("1001", "suggest"))
    assert reply_a2 == "⏳ Merci de patienter 25s avant de relancer une analyse IA."

    # Bob n'est pas impacté par le cooldown d'Alice.
    reply_b1 = handler.handle_update(_make_update("2002", "suggest"))
    assert reply_b1 is not None and "Bob" in reply_b1
    assert len(suggester.calls) == 2


def test_handler_ai_in_flight_guard_rejects_concurrent_call_and_releases_on_exception() -> None:
    started = threading.Event()
    release = threading.Event()

    class _BlockingSuggester(_FakeSuggester):
        def __init__(self, *, raise_base_exc: bool = False) -> None:
            super().__init__()
            self._raise_base_exc = raise_base_exc

        def suggest_diversification(
            self,
            *,
            held_positions: Any,
            watchlist_positions: Any,
            strategy: str,
            max_position_pct: float,
        ) -> Any:
            started.set()
            release.wait(timeout=5.0)
            if self._raise_base_exc:
                raise KeyboardInterrupt("Interruption simulée")
            return super().suggest_diversification(
                held_positions=held_positions,
                watchlist_positions=watchlist_positions,
                strategy=strategy,
                max_position_pct=max_position_pct,
            )

    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    blocking_suggester = _BlockingSuggester()
    handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=blocking_suggester,
        ai_cooldown_seconds=0.0,
    )

    first_result: list[str | None] = []

    def _run_first() -> None:
        first_result.append(handler.handle_update(_make_update("123456", "suggest")))

    worker = threading.Thread(target=_run_first)
    worker.start()
    assert started.wait(timeout=5.0)

    # Pendant l'exécution en cours, un second appel IA pour le même chat_id est refusé immédiatement.
    ack_during, ctx_during = handler.prepare_update(_make_update("123456", "suggest"))
    assert ack_during is None
    assert ctx_during is not None
    concurrent_reply = handler.handle_update(_make_update("123456", "suggest"))
    assert concurrent_reply == AI_IN_FLIGHT_MESSAGE

    release.set()
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert len(first_result) == 1
    assert first_result[0] is not None and "💡 Idées de diversification" in first_result[0]

    # Vérifie que le verrou _in_flight_ai_chats est bien libéré même sur exception non interceptée.
    started.clear()
    release.set()
    failing_handler = TelegramCommandHandler(
        store=store,
        market_data=_FakeMarketDataProvider(),
        suggester=_BlockingSuggester(raise_base_exc=True),
        ai_cooldown_seconds=0.0,
    )
    with pytest.raises(KeyboardInterrupt, match="Interruption simulée"):
        failing_handler.handle_update(_make_update("123456", "suggest"))

    # Le chat_id n'est plus bloqué comme "en cours" après l'exception.
    ack_after, _ = failing_handler.prepare_update(_make_update("123456", "suggest"))
    assert ack_after == "⏳ Recherche de 3 idées de diversification en cours..."


def test_handler_prepare_update_skips_ack_during_cooldown_without_consuming_it(
    tmp_path: Path,
) -> None:
    profile = _make_profile(
        chat_id="123456",
        positions=[PortfolioPosition(symbol="NVDA", shares=2.0)],
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    market_data = _FakeMarketDataProvider(stocks={"NVDA": _make_stock("NVDA", 120.0)})
    evaluator = _FakeContextualEvaluator()
    suggester = _FakeSuggester()
    advisor = _FakeAdvisor()
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    now = [300.0]

    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        suggester=suggester,
        advisor=advisor,
        catalog_store=catalog_store,
        ai_cooldown_seconds=30.0,
        monotonic_clock=lambda: now[0],
    )

    # prepare_update avant tout appel retourne l'accusé et ne consomme pas le cooldown.
    ack_before, ctx_before = handler.prepare_update(_make_update("123456", "suggest"))
    assert ack_before == "⏳ Recherche de 3 idées de diversification en cours..."
    assert ctx_before is not None

    reply = handler.handle_prepared_update(_make_update("123456", "suggest"), ctx_before)
    assert reply is not None and "💡 Idées de diversification" in reply

    # Pendant le cooldown, prepare_update retourne (None, context) pour toutes les commandes IA.
    now[0] = 310.0
    for ai_cmd in ("suggest", "advise", "eval NVDA"):
        ack_blocked, ctx_blocked = handler.prepare_update(_make_update("123456", ai_cmd))
        assert ack_blocked is None
        assert ctx_blocked is not None


def test_handler_validates_ai_cooldown_seconds() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))

    for invalid_cooldown in (-0.1, -30.0, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError, match="ai_cooldown_seconds"):
            TelegramCommandHandler(store=store, ai_cooldown_seconds=invalid_cooldown)


def test_handler_suggest_and_advise_format_503_and_timeout_errors() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))

    for exc, expected_reason in (
        (
            EvaluationError("HTTP 503: This model is currently experiencing high demand."),
            "modèle Gemini temporairement surchargé, réessayez dans quelques instants",
        ),
        (
            EvaluationError("Délai d'attente dépassé (60s)."),
            "délai d'attente Gemini dépassé, réessayez plus tard",
        ),
    ):
        suggest_handler = TelegramCommandHandler(
            store=store,
            market_data=_FakeMarketDataProvider(),
            suggester=_FakeSuggester(error=exc),
        )
        suggest_reply = suggest_handler.handle_update(_make_update("123456", "suggest"))
        assert suggest_reply == f"❌ Impossible de générer des suggestions : {expected_reason}."

        advise_handler = TelegramCommandHandler(
            store=store,
            market_data=_FakeMarketDataProvider(),
            advisor=_FakeAdvisor(error=exc),
        )
        advise_reply = advise_handler.handle_update(_make_update("123456", "advise"))
        assert advise_reply == f"❌ Impossible de générer des conseils : {expected_reason}."


def test_handler_alerts_status_toggle_and_help() -> None:
    profile = _make_profile(chat_id="123456")
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    handler = TelegramCommandHandler(store=store)

    help_reply = handler.handle_update(_make_update("123456", "help"))
    assert help_reply is not None
    assert "alerts [on|off]" in help_reply

    status_reply = handler.handle_update(_make_update("123456", "alerts"))
    assert status_reply is not None
    assert "✅ Activées" in status_reply
    assert "±10 pts" in status_reply

    off_reply = handler.handle_update(_make_update("123456", "alerts off"))
    assert off_reply == "🔕 Alertes passives désactivées."
    assert store.load_preferences()[0].profiles[0].alerts.enabled is False

    already_off = handler.handle_update(_make_update("123456", "alerts off"))
    assert already_off == "ℹ️ Les alertes passives sont déjà désactivées."

    on_reply = handler.handle_update(_make_update("123456", "alerts on"))
    assert on_reply == "🔔 Alertes passives activées."
    assert store.load_preferences()[0].profiles[0].alerts.enabled is True

    bad_syntax = handler.handle_update(_make_update("123456", "alerts invalid"))
    assert bad_syntax == "Syntaxe attendue : alerts [on|off]"
