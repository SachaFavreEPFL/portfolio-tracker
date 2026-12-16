"""Bot Telegram bidirectionnel : routeur de commandes pur, formatage et client HTTP sécurisé."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from portfolio_tracker._evaluation import (
    build_portfolio_context,
    collect_profile_symbols,
    evaluate_stock_with_context,
    format_safe_symbol_error,
    is_gemini_auth_error,
)
from portfolio_tracker._http import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_SECONDS,
    read_env_file_key,
    request_json,
    sanitize_error_message,
)
from portfolio_tracker.contracts import (
    ADVISE_BUY_ACTIONS,
    AdviseActionType,
    CatalogEntry,
    DiversificationSuggestions,
    MarketDataProvider,
    PortfolioAdvice,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PortfolioStore,
    PortfolioValuation,
    PreferencesConfig,
    StockAdvisor,
    StockCatalogStore,
    StockData,
    StockEvaluation,
    StockEvaluator,
    StockSuggester,
    SuggestPositionContext,
    normalize_symbol,
)
from portfolio_tracker.gcs_catalog import (
    is_catalog_entry_fresh,
    resolve_catalog_max_age,
)
from portfolio_tracker.gcs_store import GcsPreconditionError
from portfolio_tracker.market_data import MarketDataError, StockNotFoundError
from portfolio_tracker.portfolio_math import (
    PortfolioMathError,
    _resolve_fx_rate,
    valuate_portfolio,
)
from portfolio_tracker.portfolio_math import (
    normalize_price_and_currency as _normalize_price_and_currency,
)

logger = logging.getLogger(__name__)

ENV_PATH_ENV_VAR = "PORTFOLIO_TRACKER_ENV_PATH"
TELEGRAM_BOT_TOKEN_ENV_VAR = "TELEGRAM_BOT_TOKEN"
TELEGRAM_API_BASE_URL = "https://api.telegram.org"
TELEGRAM_MAX_MESSAGE_LENGTH = 4096
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_POLLING_TIMEOUT_SECONDS = 30
DEFAULT_MAX_SAVE_RETRIES = 3
ZERO_SHARES_EPSILON = 1e-9
AI_IN_FLIGHT_MESSAGE = (
    "⏳ Une analyse IA est déjà en cours pour votre profil. Patientez quelques instants."
)
INVALID_SYMBOL_MESSAGE = (
    "Symbole boursier invalide : utilisez 1 à 16 caractères parmi "
    "lettres, chiffres, '.', '-', '^', '=' (ex. NVDA, MC.PA, BRK-B)."
)

TelegramHttpClient = Callable[[str, dict[str, Any] | None, int], dict[str, Any]]


class TelegramError(Exception):
    """Erreur de configuration, de transport ou de réponse de l'API Telegram."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _resolve_default_env_path() -> Path:
    """Résout le chemin du fichier .env depuis l'environnement, le dépôt source ou le dossier courant."""
    env_override = os.environ.get(ENV_PATH_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()

    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "pyproject.toml").is_file():
        return repo_root / ".env"
    return Path.cwd() / ".env"


def resolve_telegram_bot_token(
    token: str | None = None,
    env_path: Path | None = None,
) -> str:
    """Résout TELEGRAM_BOT_TOKEN depuis l'argument explicite, l'environnement ou un fichier .env."""
    resolved_env_path = env_path if env_path is not None else _resolve_default_env_path()
    candidate: str | None
    if token is not None:
        candidate = token
    else:
        env_value = os.environ.get(TELEGRAM_BOT_TOKEN_ENV_VAR)
        if env_value is not None and env_value.strip():
            candidate = env_value
        else:
            candidate = read_env_file_key(
                resolved_env_path,
                TELEGRAM_BOT_TOKEN_ENV_VAR,
                error_cls=TelegramError,
            )

    resolved = candidate.strip() if candidate is not None else ""
    if not resolved:
        raise TelegramError(
            "Token du bot Telegram introuvable ou vide : fournissez token, définissez "
            f"{TELEGRAM_BOT_TOKEN_ENV_VAR} ou renseignez le fichier .env."
        )
    return resolved


def _exception_contains_token(exc: BaseException, token: str) -> bool:
    """Détecte si le token apparaît dans l'exception, ses attributs ou sa chaîne de causes."""
    if not token:
        return False

    visited: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        candidates: list[str] = [str(current)]
        for attr in ("reason", "msg", "url", "filename"):
            value = getattr(current, attr, None)
            if value is not None:
                candidates.append(str(value))
        for arg in getattr(current, "args", ()):
            if arg is not None:
                candidates.append(str(arg))
        if any(token in text for text in candidates):
            return True
        current = current.__cause__ or current.__context__
    return False


