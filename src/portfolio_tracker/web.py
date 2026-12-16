"""Service web FastAPI pour Cloud Run (webhook Telegram et job mensuel Cloud Scheduler)."""

from __future__ import annotations

import hmac
import inspect
import json
import logging
import math
import os
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, TextIO, cast

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from portfolio_tracker._evaluation import (
    collect_profile_symbols,
    format_safe_symbol_error,
    is_gemini_auth_error,
)
from portfolio_tracker.alerts import (
    create_alert_state_store,
    evaluate_profile_alerts,
    filter_alerts_by_cooldown,
    format_alerts_messages,
)
from portfolio_tracker.contracts import (
    AlertStateStore,
    CatalogEntry,
    MarketDataProvider,
    PortfolioProfile,
    PortfolioStore,
    PortfolioValuation,
    StockAdvisor,
    StockCatalogStore,
    StockData,
    StockEvaluation,
    StockEvaluator,
    StockSuggester,
)
from portfolio_tracker.evaluator import EvaluationError, GeminiStockEvaluator
from portfolio_tracker.gcs_catalog import (
    _to_utc,
    create_catalog_store,
    is_catalog_entry_fresh,
    resolve_catalog_max_age,
)
from portfolio_tracker.gcs_store import create_portfolio_store
from portfolio_tracker.market_data import (
    MarketDataError,
    StockNotFoundError,
    YFinanceMarketDataProvider,
)
from portfolio_tracker.portfolio_math import PortfolioMathError, valuate_portfolio
from portfolio_tracker.telegram_bot import (
    TelegramClient,
    TelegramCommandHandler,
    extract_chat_id,
)

logger = logging.getLogger(__name__)

TELEGRAM_WEBHOOK_SECRET_ENV_VAR = "TELEGRAM_WEBHOOK_SECRET"
TELEGRAM_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
MONTHLY_JOB_SECRET_ENV_VAR = "MONTHLY_JOB_SECRET"
MONTHLY_JOB_SECRET_HEADER = "X-Job-Secret"
MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR = "MONTHLY_JOB_OIDC_AUDIENCE"
CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR = "CATALOG_REFRESH_OIDC_AUDIENCE"
MONTHLY_JOB_OIDC_EMAIL_ENV_VAR = "MONTHLY_JOB_OIDC_EMAIL"
ENABLE_DOCS_ENV_VAR = "PORTFOLIO_ENABLE_DOCS"
WEBHOOK_BACKGROUND_EVAL_ENV_VAR = "PORTFOLIO_WEBHOOK_BACKGROUND_EVAL"
LOG_LEVEL_ENV_VAR = "PORTFOLIO_LOG_LEVEL"
CLOUD_RUN_SERVICE_ENV_VAR = "K_SERVICE"
CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR = "PORTFOLIO_CATALOG_MAX_AGE_DAYS"
CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR = "PORTFOLIO_CATALOG_PRICE_DELTA_PCT"
CATALOG_GEMINI_MAX_AGE_DAYS = 7
CATALOG_GEMINI_PRICE_DELTA_PCT = 5.0
AI_COOLDOWN_SECONDS_ENV_VAR = "PORTFOLIO_AI_COOLDOWN_SECONDS"
DEFAULT_AI_COOLDOWN_SECONDS = 30.0

MAX_WEBHOOK_BODY_BYTES = 1024 * 1024
MAX_PROCESSED_UPDATE_IDS = 1000
OIDC_CERTS_DEFAULT_CACHE_TTL_SECONDS = 300.0
OIDC_CERTS_MAX_CACHE_TTL_SECONDS = 3600.0
OIDC_CERTS_FETCH_TIMEOUT_SECONDS = 10.0
OIDC_CERTS_MAX_CACHE_ENTRIES = 16
_GOOGLE_OIDC_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})

MONTHLY_DEPENDENCIES_ERROR_MESSAGE = "Configuration du service incomplète ou invalide."
MONTHLY_RUN_IN_PROGRESS_MESSAGE = "Exécution mensuelle déjà en cours."
CATALOG_REFRESH_IN_PROGRESS_MESSAGE = "Rafraîchissement du catalogue déjà en cours."
CATALOG_DELETE_ERROR_MESSAGE = "Erreur lors de la suppression de l'entrée catalogue."
CATALOG_SAVE_ERROR_MESSAGE = "Erreur lors de l'enregistrement de l'entrée catalogue."
SYMBOL_EVALUATION_ERROR_MESSAGE = "Erreur lors de l'évaluation du titre."
PROFILE_PROCESSING_ERROR_MESSAGE = "Erreur lors du traitement du profil."
WEBHOOK_INTERNAL_ERROR_MESSAGE = (
    "❌ Erreur interne lors du traitement de votre commande. Réessayez plus tard."
)

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

OidcTokenVerifier = Callable[[str, str], Mapping[str, Any]]


class _CloudLoggingJsonFormatter(logging.Formatter):
    """Formate les journaux en JSON structuré (severity/message) pour Google Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "severity": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class _WebStreamHandler(logging.StreamHandler[TextIO]):
    """Handler stderr dédié au service web qui suit sys.stderr sans doublon."""

    def flush(self) -> None:
        self.stream = sys.stderr
        if self.stream and not getattr(self.stream, "closed", False):
            super().flush()

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def configure_web_logging(*, level: str | None = None) -> None:
    """Configure de façon idempotente les journaux de portfolio_tracker sous uvicorn/Cloud Run."""
    raw_level = (
        level if level is not None else os.environ.get(LOG_LEVEL_ENV_VAR, "INFO")
    ).strip().upper()
    resolved_level_name = raw_level if raw_level in _VALID_LOG_LEVELS else "INFO"
    resolved_level = getattr(logging, resolved_level_name, logging.INFO)

    pkg_logger = logging.getLogger("portfolio_tracker")
    pkg_logger.setLevel(resolved_level)

    on_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())
    formatter: logging.Formatter = (
        _CloudLoggingJsonFormatter()
        if on_cloud_run
        else logging.Formatter("[%(levelname)s] %(name)s: %(message)s")
    )

    existing_handler = next(
        (h for h in pkg_logger.handlers if isinstance(h, _WebStreamHandler)),
        None,
    )
    if existing_handler is None:
        handler = _WebStreamHandler(sys.stderr)
        handler.setFormatter(formatter)
        pkg_logger.addHandler(handler)
    else:
        existing_handler.setFormatter(formatter)


def _is_env_truthy(var_name: str) -> bool:
    """Retourne True si la variable d'environnement contient une valeur booléenne vraie."""
    return os.environ.get(var_name, "").strip().lower() in _TRUTHY_ENV_VALUES


def _constant_time_equals(actual: str, expected: str) -> bool:
    """Compare deux chaînes en temps constant sans échouer sur des caractères non-ASCII."""
    return hmac.compare_digest(actual.encode("utf-8"), expected.encode("utf-8"))


