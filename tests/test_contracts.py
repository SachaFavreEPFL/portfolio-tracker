"""Tests unitaires isolés pour les contrats Pydantic et Protocol de diversification."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from pydantic import ValidationError

from portfolio_tracker.contracts import (
    MAX_DIAGNOSIS_LENGTH,
    MAX_RATIONALE_LENGTH,
    AdviseActionType,
    DiversificationIdea,
    DiversificationSuggestions,
    PortfolioAdvice,
    PortfolioAdviceItem,
    PortfolioProfile,
    PreferencesConfig,
    StockAdvisor,
    StockData,
    StockSuggester,
    SuggestPositionContext,
)
from portfolio_tracker.evaluator import GeminiStockEvaluator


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


def _advice_item(
    symbol: str,
    *,
    action: AdviseActionType = "RENFORCER",
    allocation_pct: float | None = None,
    sector: str = "Santé",
) -> PortfolioAdviceItem:
    return PortfolioAdviceItem(
        action=action,
        symbol=symbol,
        name=f"{symbol} Corp",
        sector=sector,
        allocation_pct=allocation_pct,
        rationale="Action cohérente avec la stratégie du portefeuille.",
    )


def test_portfolio_advice_item_validates_action_symbol_allocation_and_rationale() -> None:
    for valid_action in ("RENFORCER", "ALLEGER", "INITIER", "DIVERSIFIER"):
        item = PortfolioAdviceItem(
            action=valid_action,  # type: ignore[arg-type]
            symbol="  mc.pa ",
            name="  LVMH ",
            sector="  Luxe ",
            allocation_pct=33.3,
            rationale="Justification concise. " + ("mot " * 80),
        )
        assert item.action == valid_action
        assert item.symbol == "MC.PA"
        assert item.name == "LVMH"
        assert item.sector == "Luxe"
        assert item.allocation_pct == 33.3
        assert len(item.rationale) <= MAX_RATIONALE_LENGTH == 280
        assert item.rationale.endswith("…")

    with pytest.raises(ValidationError):
        setattr(item, "symbol", "AAPL")

    # Rejet d'une action non autorisée (ex. VENDRE)
    with pytest.raises(ValidationError):
        PortfolioAdviceItem(
            action="VENDRE",  # type: ignore[arg-type]
            symbol="NVDA",
            name="NVIDIA",
            sector="Tech",
            rationale="Sortie totale.",
        )

    # Rejet bool et hors bornes pour allocation_pct
    for bad_alloc in (True, False, -0.1, 100.1, float("nan")):
        with pytest.raises(ValidationError):
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="NVDA",
                name="NVIDIA",
                sector="Tech",
                allocation_pct=bad_alloc,
                rationale="Renforcement.",
            )

    # Bornes exactes 0 et 100 acceptées sur PortfolioAdviceItem
    assert _advice_item("NVDA", allocation_pct=0.0).allocation_pct == 0.0
    assert _advice_item("NVDA", allocation_pct=100.0).allocation_pct == 100.0


def test_portfolio_advice_validates_diagnosis_count_and_unique_symbols() -> None:
    long_diagnosis = "Trop exposé à la Tech US et sous-pondéré en Santé. " + ("mot " * 60)
    advice = PortfolioAdvice(
        diagnosis=long_diagnosis,
        recommendations=[
            _advice_item("nvda", action="ALLEGER"),
            _advice_item("jnj", action="INITIER"),
            _advice_item("asml.as", action="RENFORCER"),
        ],
        model="gemini-2.5-flash",
        sources=["https://example.com/a"],
    )
    assert len(advice.diagnosis) <= MAX_DIAGNOSIS_LENGTH == 240
    assert advice.diagnosis.endswith("…")
    assert [r.symbol for r in advice.recommendations] == ["NVDA", "JNJ", "ASML.AS"]
    assert advice.budget_amount is None

    # 3 à 5 recommandations acceptées, < 3 ou > 5 rejetés
    five_advice = PortfolioAdvice(
        diagnosis="Portefeuille concentré.",
        recommendations=[
            _advice_item("NVDA", action="ALLEGER"),
            _advice_item("JNJ", action="INITIER"),
            _advice_item("ASML.AS", action="RENFORCER"),
            _advice_item("MC.PA", action="DIVERSIFIER"),
            _advice_item("SAP.DE", action="INITIER"),
        ],
        model="gemini-2.5-flash",
    )
    assert len(five_advice.recommendations) == 5

    for bad_count in (0, 1, 2, 6):
        recs = [_advice_item(f"SYM{i}") for i in range(bad_count)]
        with pytest.raises(ValidationError):
            PortfolioAdvice(
                diagnosis="Diagnostic valide.",
                recommendations=recs,
                model="gemini-2.5-flash",
            )

    # Doublons de symboles (même après normalisation)
    with pytest.raises(ValidationError):
        PortfolioAdvice(
            diagnosis="Diagnostic valide.",
            recommendations=[
                _advice_item("NVDA", action="ALLEGER"),
                _advice_item(" nvda ", action="RENFORCER"),
                _advice_item("JNJ", action="INITIER"),
            ],
            model="gemini-2.5-flash",
        )


def test_portfolio_advice_validates_budget_and_allocation_coherence() -> None:
    # Budget valide avec ALLEGER sans allocation (ou 0%) et somme d'achat == 100
    advice = PortfolioAdvice(
        diagnosis="Renforcer la Santé et alléger la Tech.",
        recommendations=[
            _advice_item("NVDA", action="ALLEGER", allocation_pct=None),
            _advice_item("ASML.AS", action="RENFORCER", allocation_pct=40.0),
            _advice_item("JNJ", action="INITIER", allocation_pct=35.0),
            _advice_item("MC.PA", action="DIVERSIFIER", allocation_pct=25.0),
        ],
        budget_amount=2000.0,
        model="gemini-2.5-flash",
    )
    assert advice.budget_amount == 2000.0

    advice_zero_alleger = PortfolioAdvice(
        diagnosis="Renforcer la Santé et alléger la Tech.",
        recommendations=[
            _advice_item("NVDA", action="ALLEGER", allocation_pct=0.0),
            _advice_item("ASML.AS", action="RENFORCER", allocation_pct=60.0),
            _advice_item("JNJ", action="INITIER", allocation_pct=40.0),
        ],
        budget_amount=1500.0,
        model="gemini-2.5-flash",
    )
    assert advice_zero_alleger.recommendations[0].allocation_pct == 0.0

    # Rejet budget_amount bool ou <= 0
    for bad_budget in (True, False, 0, -500.0):
        with pytest.raises(ValidationError):
            PortfolioAdvice(
                diagnosis="Diagnostic valide.",
                recommendations=[
                    _advice_item("ASML.AS", action="RENFORCER", allocation_pct=50.0),
                    _advice_item("JNJ", action="INITIER", allocation_pct=30.0),
                    _advice_item("MC.PA", action="DIVERSIFIER", allocation_pct=20.0),
                ],
                budget_amount=bad_budget,
                model="gemini-2.5-flash",
            )

    # Somme != 100 en mode budget
    with pytest.raises(ValidationError):
        PortfolioAdvice(
            diagnosis="Diagnostic valide.",
            recommendations=[
                _advice_item("ASML.AS", action="RENFORCER", allocation_pct=50.0),
                _advice_item("JNJ", action="INITIER", allocation_pct=30.0),
                _advice_item("MC.PA", action="DIVERSIFIER", allocation_pct=10.0),
            ],
            budget_amount=1000.0,
            model="gemini-2.5-flash",
        )

    # ALLEGER avec allocation_pct > 0 en mode budget
    with pytest.raises(ValidationError):
        PortfolioAdvice(
            diagnosis="Diagnostic valide.",
            recommendations=[
                _advice_item("NVDA", action="ALLEGER", allocation_pct=20.0),
                _advice_item("ASML.AS", action="RENFORCER", allocation_pct=50.0),
                _advice_item("JNJ", action="INITIER", allocation_pct=50.0),
            ],
            budget_amount=1000.0,
            model="gemini-2.5-flash",
        )

    # Ligne d'achat sans allocation_pct > 0 en mode budget
    with pytest.raises(ValidationError):
        PortfolioAdvice(
            diagnosis="Diagnostic valide.",
            recommendations=[
                _advice_item("ASML.AS", action="RENFORCER", allocation_pct=100.0),
                _advice_item("JNJ", action="INITIER", allocation_pct=None),
                _advice_item("NVDA", action="ALLEGER", allocation_pct=None),
            ],
            budget_amount=1000.0,
            model="gemini-2.5-flash",
        )


def test_stock_advisor_protocol_compatible_with_gemini_evaluator() -> None:
    assert callable(getattr(GeminiStockEvaluator, "advise_portfolio", None))
    evaluator: StockAdvisor = GeminiStockEvaluator(api_key="test-key")
    assert hasattr(evaluator, "advise_portfolio")


def test_portfolio_profile_email_and_telegram_backward_compatibility() -> None:
    # Rétrocompatibilité : un preferences.json historique sans clé "email" reste valide
    legacy = PortfolioProfile.model_validate(
        {
            "id": "alice",
            "name": "Alice",
            "telegram_chat_id": "1001",
            "strategy": "Croissance long terme",
        }
    )
    assert legacy.email is None
    assert legacy.telegram_chat_id == "1001"

    # Profil PWA pur sans telegram_chat_id, avec normalisation d'e-mail
    pwa_profile = PortfolioProfile(
        id="bob-pwa",
        name="Bob",
        email="  Bob.Dupont@Example.COM ",
        strategy="Rendement et valeur",
    )
    assert pwa_profile.email == "bob.dupont@example.com"
    assert pwa_profile.telegram_chat_id is None

    # Profil mixte (e-mail + Telegram liés)
    linked = PortfolioProfile(
        id="carol",
        name="Carol",
        email="carol@example.com",
        telegram_chat_id="2002",
        strategy="Équilibré",
    )
    assert linked.email == "carol@example.com"
    assert linked.telegram_chat_id == "2002"


def test_portfolio_profile_requires_email_or_telegram_and_validates_email() -> None:
    # Au moins un canal (email ou telegram_chat_id) est obligatoire
    with pytest.raises(ValidationError):
        PortfolioProfile(
            id="nobody",
            name="Nobody",
            strategy="Croissance",
        )

    with pytest.raises(ValidationError):
        PortfolioProfile(
            id="nobody-none",
            name="Nobody",
            email=None,
            telegram_chat_id=None,
            strategy="Croissance",
        )

    # E-mails invalides rejetés
    for bad_email in ("", "   ", "pas-un-email", "user@", "@domain.com", "user@domain"):
        with pytest.raises(ValidationError):
            PortfolioProfile(
                id="bad-mail",
                name="Bad",
                email=bad_email,
                strategy="Croissance",
            )


def test_preferences_config_enforces_email_and_telegram_uniqueness_when_present() -> None:
    # Plusieurs profils sans e-mail (Telegram uniquement) sont autorisés
    cfg_legacy = PreferencesConfig(
        profiles=[
            PortfolioProfile(id="p1", name="P1", telegram_chat_id="101", strategy="S1"),
            PortfolioProfile(id="p2", name="P2", telegram_chat_id="102", strategy="S2"),
        ]
    )
    assert len(cfg_legacy.profiles) == 2

    # Plusieurs profils sans telegram_chat_id (PWA uniquement) sont autorisés
    cfg_pwa = PreferencesConfig(
        profiles=[
            PortfolioProfile(id="p1", name="P1", email="a@example.com", strategy="S1"),
            PortfolioProfile(id="p2", name="P2", email="b@example.com", strategy="S2"),
        ]
    )
    assert len(cfg_pwa.profiles) == 2

    # Doublon d'e-mail (même avec casse/espaces différents) rejeté
    with pytest.raises(ValidationError):
        PreferencesConfig(
            profiles=[
                PortfolioProfile(id="p1", name="P1", email="alice@example.com", strategy="S1"),
                PortfolioProfile(id="p2", name="P2", email="  ALICE@EXAMPLE.COM ", strategy="S2"),
            ]
        )

    # Doublon de telegram_chat_id non nul rejeté
    with pytest.raises(ValidationError):
        PreferencesConfig(
            profiles=[
                PortfolioProfile(id="p1", name="P1", telegram_chat_id="999", strategy="S1"),
                PortfolioProfile(
                    id="p2",
                    name="P2",
                    email="p2@example.com",
                    telegram_chat_id="999",
                    strategy="S2",
                ),
            ]
        )
