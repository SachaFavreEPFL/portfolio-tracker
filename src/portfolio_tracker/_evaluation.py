"""Helpers internes partagés pour l'évaluation contextuelle d'actions et le formatage d'erreurs."""

from __future__ import annotations

import inspect
from typing import Protocol, cast

from portfolio_tracker.contracts import (
    PortfolioProfile,
    PortfolioValuation,
    StockData,
    StockEvaluation,
    StockEvaluator,
)
from portfolio_tracker.evaluator import EvaluationError
from portfolio_tracker.market_data import MarketDataError, StockNotFoundError


class ContextualStockEvaluator(Protocol):
    """Contrat interne pour les évaluateurs acceptant un contexte portefeuille."""

    def evaluate(
        self,
        stock: StockData,
        *,
        portfolio_context: str | None = None,
    ) -> StockEvaluation: ...


def supports_portfolio_context(evaluator: StockEvaluator) -> bool:
    """Détermine si evaluator.evaluate accepte l'argument nommé portfolio_context."""
    try:
        signature = inspect.signature(evaluator.evaluate)
    except (TypeError, ValueError):
        return False
    for param in signature.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "portfolio_context" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def evaluate_stock_with_context(
    evaluator: StockEvaluator,
    stock: StockData,
    portfolio_context: str,
) -> StockEvaluation:
    """Appelle evaluator.evaluate en transmettant portfolio_context si supporté."""
    if supports_portfolio_context(evaluator):
        contextual = cast(ContextualStockEvaluator, evaluator)
        return contextual.evaluate(stock, portfolio_context=portfolio_context)
    return evaluator.evaluate(stock)


def collect_profile_symbols(
    profile: PortfolioProfile,
    *,
    explicit_symbol: str | None = None,
) -> list[str]:
    """Retourne la liste ordonnée et dédupliquée des symboles à évaluer."""
    if explicit_symbol is not None:
        return [explicit_symbol]
    symbols: list[str] = []
    seen: set[str] = set()
    for position in profile.snapshot.positions:
        symbol = position.symbol.strip().upper()
        if symbol and symbol not in seen:
            seen.add(symbol)
            symbols.append(symbol)
    return symbols


def build_portfolio_context(
    profile: PortfolioProfile,
    valuation: PortfolioValuation,
    symbol: str,
) -> str:
    """Construit le contexte portefeuille transmis à l'évaluateur pour un symbole donné."""
    line = next((item for item in valuation.lines if item.symbol == symbol), None)
    if line is not None and line.shares > 0:
        overweight_note = (
            " (au-dessus de la limite d'exposition)"
            if line.exceeds_max_weight
            else ""
        )
        weight_text = f"{line.weight_pct:.1f}%{overweight_note}"
    else:
        weight_text = "0.0% (action suivie, position non détenue)"

    return (
        f"Stratégie : {profile.strategy}\n"
        f"Poids actuel de {symbol} dans le portefeuille : {weight_text}\n"
        f"Exposition maximale autorisée par position : {profile.max_position_pct:.1f}%"
    )


def is_gemini_auth_error(exc: Exception) -> bool:
    """Détecte une erreur globale d'authentification sur l'API Gemini (clé invalide ou refusée)."""
    if not isinstance(exc, EvaluationError):
        return False
    lowered = str(exc).lower()
    return any(
        marker in lowered
        for marker in (
            "api key not valid",
            "api_key_invalid",
            "http 401",
            "http 403",
            "clé api",
            "invalid api key",
        )
    )


def format_safe_symbol_error(exc: Exception) -> str:
    """Retourne un motif d'erreur utilisateur explicite sans jamais exposer de secret."""
    if isinstance(exc, StockNotFoundError):
        return "symbole introuvable sur Yahoo Finance (vérifie le ticker)"
    if isinstance(exc, MarketDataError):
        return "données marché indisponibles"
    if isinstance(exc, EvaluationError):
        if is_gemini_auth_error(exc):
            return "clé API Gemini invalide ou non autorisée (vérifie GEMINI_API_KEY)"
        lowered = str(exc).lower()
        if any(marker in lowered for marker in ("http 429", "resource_exhausted", "quota")):
            return "quota API Gemini dépassé, réessayez plus tard"
        if any(
            marker in lowered
            for marker in (
                "http 503",
                "http 502",
                "http 504",
                "high demand",
                "overloaded",
                "unavailable",
                "service unavailable",
            )
        ):
            return "modèle Gemini temporairement surchargé, réessayez dans quelques instants"
        if any(
            marker in lowered
            for marker in ("timeout", "timed out", "expiré", "délai d'attente")
        ):
            return "délai d'attente Gemini dépassé, réessayez plus tard"
        if any(marker in lowered for marker in ("http 404", "is not found")):
            return "modèle Gemini introuvable (vérifie GEMINI_MODEL)"
        if any(
            marker in lowered
            for marker in ("erreur réseau", "erreur protocole http", "erreur d'entrée/sortie")
        ):
            return "erreur réseau lors de l'appel Gemini, réessayez plus tard"
        if any(
            marker in lowered
            for marker in (
                "blockreason",
                "finishreason",
                "json invalide",
                "évaluation invalide",
                "suggestions de diversification invalides",
                "conseil portefeuille invalide",
            )
        ):
            return "réponse Gemini invalide ou incomplète, réessayez"
        return "évaluation Gemini indisponible"
    return "erreur interne lors de l'évaluation"