def resolve_catalog_gemini_max_age_days(max_age_days: int | None = None) -> int:
    """Résout le TTL maximal (en jours) avant réévaluation Gemini depuis l'argument, l'env ou le défaut."""
    if max_age_days is not None:
        if isinstance(max_age_days, bool) or not isinstance(max_age_days, int) or max_age_days <= 0:
            raise ValueError(
                f"{CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR} doit être un entier strictement positif "
                f"(reçu : {max_age_days!r})."
            )
        try:
            timedelta(days=max_age_days)
        except OverflowError as exc:
            raise ValueError(
                f"{CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR} dépasse la durée maximale supportée "
                f"(reçu : {max_age_days!r})."
            ) from exc
        return max_age_days

    raw_days = os.environ.get(CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR, "").strip()
    if not raw_days:
        return CATALOG_GEMINI_MAX_AGE_DAYS

    try:
        days = int(raw_days)
    except ValueError as exc:
        raise ValueError(
            f"{CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR} doit être un entier strictement positif "
            f"(reçu : {raw_days!r})."
        ) from exc

    if days <= 0:
        raise ValueError(
            f"{CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR} doit être un entier strictement positif "
            f"(reçu : {raw_days!r})."
        )

    try:
        timedelta(days=days)
    except OverflowError as exc:
        raise ValueError(
            f"{CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR} dépasse la durée maximale supportée "
            f"(reçu : {raw_days!r})."
        ) from exc

    return days


def resolve_catalog_gemini_price_delta_pct(price_delta_pct: float | None = None) -> float:
    """Résout le seuil de variation de cours (%) déclenchant Gemini depuis l'argument, l'env ou le défaut."""
    if price_delta_pct is not None:
        if isinstance(price_delta_pct, bool) or not isinstance(price_delta_pct, (int, float)):
            raise ValueError(
                f"{CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR} doit être un nombre fini >= 0 "
                f"(reçu : {price_delta_pct!r})."
            )
        delta = float(price_delta_pct)
        if not math.isfinite(delta) or delta < 0.0:
            raise ValueError(
                f"{CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR} doit être un nombre fini >= 0 "
                f"(reçu : {price_delta_pct!r})."
            )
        return delta

    raw_delta = os.environ.get(CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR, "").strip()
    if not raw_delta:
        return CATALOG_GEMINI_PRICE_DELTA_PCT

    try:
        delta = float(raw_delta)
    except ValueError as exc:
        raise ValueError(
            f"{CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR} doit être un nombre fini >= 0 "
            f"(reçu : {raw_delta!r})."
        ) from exc

    if not math.isfinite(delta) or delta < 0.0:
        raise ValueError(
            f"{CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR} doit être un nombre fini >= 0 "
            f"(reçu : {raw_delta!r})."
        )

    return delta


def resolve_ai_cooldown_seconds(cooldown_seconds: float | None = None) -> float:
    """Résout le délai minimal (en secondes) entre deux commandes IA par utilisateur."""
    if cooldown_seconds is not None:
        if isinstance(cooldown_seconds, bool) or not isinstance(cooldown_seconds, (int, float)):
            raise ValueError(
                f"{AI_COOLDOWN_SECONDS_ENV_VAR} doit être un nombre fini >= 0 "
                f"(reçu : {cooldown_seconds!r})."
            )
        seconds = float(cooldown_seconds)
        if not math.isfinite(seconds) or seconds < 0.0:
            raise ValueError(
                f"{AI_COOLDOWN_SECONDS_ENV_VAR} doit être un nombre fini >= 0 "
                f"(reçu : {cooldown_seconds!r})."
            )
        return seconds

    raw_seconds = os.environ.get(AI_COOLDOWN_SECONDS_ENV_VAR, "").strip()
    if not raw_seconds:
        return DEFAULT_AI_COOLDOWN_SECONDS

    try:
        seconds = float(raw_seconds)
    except ValueError as exc:
        raise ValueError(
            f"{AI_COOLDOWN_SECONDS_ENV_VAR} doit être un nombre fini >= 0 "
            f"(reçu : {raw_seconds!r})."
        ) from exc

    if not math.isfinite(seconds) or seconds < 0.0:
        raise ValueError(
            f"{AI_COOLDOWN_SECONDS_ENV_VAR} doit être un nombre fini >= 0 "
            f"(reçu : {raw_seconds!r})."
        )

    return seconds


def should_refresh_gemini(
    existing: CatalogEntry | None,
    fresh_stock: StockData,
    now: datetime,
    max_age_days: int = CATALOG_GEMINI_MAX_AGE_DAYS,
    price_delta_pct: float = CATALOG_GEMINI_PRICE_DELTA_PCT,
) -> tuple[bool, str]:
    """Détermine si un titre nécessite une réévaluation Gemini et retourne ``(needs_refresh, reason)``.

    Motifs possibles : ``"missing"``, ``"ttl_expired"``, ``"price_delta"`` ou ``"fresh"``.
    """
    resolved_max_age_days = resolve_catalog_gemini_max_age_days(max_age_days)
    resolved_price_delta_pct = resolve_catalog_gemini_price_delta_pct(price_delta_pct)

    if existing is None:
        return True, "missing"

    # Normalisation UTC pour comparer sans erreur des datetimes naïfs ou avec fuseau.
    if _to_utc(now) - _to_utc(existing.updated_at) >= timedelta(days=resolved_max_age_days):
        return True, "ttl_expired"

    # Un cours de référence <= 0 ou non fini empêche le calcul d'un écart relatif valide.
    if (
        existing.stock.price is not None
        and fresh_stock.price is not None
        and existing.stock.price > 0
        and math.isfinite(existing.stock.price)
        and math.isfinite(fresh_stock.price)
    ):
        delta_pct = abs(fresh_stock.price - existing.stock.price) / existing.stock.price * 100.0
        if delta_pct >= resolved_price_delta_pct:
            return True, "price_delta"

    return False, "fresh"


def _parse_cache_control_max_age(headers: Mapping[str, Any] | None) -> float | None:
    """Extrait max-age (en secondes) depuis Cache-Control, ou 0.0 si no-store/no-cache."""
    if not isinstance(headers, Mapping):
        return None
    raw_value: Any = None
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == "cache-control":
            raw_value = value
            break
    if not isinstance(raw_value, str):
        return None

    directives = [part.strip().lower() for part in raw_value.split(",")]
    if "no-store" in directives or "no-cache" in directives:
        return 0.0
    for directive in directives:
        if directive.startswith("max-age="):
            raw_seconds = directive.split("=", 1)[1].strip().strip('"')
            if raw_seconds.isascii() and raw_seconds.isdigit():
                return float(int(raw_seconds))
            return 0.0
    return None


