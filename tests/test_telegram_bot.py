"""Tests unitaires isolés pour le bot Telegram (routeur, formatage, client HTTP, sécurité)."""

from __future__ import annotations

import io
import logging
import traceback
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from portfolio_tracker.contracts import (
    AllocationLine,
    CatalogEntry,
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
from portfolio_tracker.market_data import (
    MarketDataError,
    StockNotFoundError,
    YFinanceMarketDataProvider,
)
from portfolio_tracker.telegram_bot import (
    INVALID_SYMBOL_MESSAGE,
    TELEGRAM_BOT_TOKEN_ENV_VAR,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    TelegramClient,
    TelegramCommandHandler,
    TelegramError,
    compute_target_weight_pct,
    extract_chat_id,
    format_portfolio_display,
    format_portfolio_report,
    format_portfolio_snapshot,
    resolve_telegram_bot_token,
    select_buy_priorities,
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
    updated_at: datetime | None = None,
) -> PortfolioProfile:
    return PortfolioProfile(
        id=profile_id,
        name=name,
        telegram_chat_id=chat_id,
        strategy="Croissance tech long terme",
        max_position_pct=max_position_pct,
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
    # Avec une seule évaluation, la section Top 5 priorités n'est pas affichée.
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


def test_format_portfolio_report_top_5_priorities_ranking_exclusions_and_limit() -> None:
    profile = _make_profile(max_position_pct=25.0)
    valuation = PortfolioValuation(
        profile_id=profile.id,
        total_equity_value=1000.0,
        cash=0.0,
        total_value=1000.0,
        lines=[
            # OVER : ACHAT 95 mais dépasse le plafond -> exclu
            AllocationLine(
                symbol="OVER",
                shares=4.0,
                price=100.0,
                market_value=400.0,
                weight_pct=40.0,
                exceeds_max_weight=True,
            ),
            # ATMAX : ACHAT 92 mais weight_pct == max_pct (25.0) -> exclu
            AllocationLine(
                symbol="ATMAX",
                shares=2.5,
                price=100.0,
                market_value=250.0,
                weight_pct=25.0,
                exceeds_max_weight=False,
            ),
            # HEAVY : ACHAT 90, poids 15% -> marge 0.4 -> priorité 36.0
            AllocationLine(
                symbol="HEAVY",
                shares=1.5,
                price=100.0,
                market_value=150.0,
                weight_pct=15.0,
                exceeds_max_weight=False,
            ),
            # MID : ACHAT 80, poids 5% -> marge 0.8 -> priorité 64.0
            AllocationLine(
                symbol="MID",
                shares=0.5,
                price=100.0,
                market_value=50.0,
                weight_pct=5.0,
                exceeds_max_weight=False,
            ),
            # LIGHT : ACHAT 75, poids 0% -> marge 1.0 -> priorité 75.0
            AllocationLine(
                symbol="LIGHT",
                shares=0.0,
                price=100.0,
                market_value=0.0,
                weight_pct=0.0,
                exceeds_max_weight=False,
            ),
            # SMALL1 : ACHAT 72, poids 0% -> marge 1.0 -> priorité 72.0
            AllocationLine(
                symbol="SMALL1",
                shares=0.0,
                price=100.0,
                market_value=0.0,
                weight_pct=0.0,
                exceeds_max_weight=False,
            ),
            # SMALL2 : ACHAT 70, poids 0% -> marge 1.0 -> priorité 70.0
            AllocationLine(
                symbol="SMALL2",
                shares=0.0,
                price=100.0,
                market_value=0.0,
                weight_pct=0.0,
                exceeds_max_weight=False,
            ),
            # SIXTH : ACHAT 70, poids 10% -> marge 0.6 -> priorité 42.0 (5e devant HEAVY 36.0)
            AllocationLine(
                symbol="SIXTH",
                shares=1.0,
                price=100.0,
                market_value=100.0,
                weight_pct=10.0,
                exceeds_max_weight=False,
            ),
            # HOLD : CONSERVER 65, poids 5% -> exclu
            AllocationLine(
                symbol="HOLD",
                shares=0.5,
                price=100.0,
                market_value=50.0,
                weight_pct=5.0,
                exceeds_max_weight=False,
            ),
            # SELL : VENDRE 25, poids 0% -> exclu
            AllocationLine(
                symbol="SELL",
                shares=0.0,
                price=100.0,
                market_value=0.0,
                weight_pct=0.0,
                exceeds_max_weight=False,
            ),
        ],
    )
    evaluations = [
        _make_evaluation("OVER", 95),
        _make_evaluation("ATMAX", 92),
        _make_evaluation("HEAVY", 90),
        _make_evaluation("MID", 80),
        _make_evaluation("LIGHT", 75),
        _make_evaluation("SMALL1", 72),
        _make_evaluation("SMALL2", 70),
        _make_evaluation("SIXTH", 70),
        _make_evaluation("HOLD", 65),
        _make_evaluation("SELL", 25),
    ]

    # 6 positions détenues (shares > 0) -> cible = min(100 / 6, 25.0) = 16.7%
    report = format_portfolio_report(profile, valuation, evaluations)
    assert "🏆 Top 5 priorités (rééquilibrage < 16.7%) :" in report
    top_section = report.split("🏆 Top 5 priorités (rééquilibrage < 16.7%) :\n", 1)[1]
    top_lines = top_section.splitlines()

    assert top_lines == [
        "1. HEAVY — 90/100 | poids 15.0% / cible 16.7%",
        "2. MID — 80/100 | poids 5.0% / cible 16.7%",
        "3. LIGHT — 75/100 | poids 0.0% / cible 16.7%",
        "4. SMALL1 — 72/100 | poids 0.0% / cible 16.7%",
        "5. SMALL2 — 70/100 | poids 0.0% / cible 16.7%",
    ]
    assert "SIXTH" not in top_section
    assert "OVER" not in top_section
    assert "ATMAX" not in top_section
    assert "HOLD" not in top_section
    assert "SELL" not in top_section


def test_format_portfolio_report_top_5_priorities_empty_eligible_case() -> None:
    profile = _make_profile(max_position_pct=25.0)
    valuation = PortfolioValuation(
        profile_id=profile.id,
        total_equity_value=1000.0,
        cash=0.0,
        total_value=1000.0,
        lines=[
            AllocationLine(
                symbol="NVDA",
                shares=4.0,
                price=100.0,
                market_value=400.0,
                weight_pct=40.0,
                exceeds_max_weight=True,
            ),
            AllocationLine(
                symbol="MSFT",
                shares=1.0,
                price=100.0,
                market_value=100.0,
                weight_pct=10.0,
                exceeds_max_weight=False,
            ),
        ],
    )
    evaluations = [
        _make_evaluation("NVDA", 90),  # ACHAT mais dépassement de plafond
        _make_evaluation("MSFT", 60),  # CONSERVER
    ]

    priorities, target_pct, used_fallback = select_buy_priorities(
        evaluations,
        valuation,
        max_pct=25.0,
    )
    assert priorities == []
    assert target_pct == pytest.approx(25.0)
    assert used_fallback is False

    report = format_portfolio_report(profile, valuation, evaluations)
    assert "🏆 Top 5 priorités :\nAucune priorité d'achat sous la limite d'exposition." in report


@pytest.mark.parametrize(
    ("held_count", "max_pct", "expected"),
    [
        (20, 25.0, 5.0),
        (10, 25.0, 10.0),
        (10, 8.0, 8.0),
        (2, 25.0, 25.0),
        (4, 25.0, 25.0),
        (0, 25.0, 25.0),
        (-3, 25.0, 25.0),
        (20, 0.0, 0.0),
        (0, 0.0, 0.0),
        (10, -5.0, 0.0),
    ],
)
def test_compute_target_weight_pct(held_count: int, max_pct: float, expected: float) -> None:
    assert compute_target_weight_pct(held_count, max_pct) == pytest.approx(expected)


def test_select_buy_priorities_and_report_nominal_rebalancing_20_positions() -> None:
    profile = _make_profile(max_position_pct=25.0)
    named_lines = [
        AllocationLine(
            symbol="ASML",
            shares=1.0,
            price=61.0,
            market_value=61.0,
            weight_pct=6.1,
            exceeds_max_weight=False,
        ),
        AllocationLine(
            symbol="AVGO",
            shares=1.0,
            price=41.0,
            market_value=41.0,
            weight_pct=4.1,
            exceeds_max_weight=False,
        ),
        AllocationLine(
            symbol="SAP.DE",
            shares=1.0,
            price=32.0,
            market_value=32.0,
            weight_pct=3.2,
            exceeds_max_weight=False,
        ),
        AllocationLine(
            symbol="SAN.PA",
            shares=1.0,
            price=35.0,
            market_value=35.0,
            weight_pct=3.5,
            exceeds_max_weight=False,
        ),
    ]
    filler_lines = [
        AllocationLine(
            symbol=f"HOLD{i:02d}",
            shares=1.0,
            price=51.9375,
            market_value=51.9375,
            weight_pct=5.2,
            exceeds_max_weight=False,
        )
        for i in range(1, 17)
    ]
    valuation = PortfolioValuation(
        profile_id=profile.id,
        total_equity_value=1000.0,
        cash=0.0,
        total_value=1000.0,
        lines=[*named_lines, *filler_lines],
    )
    evaluations = [
        _make_evaluation("ASML", 81),
        _make_evaluation("AVGO", 76),
        _make_evaluation("SAP.DE", 73),
        _make_evaluation("SAN.PA", 72),
    ]

    priorities, target_pct, used_fallback = select_buy_priorities(
        evaluations,
        valuation,
        max_pct=25.0,
    )
    assert target_pct == pytest.approx(5.0)
    assert used_fallback is False
    assert [(item.symbol, item.score, weight) for item, weight in priorities] == [
        ("AVGO", 76, 4.1),
        ("SAP.DE", 73, 3.2),
        ("SAN.PA", 72, 3.5),
    ]

    report = format_portfolio_report(profile, valuation, evaluations)
    header = "🏆 Top 5 priorités (rééquilibrage < 5.0%) :"
    assert header in report
    top_section = report.split(f"{header}\n", 1)[1]
    assert top_section.splitlines() == [
        "1. AVGO — 76/100 | poids 4.1% / cible 5.0%",
        "2. SAP.DE — 73/100 | poids 3.2% / cible 5.0%",
        "3. SAN.PA — 72/100 | poids 3.5% / cible 5.0%",
    ]
    assert "ASML" not in top_section


def test_select_buy_priorities_and_report_fallback_under_max_limit() -> None:
    profile = _make_profile(max_position_pct=25.0)
    named_lines = [
        AllocationLine(
            symbol="OVER",
            shares=3.0,
            price=100.0,
            market_value=300.0,
            weight_pct=30.0,
            exceeds_max_weight=True,
        ),
        AllocationLine(
            symbol="ASML",
            shares=1.0,
            price=61.0,
            market_value=61.0,
            weight_pct=6.1,
            exceeds_max_weight=False,
        ),
        AllocationLine(
            symbol="MSFT",
            shares=1.0,
            price=80.0,
            market_value=80.0,
            weight_pct=8.0,
            exceeds_max_weight=False,
        ),
        AllocationLine(
            symbol="NVDA",
            shares=1.0,
            price=70.0,
            market_value=70.0,
            weight_pct=7.0,
            exceeds_max_weight=False,
        ),
    ]
    filler_lines = [
        AllocationLine(
            symbol=f"POS{i:02d}",
            shares=1.0,
            price=30.5625,
            market_value=30.5625,
            weight_pct=3.1,
            exceeds_max_weight=False,
        )
        for i in range(1, 17)
    ]
    valuation = PortfolioValuation(
        profile_id=profile.id,
        total_equity_value=1000.0,
        cash=0.0,
        total_value=1000.0,
        lines=[*named_lines, *filler_lines],
    )
    evaluations = [
        _make_evaluation("OVER", 95),  # ACHAT mais surpondérée -> exclue
        _make_evaluation("ASML", 81),  # >= cible 5.0% mais < max 25.0%
        _make_evaluation("MSFT", 78),  # égalité de score avec NVDA, poids supérieur
        _make_evaluation("NVDA", 78),  # égalité de score avec MSFT, poids inférieur -> devant
        _make_evaluation("POS01", 60),  # CONSERVER -> exclue même si < 5.0%
    ]

    priorities, target_pct, used_fallback = select_buy_priorities(
        evaluations,
        valuation,
        max_pct=25.0,
    )
    assert target_pct == pytest.approx(5.0)
    assert used_fallback is True
    assert [(item.symbol, item.score, weight) for item, weight in priorities] == [
        ("ASML", 81, 6.1),
        ("NVDA", 78, 7.0),
        ("MSFT", 78, 8.0),
    ]

    report = format_portfolio_report(profile, valuation, evaluations)
    header = "🏆 Top 5 priorités (sous limite 25.0%) :"
    assert header in report
    top_section = report.split(f"{header}\n", 1)[1]
    assert top_section.splitlines() == [
        "1. ASML — 81/100 | poids 6.1% / 25.0%",
        "2. NVDA — 78/100 | poids 7.0% / 25.0%",
        "3. MSFT — 78/100 | poids 8.0% / 25.0%",
    ]
    assert "OVER" not in top_section
    assert "POS01" not in top_section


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
        assert "• buy <SYMBOL> <QTY>" in reply
        assert "• sell <SYMBOL> <QTY>" in reply
        assert "• eval [SYMBOL]" in reply
        assert (
            "• seval [SYMBOL] — Évaluation directe en temps réel avec contexte profil (temporaire)"
            in reply
        )
        assert "/display" not in reply
        assert "/buy" not in reply
        assert "/sell" not in reply
        assert "/eval" not in reply
        assert "/seval" not in reply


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

    # Vente totale -> suppression de la position
    reply_full = handler.handle_update(_make_update(123456, "sell NVDA 2.5"))
    assert reply_full == "✅ Vente enregistrée : -2.5 NVDA (restant : 0 actions)"
    assert store.config.profiles[0].snapshot.positions == []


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

    assert handler.handle_update(_make_update(123456, f"buy {bad_symbol} 1")) == INVALID_SYMBOL_MESSAGE
    assert handler.handle_update(_make_update(123456, f"sell {bad_symbol} 1")) == INVALID_SYMBOL_MESSAGE
    assert handler.handle_update(_make_update(123456, f"eval {bad_symbol}")) == INVALID_SYMBOL_MESSAGE
    assert handler.get_ack_message(_make_update(123456, f"eval {bad_symbol}")) is None

    assert store.saved_calls == []
    assert market_data.calls == []
    assert evaluator.calls == []


# ---------------------------------------------------------------------------
# Catalogue partagé (Étape 7) : eval sur cache hit/miss, zéro pollution, seval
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
    assert "🏆 Top 5 priorités (rééquilibrage < 25.0%) :" in reply
    top_section = reply.split("🏆 Top 5 priorités (rééquilibrage < 25.0%) :\n", 1)[1]
    assert top_section.splitlines() == [
        "1. AAPL — 85/100 | poids 0.0% / cible 25.0%",
        "2. MSFT — 80/100 | poids 10.0% / cible 25.0%",
    ]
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


def test_handler_seval_bypasses_catalog_uses_portfolio_context_and_returns_ack() -> None:
    profile = _make_profile(
        chat_id="123456",
        max_position_pct=25.0,
        positions=[
            PortfolioPosition(symbol="NVDA", shares=5.0),
            PortfolioPosition(symbol="AAPL", shares=0.0),
        ],
        cash=500.0,
    )
    store = _InMemoryStore(PreferencesConfig(profiles=[profile]))
    catalog = _InMemoryCatalogStore(
        entries={
            "NVDA": _make_catalog_entry("NVDA", price=100.0, score=99),
            "AAPL": _make_catalog_entry("AAPL", price=150.0, score=99),
        }
    )
    market_data = _FakeMarketDataProvider(
        stocks={
            "NVDA": _make_stock("NVDA", price=100.0),
            "AAPL": _make_stock("AAPL", price=150.0),
        }
    )
    evaluator = _FakeContextualEvaluator(
        evaluations={
            "NVDA": _make_evaluation("NVDA", 81),
            "AAPL": _make_evaluation("AAPL", 62),
        }
    )
    handler = TelegramCommandHandler(
        store=store,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog,
    )

    # get_ack_message retourne toujours l'accusé pour seval sans lire le catalogue.
    assert (
        handler.get_ack_message(_make_update("123456", "seval"))
        == "⏳ Évaluation en cours (2 titres)..."
    )
    assert (
        handler.get_ack_message(_make_update("123456", "seval nvda"))
        == "⏳ Évaluation en cours pour NVDA..."
    )
    assert catalog.get_calls == []

    # seval (portefeuille complet) : direct avec portfolio_context, 0 lecture/écriture catalogue.
    reply_all = handler.handle_update(_make_update("123456", "seval"))
    assert reply_all is not None
    assert "NVDA — ACHAT (81/100)" in reply_all
    assert "AAPL — CONSERVER (62/100)" in reply_all
    assert [sym for sym, _ in evaluator.calls] == ["NVDA", "AAPL"]
    assert evaluator.calls[0][1] is not None
    assert "Croissance tech long terme" in evaluator.calls[0][1]
    assert "50.0%" in evaluator.calls[0][1]
    assert evaluator.calls[1][1] is not None
    assert "0.0% (action suivie, position non détenue)" in evaluator.calls[1][1]
    assert catalog.get_calls == []
    assert catalog.save_calls == []

    # seval <SYMBOL> : direct sur un titre précis, 0 lecture/écriture catalogue.
    reply_one = handler.handle_update(_make_update("123456", "seval nvda"))
    assert reply_one is not None
    assert "NVDA — ACHAT (81/100)" in reply_one
    assert len(evaluator.calls) == 3
    assert evaluator.calls[2][0] == "NVDA"
    assert evaluator.calls[2][1] is not None
    assert catalog.get_calls == []
    assert catalog.save_calls == []

    # Syntaxe invalide sur seval
    bad_syntax = handler.handle_update(_make_update("123456", "seval NVDA AAPL"))
    assert bad_syntax is not None
    assert "seval [SYMBOL]" in bad_syntax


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
