"""Tests unitaires isolés pour les contrats Pydantic et Protocol de diversification."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from portfolio_tracker.contracts import (
    MAX_DIAGNOSIS_LENGTH,
    MAX_PORTFOLIO_CASH,
    MAX_PORTFOLIO_POSITIONS,
    MAX_POSITION_AVG_COST,
    MAX_POSITION_SHARES,
    MAX_RATIONALE_LENGTH,
    AdviseActionType,
    AlertKind,
    AlertSettings,
    ApiUsageLog,
    ApiUsageStore,
    DiversificationIdea,
    DiversificationSuggestions,
    PendingAlert,
    PortfolioAdvice,
    PortfolioAdviceItem,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
    StockAdvisor,
    StockAlert,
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
            include_etfs: bool = True,
        ) -> DiversificationSuggestions:
            _ = (held_positions, watchlist_positions, strategy, max_position_pct, include_etfs)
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
    target_weight_pct: float | None = None,
    sector: str = "Santé",
) -> PortfolioAdviceItem:
    return PortfolioAdviceItem(
        action=action,
        symbol=symbol,
        name=f"{symbol} Corp",
        sector=sector,
        allocation_pct=allocation_pct,
        target_weight_pct=target_weight_pct,
        rationale="Action cohérente avec la stratégie du portefeuille.",
    )


def test_portfolio_advice_item_validates_action_symbol_allocation_and_rationale() -> None:
    for valid_action in ("RENFORCER", "ALLEGER", "VENDRE", "INITIER", "DIVERSIFIER"):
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

    # Rejet d'une action non autorisée (ex. CONSERVER)
    with pytest.raises(ValidationError):
        PortfolioAdviceItem(
            action="CONSERVER",  # type: ignore[arg-type]
            symbol="NVDA",
            name="NVIDIA",
            sector="Tech",
            rationale="Conserver en l'état.",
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


def test_portfolio_advice_item_validates_target_weight_pct() -> None:
    assert _advice_item("NVDA").target_weight_pct is None
    assert _advice_item("NVDA", action="VENDRE", target_weight_pct=0.0).target_weight_pct == 0.0
    assert _advice_item("NVDA", action="ALLEGER", target_weight_pct=15.5).target_weight_pct == 15.5
    assert _advice_item("NVDA", action="RENFORCER", target_weight_pct=100.0).target_weight_pct == 100.0

    for bad_target in (True, False, -0.1, 100.1, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            PortfolioAdviceItem(
                action="RENFORCER",
                symbol="NVDA",
                name="NVIDIA",
                sector="Tech",
                target_weight_pct=bad_target,
                rationale="Renforcement.",
            )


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


def test_portfolio_profile_email_required_and_ignores_legacy_telegram_chat_id() -> None:
    # Rétrocompatibilité : un preferences.json historique contenant telegram_chat_id l'ignore
    legacy = PortfolioProfile.model_validate(
        {
            "id": "alice",
            "name": "Alice",
            "email": "Alice@Example.COM",
            "telegram_chat_id": "1001",
            "strategy": "Croissance long terme",
        }
    )
    assert legacy.email == "alice@example.com"
    assert not hasattr(legacy, "telegram_chat_id")

    # Profil PWA avec normalisation d'e-mail
    pwa_profile = PortfolioProfile(
        id="bob-pwa",
        name="Bob",
        email="  Bob.Dupont@Example.COM ",
        strategy="Rendement et valeur",
    )
    assert pwa_profile.email == "bob.dupont@example.com"


def test_portfolio_profile_requires_valid_email() -> None:
    # L'e-mail est obligatoire
    with pytest.raises(ValidationError):
        PortfolioProfile.model_validate(
            {
                "id": "nobody",
                "name": "Nobody",
                "strategy": "Croissance",
            }
        )

    with pytest.raises(ValidationError):
        PortfolioProfile.model_validate(
            {
                "id": "nobody-none",
                "name": "Nobody",
                "email": None,
                "strategy": "Croissance",
            }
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


def test_preferences_config_enforces_email_uniqueness() -> None:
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


def test_api_usage_log_validation_immutability_and_protocol() -> None:
    naive_ts = datetime(2026, 4, 1, 12, 0, 0)
    offset_expire = datetime(2026, 7, 1, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    log = ApiUsageLog(
        timestamp=naive_ts,
        provider="gemini",
        operation="  evaluate  ",
        actor_type="user",
        actor_id="  sacha  ",
        symbols=[" aapl ", "msft"],
        status="success",
        error_type="  ",
        error_message=None,
        duration_ms=42,
        expire_at=offset_expire,
    )

    assert log.timestamp == datetime(2026, 4, 1, 12, 0, 0, tzinfo=UTC)
    assert log.expire_at == datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)
    assert log.operation == "evaluate"
    assert log.actor_id == "sacha"
    assert log.symbols == ["AAPL", "MSFT"]
    assert log.error_type is None
    assert log.duration_ms == 42

    with pytest.raises(ValidationError):
        log.status = "error"  # type: ignore[misc]

    for invalid_kwargs in (
        {"duration_ms": -1},
        {"duration_ms": True},
        {"provider": "other"},
        {"actor_type": "system"},
        {"status": "pending"},
        {"operation": "   "},
        {"actor_id": ""},
        {"symbols": ["BAD!"]},
    ):
        base: dict[str, object] = {
            "timestamp": naive_ts,
            "provider": "yfinance",
            "operation": "search",
            "actor_type": "job",
            "actor_id": "job:refresh-catalog",
            "symbols": ["AAPL"],
            "status": "error",
            "error_type": "MarketDataError",
            "error_message": "timeout",
            "duration_ms": 10,
            "expire_at": offset_expire,
        }
        base.update(invalid_kwargs)
        with pytest.raises(ValidationError):
            ApiUsageLog.model_validate(base)

    class _DummyStore:
        def record_call(self, entry: ApiUsageLog) -> None:
            _ = entry

    store: ApiUsageStore = _DummyStore()
    store.record_call(log)


def test_alert_settings_defaults_validation_and_legacy_migration() -> None:
    defaults = AlertSettings()
    assert defaults.enabled is True
    assert defaults.notify_rebalance is True
    assert defaults.notify_watch is True
    assert defaults.score_drop_threshold == 10

    # Rétrocompatibilité des anciens profils : migration douce + extra="ignore"
    legacy = AlertSettings.model_validate(
        {
            "enabled": True,
            "score_delta_threshold": 15,
            "price_change_pct_threshold": 8.0,
            "near_52w_margin_pct": 5.0,
            "cooldown_hours": 72,
            "notify_overweight": False,
            "unknown_legacy_field": "ignored",
        }
    )
    assert legacy.enabled is True
    assert legacy.notify_rebalance is False
    assert legacy.notify_watch is True
    assert legacy.score_drop_threshold == 15
    assert not hasattr(legacy, "cooldown_hours")
    assert not hasattr(legacy, "price_change_pct_threshold")
    assert not hasattr(legacy, "near_52w_margin_pct")
    assert not hasattr(legacy, "score_delta_threshold")
    assert not hasattr(legacy, "notify_overweight")

    # Les nouveaux champs priment sur les anciens s'ils coexistent
    mixed = AlertSettings.model_validate(
        {
            "notify_rebalance": True,
            "notify_overweight": False,
            "score_drop_threshold": 20,
            "score_delta_threshold": 5,
        }
    )
    assert mixed.notify_rebalance is True
    assert mixed.score_drop_threshold == 20

    # Rejet des booléens pour les champs numériques
    for bad_payload in (
        {"score_drop_threshold": True},
        {"score_drop_threshold": 0},
        {"score_drop_threshold": 101},
    ):
        with pytest.raises(ValidationError):
            AlertSettings.model_validate(bad_payload)


def test_alert_models_accept_only_rebalance_and_watch() -> None:
    allowed: tuple[AlertKind, ...] = ("REBALANCE", "WATCH")
    for kind in allowed:
        alert = StockAlert(symbol="  nvda ", kind=kind, title="Titre", detail="Détail")
        assert alert.symbol == "NVDA"
        assert alert.kind == kind

        pending = PendingAlert(
            id="alert-1",
            symbol="msft",
            kind=kind,
            title="Titre",
            detail="Détail",
            created_at=datetime(2026, 12, 18, 12, 0),
        )
        assert pending.symbol == "MSFT"
        assert pending.created_at.tzinfo == UTC
        assert pending.read is False

    for legacy_kind in (
        "NEAR_52W_LOW",
        "NEAR_52W_HIGH",
        "PRICE_SURGE",
        "PRICE_DROP",
        "SCORE_SURGE",
        "SCORE_DROP",
        "VERDICT_UPGRADE",
        "VERDICT_DOWNGRADE",
        "OVERWEIGHT",
    ):
        with pytest.raises(ValidationError):
            StockAlert(
                symbol="NVDA",
                kind=legacy_kind,  # type: ignore[arg-type]
                title="Titre",
                detail="Détail",
            )
        with pytest.raises(ValidationError):
            PendingAlert(
                id="alert-legacy",
                symbol="NVDA",
                kind=legacy_kind,  # type: ignore[arg-type]
                title="Titre",
                detail="Détail",
            )


def test_stock_data_quote_type_validation_and_legacy_fallback() -> None:
    legacy = StockData.model_validate({"symbol": "AAPL", "name": "Apple Inc."})
    assert legacy.quote_type is None

    equity = StockData(symbol="AAPL", name="Apple Inc.", quote_type="EQUITY")
    assert equity.quote_type == "EQUITY"

    etf = StockData(symbol="CW8.PA", name="Amundi MSCI World", quote_type="ETF")
    assert etf.quote_type == "ETF"

    explicit_none = StockData(symbol="NVDA", name="NVIDIA", quote_type=None)
    assert explicit_none.quote_type is None

    for bad_quote_type in ("MUTUALFUND", "INDEX", "etf", "equity", "", 123):
        with pytest.raises(ValidationError):
            StockData.model_validate(
                {
                    "symbol": "TEST",
                    "name": "Test Corp",
                    "quote_type": bad_quote_type,
                }
            )


def test_portfolio_profile_include_etfs_defaults_and_backwards_compatibility() -> None:
    default_profile = PortfolioProfile(
        id="alice",
        name="Alice",
        email="alice@example.com",
        strategy="Croissance long terme",
    )
    assert default_profile.include_etfs is True

    no_etf_profile = PortfolioProfile(
        id="bob",
        name="Bob",
        email="bob@example.com",
        strategy="Actions individuelles uniquement",
        include_etfs=False,
    )
    assert no_etf_profile.include_etfs is False

    # Rétrocompatibilité : un profil existant sans champ include_etfs revient avec True.
    legacy = PortfolioProfile.model_validate(
        {
            "id": "legacy-user",
            "name": "Legacy",
            "email": "legacy@example.com",
            "strategy": "Croissance",
        }
    )
    assert legacy.include_etfs is True


def test_suggest_position_context_supports_quote_type() -> None:
    default_ctx = SuggestPositionContext(symbol="AAPL")
    assert default_ctx.quote_type is None

    etf_ctx = SuggestPositionContext(symbol="CW8.PA", quote_type="ETF")
    assert etf_ctx.quote_type == "ETF"

    equity_ctx = SuggestPositionContext(symbol="NVDA", quote_type="EQUITY")
    assert equity_ctx.quote_type == "EQUITY"

    with pytest.raises(ValidationError):
        SuggestPositionContext.model_validate({"symbol": "CW8.PA", "quote_type": "MUTUALFUND"})


def test_portfolio_profile_account_type_defaults_and_validation() -> None:
    legacy = PortfolioProfile.model_validate(
        {
            "id": "legacy-acc",
            "name": "Legacy",
            "email": "legacy@example.com",
            "strategy": "Croissance",
        }
    )
    assert legacy.account_type == "CTO_PEA"

    for account_type in ("CTO", "PEA", "CTO_PEA"):
        profile = PortfolioProfile(
            id=f"user-{account_type.lower()}",
            name="Test",
            email="test@example.com",
            strategy="Croissance",
            account_type=account_type,  # type: ignore[arg-type]
        )
        assert profile.account_type == account_type

    with pytest.raises(ValidationError):
        PortfolioProfile.model_validate(
            {
                "id": "bad-acc",
                "name": "Bad",
                "email": "bad@example.com",
                "strategy": "Croissance",
                "account_type": "ASSURANCE_VIE",
            }
        )


def test_portfolio_profile_id_rejects_path_traversal_characters() -> None:
    for invalid_id in ("/", "alice/bob", "/alice", "..", "../alice", "alice..bob", ".hidden", "mon profil", "a" * 65):
        with pytest.raises(ValidationError):
            PortfolioProfile(
                id=invalid_id,
                name="Alice",
                email="alice@example.com",
                strategy="Croissance",
            )


def test_profile_base_currency_length() -> None:
    with pytest.raises(ValidationError):
        PortfolioProfile(
            id="alice",
            name="Alice",
            email="alice@example.com",
            strategy="Croissance",
            base_currency="ABCDEFGHIJK",
        )


def test_portfolio_position_and_snapshot_upper_bounds() -> None:
    """Vérifie le rejet au-delà des plafonds et l'acceptation exacte aux bornes."""
    at_max_pos = PortfolioPosition(
        symbol="AAPL",
        shares=MAX_POSITION_SHARES,
        avg_cost=MAX_POSITION_AVG_COST,
    )
    assert at_max_pos.shares == MAX_POSITION_SHARES
    assert at_max_pos.avg_cost == MAX_POSITION_AVG_COST

    with pytest.raises(ValidationError):
        PortfolioPosition(symbol="AAPL", shares=MAX_POSITION_SHARES + 1.0)

    with pytest.raises(ValidationError):
        PortfolioPosition(symbol="AAPL", shares=1.0, avg_cost=MAX_POSITION_AVG_COST + 1.0)

    max_positions = [PortfolioPosition(symbol=f"S{i}", shares=1.0) for i in range(MAX_PORTFOLIO_POSITIONS)]
    at_max_snapshot = PortfolioSnapshot(
        updated_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
        positions=max_positions,
        cash=MAX_PORTFOLIO_CASH,
    )
    assert len(at_max_snapshot.positions) == MAX_PORTFOLIO_POSITIONS
    assert at_max_snapshot.cash == MAX_PORTFOLIO_CASH

    with pytest.raises(ValidationError):
        PortfolioSnapshot(
            updated_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
            positions=[],
            cash=MAX_PORTFOLIO_CASH + 1.0,
        )

    with pytest.raises(ValidationError):
        PortfolioSnapshot(
            updated_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
            positions=[*max_positions, PortfolioPosition(symbol="EXTRA", shares=1.0)],
            cash=0.0,
        )