class _CachedGoogleAuthRequest:
    """Transport google.auth mutualisé avec cache mémoire borné pour les certificats OIDC."""

    def __init__(
        self,
        transport: Callable[..., Any] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        default_ttl_seconds: float = OIDC_CERTS_DEFAULT_CACHE_TTL_SECONDS,
        max_ttl_seconds: float = OIDC_CERTS_MAX_CACHE_TTL_SECONDS,
        timeout_seconds: float = OIDC_CERTS_FETCH_TIMEOUT_SECONDS,
        max_cache_entries: int = OIDC_CERTS_MAX_CACHE_ENTRIES,
    ) -> None:
        self._transport = transport
        self._local = threading.local()
        self._clock = clock
        self._default_ttl_seconds = default_ttl_seconds
        self._max_ttl_seconds = max_ttl_seconds
        self._timeout_seconds = timeout_seconds
        self._max_cache_entries = max(1, max_cache_entries)
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def _get_transport(self) -> Callable[..., Any]:
        if self._transport is not None:
            return self._transport
        # requests.Session n'est pas thread-safe : chaque thread du pool obtient son propre transport.
        thread_transport = getattr(self._local, "transport", None)
        if thread_transport is None:
            from google.auth.transport import requests as google_auth_requests

            thread_transport = google_auth_requests.Request()
            self._local.transport = thread_transport
        return cast(Callable[..., Any], thread_transport)

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> Any:
        effective_timeout = self._timeout_seconds if timeout is None else timeout
        cacheable = method.upper() == "GET" and body is None and not headers and not kwargs
        if cacheable:
            now = self._clock()
            with self._lock:
                cached = self._cache.get(url)
                if cached is not None:
                    if now < cached[0]:
                        self._cache.move_to_end(url)
                        return cached[1]
                    del self._cache[url]

        transport = self._get_transport()

        response = transport(
            url,
            method=method,
            body=body,
            headers=headers,
            timeout=effective_timeout,
            **kwargs,
        )

        if cacheable and getattr(response, "status", None) == 200:
            parsed_ttl = _parse_cache_control_max_age(getattr(response, "headers", None))
            ttl = (
                self._default_ttl_seconds
                if parsed_ttl is None
                else min(parsed_ttl, self._max_ttl_seconds)
            )
            if ttl > 0:
                now = self._clock()
                expires_at = now + ttl
                with self._lock:
                    expired_urls = [
                        cached_url
                        for cached_url, (cached_exp, _) in self._cache.items()
                        if now >= cached_exp
                    ]
                    for cached_url in expired_urls:
                        del self._cache[cached_url]
                    self._cache[url] = (expires_at, response)
                    self._cache.move_to_end(url)
                    while len(self._cache) > self._max_cache_entries:
                        self._cache.popitem(last=False)
        return response


_GOOGLE_OIDC_REQUEST = _CachedGoogleAuthRequest()


def _verify_google_oidc_token(token: str, audience: str) -> Mapping[str, Any]:
    """Vérifie la signature, l'expiration et l'audience d'un jeton OIDC Google."""
    from google.oauth2 import id_token

    claims = id_token.verify_oauth2_token(
        token,
        _GOOGLE_OIDC_REQUEST,
        audience=audience,
    )
    if not isinstance(claims, Mapping):
        raise ValueError("Claims OIDC invalides.")
    return claims


def _extract_bearer_token(authorization: str | None) -> str | None:
    """Extrait le jeton Bearer depuis l'en-tête Authorization, ou None si absent/invalide."""
    if not authorization:
        return None
    scheme, _, token = authorization.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    cleaned = token.strip()
    return cleaned or None


def _send_portfolio_report_with_errors(
    client: TelegramMessenger,
    chat_id: str,
    profile: PortfolioProfile | None,
    valuation: PortfolioValuation,
    evaluations: Sequence[StockEvaluation],
    *,
    errors: Sequence[tuple[str, str]] = (),
    fatal_error: str | None = None,
) -> list[dict[str, Any]]:
    """Appelle send_portfolio_report en transmettant errors/fatal_error si le client les accepte."""
    extra_kwargs: dict[str, Any] = {}
    params: Mapping[str, inspect.Parameter]
    try:
        params = inspect.signature(client.send_portfolio_report).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if errors and (accepts_var_kw or "errors" in params):
        extra_kwargs["errors"] = errors
    if fatal_error is not None and (accepts_var_kw or "fatal_error" in params):
        extra_kwargs["fatal_error"] = fatal_error
    return cast(Any, client.send_portfolio_report)(
        chat_id,
        profile,
        valuation,
        evaluations,
        **extra_kwargs,
    )


class TelegramUpdateHandler(Protocol):
    """Contrat minimal pour le routeur d'updates Telegram."""

    def handle_update(self, update: dict[str, Any]) -> str | None: ...


class TelegramMessenger(Protocol):
    """Contrat minimal pour l'envoi de messages et bilans Telegram."""

    def send_message(self, chat_id: str, text: str) -> list[dict[str, Any]]: ...

    def send_portfolio_report(
        self,
        chat_id: str,
        profile: PortfolioProfile | None,
        valuation: PortfolioValuation,
        evaluations: Sequence[StockEvaluation],
    ) -> list[dict[str, Any]]: ...


class _CatalogBackedMarketDataProvider:
    """Fournisseur mémoire servant les StockData déjà résolus et déléguant le reste (ex. FX)."""

    def __init__(
        self,
        stocks: dict[str, StockData],
        fallback: MarketDataProvider,
    ) -> None:
        self._stocks = stocks
        self._fallback = fallback

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        normalized = symbol.strip().upper()
        if not force_refresh and normalized in self._stocks:
            return self._stocks[normalized]
        stock = self._fallback.get(symbol, force_refresh=force_refresh)
        if not force_refresh:
            self._stocks[normalized] = stock
        return stock


def _dispatch_refresh_alerts(
    *,
    profiles: Sequence[PortfolioProfile],
    previous_entries: Mapping[str, CatalogEntry | None],
    current_entries: Mapping[str, CatalogEntry],
    get_alert_state_store: Callable[[], AlertStateStore],
    get_telegram_client: Callable[[], TelegramMessenger],
) -> dict[str, Any]:
    """Évalue et envoie les alertes passives par profil sans faire échouer le rafraîchissement."""
    sent_count = 0
    skipped_count = 0
    alert_errors: list[str] = []

    if not current_entries:
        return {"sent": sent_count, "skipped": skipped_count, "errors": alert_errors}

    now = datetime.now(UTC)
    resolved_alert_store: AlertStateStore | None = None
    resolved_telegram_client: TelegramMessenger | None = None

    for profile in profiles:
        if not profile.alerts.enabled:
            skipped_count += 1
            continue

        candidates = evaluate_profile_alerts(
            profile,
            previous_entries=previous_entries,
            current_entries=current_entries,
        )
        if not candidates:
            continue

        try:
            if resolved_alert_store is None:
                resolved_alert_store = get_alert_state_store()
            state = resolved_alert_store.load_state(profile.id)
            triggered, updated_state = filter_alerts_by_cooldown(
                candidates,
                state=state,
                cooldown_hours=profile.alerts.cooldown_hours,
                now=now,
            )
            if not triggered:
                skipped_count += len(candidates)
                continue

            messages = format_alerts_messages(profile, triggered)
            if not messages:
                continue

            if resolved_telegram_client is None:
                resolved_telegram_client = get_telegram_client()
            for message in messages:
                resolved_telegram_client.send_message(profile.telegram_chat_id, message)
            resolved_alert_store.save_state(profile.id, updated_state)
            sent_count += len(triggered)
        except Exception as exc:
            logger.warning(
                "Échec d'envoi des alertes passives pour le profil %s (%s) : %s",
                profile.id,
                type(exc).__name__,
                exc,
            )
            alert_errors.append(f"{profile.id}: échec d'envoi des alertes")

    return {"sent": sent_count, "skipped": skipped_count, "errors": alert_errors}


