"""Tests unitaires isolés pour les contrats Pydantic et Protocol de diversification."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from pydantic import ValidationError

from portfolio_tracker.contracts import (
    MAX_RATIONALE_LENGTH,
    DiversificationIdea,
    DiversificationSuggestions,
    StockData,
    StockSuggester,
    SuggestPositionContext,
)


def _idea(symbol: str, *, name: str | None = None, sector: str = "Santé") -> DiversificationIdea:
    return DiversificationIdea(
        symbol=symbol,
        name=name or f"{symbol} Corp",
        sector=sector,
        rationale="Exposition défensive peu corrélée aux semi-conducteurs.",
    )


def test_stock_data_country_defaults_to_none_and_accepts_legacy_json() -> None:
    legacy = StockData.model_validate({"symbol": "AAPL", "name": "Apple Inc."})
    assert legacy.country is None

    enriched = StockData(symbol="MC.PA", name="LVMH", country="France")
    assert enriched.country == "France"


def test_suggest_position_context_normalizes_and_validates_fields() -> None:
    ctx = SuggestPositionContext(
        symbol="  asml.as ",
        weight_pct=18.5,
        sector="Technology",
        country="Netherlands",
        currency="EUR",
        score=82,
    )
    assert ctx.symbol == "ASML.AS"
    assert ctx.weight_pct == 18.5
    assert ctx.sector == "Technology"
    assert ctx.country == "Netherlands"
    assert ctx.currency == "EUR"
    assert ctx.score == 82

    with pytest.raises(ValidationError):
        setattr(ctx, "weight_pct", 10.0)

    minimal = SuggestPositionContext(symbol="nvda")
    assert minimal.symbol == "NVDA"
    assert minimal.weight_pct is None
    assert minimal.sector is None
    assert minimal.country is None
    assert minimal.currency is None
    assert minimal.score is None

    with pytest.raises(ValidationError):
        SuggestPositionContext(symbol="INVALID SYMBOL!")

    with pytest.raises(ValidationError):
        SuggestPositionContext(symbol="NVDA", weight_pct=True)  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        SuggestPositionContext(symbol="NVDA", score=False)  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        SuggestPositionContext(symbol="NVDA", weight_pct=float("nan"))


def test_diversification_idea_validates_symbol_and_bounds_rationale() -> None:
    long_rationale = "Diversification géographique européenne. " + ("mot " * 80)
    idea = DiversificationIdea(
        symbol="  mc.pa ",
        name="  LVMH Moët Hennessy  ",
        sector="  Luxe ",
        rationale=long_rationale,
    )
    assert idea.symbol == "MC.PA"
    assert idea.name == "LVMH Moët Hennessy"
    assert idea.sector == "Luxe"
    assert len(idea.rationale) <= MAX_RATIONALE_LENGTH == 280
    assert idea.rationale.endswith("…")

    with pytest.raises(ValidationError):
        setattr(idea, "sector", "Tech")

    for bad_symbol in ("", "   ", "../BAD", "TOO LONG SYMBOL"):
        with pytest.raises(ValidationError):
            DiversificationIdea(
                symbol=bad_symbol,
                name="Test",
                sector="Tech",
                rationale="Raison valide.",
            )

    with pytest.raises(ValidationError):
        DiversificationIdea(symbol="SAP", name="  ", sector="Tech", rationale="Raison valide.")

    with pytest.raises(ValidationError):
        DiversificationIdea(symbol="SAP", name="SAP SE", sector=" ", rationale="Raison valide.")

    with pytest.raises(ValidationError):
        DiversificationIdea(symbol="SAP", name="SAP SE", sector="Tech", rationale="   ")


def test_diversification_suggestions_requires_three_unique_ideas() -> None:
    suggestions = DiversificationSuggestions(
        ideas=[_idea("jnj"), _idea("ASML.AS"), _idea("SAP.DE")],
        model="gemini-2.5-flash",
        sources=["https://example.com/1"],
    )
    assert [idea.symbol for idea in suggestions.ideas] == ["JNJ", "ASML.AS", "SAP.DE"]
    assert suggestions.model == "gemini-2.5-flash"
    assert suggestions.sources == ["https://example.com/1"]

    with pytest.raises(ValidationError):
        setattr(suggestions, "model", "other")

    # Moins de 3 idées ou plus de 3 idées
    for count in (0, 1, 2, 4):
        ideas = [_idea(f"SYM{i}") for i in range(count)]
        with pytest.raises(ValidationError):
            DiversificationSuggestions(ideas=ideas, model="gemini-2.5-flash")

    # Doublon (y compris après normalisation)
    with pytest.raises(ValidationError):
        DiversificationSuggestions(
            ideas=[_idea("JNJ"), _idea(" jnj "), _idea("SAP.DE")],
            model="gemini-2.5-flash",
        )


def test_stock_suggester_protocol_signature_is_compatible() -> None:
    class _DummySuggester:
        def suggest_diversification(
            self,
            *,
            held_positions: Sequence[SuggestPositionContext],
            watchlist_positions: Sequence[SuggestPositionContext],
            strategy: str,
            max_position_pct: float,
        ) -> DiversificationSuggestions:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct)
            return DiversificationSuggestions(
                ideas=[_idea("JNJ"), _idea("ASML.AS"), _idea("SAP.DE")],
                model="dummy-model",
            )

    suggester: StockSuggester = _DummySuggester()
    result = suggester.suggest_diversification(
        held_positions=[SuggestPositionContext(symbol="NVDA", weight_pct=50.0)],
        watchlist_positions=[SuggestPositionContext(symbol="AAPL")],
        strategy="Croissance diversifiée",
        max_position_pct=25.0,
    )
    assert len(result.ideas) == 3