class _RedactingLogger(logging.Logger):
    """Logger proxy qui masque le token Telegram avant toute émission dans les journaux."""

    def __init__(self, target: logging.Logger, secret: str) -> None:
        super().__init__(target.name, target.level)
        self._target = target
        self._secret = secret

    def _sanitize_arg(self, value: Any) -> Any:
        if isinstance(value, str):
            return sanitize_error_message(value, self._secret)
        return value

    def _emit_sanitized(
        self,
        level: int,
        msg: object,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        clean_msg = sanitize_error_message(str(msg), self._secret)
        clean_args = tuple(self._sanitize_arg(arg) for arg in args)
        self._target.log(level, clean_msg, *clean_args, **kwargs)

    def debug(self, msg: object, *args: Any, **kwargs: Any) -> None:
        self._emit_sanitized(logging.DEBUG, msg, args, kwargs)

    def info(self, msg: object, *args: Any, **kwargs: Any) -> None:
        self._emit_sanitized(logging.INFO, msg, args, kwargs)

    def warning(self, msg: object, *args: Any, **kwargs: Any) -> None:
        self._emit_sanitized(logging.WARNING, msg, args, kwargs)

    def error(self, msg: object, *args: Any, **kwargs: Any) -> None:
        self._emit_sanitized(logging.ERROR, msg, args, kwargs)

    def critical(self, msg: object, *args: Any, **kwargs: Any) -> None:
        self._emit_sanitized(logging.CRITICAL, msg, args, kwargs)

    def log(self, level: int, msg: object, *args: Any, **kwargs: Any) -> None:
        self._emit_sanitized(level, msg, args, kwargs)


def split_telegram_message(
    text: str,
    *,
    max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH,
) -> list[str]:
    """Découpe un texte en morceaux de taille <= max_length en privilégiant les coupures naturelles."""
    if isinstance(max_length, bool) or max_length <= 0:
        raise ValueError("max_length doit être un entier strictement positif.")
    if len(text) <= max_length:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_length:
            chunks.append(remaining)
            break

        window = remaining[:max_length]
        chunk = ""
        next_remaining = ""

        # Privilégie dans l'ordre : paragraphe, ligne, mot, puis coupe dure.
        for separator in ("\n\n", "\n", " "):
            split_idx = window.rfind(separator)
            if split_idx > 0:
                candidate = remaining[:split_idx].rstrip()
                if candidate:
                    chunk = candidate
                    next_remaining = remaining[split_idx + len(separator) :].lstrip("\n")
                    if separator == " ":
                        next_remaining = remaining[split_idx + 1 :].lstrip(" ")
                    break

        if not chunk:
            chunk = remaining[:max_length]
            next_remaining = remaining[max_length:]

        chunks.append(chunk)
        remaining = next_remaining

    return chunks


def _format_quantity(value: float) -> str:
    """Formate une quantité d'actions sans zéros décimaux superflus."""
    if abs(value) < ZERO_SHARES_EPSILON:
        return "0"
    formatted = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if formatted == "-0" else formatted


def _format_timestamp(dt: datetime) -> str:
    """Formate un horodatage de snapshot de façon lisible."""
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return dt.strftime("%Y-%m-%d %H:%M")


def format_portfolio_snapshot(profile: PortfolioProfile) -> str:
    """Formate le snapshot brut d'un portefeuille pour Telegram (sans appel marché)."""
    snapshot = profile.snapshot
    lines: list[str] = [
        f"📊 Portefeuille — {profile.name}",
        f"Mis à jour : {_format_timestamp(snapshot.updated_at)}",
    ]

    if not snapshot.positions:
        lines.append("")
        if snapshot.cash <= 0:
            lines.append("Portefeuille vide : aucune position ni liquidité enregistrée.")
            return "\n".join(lines)
        lines.append("Aucune position en actions.")
        lines.append(f"Liquidités : {snapshot.cash:.2f}")
        return "\n".join(lines)

    held_positions = sorted(
        (pos for pos in snapshot.positions if pos.shares >= ZERO_SHARES_EPSILON),
        key=lambda item: item.symbol,
    )
    watchlist_positions = sorted(
        (pos for pos in snapshot.positions if pos.shares < ZERO_SHARES_EPSILON),
        key=lambda item: item.symbol,
    )

    if held_positions:
        lines.append("")
        for position in held_positions:
            avg_cost_suffix = (
                f" | PRU : {position.avg_cost:.2f}" if position.avg_cost is not None else ""
            )
            lines.append(
                f"{position.symbol} — {_format_quantity(position.shares)} actions{avg_cost_suffix}"
            )
    else:
        lines.append("")
        lines.append("Aucune position en actions.")

    if watchlist_positions:
        lines.append("")
        lines.append("👀 Watchlist :")
        for position in watchlist_positions:
            lines.append(f"• {position.symbol}")

    if snapshot.cash > 0:
        lines.append("")
        lines.append(f"Liquidités : {snapshot.cash:.2f}")

    return "\n".join(lines)


def format_portfolio_display(
    profile: PortfolioProfile,
    valuation: PortfolioValuation,
) -> str:
    """Formate la vue détaillée d'un portefeuille pour Telegram."""
    lines: list[str] = [
        f"📊 Portefeuille — {profile.name}",
        f"Mis à jour : {_format_timestamp(profile.snapshot.updated_at)}",
    ]

    if not valuation.lines:
        if valuation.cash <= 0:
            lines.append("")
            lines.append("Portefeuille vide : aucune position ni liquidité enregistrée.")
            return "\n".join(lines)
        lines.append("")
        lines.append("Aucune position en actions.")
        lines.append(f"Liquidités : {valuation.cash:.2f}")
        lines.append(f"Valeur totale : {valuation.total_value:.2f}")
        return "\n".join(lines)

    lines.append("")
    has_overweight = False
    for line in valuation.lines:
        alert = ""
        if line.exceeds_max_weight:
            has_overweight = True
            alert = " ⚠️"
        lines.append(
            f"{line.symbol} — {_format_quantity(line.shares)} actions | "
            f"{line.price:.2f} | {line.market_value:.2f} ({line.weight_pct:.1f}%){alert}"
        )

    lines.append("")
    if valuation.cash > 0:
        lines.append(f"Liquidités : {valuation.cash:.2f}")
    lines.append(f"Valeur totale : {valuation.total_value:.2f}")
    if has_overweight:
        lines.append(f"⚠️ Exposition supérieure à la limite ({profile.max_position_pct:.1f}%).")

    return "\n".join(lines)


VERDICT_EMOJIS: dict[str, str] = {
    "ACHAT": "🟢",
    "CONSERVER": "🟡",
    "VENDRE": "🔴",
}


def _format_evaluation_lines(
    evaluation: StockEvaluation,
    *,
    detailed: bool = False,
) -> list[str]:
    """Formate une évaluation Gemini en mode compact (1 ligne) ou fiche détaillée."""
    emoji = VERDICT_EMOJIS.get(evaluation.verdict, "•")
    lines = [
        f"{emoji} {evaluation.symbol} — {evaluation.verdict} ({evaluation.score}/100) : "
        f"{evaluation.comment}"
    ]
    if not detailed:
        return lines

    breakdown = evaluation.breakdown
    if breakdown is not None:
        lines.append(
            f"📊 Détail : Fondamentaux {breakdown.fundamentals}/25 | "
            f"Valorisation {breakdown.valuation}/25 | "
            f"Actualité {breakdown.catalysts_news}/25 | "
            f"Risques {breakdown.risks_news}/25"
        )

    lines.append(f"📝 Synthèse : {evaluation.summary}")

    strengths = [item.strip() for item in evaluation.strengths if item.strip()]
    if strengths:
        lines.append("✅ Points forts :")
        for item in strengths:
            lines.append(f"• {item}")

    risks = [item.strip() for item in evaluation.risks if item.strip()]
    if risks:
        lines.append("⚠️ Risques :")
        for item in risks:
            lines.append(f"• {item}")

    if not evaluation.sources:
        lines.append("ℹ️ Aucune source web récente citée.")

    return lines


def format_portfolio_report(
    profile: PortfolioProfile | None,
    valuation: PortfolioValuation,
    evaluations: Sequence[StockEvaluation],
    *,
    errors: Sequence[tuple[str, str]] = (),
    fatal_error: str | None = None,
    detailed: bool = False,
) -> str:
    """Formate un bilan complet combinant répartition du portefeuille et analyses Gemini."""
    sections: list[str] = []
    if profile is not None:
        sections.append(format_portfolio_display(profile, valuation))
    else:
        summary_lines = [f"📊 Bilan portefeuille — {valuation.profile_id}"]
        if not valuation.lines:
            summary_lines.append("Aucune position en actions.")
        else:
            for line in valuation.lines:
                alert = " ⚠️" if line.exceeds_max_weight else ""
                summary_lines.append(
                    f"{line.symbol} — {_format_quantity(line.shares)} actions | "
                    f"{line.price:.2f} | {line.market_value:.2f} ({line.weight_pct:.1f}%){alert}"
                )
        if valuation.cash > 0:
            summary_lines.append(f"Liquidités : {valuation.cash:.2f}")
        summary_lines.append(f"Valeur totale : {valuation.total_value:.2f}")
        sections.append("\n".join(summary_lines))

    eval_lines = ["🧠 Analyses Gemini :"]
    if fatal_error is not None:
        eval_lines.append(f"❌ {fatal_error}")
    elif not evaluations:
        eval_lines.append("Aucune évaluation disponible.")
    else:
        sorted_evaluations = sorted(
            evaluations,
            key=lambda item: (-item.score, item.symbol),
        )
        for evaluation in sorted_evaluations:
            eval_lines.extend(_format_evaluation_lines(evaluation, detailed=detailed))
    sections.append("\n".join(eval_lines))

    if errors:
        error_lines = ["⚠️ Symboles en erreur :"]
        for symbol, reason in errors:
            error_lines.append(f"• {symbol} — {reason}")
        sections.append("\n".join(error_lines))

    return "\n\n".join(sections)


def extract_chat_id(update: dict[str, Any]) -> str | None:
    """Extrait l'identifiant de chat Telegram sous forme de chaîne depuis un update brut."""
    if not isinstance(update, dict):
        return None
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if not isinstance(chat, dict):
        return None
    chat_id = chat.get("id")
    if isinstance(chat_id, bool) or not isinstance(chat_id, (int, str)):
        return None
    cleaned = str(chat_id).strip()
    return cleaned or None


def extract_message_text(update: dict[str, Any]) -> str | None:
    """Extrait le texte d'un message Telegram exploitable depuis un update brut."""
    if not isinstance(update, dict):
        return None
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    text = message.get("text")
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    return cleaned or None


def _parse_symbol(raw_value: str) -> str | None:
    """Normalise et valide un symbole boursier utilisateur, ou retourne None s'il est invalide."""
    try:
        return normalize_symbol(raw_value)
    except ValueError:
        return None


def _parse_positive_quantity(raw_value: str) -> float | None:
    """Parse une quantité finie strictement positive (virgule décimale acceptée)."""
    normalized = raw_value.strip().replace(",", ".")
    if not normalized:
        return None
    try:
        quantity = float(normalized)
    except ValueError:
        return None
    if not math.isfinite(quantity) or quantity <= 0:
        return None
    return quantity


def _replace_profile(
    config: PreferencesConfig,
    updated_profile: PortfolioProfile,
) -> PreferencesConfig:
    """Retourne une nouvelle PreferencesConfig avec le profil mis à jour."""
    updated_profiles = [
        updated_profile if item.id == updated_profile.id else item
        for item in config.profiles
    ]
    return PreferencesConfig(profiles=updated_profiles)


def _find_position_in_error(
    profile: PortfolioProfile,
    exc: Exception,
) -> PortfolioPosition | None:
    """Identifie la position du snapshot mentionnée dans un message d'erreur de valorisation."""
    message = str(exc).upper()
    # Trie par longueur décroissante pour éviter qu'un préfixe court masque un ticker plus long.
    for position in sorted(
        profile.snapshot.positions,
        key=lambda item: len(item.symbol),
        reverse=True,
    ):
        if position.symbol in message:
            return position
    return None


def _validate_stock_price(symbol: str, stock: StockData) -> None:
    """Vérifie qu'un cours boursier est présent, fini et positif ou nul avant usage."""
    if stock.price is None or not math.isfinite(stock.price) or stock.price < 0:
        raise MarketDataError(
            f"Cours indisponible ou invalide pour le symbole {symbol} : {stock.price!r}."
        )


def _format_valuation_error(profile: PortfolioProfile, exc: Exception) -> str:
    """Construit un message clair et actionnable lorsque la valorisation du portefeuille échoue."""
    offending = _find_position_in_error(profile, exc)
    if isinstance(exc, StockNotFoundError):
        if offending is not None:
            if offending.shares < ZERO_SHARES_EPSILON:
                return (
                    f"❌ Impossible de valoriser le portefeuille : symbole introuvable sur Yahoo Finance "
                    f"({offending.symbol}).\n"
                    f"Vérifie le ticker ou retire-le de la watchlist avec : remove {offending.symbol}"
                )
            qty = _format_quantity(offending.shares)
            return (
                f"❌ Impossible de valoriser le portefeuille : symbole introuvable sur Yahoo Finance "
                f"({offending.symbol}).\n"
                f"Vérifie le ticker ou retire cette position avec : sell {offending.symbol} {qty}"
            )
        return (
            "❌ Impossible de valoriser le portefeuille : un symbole du portefeuille est "
            "introuvable sur Yahoo Finance."
        )
    if isinstance(exc, PortfolioMathError):
        if offending is not None:
            return (
                f"❌ Impossible de valoriser le portefeuille : cours indisponible ou invalide "
                f"pour {offending.symbol}."
            )
        return (
            "❌ Impossible de valoriser le portefeuille : cours indisponible ou invalide "
            "pour une position."
        )
    return (
        "❌ Impossible de valoriser le portefeuille pour le moment "
        "(données marché indisponibles)."
    )


def _parse_advise_budget(args: Sequence[str]) -> tuple[bool, float | None]:
    """Valide les arguments de advise [MONTANT] : (syntaxe_valide, montant_ou_None)."""
    if not args:
        return True, None
    if len(args) > 1:
        return False, None
    amount = _parse_positive_quantity(args[0])
    if amount is None:
        return False, None
    return True, amount


_ADVISE_ACTION_LABELS: dict[AdviseActionType, str] = {
    "RENFORCER": "➕ RENFORCER",
    "ALLEGER": "➖ ALLÉGER",
    "INITIER": "🆕 INITIER",
    "DIVERSIFIER": "🆕 DIVERSIFIER",
}


def format_diversification_suggestions(
    profile: PortfolioProfile,
    suggestions: DiversificationSuggestions,
) -> str:
    """Formate les 3 propositions de diversification pour Telegram."""
    lines: list[str] = [
        f"💡 Idées de diversification — {profile.name}",
        f"Modèle : {suggestions.model}",
        "",
    ]
    for idx, idea in enumerate(suggestions.ideas, start=1):
        lines.append(f"{idx}. {idea.symbol} — {idea.name} ({idea.sector})")
        lines.append(f"   {idea.rationale}")
        lines.append("")
    if suggestions.sources:
        lines.append(f"Sources : {', '.join(suggestions.sources[:3])}")
        lines.append("")
    lines.append("Pour suivre : watch <SYMBOL> | Pour acheter : buy <SYMBOL> <QTY>")
    return "\n".join(lines)


def _resolve_budget_currency(profile: PortfolioProfile) -> str:
    """Résout la devise cible du budget (profile.base_currency ou EUR par défaut)."""
    if profile.base_currency:
        cleaned = profile.base_currency.strip().upper()
        if cleaned:
            return cleaned
    return "EUR"


def format_portfolio_advice(
    profile: PortfolioProfile,
    advice: PortfolioAdvice,
    *,
    prices_by_symbol: Mapping[str, float] | None = None,
) -> str:
    """Formate le diagnostic global et les recommandations d'amélioration pour Telegram."""
    budget_currency = _resolve_budget_currency(profile)
    lines: list[str] = [
        f"🧭 Conseil global — {profile.name}",
        f"Modèle : {advice.model}",
    ]
    if advice.budget_amount is not None:
        lines.append(f"Budget à déployer : {advice.budget_amount:.2f} {budget_currency}")
    lines.extend(
        [
            "",
            f"Diagnostic : {advice.diagnosis}",
            "",
        ]
    )

    for idx, item in enumerate(advice.recommendations, start=1):
        action_label = _ADVISE_ACTION_LABELS.get(item.action, item.action)
        lines.append(f"{idx}. {action_label} — {item.symbol} ({item.name}, {item.sector})")
        lines.append(f"   {item.rationale}")
        if advice.budget_amount is not None:
            if item.action in ADVISE_BUY_ACTIONS and item.allocation_pct is not None:
                allocated_amount = advice.budget_amount * item.allocation_pct / 100.0
                allocation_line = (
                    f"   Allocation : {item.allocation_pct:.1f}% -> "
                    f"{allocated_amount:.2f} {budget_currency}"
                )
                price = prices_by_symbol.get(item.symbol) if prices_by_symbol is not None else None
                if price is not None and math.isfinite(price) and price > 0:
                    estimated_shares = allocated_amount / price
                    allocation_line += f" (~{estimated_shares:.2f} actions)"
                lines.append(allocation_line)
            else:
                lines.append("   Allocation : 0 % (hors budget)")
        lines.append("")

    if advice.sources:
        lines.append(f"Sources : {', '.join(advice.sources[:3])}")
        lines.append("")
    lines.append("Actions : buy <SYMBOL> <QTY> | sell <SYMBOL> <QTY> | eval <SYMBOL>")
    return "\n".join(lines)


class _CatalogBackedMarketDataProvider:
    """Adapte le catalogue précalculé en MarketDataProvider pour éviter les appels marché redondants."""

    def __init__(
        self,
        cached_stocks: dict[str, StockData],
        *,
        catalog_store: StockCatalogStore,
        fallback: MarketDataProvider | None = None,
        clock: Callable[[], datetime] = _utc_now,
        catalog_max_age: timedelta | None = None,
    ) -> None:
        self._cached_stocks = cached_stocks
        self._catalog_store = catalog_store
        self._fallback = fallback
        self._clock = clock
        self._catalog_max_age = resolve_catalog_max_age(catalog_max_age)

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        normalized = symbol.strip().upper()
        if not force_refresh and normalized in self._cached_stocks:
            return self._cached_stocks[normalized]
        # Les paires FX (ex. USDEUR=X) ne sont jamais stockées dans le catalogue global.
        if not force_refresh and not normalized.endswith("=X"):
            try:
                entry = self._catalog_store.get_entry(normalized)
            except Exception as exc:
                logger.warning("Lecture du catalogue impossible pour %s : %s", normalized, exc)
                entry = None
            if entry is not None:
                if is_catalog_entry_fresh(
                    entry,
                    now=self._clock(),
                    max_age=self._catalog_max_age,
                ):
                    self._cached_stocks[normalized] = entry.stock
                    return entry.stock
                logger.info(
                    "Entrée catalogue expirée ou invalide pour %s (updated_at=%s) : recalcul à la volée.",
                    normalized,
                    entry.updated_at.isoformat(),
                )
        if self._fallback is None:
            raise MarketDataError(
                f"Données marché indisponibles pour {normalized} (fournisseur non configuré)."
            )
        stock = self._fallback.get(normalized, force_refresh=force_refresh)
        self._cached_stocks[normalized] = stock
        return stock


@dataclass(frozen=True)
class PreparedUpdateContext:
    """Contexte préchargé entre la phase d'accusé et l'exécution pour éviter les doubles lectures GCS."""

    config: PreferencesConfig
    version_token: str | int | None
    catalog_entries: Mapping[str, CatalogEntry | None]


class TelegramCommandHandler:
    """Routeur pur et synchrone des commandes Telegram (indépendant du transport HTTP)."""

    def __init__(
        self,
        store: PortfolioStore,
        *,
        market_data: MarketDataProvider | None = None,
        evaluator: StockEvaluator | None = None,
        suggester: StockSuggester | None = None,
        advisor: StockAdvisor | None = None,
        catalog_store: StockCatalogStore | None = None,
        clock: Callable[[], datetime] = _utc_now,
        catalog_max_age: timedelta | None = None,
        max_save_retries: int = DEFAULT_MAX_SAVE_RETRIES,
        ai_cooldown_seconds: float = 0.0,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            isinstance(max_save_retries, bool)
            or not isinstance(max_save_retries, int)
            or max_save_retries < 0
        ):
            raise ValueError("max_save_retries doit être un entier supérieur ou égal à 0.")
        if (
            isinstance(ai_cooldown_seconds, bool)
            or not isinstance(ai_cooldown_seconds, (int, float))
            or not math.isfinite(ai_cooldown_seconds)
            or ai_cooldown_seconds < 0
        ):
            raise ValueError(
                "ai_cooldown_seconds doit être un nombre fini supérieur ou égal à 0."
            )

        self._store = store
        self._market_data = market_data
        self._evaluator = evaluator
        self._suggester = suggester
        if advisor is not None:
            self._advisor: StockAdvisor | None = advisor
        elif evaluator is not None and callable(getattr(evaluator, "advise_portfolio", None)):
            # Rétrocompatibilité si seul evaluator est injecté (ex. tests) tout en implémentant StockAdvisor.
            self._advisor = cast(StockAdvisor, evaluator)
        else:
            self._advisor = None
        self._catalog_store = catalog_store
        self._clock = clock
        self._catalog_max_age = resolve_catalog_max_age(catalog_max_age)
        self._max_save_retries = max_save_retries
        self._ai_cooldown_seconds = float(ai_cooldown_seconds)
        self._monotonic_clock = monotonic_clock
        self._ai_rate_lock = threading.Lock()
        self._in_flight_ai_chats: set[str] = set()
        self._last_ai_call_by_chat: dict[str, float] = {}

    def _check_ai_rate_limit(self, chat_id: str) -> str | None:
        """Vérifie sans consommer le quota si une commande IA serait refusée pour ce chat_id."""
        with self._ai_rate_lock:
            if chat_id in self._in_flight_ai_chats:
                return AI_IN_FLIGHT_MESSAGE
            if self._ai_cooldown_seconds > 0:
                last_call = self._last_ai_call_by_chat.get(chat_id)
                if last_call is not None:
                    elapsed = self._monotonic_clock() - last_call
                    if elapsed < self._ai_cooldown_seconds:
                        remaining = max(1, math.ceil(self._ai_cooldown_seconds - elapsed))
                        return (
                            f"⏳ Merci de patienter {remaining}s avant de relancer une analyse IA."
                        )
        return None

    def _acquire_ai_slot(self, chat_id: str) -> str | None:
        """Réserve atomiquement un créneau IA pour chat_id ou retourne le message de refus."""
        with self._ai_rate_lock:
            if chat_id in self._in_flight_ai_chats:
                return AI_IN_FLIGHT_MESSAGE
            now = self._monotonic_clock()
            if self._ai_cooldown_seconds > 0:
                last_call = self._last_ai_call_by_chat.get(chat_id)
                if last_call is not None:
                    elapsed = now - last_call
                    if elapsed < self._ai_cooldown_seconds:
                        remaining = max(1, math.ceil(self._ai_cooldown_seconds - elapsed))
                        return (
                            f"⏳ Merci de patienter {remaining}s avant de relancer une analyse IA."
                        )
            self._in_flight_ai_chats.add(chat_id)
            self._last_ai_call_by_chat[chat_id] = now
        return None

    def _release_ai_slot(self, chat_id: str) -> None:
        """Libère le verrou d'exécution IA en cours pour chat_id."""
        with self._ai_rate_lock:
            self._in_flight_ai_chats.discard(chat_id)

    def _run_with_ai_rate_limit(
        self,
        chat_id: str,
        action: Callable[[], str],
    ) -> str:
        """Exécute une commande IA sous garde-fou d'unicité et cooldown par utilisateur."""
        rejection = self._acquire_ai_slot(chat_id)
        if rejection is not None:
            return rejection
        try:
            return action()
        finally:
            self._release_ai_slot(chat_id)

    def _get_catalog_entry_safe(self, symbol: str) -> CatalogEntry | None:
        if self._catalog_store is None:
            return None
        try:
            entry = self._catalog_store.get_entry(symbol)
        except Exception as exc:
            logger.warning("Lecture du catalogue impossible pour %s : %s", symbol, exc)
            return None
        if entry is None:
            return None
        if not is_catalog_entry_fresh(
            entry,
            now=self._clock(),
            max_age=self._catalog_max_age,
        ):
            logger.info(
                "Entrée catalogue expirée ou invalide pour %s (updated_at=%s) : ignorée.",
                symbol,
                entry.updated_at.isoformat(),
            )
            return None
        return entry

    def _prepare_profile_context(
        self, chat_id: str
    ) -> tuple[PortfolioProfile | None, PreparedUpdateContext] | None:
        """Précharge les préférences et identifie le profil pour l'accusé immédiat."""
        try:
            config, version_token = self._store.load_preferences()
        except Exception:
            return None
        profile = next(
            (item for item in config.profiles if item.telegram_chat_id == chat_id),
            None,
        )
        context = PreparedUpdateContext(
            config=config,
            version_token=version_token,
            catalog_entries={},
        )
        return profile, context

    def prepare_update(
        self, update: dict[str, Any]
    ) -> tuple[str | None, PreparedUpdateContext | None]:
        """Calcule l'accusé immédiat éventuel et précharge préférences/catalogue pour réutilisation."""
        chat_id = extract_chat_id(update)
        text = extract_message_text(update)
        if chat_id is None or text is None:
            return None, None

        parts = text.split()
        command = parts[0].lstrip("/").split("@", 1)[0].lower()
        args = parts[1:]
        if command == "suggest":
            if args or self._suggester is None:
                return None, None
            prepared = self._prepare_profile_context(chat_id)
            if prepared is None:
                return None, None
            profile, context = prepared
            if profile is None or self._check_ai_rate_limit(chat_id) is not None:
                return None, context
            return "⏳ Recherche de 3 idées de diversification en cours...", context

        if command == "advise":
            is_valid_args, _ = _parse_advise_budget(args)
            if not is_valid_args or self._advisor is None:
                return None, None
            prepared = self._prepare_profile_context(chat_id)
            if prepared is None:
                return None, None
            profile, context = prepared
            if profile is None or self._check_ai_rate_limit(chat_id) is not None:
                return None, context
            return "⏳ Analyse globale du portefeuille et préparation des conseils en cours...", context

        if command != "eval" or len(args) > 1:
            return None, None
        if self._market_data is None or self._evaluator is None:
            return None, None

        explicit_symbol: str | None = None
        if len(args) == 1:
            explicit_symbol = _parse_symbol(args[0])
            if explicit_symbol is None:
                return None, None

        try:
            config, version_token = self._store.load_preferences()
        except Exception:
            return None, None

        profile = next(
            (item for item in config.profiles if item.telegram_chat_id == chat_id),
            None,
        )
        if profile is None:
            return None, PreparedUpdateContext(
                config=config,
                version_token=version_token,
                catalog_entries={},
            )

        target_symbols = collect_profile_symbols(profile, explicit_symbol=explicit_symbol)
        if not target_symbols:
            return None, PreparedUpdateContext(
                config=config,
                version_token=version_token,
                catalog_entries={},
            )

        catalog_entries: dict[str, CatalogEntry | None] = {}
        # Pour eval avec catalogue, aucun accusé si tous les symboles ciblés sont déjà précalculés.
        if self._catalog_store is not None:
            has_cache_miss = False
            for symbol in target_symbols:
                entry = self._get_catalog_entry_safe(symbol)
                catalog_entries[symbol] = entry
                if entry is None:
                    has_cache_miss = True
                    break
            if not has_cache_miss:
                return None, PreparedUpdateContext(
                    config=config,
                    version_token=version_token,
                    catalog_entries=catalog_entries,
                )

        context = PreparedUpdateContext(
            config=config,
            version_token=version_token,
            catalog_entries=catalog_entries,
        )
        if self._check_ai_rate_limit(chat_id) is not None:
            return None, context
        if explicit_symbol is not None:
            return f"⏳ Évaluation en cours pour {explicit_symbol}...", context
        count = len(target_symbols)
        label = "1 titre" if count == 1 else f"{count} titres"
        return f"⏳ Évaluation en cours ({label})...", context

    def get_ack_message(self, update: dict[str, Any]) -> str | None:
        """Retourne un accusé de réception immédiat pour les commandes longues (eval/suggest/advise), ou None."""
        ack_message, _ = self.prepare_update(update)
        return ack_message

    def handle_update(self, update: dict[str, Any]) -> str | None:
        """Traite un update Telegram brut et retourne la réponse texte à envoyer (ou None)."""
        return self.handle_prepared_update(update, None)

    def handle_prepared_update(
        self,
        update: dict[str, Any],
        prepared_context: PreparedUpdateContext | None = None,
    ) -> str | None:
        """Traite un update Telegram brut en réutilisant un contexte préchargé si disponible."""
        chat_id = extract_chat_id(update)
        text = extract_message_text(update)
        if chat_id is None or text is None:
            return None
        return self._handle_message(chat_id, text, prepared_context=prepared_context)

    def handle_message(self, chat_id: str, text: str) -> str | None:
        """Traite un message texte déjà extrait pour un chat_id donné."""
        return self._handle_message(chat_id, text, prepared_context=None)

    def _handle_message(
        self,
        chat_id: str,
        text: str,
        *,
        prepared_context: PreparedUpdateContext | None = None,
    ) -> str | None:
        cleaned_text = text.strip()
        if not cleaned_text:
            return None

        if prepared_context is not None:
            config = prepared_context.config
            version_token = prepared_context.version_token
        else:
            try:
                config, version_token = self._store.load_preferences()
            except Exception as exc:
                logger.error("Erreur lors du chargement des préférences : %s", exc)
                return "Erreur interne : impossible de charger la configuration du portefeuille."

        profile = next(
            (item for item in config.profiles if item.telegram_chat_id == chat_id),
            None,
        )
        if profile is None:
            return "Accès non autorisé."

        parts = cleaned_text.split()
        # Tolère un '/' initial (notamment /start envoyé par Telegram) tout en privilégiant la syntaxe naturelle sans '/'.
        command = parts[0].lstrip("/").split("@", 1)[0].lower()
        args = parts[1:]

        if command in {"help", "start"}:
            return self._handle_help()
        if command == "display":
            return self._handle_display(profile)
        if command == "buy":
            return self._handle_buy(config, profile, version_token, args)
        if command == "sell":
            return self._handle_sell(config, profile, version_token, args)
        if command == "watch":
            return self._handle_watch(config, profile, version_token, args)
        if command == "remove":
            return self._handle_remove(config, profile, version_token, args)
        if command == "eval":
            return self._handle_eval(
                profile,
                args,
                preloaded_catalog_entries=(
                    prepared_context.catalog_entries if prepared_context is not None else None
                ),
            )
        if command == "suggest":
            return self._handle_suggest(
                profile,
                args,
                preloaded_catalog_entries=(
                    prepared_context.catalog_entries if prepared_context is not None else None
                ),
            )
        if command == "advise":
            return self._handle_advise(
                profile,
                args,
                preloaded_catalog_entries=(
                    prepared_context.catalog_entries if prepared_context is not None else None
                ),
            )
        if command == "alerts":
            return self._handle_alerts(config, profile, version_token, args)
        return "Commande inconnue. Envoyez help pour afficher les commandes disponibles."

    def _handle_help(self) -> str:
        return "\n".join(
            [
                "Commandes disponibles :",
                "• display — Afficher les positions du portefeuille (sans appel marché)",
                "• buy <SYMBOL> <QTY> — Enregistrer un achat d'actions (ex. buy NVDA 3)",
                "• sell <SYMBOL> <QTY> — Enregistrer une vente d'actions (ex. sell NVDA 2)",
                "• watch <SYMBOL> — Ajouter une action à la watchlist (ex. watch NVDA)",
                "• remove <SYMBOL> — Retirer une action de la watchlist (ex. remove NVDA)",
                "• eval [SYMBOL] — Évaluer le portefeuille ou une action précise (ex. eval NVDA)",
                "• suggest — Proposer 3 nouvelles actions pour diversifier le portefeuille",
                "• advise [MONTANT] — Analyser le portefeuille et proposer des actions d'amélioration (ex. advise 2000)",
                "• alerts [on|off] — Afficher ou activer/désactiver les alertes passives (ex. alerts off)",
                "• help — Afficher cette aide",
            ]
        )

    def _handle_display(self, profile: PortfolioProfile) -> str:
        return format_portfolio_snapshot(profile)

    def _build_portfolio_advice_context(
        self,
        profile: PortfolioProfile,
        *,
        preloaded_catalog_entries: Mapping[str, CatalogEntry | None] | None = None,
        include_analysis: bool = False,
        command_label: str,
    ) -> tuple[list[SuggestPositionContext], list[SuggestPositionContext], dict[str, StockData]]:
        """Construit les contextes anonymisés (détenu et watchlist) sans données absolues."""
        held_positions = [
            pos for pos in profile.snapshot.positions if pos.shares >= ZERO_SHARES_EPSILON
        ]
        watchlist_positions = [
            pos for pos in profile.snapshot.positions if pos.shares < ZERO_SHARES_EPSILON
        ]

        catalog_entries: dict[str, CatalogEntry | None] = {}
        cached_stocks: dict[str, StockData] = {}
        for pos in profile.snapshot.positions:
            symbol = pos.symbol.strip().upper()
            if preloaded_catalog_entries is not None and symbol in preloaded_catalog_entries:
                entry = preloaded_catalog_entries[symbol]
            else:
                entry = self._get_catalog_entry_safe(symbol)
            catalog_entries[symbol] = entry
            if entry is not None:
                cached_stocks[symbol] = entry.stock

        weights_by_symbol: dict[str, float] = {}
        if held_positions:
            valuation_provider: MarketDataProvider | None
            if self._catalog_store is not None:
                valuation_provider = _CatalogBackedMarketDataProvider(
                    cached_stocks,
                    catalog_store=self._catalog_store,
                    fallback=self._market_data,
                    clock=self._clock,
                    catalog_max_age=self._catalog_max_age,
                )
            else:
                valuation_provider = self._market_data

            if valuation_provider is not None:
                held_profile = profile.model_copy(
                    update={
                        "snapshot": profile.snapshot.model_copy(
                            update={"positions": held_positions}
                        )
                    }
                )
                try:
                    valuation = valuate_portfolio(held_profile, valuation_provider)
                except Exception as exc:
                    # Dégradation gracieuse : l'absence de cours ne doit pas bloquer la commande.
                    logger.warning(
                        "Valorisation impossible pour %s (%s), dégradation vers weight_pct=None : %s",
                        command_label,
                        profile.id,
                        exc,
                    )
                else:
                    weights_by_symbol = {
                        line.symbol.strip().upper(): line.weight_pct for line in valuation.lines
                    }

        def _build_context(
            position: PortfolioPosition,
            *,
            weight_pct: float | None,
        ) -> SuggestPositionContext:
            symbol = position.symbol.strip().upper()
            entry = catalog_entries.get(symbol)
            stock = entry.stock if entry is not None else cached_stocks.get(symbol)
            return SuggestPositionContext(
                symbol=symbol,
                weight_pct=weight_pct,
                sector=stock.sector if stock is not None else None,
                country=stock.country if stock is not None else None,
                currency=stock.currency if stock is not None else None,
                score=entry.evaluation.score if entry is not None else None,
                verdict=(
                    entry.evaluation.verdict if (include_analysis and entry is not None) else None
                ),
                summary=(
                    entry.evaluation.summary if (include_analysis and entry is not None) else None
                ),
            )

        held_contexts = [
            _build_context(pos, weight_pct=weights_by_symbol.get(pos.symbol.strip().upper()))
            for pos in held_positions
        ]
        watchlist_contexts = [
            _build_context(pos, weight_pct=None) for pos in watchlist_positions
        ]
        return held_contexts, watchlist_contexts, cached_stocks

    def _resolve_advice_prices(
        self,
        advice: PortfolioAdvice,
        cached_stocks: Mapping[str, StockData],
        *,
        target_currency: str = "EUR",
    ) -> dict[str, float]:
        """Résout de façon best-effort les cours actuels convertis dans la devise du budget."""
        if advice.budget_amount is None:
            return {}

        normalized_target = target_currency.strip().upper() or "EUR"
        prices_by_symbol: dict[str, float] = {}
        fx_cache: dict[tuple[str, str], float] = {}
        failed_fx_pairs: set[tuple[str, str]] = set()

        for item in advice.recommendations:
            if item.action not in ADVISE_BUY_ACTIONS or item.allocation_pct is None:
                continue
            symbol = item.symbol
            stock = cached_stocks.get(symbol)
            if stock is None:
                entry = self._get_catalog_entry_safe(symbol)
                if entry is not None:
                    stock = entry.stock
            if stock is None and self._market_data is not None:
                try:
                    stock = self._market_data.get(symbol)
                except (MarketDataError, StockNotFoundError) as exc:
                    logger.debug(
                        "Cours indisponible pour estimation advise (%s) : %s",
                        symbol,
                        exc,
                    )
                    stock = None
                except Exception as exc:
                    logger.warning(
                        "Erreur inattendue lors de la récupération du cours advise (%s) : %s",
                        symbol,
                        exc,
                    )
                    stock = None
            if (
                stock is None
                or stock.price is None
                or not math.isfinite(stock.price)
                or stock.price <= 0
            ):
                continue

            effective_price, src_currency = _normalize_price_and_currency(
                stock.price,
                stock.currency,
            )
            if src_currency is not None and src_currency != normalized_target:
                if self._market_data is None:
                    continue
                pair = (src_currency, normalized_target)
                if pair in failed_fx_pairs:
                    continue
                try:
                    fx_rate = _resolve_fx_rate(
                        src_currency,
                        normalized_target,
                        provider=self._market_data,
                        force_refresh=False,
                        normalized_fx_rates={},
                        fx_cache=fx_cache,
                    )
                except PortfolioMathError as exc:
                    failed_fx_pairs.add(pair)
                    logger.debug(
                        "Taux FX indisponible pour estimation advise (%s -> %s) : %s",
                        src_currency,
                        normalized_target,
                        exc,
                    )
                    continue
                effective_price *= fx_rate

            if math.isfinite(effective_price) and effective_price > 0:
                prices_by_symbol[symbol] = effective_price
        return prices_by_symbol

    def _handle_suggest(
        self,
        profile: PortfolioProfile,
        args: list[str],
        *,
        preloaded_catalog_entries: Mapping[str, CatalogEntry | None] | None = None,
    ) -> str:
        if args:
            return "Syntaxe attendue : suggest"
        if self._suggester is None:
            return (
                "Suggestions indisponibles : fournisseur Gemini non configuré "
                "(vérifiez GEMINI_API_KEY)."
            )

        suggester = self._suggester
        rate_key = profile.telegram_chat_id or profile.id

        def _execute() -> str:
            held_contexts, watchlist_contexts, _ = self._build_portfolio_advice_context(
                profile,
                preloaded_catalog_entries=preloaded_catalog_entries,
                include_analysis=False,
                command_label="suggest",
            )

            try:
                suggestions = suggester.suggest_diversification(
                    held_positions=held_contexts,
                    watchlist_positions=watchlist_contexts,
                    strategy=profile.strategy,
                    max_position_pct=profile.max_position_pct,
                )
            except Exception as exc:
                logger.warning("Échec des suggestions de diversification : %s", exc)
                if is_gemini_auth_error(exc):
                    return (
                        "Suggestions indisponibles : clé API Gemini invalide ou non autorisée "
                        "(vérifiez GEMINI_API_KEY)."
                    )
                return (
                    "❌ Impossible de générer des suggestions : "
                    f"{format_safe_symbol_error(exc)}."
                )

            return format_diversification_suggestions(profile, suggestions)

        return self._run_with_ai_rate_limit(rate_key, _execute)

    def _handle_advise(
        self,
        profile: PortfolioProfile,
        args: list[str],
        *,
        preloaded_catalog_entries: Mapping[str, CatalogEntry | None] | None = None,
    ) -> str:
        """Exécute la commande advise [MONTANT] et formate le conseil global."""
        is_valid_args, budget_amount = _parse_advise_budget(args)
        if not is_valid_args:
            return "Syntaxe attendue : advise [MONTANT]"
        if self._advisor is None:
            return (
                "Conseils indisponibles : fournisseur Gemini non configuré "
                "(vérifiez GEMINI_API_KEY)."
            )

        advisor = self._advisor
        rate_key = profile.telegram_chat_id or profile.id

        def _execute() -> str:
            held_contexts, watchlist_contexts, cached_stocks = self._build_portfolio_advice_context(
                profile,
                preloaded_catalog_entries=preloaded_catalog_entries,
                include_analysis=True,
                command_label="advise",
            )

            try:
                advice = advisor.advise_portfolio(
                    held_positions=held_contexts,
                    watchlist_positions=watchlist_contexts,
                    strategy=profile.strategy,
                    max_position_pct=profile.max_position_pct,
                    budget_amount=budget_amount,
                )
            except Exception as exc:
                logger.warning("Échec du conseil global de portefeuille : %s", exc)
                if is_gemini_auth_error(exc):
                    return (
                        "Conseils indisponibles : clé API Gemini invalide ou non autorisée "
                        "(vérifiez GEMINI_API_KEY)."
                    )
                return (
                    "❌ Impossible de générer des conseils : "
                    f"{format_safe_symbol_error(exc)}."
                )

            budget_currency = _resolve_budget_currency(profile)
            prices_by_symbol = self._resolve_advice_prices(
                advice,
                cached_stocks,
                target_currency=budget_currency,
            )
            return format_portfolio_advice(
                profile,
                advice,
                prices_by_symbol=prices_by_symbol,
            )

        return self._run_with_ai_rate_limit(rate_key, _execute)

    def _handle_eval(
        self,
        profile: PortfolioProfile,
        args: list[str],
        *,
        preloaded_catalog_entries: Mapping[str, CatalogEntry | None] | None = None,
    ) -> str:
        if self._catalog_store is None:
            return self._handle_direct_eval(profile, args)
        return self._handle_catalog_eval(
            profile,
            args,
            preloaded_catalog_entries=preloaded_catalog_entries,
        )

    def _handle_catalog_eval(
        self,
        profile: PortfolioProfile,
        args: list[str],
        *,
        preloaded_catalog_entries: Mapping[str, CatalogEntry | None] | None = None,
    ) -> str:
        assert self._catalog_store is not None
        if len(args) > 1:
            return "Syntaxe attendue : eval [SYMBOL] (ex. eval ou eval NVDA)"

        explicit_symbol: str | None = None
        if len(args) == 1:
            explicit_symbol = _parse_symbol(args[0])
            if explicit_symbol is None:
                return INVALID_SYMBOL_MESSAGE

        target_symbols = collect_profile_symbols(profile, explicit_symbol=explicit_symbol)
        if not target_symbols:
            return "Aucun symbole à évaluer : ajoutez des positions à votre profil."

        catalog_entries: dict[str, CatalogEntry | None] = {
            symbol: (
                preloaded_catalog_entries[symbol]
                if preloaded_catalog_entries is not None and symbol in preloaded_catalog_entries
                else self._get_catalog_entry_safe(symbol)
            )
            for symbol in target_symbols
        }
        has_cache_miss = any(entry is None for entry in catalog_entries.values())
        if has_cache_miss:
            if self._market_data is None:
                return "Évaluation indisponible : fournisseur de données marché non configuré."
            if self._evaluator is None:
                return (
                    "Évaluation indisponible : évaluateur Gemini non configuré "
                    "(vérifiez GEMINI_API_KEY)."
                )

        catalog_store = self._catalog_store

        def _execute() -> str:
            cached_stocks: dict[str, StockData] = {}
            errors: list[tuple[str, str]] = []
            failed_symbols: set[str] = set()
            position_exceptions: list[Exception] = []

            # Pré-résout les cours des positions du profil afin qu'un titre en échec
            # n'empêche pas la valorisation et l'évaluation des autres positions.
            for symbol in collect_profile_symbols(profile):
                entry = (
                    catalog_entries[symbol]
                    if symbol in catalog_entries
                    else self._get_catalog_entry_safe(symbol)
                )
                try:
                    if entry is not None:
                        stock = entry.stock
                    else:
                        if self._market_data is None:
                            raise MarketDataError(
                                f"Données marché indisponibles pour {symbol} "
                                "(fournisseur non configuré)."
                            )
                        stock = self._market_data.get(symbol)
                    _validate_stock_price(symbol, stock)
                except Exception as exc:
                    logger.warning("Données marché indisponibles pour %s : %s", symbol, exc)
                    failed_symbols.add(symbol)
                    position_exceptions.append(exc)
                    errors.append((symbol, format_safe_symbol_error(exc)))
                    continue
                cached_stocks[symbol] = stock

            valid_positions = [
                position
                for position in profile.snapshot.positions
                if position.symbol.strip().upper() in cached_stocks
            ]

            valuation_provider = _CatalogBackedMarketDataProvider(
                cached_stocks,
                catalog_store=catalog_store,
                fallback=self._market_data,
                clock=self._clock,
                catalog_max_age=self._catalog_max_age,
            )

            try:
                if profile.snapshot.positions and not valid_positions:
                    if len(position_exceptions) == 1 and isinstance(
                        position_exceptions[0], (PortfolioMathError, MarketDataError)
                    ):
                        raise position_exceptions[0]
                    raise PortfolioMathError("Aucun titre du profil n'a pu être valorisé.")

                valuation_profile = (
                    profile
                    if len(valid_positions) == len(profile.snapshot.positions)
                    else profile.model_copy(
                        update={
                            "snapshot": profile.snapshot.model_copy(
                                update={"positions": valid_positions}
                            )
                        }
                    )
                )
                valuation = valuate_portfolio(valuation_profile, valuation_provider)
            except (PortfolioMathError, MarketDataError) as exc:
                logger.warning("Échec de valorisation du portefeuille %s : %s", profile.id, exc)
                return _format_valuation_error(profile, exc)
            except Exception as exc:
                logger.error(
                    "Erreur inattendue lors de la valorisation du portefeuille %s : %s",
                    profile.id,
                    exc,
                )
                return "Impossible de valoriser le portefeuille pour le moment. Réessayez plus tard."

            evaluations: list[StockEvaluation] = []
            fatal_error: str | None = None

            for symbol in target_symbols:
                if symbol in failed_symbols:
                    continue

                entry = catalog_entries.get(symbol)
                if entry is not None:
                    evaluations.append(entry.evaluation)
                    continue

                assert self._market_data is not None
                assert self._evaluator is not None
                try:
                    cached_stock = cached_stocks.get(symbol)
                    if cached_stock is None:
                        cached_stock = self._market_data.get(symbol)
                        _validate_stock_price(symbol, cached_stock)
                        cached_stocks[symbol] = cached_stock
                    # Évaluation intrinsèque (sans portfolio_context) pour mutualiser l'entrée dans le catalogue.
                    evaluation = self._evaluator.evaluate(cached_stock)
                except Exception as exc:
                    logger.warning("Échec de l'évaluation pour %s : %s", symbol, exc)
                    if is_gemini_auth_error(exc):
                        fatal_error = (
                            "Évaluation interrompue : clé API Gemini invalide ou non autorisée "
                            "(vérifie GEMINI_API_KEY)."
                        )
                        break
                    errors.append((symbol, format_safe_symbol_error(exc)))
                    continue

                new_entry = CatalogEntry(
                    symbol=symbol,
                    stock=cached_stock,
                    evaluation=evaluation,
                    updated_at=self._clock(),
                )
                try:
                    catalog_store.save_entry(new_entry)
                except Exception as exc:
                    logger.warning(
                        "Impossible d'enregistrer %s dans le catalogue : %s", symbol, exc
                    )

                evaluations.append(evaluation)

            return format_portfolio_report(
                profile,
                valuation,
                evaluations,
                errors=errors,
                fatal_error=fatal_error,
                detailed=explicit_symbol is not None,
            )

        if has_cache_miss:
            rate_key = profile.telegram_chat_id or profile.id
            return self._run_with_ai_rate_limit(rate_key, _execute)
        return _execute()

    def _handle_direct_eval(
        self,
        profile: PortfolioProfile,
        args: list[str],
    ) -> str:
        if len(args) > 1:
            return "Syntaxe attendue : eval [SYMBOL] (ex. eval ou eval NVDA)"

        explicit_symbol: str | None = None
        if len(args) == 1:
            explicit_symbol = _parse_symbol(args[0])
            if explicit_symbol is None:
                return INVALID_SYMBOL_MESSAGE

        if self._market_data is None:
            return "Évaluation indisponible : fournisseur de données marché non configuré."
        if self._evaluator is None:
            return (
                "Évaluation indisponible : évaluateur Gemini non configuré "
                "(vérifiez GEMINI_API_KEY)."
            )

        target_symbols = collect_profile_symbols(profile, explicit_symbol=explicit_symbol)

        if not target_symbols:
            return "Aucun symbole à évaluer : ajoutez des positions à votre profil."

        market_data = self._market_data
        evaluator = self._evaluator
        rate_key = profile.telegram_chat_id or profile.id

        def _execute() -> str:
            try:
                valuation = valuate_portfolio(profile, market_data)
            except (PortfolioMathError, MarketDataError) as exc:
                logger.warning("Échec de valorisation du portefeuille %s : %s", profile.id, exc)
                return _format_valuation_error(profile, exc)
            except Exception as exc:
                logger.error(
                    "Erreur inattendue lors de la valorisation du portefeuille %s : %s",
                    profile.id,
                    exc,
                )
                return "Impossible de valoriser le portefeuille pour le moment. Réessayez plus tard."

            evaluations: list[StockEvaluation] = []
            errors: list[tuple[str, str]] = []
            fatal_error: str | None = None

            for symbol in target_symbols:
                try:
                    stock = market_data.get(symbol)
                    context = build_portfolio_context(profile, valuation, symbol)
                    evaluation = evaluate_stock_with_context(evaluator, stock, context)
                except Exception as exc:
                    logger.warning("Échec de l'évaluation pour %s : %s", symbol, exc)
                    if is_gemini_auth_error(exc):
                        # Interrompt immédiatement pour éviter N appels inutiles avec une clé API invalide.
                        fatal_error = (
                            "Évaluation interrompue : clé API Gemini invalide ou non autorisée "
                            "(vérifie GEMINI_API_KEY)."
                        )
                        break
                    errors.append((symbol, format_safe_symbol_error(exc)))
                else:
                    evaluations.append(evaluation)

            return format_portfolio_report(
                profile,
                valuation,
                evaluations,
                errors=errors,
                fatal_error=fatal_error,
                detailed=explicit_symbol is not None,
            )

        return self._run_with_ai_rate_limit(rate_key, _execute)

    def _mutate_profile(
        self,
        config: PreferencesConfig,
        profile: PortfolioProfile,
        version_token: str | int | None,
        mutate: Callable[[PortfolioProfile], tuple[PortfolioProfile | None, str]],
        *,
        action_label: str,
        error_message: str,
    ) -> str:
        """Applique une mutation métier sur un profil avec retry sur conflit optimiste GCS."""
        chat_id = profile.telegram_chat_id
        current_config = config
        current_profile: PortfolioProfile | None = profile
        current_token = version_token

        for attempt in range(self._max_save_retries + 1):
            if current_profile is None:
                return "Accès non autorisé."

            updated_profile, response_message = mutate(current_profile)
            if updated_profile is None:
                return response_message

            updated_config = _replace_profile(current_config, updated_profile)
            try:
                self._store.save_preferences(updated_config, version_token=current_token)
            except GcsPreconditionError as exc:
                if attempt >= self._max_save_retries:
                    logger.error(
                        "Conflit de version GCS persistant après %s (%d tentative(s) épuisée(s)) : %s",
                        action_label,
                        self._max_save_retries + 1,
                        exc,
                    )
                    return error_message
                logger.warning(
                    "Conflit de version GCS après %s (tentative %d/%d), rechargement : %s",
                    action_label,
                    attempt + 1,
                    self._max_save_retries + 1,
                    exc,
                )
                try:
                    current_config, current_token = self._store.load_preferences()
                except Exception as load_exc:
                    logger.error(
                        "Erreur lors du rechargement des préférences après conflit %s : %s",
                        action_label,
                        load_exc,
                    )
                    return error_message
                current_profile = next(
                    (item for item in current_config.profiles if item.telegram_chat_id == chat_id),
                    None,
                )
                continue
            except Exception as exc:
                logger.error("Erreur lors de la sauvegarde après %s : %s", action_label, exc)
                return error_message

            return response_message

        return error_message

    def _mutate_profile_positions(
        self,
        config: PreferencesConfig,
        profile: PortfolioProfile,
        version_token: str | int | None,
        mutate: Callable[[PortfolioProfile], tuple[list[PortfolioPosition] | None, str]],
        *,
        action_label: str,
        error_message: str,
    ) -> str:
        """Applique une mutation métier sur les positions avec retry sur conflit optimiste GCS."""

        def _mutate_snapshot(
            current_profile: PortfolioProfile,
        ) -> tuple[PortfolioProfile | None, str]:
            new_positions, response_message = mutate(current_profile)
            if new_positions is None:
                return None, response_message
            updated_snapshot = PortfolioSnapshot(
                updated_at=self._clock(),
                positions=new_positions,
                cash=current_profile.snapshot.cash,
            )
            return current_profile.model_copy(update={"snapshot": updated_snapshot}), response_message

        return self._mutate_profile(
            config,
            profile,
            version_token,
            _mutate_snapshot,
            action_label=action_label,
            error_message=error_message,
        )

    def _handle_alerts(
        self,
        config: PreferencesConfig,
        profile: PortfolioProfile,
        version_token: str | int | None,
        args: list[str],
    ) -> str:
        if not args:
            settings = profile.alerts
            status_label = "✅ Activées" if settings.enabled else "⏸️ Désactivées"
            overweight_label = "oui" if settings.notify_overweight else "non"
            return "\n".join(
                [
                    f"🔔 Alertes passives — {profile.name}",
                    f"• État : {status_label}",
                    f"• Variation de note : ±{settings.score_delta_threshold} pts",
                    f"• Variation de cours : ±{settings.price_change_pct_threshold:.1f}%",
                    f"• Proximité plus haut/bas 52 sem. : ±{settings.near_52w_margin_pct:.1f}%",
                    f"• Cooldown anti-spam : {settings.cooldown_hours}h",
                    f"• Alerte surpondération : {overweight_label}",
                    "",
                    "Utilisez alerts on ou alerts off pour activer ou désactiver.",
                ]
            )

        if len(args) != 1 or args[0].lower() not in {"on", "off"}:
            return "Syntaxe attendue : alerts [on|off]"

        target_enabled = args[0].lower() == "on"

        def _apply_toggle(
            current_profile: PortfolioProfile,
        ) -> tuple[PortfolioProfile | None, str]:
            if current_profile.alerts.enabled == target_enabled:
                state_text = "déjà activées" if target_enabled else "déjà désactivées"
                return None, f"ℹ️ Les alertes passives sont {state_text}."
            updated_alerts = current_profile.alerts.model_copy(update={"enabled": target_enabled})
            updated_profile = current_profile.model_copy(update={"alerts": updated_alerts})
            confirmation = (
                "🔔 Alertes passives activées."
                if target_enabled
                else "🔕 Alertes passives désactivées."
            )
            return updated_profile, confirmation

        return self._mutate_profile(
            config,
            profile,
            version_token,
            _apply_toggle,
            action_label="alerts",
            error_message="Impossible d'enregistrer le réglage des alertes pour le moment. Réessayez.",
        )

    def _handle_buy(
        self,
        config: PreferencesConfig,
        profile: PortfolioProfile,
        version_token: str | int | None,
        args: list[str],
    ) -> str:
        if len(args) != 2:
            return "Syntaxe attendue : buy <SYMBOL> <QTY> (ex. buy NVDA 3)"

        symbol = _parse_symbol(args[0])
        if symbol is None:
            return INVALID_SYMBOL_MESSAGE

        quantity = _parse_positive_quantity(args[1])
        if quantity is None:
            return "Quantité invalide : indiquez un nombre fini strictement positif (ex. buy NVDA 1.5)."

        def _apply_buy(
            current_profile: PortfolioProfile,
        ) -> tuple[list[PortfolioPosition] | None, str]:
            new_positions: list[PortfolioPosition] = []
            updated_existing = False
            new_total = quantity
            for position in current_profile.snapshot.positions:
                if position.symbol == symbol:
                    new_total = position.shares + quantity
                    new_positions.append(
                        PortfolioPosition(
                            symbol=position.symbol,
                            shares=new_total,
                            avg_cost=position.avg_cost,
                        )
                    )
                    updated_existing = True
                else:
                    new_positions.append(position)

            if not updated_existing:
                new_positions.append(PortfolioPosition(symbol=symbol, shares=quantity))

            return (
                new_positions,
                f"✅ Achat enregistré : +{_format_quantity(quantity)} {symbol} "
                f"(nouveau total : {_format_quantity(new_total)} actions)",
            )

        return self._mutate_profile_positions(
            config,
            profile,
            version_token,
            _apply_buy,
            action_label="buy",
            error_message="Impossible d'enregistrer l'achat pour le moment. Réessayez.",
        )

    def _handle_sell(
        self,
        config: PreferencesConfig,
        profile: PortfolioProfile,
        version_token: str | int | None,
        args: list[str],
    ) -> str:
        if len(args) != 2:
            return "Syntaxe attendue : sell <SYMBOL> <QTY> (ex. sell NVDA 2)"

        symbol = _parse_symbol(args[0])
        if symbol is None:
            return INVALID_SYMBOL_MESSAGE

        quantity = _parse_positive_quantity(args[1])
        if quantity is None:
            return "Quantité invalide : indiquez un nombre fini strictement positif (ex. sell NVDA 1.5)."

        def _apply_sell(
            current_profile: PortfolioProfile,
        ) -> tuple[list[PortfolioPosition] | None, str]:
            existing = next(
                (
                    position
                    for position in current_profile.snapshot.positions
                    if position.symbol == symbol
                ),
                None,
            )
            if existing is None:
                return None, f"Impossible de vendre {symbol} : position absente du portefeuille."

            if existing.shares < ZERO_SHARES_EPSILON:
                return (
                    None,
                    f"Impossible de vendre {symbol} : aucune action détenue (en watchlist). "
                    f"Utilisez remove {symbol} pour le retirer.",
                )

            if quantity > existing.shares:
                return (
                    None,
                    f"Quantité insuffisante pour {symbol} : vous détenez "
                    f"{_format_quantity(existing.shares)} actions.",
                )

            remaining = existing.shares - quantity
            sold_out = remaining < ZERO_SHARES_EPSILON
            new_positions: list[PortfolioPosition] = []
            for position in current_profile.snapshot.positions:
                if position.symbol == symbol:
                    if not sold_out:
                        new_positions.append(
                            PortfolioPosition(
                                symbol=position.symbol,
                                shares=remaining,
                                avg_cost=position.avg_cost,
                            )
                        )
                    else:
                        # Conserve le titre en watchlist après vente totale en réinitialisant le PRU.
                        new_positions.append(
                            PortfolioPosition(
                                symbol=position.symbol,
                                shares=0.0,
                                avg_cost=None,
                            )
                        )
                else:
                    new_positions.append(position)

            if sold_out:
                return (
                    new_positions,
                    f"✅ Vente enregistrée : -{_format_quantity(quantity)} {symbol} "
                    f"(position soldée, conservée en watchlist — remove {symbol} pour la retirer).",
                )

            return (
                new_positions,
                f"✅ Vente enregistrée : -{_format_quantity(quantity)} {symbol} "
                f"(restant : {_format_quantity(remaining)} actions)",
            )

        return self._mutate_profile_positions(
            config,
            profile,
            version_token,
            _apply_sell,
            action_label="sell",
            error_message="Impossible d'enregistrer la vente pour le moment. Réessayez.",
        )

    def _handle_watch(
        self,
        config: PreferencesConfig,
        profile: PortfolioProfile,
        version_token: str | int | None,
        args: list[str],
    ) -> str:
        if len(args) != 1:
            return "Syntaxe attendue : watch <SYMBOL> (ex. watch NVDA)"

        symbol = _parse_symbol(args[0])
        if symbol is None:
            return INVALID_SYMBOL_MESSAGE

        def _apply_watch(
            current_profile: PortfolioProfile,
        ) -> tuple[list[PortfolioPosition] | None, str]:
            existing = next(
                (
                    position
                    for position in current_profile.snapshot.positions
                    if position.symbol == symbol
                ),
                None,
            )
            if existing is not None:
                if existing.shares < ZERO_SHARES_EPSILON:
                    return None, f"ℹ️ {symbol} est déjà dans votre watchlist."
                return (
                    None,
                    f"ℹ️ {symbol} est déjà en portefeuille ({_format_quantity(existing.shares)} actions) "
                    "et suivi automatiquement.",
                )

            new_positions = [
                *current_profile.snapshot.positions,
                PortfolioPosition(symbol=symbol, shares=0.0),
            ]
            return new_positions, f"👀 {symbol} ajouté à la watchlist."

        return self._mutate_profile_positions(
            config,
            profile,
            version_token,
            _apply_watch,
            action_label="watch",
            error_message="Impossible d'enregistrer l'ajout à la watchlist pour le moment. Réessayez.",
        )

    def _handle_remove(
        self,
        config: PreferencesConfig,
        profile: PortfolioProfile,
        version_token: str | int | None,
        args: list[str],
    ) -> str:
        if len(args) != 1:
            return "Syntaxe attendue : remove <SYMBOL> (ex. remove NVDA)"

        symbol = _parse_symbol(args[0])
        if symbol is None:
            return INVALID_SYMBOL_MESSAGE

        def _apply_remove(
            current_profile: PortfolioProfile,
        ) -> tuple[list[PortfolioPosition] | None, str]:
            existing = next(
                (
                    position
                    for position in current_profile.snapshot.positions
                    if position.symbol == symbol
                ),
                None,
            )
            if existing is None:
                return (
                    None,
                    f"Impossible de retirer {symbol} : absent du portefeuille et de la watchlist.",
                )

            if existing.shares >= ZERO_SHARES_EPSILON:
                qty = _format_quantity(existing.shares)
                return (
                    None,
                    f"Impossible de retirer {symbol} : vous détenez encore {qty} actions. "
                    f"Vendez d'abord avec : sell {symbol} {qty}",
                )

            new_positions = [
                position
                for position in current_profile.snapshot.positions
                if position.symbol != symbol
            ]
            return new_positions, f"🗑️ {symbol} retiré de la watchlist."

        return self._mutate_profile_positions(
            config,
            profile,
            version_token,
            _apply_remove,
            action_label="remove",
            error_message="Impossible de retirer le titre de la watchlist pour le moment. Réessayez.",
        )


class TelegramClient:
    """Client HTTP sécurisé pour l'API Bot Telegram (sendMessage, getUpdates)."""

    def __init__(
        self,
        *,
        token: str | None = None,
        env_path: Path | None = None,
        base_url: str = TELEGRAM_API_BASE_URL,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
        http_client: TelegramHttpClient | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        cleaned_base_url = base_url.strip().rstrip("/")
        if not cleaned_base_url:
            raise TelegramError("base_url ne peut pas être vide.")
        if isinstance(timeout, bool) or timeout <= 0:
            raise TelegramError("timeout doit être un entier strictement positif.")
        if isinstance(max_retries, bool) or max_retries < 0:
            raise TelegramError("max_retries doit être un entier supérieur ou égal à 0.")
        if (
            isinstance(backoff_seconds, bool)
            or not math.isfinite(backoff_seconds)
            or backoff_seconds < 0
        ):
            raise TelegramError("backoff_seconds doit être un nombre fini supérieur ou égal à 0.")

        self._token = resolve_telegram_bot_token(token=token, env_path=env_path)
        self._base_url = cleaned_base_url
        self._timeout = timeout
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._http_client = http_client
        self._sleep = sleep
        self._logger = _RedactingLogger(logger, self._token)

    def _build_url(self, method: str) -> str:
        return f"{self._base_url}/bot{self._token}/{method}"

    def _call_api(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: int | None = None,
    ) -> Any:
        url = self._build_url(method)
        effective_timeout = timeout if timeout is not None else self._timeout

        try:
            if self._http_client is not None:
                response = self._http_client(url, payload, effective_timeout)
            else:
                response = request_json(
                    url,
                    payload=payload,
                    timeout=effective_timeout,
                    error_cls=TelegramError,
                    max_retries=self._max_retries,
                    backoff_seconds=self._backoff_seconds,
                    sleep=self._sleep,
                    logger_instance=self._logger,
                )
        except Exception as exc:
            # Le token fait partie de l'URL Telegram : on le masque systématiquement et on coupe la chaîne.
            sanitized = sanitize_error_message(str(exc), self._token)
            if _exception_contains_token(exc, self._token):
                raise TelegramError(sanitized) from None
            if isinstance(exc, TelegramError):
                raise TelegramError(sanitized) from exc.__cause__
            raise TelegramError(sanitized) from exc

        if not isinstance(response, dict):
            raise TelegramError(
                f"Réponse API Telegram invalide pour {method} : {type(response).__name__}."
            )
        if response.get("ok") is not True:
            raw_desc = response.get("description")
            desc = (
                sanitize_error_message(str(raw_desc), self._token)
                if raw_desc is not None
                else "réponse non valide"
            )
            raise TelegramError(f"Erreur API Telegram ({method}) : {desc}.")

        return response.get("result")

    def send_chat_action(self, chat_id: str, action: str = "typing") -> bool:
        """Envoie un indicateur d'activité Telegram (ex. 'typing') au chat."""
        cleaned_chat_id = str(chat_id).strip()
        if not cleaned_chat_id:
            raise TelegramError("chat_id ne peut pas être vide.")
        cleaned_action = action.strip()
        if not cleaned_action:
            raise TelegramError("action ne peut pas être vide.")
        result = self._call_api(
            "sendChatAction",
            {"chat_id": cleaned_chat_id, "action": cleaned_action},
        )
        return bool(result)

    def send_message(self, chat_id: str, text: str) -> list[dict[str, Any]]:
        """Envoie un message texte à un chat Telegram en le découpant si nécessaire (<= 4096 chars)."""
        cleaned_chat_id = str(chat_id).strip()
        if not cleaned_chat_id:
            raise TelegramError("chat_id ne peut pas être vide.")

        chunks = split_telegram_message(text)
        responses: list[dict[str, Any]] = []
        for chunk in chunks:
            result = self._call_api(
                "sendMessage",
                {"chat_id": cleaned_chat_id, "text": chunk},
            )
            if isinstance(result, dict):
                responses.append(result)
            else:
                responses.append({"result": result})
        return responses

    def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = DEFAULT_POLLING_TIMEOUT_SECONDS,
    ) -> list[dict[str, Any]]:
        """Récupère les nouveaux updates Telegram via long-polling (getUpdates)."""
        if isinstance(timeout, bool) or timeout < 0:
            raise TelegramError("timeout doit être un entier supérieur ou égal à 0.")
        if offset is not None and (isinstance(offset, bool) or not isinstance(offset, int)):
            raise TelegramError("offset doit être un entier ou None.")

        payload: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset

        # Laisse une marge réseau au-dessus du timeout de long-polling côté serveur Telegram.
        http_timeout = max(self._timeout, timeout + 10)
        result = self._call_api("getUpdates", payload, timeout=http_timeout)
        if not isinstance(result, list):
            raise TelegramError(
                f"Format de résultat getUpdates inattendu : {type(result).__name__}."
            )
        return [item for item in result if isinstance(item, dict)]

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
        """Formate et envoie le bilan portefeuille + analyses Gemini sur Telegram."""
        report = format_portfolio_report(
            profile,
            valuation,
            evaluations,
            errors=errors,
            fatal_error=fatal_error,
        )
        return self.send_message(chat_id, report)