def create_app(
    *,
    store: PortfolioStore | None = None,
    catalog_store: StockCatalogStore | None = None,
    alert_state_store: AlertStateStore | None = None,
    market_data: MarketDataProvider | None = None,
    evaluator: StockEvaluator | None = None,
    suggester: StockSuggester | None = None,
    advisor: StockAdvisor | None = None,
    telegram_client: TelegramMessenger | None = None,
    webhook_secret: str | None = None,
    monthly_job_secret: str | None = None,
    monthly_job_oidc_audience: str | None = None,
    catalog_refresh_oidc_audience: str | None = None,
    monthly_job_oidc_email: str | None = None,
    oidc_verifier: OidcTokenVerifier | None = None,
    command_handler: TelegramUpdateHandler | None = None,
    catalog_max_age: timedelta | None = None,
    ai_cooldown_seconds: float | None = None,
    enable_docs: bool | None = None,
    webhook_background_eval: bool | None = None,
    max_webhook_body_bytes: int = MAX_WEBHOOK_BODY_BYTES,
    max_processed_update_ids: int = MAX_PROCESSED_UPDATE_IDS,
) -> FastAPI:
    """Fabrique l'application FastAPI avec instanciation paresseuse et injection de dépendances."""
    configure_web_logging()

    docs_enabled = (
        enable_docs if enable_docs is not None else _is_env_truthy(ENABLE_DOCS_ENV_VAR)
    )
    application = FastAPI(
        title="Portfolio Tracker API",
        version="0.1.0",
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    cached_store: PortfolioStore | None = store
    cached_catalog_store: StockCatalogStore | None = catalog_store
    cached_alert_state_store: AlertStateStore | None = alert_state_store
    cached_market_data: MarketDataProvider | None = market_data
    cached_evaluator: StockEvaluator | None = evaluator
    cached_suggester: StockSuggester | None = suggester
    cached_advisor: StockAdvisor | None = advisor
    cached_gemini_fallback: Any = None
    cached_telegram_client: TelegramMessenger | None = telegram_client
    cached_command_handler: TelegramUpdateHandler | None = command_handler
    command_handler_has_evaluator = command_handler is not None or evaluator is not None
    command_handler_has_suggester = command_handler is not None or suggester is not None
    command_handler_has_advisor = command_handler is not None or advisor is not None
    deps_lock = threading.RLock()
    monthly_run_lock = threading.Lock()
    catalog_refresh_lock = threading.Lock()
    processed_update_ids: OrderedDict[int, None] = OrderedDict()
    update_ids_lock = threading.Lock()

    def _get_store() -> PortfolioStore:
        nonlocal cached_store
        with deps_lock:
            if cached_store is None:
                cached_store = create_portfolio_store()
            return cached_store

    def _get_catalog_store() -> StockCatalogStore:
        nonlocal cached_catalog_store
        with deps_lock:
            if cached_catalog_store is None:
                cached_catalog_store = create_catalog_store()
            return cached_catalog_store

    def _get_alert_state_store() -> AlertStateStore:
        nonlocal cached_alert_state_store
        with deps_lock:
            if cached_alert_state_store is None:
                cached_alert_state_store = create_alert_state_store()
            return cached_alert_state_store

    def _get_market_data() -> MarketDataProvider:
        nonlocal cached_market_data
        with deps_lock:
            if cached_market_data is None:
                cached_market_data = YFinanceMarketDataProvider()
            return cached_market_data

    def _get_gemini_fallback() -> Any:
        nonlocal cached_gemini_fallback
        with deps_lock:
            if cached_gemini_fallback is None:
                cached_gemini_fallback = GeminiStockEvaluator(market_data=_get_market_data())
            return cached_gemini_fallback

    def _get_evaluator() -> StockEvaluator:
        nonlocal cached_evaluator
        with deps_lock:
            if cached_evaluator is None:
                cached_evaluator = cast(StockEvaluator, _get_gemini_fallback())
            return cached_evaluator

    def _get_suggester() -> StockSuggester | None:
        nonlocal cached_suggester
        with deps_lock:
            if cached_suggester is None:
                if cached_evaluator is not None and callable(
                    getattr(cached_evaluator, "suggest_diversification", None)
                ):
                    cached_suggester = cast(StockSuggester, cached_evaluator)
                elif cached_advisor is not None and callable(
                    getattr(cached_advisor, "suggest_diversification", None)
                ):
                    cached_suggester = cast(StockSuggester, cached_advisor)
                else:
                    fallback = _get_gemini_fallback()
                    if callable(getattr(fallback, "suggest_diversification", None)):
                        cached_suggester = cast(StockSuggester, fallback)
            return cached_suggester

    def _get_advisor() -> StockAdvisor | None:
        nonlocal cached_advisor
        with deps_lock:
            if cached_advisor is None:
                if cached_evaluator is not None and callable(
                    getattr(cached_evaluator, "advise_portfolio", None)
                ):
                    cached_advisor = cast(StockAdvisor, cached_evaluator)
                elif cached_suggester is not None and callable(
                    getattr(cached_suggester, "advise_portfolio", None)
                ):
                    cached_advisor = cast(StockAdvisor, cached_suggester)
                else:
                    fallback = _get_gemini_fallback()
                    if callable(getattr(fallback, "advise_portfolio", None)):
                        cached_advisor = cast(StockAdvisor, fallback)
            return cached_advisor

    def _get_telegram_client() -> TelegramMessenger:
        nonlocal cached_telegram_client
        with deps_lock:
            if cached_telegram_client is None:
                cached_telegram_client = TelegramClient()
            return cached_telegram_client

    def _get_webhook_secret() -> str:
        if webhook_secret is not None:
            return webhook_secret.strip()
        return os.environ.get(TELEGRAM_WEBHOOK_SECRET_ENV_VAR, "").strip()

    def _get_monthly_job_secret() -> str:
        if monthly_job_secret is not None:
            return monthly_job_secret.strip()
        return os.environ.get(MONTHLY_JOB_SECRET_ENV_VAR, "").strip()

    def _get_monthly_job_oidc_audience() -> str:
        if monthly_job_oidc_audience is not None:
            return monthly_job_oidc_audience.strip()
        return os.environ.get(MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR, "").strip()

    def _get_catalog_refresh_oidc_audience() -> str:
        # Isolation stricte : aucun repli vers MONTHLY_JOB_OIDC_AUDIENCE.
        if catalog_refresh_oidc_audience is not None:
            return catalog_refresh_oidc_audience.strip()
        return os.environ.get(CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR, "").strip()

    def _get_monthly_job_oidc_email() -> str:
        if monthly_job_oidc_email is not None:
            return monthly_job_oidc_email.strip()
        return os.environ.get(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, "").strip()

    def _get_catalog_max_age() -> timedelta:
        return resolve_catalog_max_age(catalog_max_age)

    def _get_ai_cooldown_seconds() -> float:
        return resolve_ai_cooldown_seconds(ai_cooldown_seconds)

    def _is_webhook_background_eval_enabled() -> bool:
        if webhook_background_eval is not None:
            return webhook_background_eval
        return _is_env_truthy(WEBHOOK_BACKGROUND_EVAL_ENV_VAR)

    def _claim_update_id(raw_update_id: Any) -> bool:
        """Enregistre un update_id de façon atomique ; retourne False s'il a déjà été traité."""
        if not isinstance(raw_update_id, int) or isinstance(raw_update_id, bool):
            return True
        if max_processed_update_ids <= 0:
            return True
        with update_ids_lock:
            if raw_update_id in processed_update_ids:
                return False
            processed_update_ids[raw_update_id] = None
            while len(processed_update_ids) > max_processed_update_ids:
                processed_update_ids.popitem(last=False)
            return True

    def _verify_telegram_secret(
        secret_token: str | None = Header(default=None, alias=TELEGRAM_SECRET_HEADER),
    ) -> None:
        """Valide X-Telegram-Bot-Api-Secret-Token en temps constant avant toute lecture du corps."""
        expected_secret = _get_webhook_secret()
        if (
            not expected_secret
            or not secret_token
            or not _constant_time_equals(secret_token, expected_secret)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Accès refusé.",
            )

    async def _read_bounded_webhook_body(
        request: Request,
        _: None = Depends(_verify_telegram_secret),
    ) -> bytes:
        """Lit le corps brut après authentification en appliquant un plafond strict de taille."""
        content_length_raw = request.headers.get("content-length")
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw)
            except ValueError:
                content_length = -1
            if content_length > max_webhook_body_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Payload trop volumineux.",
                )

        buffer = bytearray()
        async for chunk in request.stream():
            buffer.extend(chunk)
            if len(buffer) > max_webhook_body_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Payload trop volumineux.",
                )
        return bytes(buffer)

    def _make_job_auth_dependency(
        audience_getter: Callable[[], str],
        audience_env_var: str,
    ) -> Callable[..., None]:
        def _verify_job_auth(
            request: Request,
            job_secret: str | None = Header(default=None, alias=MONTHLY_JOB_SECRET_HEADER),
            authorization: str | None = Header(default=None, alias="Authorization"),
        ) -> None:
            """Vérifie l'authentification des jobs Cloud Scheduler (OIDC Google et/ou X-Job-Secret)."""
            expected_secret = _get_monthly_job_secret()
            expected_audience = audience_getter()
            expected_email = _get_monthly_job_oidc_email()
            oidc_configured = bool(expected_audience or expected_email)

            if not expected_secret and not oidc_configured:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Accès refusé.",
                )

            if expected_secret and (
                not job_secret or not _constant_time_equals(job_secret, expected_secret)
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Accès refusé.",
                )

            if oidc_configured:
                if not expected_audience or not expected_email:
                    logger.error(
                        "Configuration OIDC incomplète : définissez %s et %s.",
                        audience_env_var,
                        MONTHLY_JOB_OIDC_EMAIL_ENV_VAR,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Accès refusé.",
                    )

                bearer_token = _extract_bearer_token(authorization)
                if not bearer_token:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Accès refusé.",
                    )

                verifier = oidc_verifier or _verify_google_oidc_token
                request_path = request.url.path
                try:
                    claims = verifier(bearer_token, expected_audience)
                except Exception as exc:
                    logger.warning(
                        "Validation OIDC refusée sur %s (%s).",
                        request_path,
                        type(exc).__name__,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Accès refusé.",
                    ) from exc

                issuer = claims.get("iss")
                email = claims.get("email")
                email_verified = claims.get("email_verified")
                if (
                    issuer not in _GOOGLE_OIDC_ISSUERS
                    or email_verified is not True
                    or not isinstance(email, str)
                    or not _constant_time_equals(email.lower(), expected_email.lower())
                ):
                    logger.warning("Claims OIDC non autorisés sur %s.", request_path)
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Accès refusé.",
                    )

        return _verify_job_auth

    _verify_monthly_job_auth = _make_job_auth_dependency(
        _get_monthly_job_oidc_audience,
        MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR,
    )
    _verify_catalog_refresh_auth = _make_job_auth_dependency(
        _get_catalog_refresh_oidc_audience,
        CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR,
    )

    def _get_command_handler() -> TelegramUpdateHandler:
        nonlocal cached_command_handler, command_handler_has_evaluator, command_handler_has_suggester, command_handler_has_advisor
        with deps_lock:
            if cached_command_handler is not None and (
                command_handler is not None
                or (
                    command_handler_has_evaluator
                    and command_handler_has_suggester
                    and command_handler_has_advisor
                )
            ):
                return cached_command_handler

            init_params = inspect.signature(TelegramCommandHandler.__init__).parameters
            resolved_evaluator = cached_evaluator
            if "evaluator" in init_params and resolved_evaluator is None:
                # Permet aux commandes sans IA (display/buy/sell) de fonctionner sans GEMINI_API_KEY,
                # tout en réessayant plus tard si la clé ou le client redevient disponible.
                try:
                    resolved_evaluator = _get_evaluator()
                except EvaluationError:
                    resolved_evaluator = None

            resolved_suggester = cached_suggester
            if "suggester" in init_params and resolved_suggester is None:
                if resolved_evaluator is not None and callable(
                    getattr(resolved_evaluator, "suggest_diversification", None)
                ):
                    resolved_suggester = cast(StockSuggester, resolved_evaluator)
                else:
                    try:
                        resolved_suggester = _get_suggester()
                    except EvaluationError:
                        resolved_suggester = None

            resolved_advisor = cached_advisor
            if "advisor" in init_params and resolved_advisor is None:
                if resolved_evaluator is not None and callable(
                    getattr(resolved_evaluator, "advise_portfolio", None)
                ):
                    resolved_advisor = cast(StockAdvisor, resolved_evaluator)
                elif resolved_suggester is not None and callable(
                    getattr(resolved_suggester, "advise_portfolio", None)
                ):
                    resolved_advisor = cast(StockAdvisor, resolved_suggester)
                else:
                    try:
                        resolved_advisor = _get_advisor()
                    except EvaluationError:
                        resolved_advisor = None

            if (
                cached_command_handler is not None
                and resolved_evaluator is None
                and resolved_suggester is None
                and resolved_advisor is None
            ):
                return cached_command_handler

            kwargs: dict[str, Any] = {}
            if "market_data" in init_params:
                kwargs["market_data"] = _get_market_data()
            if "evaluator" in init_params:
                kwargs["evaluator"] = resolved_evaluator
            if "suggester" in init_params:
                kwargs["suggester"] = resolved_suggester
            if "advisor" in init_params:
                kwargs["advisor"] = resolved_advisor
            if "catalog_store" in init_params:
                kwargs["catalog_store"] = _get_catalog_store()
            if "catalog_max_age" in init_params:
                kwargs["catalog_max_age"] = _get_catalog_max_age()
            if "ai_cooldown_seconds" in init_params:
                kwargs["ai_cooldown_seconds"] = _get_ai_cooldown_seconds()
            cached_command_handler = TelegramCommandHandler(_get_store(), **kwargs)
            command_handler_has_evaluator = (
                "evaluator" not in init_params or resolved_evaluator is not None
            )
            command_handler_has_suggester = (
                "suggester" not in init_params
                or resolved_suggester is not None
                or cached_gemini_fallback is not None
            )
            command_handler_has_advisor = (
                "advisor" not in init_params
                or resolved_advisor is not None
                or cached_gemini_fallback is not None
            )
            return cached_command_handler

    @application.get("/health")
    def health() -> dict[str, str]:
        """Sonde de santé Cloud Run."""
        return {"status": "ok"}

    def _process_and_reply(
        handler: TelegramUpdateHandler,
        payload: dict[str, Any],
        chat_id: str | None,
        prepared_context: Any = None,
    ) -> None:
        handle_prepared_fn = getattr(handler, "handle_prepared_update", None)
        reply: str | None
        try:
            if prepared_context is not None and callable(handle_prepared_fn):
                reply = handle_prepared_fn(payload, prepared_context)
            else:
                reply = handler.handle_update(payload)
        except Exception as exc:
            # L'update_id est déjà réclamé : éviter un 500 silencieux et notifier l'utilisateur.
            logger.error(
                "Erreur interne lors du traitement de l'update Telegram pour le chat %s (%s) : %s",
                chat_id,
                type(exc).__name__,
                exc,
            )
            reply = WEBHOOK_INTERNAL_ERROR_MESSAGE
        if reply and chat_id is not None:
            try:
                _get_telegram_client().send_message(chat_id, reply)
            except Exception as exc:
                logger.error(
                    "Impossible d'envoyer la réponse Telegram au chat %s (%s) : %s",
                    chat_id,
                    type(exc).__name__,
                    exc,
                )

    @application.post("/telegram/webhook")
    def telegram_webhook(
        background_tasks: BackgroundTasks,
        raw_body: bytes = Depends(_read_bounded_webhook_body),
    ) -> dict[str, bool]:
        """Reçoit les updates Telegram vérifiés par secret et répond au chat concerné."""
        try:
            payload = json.loads(raw_body)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payload JSON invalide.",
            ) from exc

        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Le payload JSON doit être un objet.",
            )

        # Résout le handler avant d'enregistrer update_id afin qu'une erreur d'initialisation
        # (ex. GCS indisponible) n'abandonne pas silencieusement les retries Telegram.
        handler = _get_command_handler()

        # Déduplique les retries Telegram (timeout webhook > 60s) pour éviter doubles achats/ventes et coûts IA.
        if not _claim_update_id(payload.get("update_id")):
            logger.info("Update Telegram %s déjà traité (ignoré).", payload.get("update_id"))
            return {"ok": True}

        chat_id = extract_chat_id(payload)

        prepare_fn = getattr(handler, "prepare_update", None)
        ack_message: Any = None
        prepared_context: Any = None
        try:
            if callable(prepare_fn):
                ack_message, prepared_context = prepare_fn(payload)
            else:
                ack_fn = getattr(handler, "get_ack_message", None)
                ack_message = ack_fn(payload) if callable(ack_fn) else None
        except Exception as exc:
            logger.error(
                "Erreur interne lors de la préparation de l'update Telegram pour le chat %s (%s) : %s",
                chat_id,
                type(exc).__name__,
                exc,
            )
            ack_message = None
            prepared_context = None
        if isinstance(ack_message, str) and chat_id is not None:
            try:
                client = _get_telegram_client()
                client.send_message(chat_id, ack_message)
            except Exception as exc:
                logger.warning(
                    "Impossible d'envoyer l'accusé Telegram au chat %s (%s) : %s",
                    chat_id,
                    type(exc).__name__,
                    exc,
                )
            else:
                send_action_fn = getattr(client, "send_chat_action", None)
                if callable(send_action_fn):
                    try:
                        send_action_fn(chat_id, "typing")
                    except Exception as exc:
                        logger.debug(
                            "Impossible d'envoyer sendChatAction au chat %s (%s) : %s",
                            chat_id,
                            type(exc).__name__,
                            exc,
                        )
            # Sur Cloud Run avec CPU throttling, exécuter dans le cycle de la requête par défaut ;
            # la délégation en BackgroundTasks est opt-in pour les déploiements --no-cpu-throttling.
            if _is_webhook_background_eval_enabled():
                background_tasks.add_task(
                    _process_and_reply, handler, payload, chat_id, prepared_context
                )
                return {"ok": True}

        _process_and_reply(handler, payload, chat_id, prepared_context)
        return {"ok": True}

    @application.post("/jobs/refresh-catalog", response_model=None)
    def refresh_catalog(
        _auth: None = Depends(_verify_catalog_refresh_auth),
    ) -> dict[str, Any] | JSONResponse:
        """Rafraîchit le catalogue global d'actions actives et purge les symboles orphelins."""
        if not catalog_refresh_lock.acquire(blocking=False):
            logger.warning(
                "Requête /jobs/refresh-catalog refusée : un rafraîchissement est déjà en cours."
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=CATALOG_REFRESH_IN_PROGRESS_MESSAGE,
            )

        try:
            return _execute_refresh_catalog()
        finally:
            catalog_refresh_lock.release()

    def _execute_refresh_catalog() -> dict[str, Any] | JSONResponse:
        try:
            config, _ = _get_store().load_preferences()
        except Exception as exc:
            logger.error("Impossible de charger preferences.json : %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Impossible de charger la configuration des portefeuilles.",
            ) from exc

        active_symbols: set[str] = set()
        for profile in config.profiles:
            active_symbols.update(collect_profile_symbols(profile))

        try:
            max_age_days = resolve_catalog_gemini_max_age_days()
            price_delta_pct = resolve_catalog_gemini_price_delta_pct()
            resolved_catalog_store = _get_catalog_store()
            resolved_market_data = _get_market_data() if active_symbols else None
            resolved_evaluator = _get_evaluator() if active_symbols else None
        except Exception as exc:
            logger.error(
                "Impossible d'initialiser les dépendances de /jobs/refresh-catalog (%s) : %s",
                type(exc).__name__,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=MONTHLY_DEPENDENCIES_ERROR_MESSAGE,
            ) from exc

        try:
            existing_symbols = resolved_catalog_store.list_symbols()
        except Exception as exc:
            logger.error(
                "Impossible de lister les entrées du catalogue (%s) : %s",
                type(exc).__name__,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Impossible de lister le catalogue d'actions.",
            ) from exc

        obsolete_symbols = sorted(existing_symbols - active_symbols)
        deleted: list[str] = []
        updated: list[str] = []
        gemini_updated: dict[str, int] = {
            "missing": 0,
            "ttl_expired": 0,
            "price_delta": 0,
        }
        gemini_skipped = 0
        previous_entries: dict[str, CatalogEntry | None] = {}
        daily_views: dict[str, CatalogEntry] = {}
        errors: list[str] = []

        for symbol in obsolete_symbols:
            try:
                resolved_catalog_store.delete_entry(symbol)
                deleted.append(symbol)
            except Exception as exc:
                errors.append(f"{symbol}: {CATALOG_DELETE_ERROR_MESSAGE}")
                logger.warning(
                    "Échec de suppression de l'entrée catalogue %s (%s) : %s",
                    symbol,
                    type(exc).__name__,
                    exc,
                )

        if active_symbols and resolved_market_data is not None and resolved_evaluator is not None:
            now = datetime.now(UTC)
            for symbol in sorted(active_symbols):
                try:
                    existing = resolved_catalog_store.get_entry(symbol)
                except Exception as exc:
                    errors.append(f"{symbol}: {format_safe_symbol_error(exc)}")
                    logger.warning(
                        "Impossible de lire l'entrée catalogue pour %s (%s) : %s",
                        symbol,
                        type(exc).__name__,
                        exc,
                    )
                    continue
                previous_entries[symbol] = existing

                try:
                    fresh_stock = resolved_market_data.get(symbol, force_refresh=True)
                    if (
                        fresh_stock.price is None
                        or not math.isfinite(fresh_stock.price)
                        or fresh_stock.price < 0
                    ):
                        raise MarketDataError(
                            f"Cours indisponible ou invalide pour le symbole {symbol} : "
                            f"{fresh_stock.price!r}."
                        )
                except (StockNotFoundError, MarketDataError) as exc:
                    # Garde-fou anti-pollution : aucun appel Gemini ni écriture catalogue si yfinance échoue.
                    errors.append(f"{symbol}: {format_safe_symbol_error(exc)}")
                    logger.warning(
                        "Données marché indisponibles pour %s lors du rafraîchissement (%s) : %s",
                        symbol,
                        type(exc).__name__,
                        exc,
                    )
                    continue
                except Exception as exc:
                    errors.append(f"{symbol}: {format_safe_symbol_error(exc)}")
                    logger.warning(
                        "Erreur inattendue de données marché pour %s (%s) : %s",
                        symbol,
                        type(exc).__name__,
                        exc,
                    )
                    continue

                needs_gemini, reason = should_refresh_gemini(
                    existing,
                    fresh_stock,
                    now=now,
                    max_age_days=max_age_days,
                    price_delta_pct=price_delta_pct,
                )

                if not needs_gemini:
                    assert existing is not None
                    # Journée calme : 0 appel Gemini et 0 écriture disque pour préserver updated_at,
                    # tout en conservant le cours frais du jour en mémoire pour les règles marché.
                    daily_views[symbol] = CatalogEntry(
                        symbol=symbol,
                        stock=fresh_stock,
                        evaluation=existing.evaluation,
                        updated_at=existing.updated_at,
                    )
                    gemini_skipped += 1
                    continue

                try:
                    evaluation = resolved_evaluator.evaluate(fresh_stock)
                except Exception as exc:
                    errors.append(f"{symbol}: {format_safe_symbol_error(exc)}")
                    logger.warning(
                        "Échec d'évaluation Gemini pour %s lors du rafraîchissement (%s) : %s",
                        symbol,
                        type(exc).__name__,
                        exc,
                    )
                    if is_gemini_auth_error(exc):
                        break
                    continue

                try:
                    entry = CatalogEntry(
                        symbol=symbol,
                        stock=fresh_stock,
                        evaluation=evaluation,
                        updated_at=now,
                    )
                    resolved_catalog_store.save_entry(entry)
                    updated.append(symbol)
                    gemini_updated[reason] += 1
                    daily_views[symbol] = entry
                except Exception as exc:
                    errors.append(f"{symbol}: {CATALOG_SAVE_ERROR_MESSAGE}")
                    logger.warning(
                        "Échec d'enregistrement catalogue pour %s (%s) : %s",
                        symbol,
                        type(exc).__name__,
                        exc,
                    )

        # Un run où tous les titres actifs sont "fresh" (gemini_skipped > 0) reste un succès HTTP 200.
        succeeded_count = len(updated) + gemini_skipped
        all_active_failed = len(active_symbols) > 0 and succeeded_count == 0
        alerts_summary = _dispatch_refresh_alerts(
            profiles=config.profiles,
            previous_entries=previous_entries,
            current_entries=daily_views,
            get_alert_state_store=_get_alert_state_store,
            get_telegram_client=_get_telegram_client,
        )
        payload: dict[str, Any] = {
            "status": "error" if all_active_failed else ("ok" if not errors else "partial_error"),
            "active_count": len(active_symbols),
            "updated": updated,
            "gemini_updated": gemini_updated,
            "gemini_skipped": gemini_skipped,
            "deleted": deleted,
            "errors": errors,
            "alerts": alerts_summary,
        }
        if all_active_failed:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content=payload,
            )
        return payload

    @application.post("/jobs/monthly-run", response_model=None)
    def monthly_run(
        _auth: None = Depends(_verify_monthly_job_auth),
    ) -> dict[str, Any] | JSONResponse:
        """Exécute l'analyse mensuelle de tous les profils et envoie les bilans sur Telegram."""
        # Empêche deux exécutions simultanées (ex. retry Cloud Scheduler) de dupliquer bilans et coûts IA.
        if not monthly_run_lock.acquire(blocking=False):
            logger.warning("Requête /jobs/monthly-run refusée : une exécution est déjà en cours.")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=MONTHLY_RUN_IN_PROGRESS_MESSAGE,
            )

        try:
            return _execute_monthly_run()
        finally:
            monthly_run_lock.release()

    def _execute_monthly_run() -> dict[str, Any] | JSONResponse:
        try:
            config, _ = _get_store().load_preferences()
        except Exception as exc:
            logger.error("Impossible de charger preferences.json : %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Impossible de charger la configuration des portefeuilles.",
            ) from exc

        try:
            resolved_catalog_store = _get_catalog_store()
            resolved_catalog_max_age = _get_catalog_max_age()
            resolved_market_data = _get_market_data()
            resolved_evaluator = _get_evaluator()
            resolved_telegram_client = _get_telegram_client()
        except Exception as exc:
            logger.error(
                "Impossible d'initialiser les dépendances du job mensuel (%s) : %s",
                type(exc).__name__,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=MONTHLY_DEPENDENCIES_ERROR_MESSAGE,
            ) from exc

        profile_results: list[dict[str, Any]] = []
        errors: list[str] = []
        succeeded_count = 0
        failed_count = 0
        run_entries: dict[str, CatalogEntry] = {}

        for profile in config.profiles:
            symbol_errors: dict[str, str] = {}
            telegram_symbol_errors: list[tuple[str, str]] = []
            fatal_eval_error: str | None = None
            evaluations: list[StockEvaluation] = []
            try:
                symbols = collect_profile_symbols(profile)
                profile_entries: dict[str, CatalogEntry] = {}
                profile_stocks: dict[str, StockData] = {}

                for symbol in symbols:
                    cached_entry = run_entries.get(symbol)
                    if cached_entry is None:
                        try:
                            candidate_entry = resolved_catalog_store.get_entry(symbol)
                        except Exception as exc:
                            logger.warning(
                                "Lecture catalogue impossible pour %s (%s) : %s",
                                symbol,
                                type(exc).__name__,
                                exc,
                            )
                            candidate_entry = None
                        if candidate_entry is not None:
                            if is_catalog_entry_fresh(
                                candidate_entry,
                                now=datetime.now(UTC),
                                max_age=resolved_catalog_max_age,
                            ):
                                cached_entry = candidate_entry
                                run_entries[symbol] = cached_entry
                            else:
                                logger.info(
                                    "Entrée catalogue expirée ou invalide pour %s (updated_at=%s) : "
                                    "recalcul à la volée.",
                                    symbol,
                                    candidate_entry.updated_at.isoformat(),
                                )
                    if cached_entry is not None:
                        profile_entries[symbol] = cached_entry
                        profile_stocks[symbol] = cached_entry.stock

                # Pré-résout les cours manquants par symbole afin qu'un ticker invalide
                # n'empêche pas la valorisation ni l'envoi du bilan pour les autres titres.
                for symbol in symbols:
                    if symbol in profile_stocks:
                        continue
                    try:
                        stock = resolved_market_data.get(symbol)
                        if (
                            stock.price is None
                            or not math.isfinite(stock.price)
                            or stock.price < 0
                        ):
                            raise MarketDataError(
                                f"Cours indisponible ou invalide pour le symbole {symbol} : "
                                f"{stock.price!r}."
                            )
                    except Exception as exc:
                        symbol_errors[symbol] = SYMBOL_EVALUATION_ERROR_MESSAGE
                        errors.append(
                            f"{profile.id}/{symbol}: {SYMBOL_EVALUATION_ERROR_MESSAGE}"
                        )
                        logger.warning(
                            "Données marché indisponibles pour %s (profil %s) (%s) : %s",
                            symbol,
                            profile.id,
                            type(exc).__name__,
                            exc,
                        )
                        telegram_symbol_errors.append((symbol, format_safe_symbol_error(exc)))
                        continue
                    profile_stocks[symbol] = stock

                valid_positions = [
                    position
                    for position in profile.snapshot.positions
                    if position.symbol.strip().upper() in profile_stocks
                ]
                if profile.snapshot.positions and not valid_positions:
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

                # Réutilise les cours déjà résolus pour valoriser le profil sans rappel yfinance inutile.
                valuation_provider = _CatalogBackedMarketDataProvider(
                    profile_stocks,
                    resolved_market_data,
                )
                valuation = valuate_portfolio(valuation_profile, valuation_provider)

                for symbol in symbols:
                    if symbol in symbol_errors:
                        continue
                    existing_entry = profile_entries.get(symbol)
                    if existing_entry is not None:
                        evaluations.append(existing_entry.evaluation)
                        continue

                    stock = profile_stocks[symbol]
                    try:
                        evaluation = resolved_evaluator.evaluate(stock)
                        new_entry = CatalogEntry(
                            symbol=symbol,
                            stock=stock,
                            evaluation=evaluation,
                            updated_at=datetime.now(UTC),
                        )
                        run_entries[symbol] = new_entry
                        try:
                            resolved_catalog_store.save_entry(new_entry)
                        except Exception as save_exc:
                            logger.warning(
                                "Impossible d'enregistrer %s dans le catalogue (%s) : %s",
                                symbol,
                                type(save_exc).__name__,
                                save_exc,
                            )
                        evaluations.append(evaluation)
                    except Exception as exc:
                        symbol_errors[symbol] = SYMBOL_EVALUATION_ERROR_MESSAGE
                        errors.append(
                            f"{profile.id}/{symbol}: {SYMBOL_EVALUATION_ERROR_MESSAGE}"
                        )
                        logger.warning(
                            "Échec d'évaluation pour %s (profil %s) (%s) : %s",
                            symbol,
                            profile.id,
                            type(exc).__name__,
                            exc,
                        )
                        if is_gemini_auth_error(exc):
                            # Évite N appels inutiles lorsque la clé API Gemini est invalide/révoquée.
                            fatal_eval_error = (
                                "Évaluation interrompue : clé API Gemini invalide ou non autorisée "
                                "(vérifie GEMINI_API_KEY)."
                            )
                            break
                        telegram_symbol_errors.append((symbol, format_safe_symbol_error(exc)))

                _send_portfolio_report_with_errors(
                    resolved_telegram_client,
                    profile.telegram_chat_id,
                    profile,
                    valuation,
                    evaluations,
                    errors=telegram_symbol_errors,
                    fatal_error=fatal_eval_error,
                )
                succeeded_count += 1
                profile_results.append(
                    {
                        "profile_id": profile.id,
                        "status": "ok",
                        "evaluated_symbols": [item.symbol for item in evaluations],
                        "symbol_errors": symbol_errors,
                        "error": None,
                    }
                )
            except Exception as exc:
                failed_count += 1
                errors.append(f"{profile.id}: {PROFILE_PROCESSING_ERROR_MESSAGE}")
                logger.error(
                    "Échec du traitement mensuel pour le profil %s (%s) : %s",
                    profile.id,
                    type(exc).__name__,
                    exc,
                )
                profile_results.append(
                    {
                        "profile_id": profile.id,
                        "status": "error",
                        "evaluated_symbols": [item.symbol for item in evaluations],
                        "symbol_errors": symbol_errors,
                        "error": PROFILE_PROCESSING_ERROR_MESSAGE,
                    }
                )

        all_profiles_failed = len(config.profiles) > 0 and succeeded_count == 0
        payload = {
            "status": "error" if all_profiles_failed else ("ok" if not errors else "partial_error"),
            "profiles_total": len(config.profiles),
            "profiles_succeeded": succeeded_count,
            "profiles_failed": failed_count,
            "results": profile_results,
            "errors": errors,
        }
        # Renvoie HTTP 500 si aucun profil n'a abouti afin que Cloud Scheduler détecte l'échec.
        if all_profiles_failed:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content=payload,
            )
        return payload

    return application


app = create_app()