def test_etf_details_contracts_and_retrocompatibility() -> None:
    from portfolio_tracker.contracts import EtfDetails, EtfHolding

    legacy_stock = StockData.model_validate({"symbol": "CW8.PA", "name": "Amundi MSCI World"})
    assert legacy_stock.etf_details is None

    legacy_ctx = SuggestPositionContext(symbol="CW8.PA", quote_type="ETF")
    assert legacy_ctx.etf_details is None

    details = EtfDetails(
        sector_weights={"Technology": 24.5, "InvalidBool": True, "TooBig": 150.0},  # type: ignore[dict-item]
        top_holdings=[EtfHolding(symbol=" aapl ", name="Apple Inc.", weight_pct=7.1)],
        expense_ratio_pct=0.15,
        total_assets=7_200_000_000.0,
    )
    assert details.sector_weights == {"Technology": 24.5}
    assert details.top_holdings[0].symbol == "AAPL"
    assert details.expense_ratio_pct == 0.15

    stock = StockData(symbol="EXUS.DE", name="Xtrackers Ex-US", quote_type="ETF", etf_details=details)
    assert stock.etf_details == details

    with pytest.raises(ValidationError):
        EtfHolding(symbol="AAPL", name="Apple", weight_pct=True)  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        EtfDetails(expense_ratio_pct=15.0)
