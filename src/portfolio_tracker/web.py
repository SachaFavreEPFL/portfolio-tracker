"""Service web FastAPI pour Cloud Run (API PWA et jobs Cloud Scheduler)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TextIO, TypeVar, cast, runtime_checkable
from urllib.parse import urlsplit

from fastapi import (
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError, field_validator

from portfolio_tracker._evaluation import (
    collect_profile_symbols,
    format_safe_symbol_error,
    is_gemini_auth_error,
)
from portfolio_tracker.alerts import (
    create_alert_state_store,
    evaluate_profile_alerts,
    filter_alerts_by_cooldown,
)
from portfolio_tracker.contracts import (
    AccountType,
    AlertSettings,
    AlertStateStore,
    ApiUsageActorType,
    ApiUsageLog,
    ApiUsageProvider,
    ApiUsageStatus,
    ApiUsageStore,
    CatalogEntry,
    MarketDataProvider,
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
    merge_catalog_market_data,
    normalize_symbol,
)
from portfolio_tracker.evaluator import GeminiStockEvaluator
from portfolio_tracker.firestore_store import (
    DEFAULT_API_USAGE_TTL_DAYS,
    AlertInboxStore,
    FirestoreConflictError,
    FirestoreLimitError,
    FirestoreNotFoundError,
    FirestorePortfolioStore,
    FirestoreStoreError,
    create_alert_inbox_store,
    create_api_usage_store,
    sanitize_usage_error_message,
)
from portfolio_tracker.gcs_catalog import (
    _to_utc,
    create_catalog_store,
    is_catalog_entry_fresh,
    resolve_catalog_max_age,
)
from portfolio_tracker.gcs_store import GcsPreconditionError, create_portfolio_store
from portfolio_tracker.market_data import (
    MarketDataError,
    StockNotFoundError,
    YFinanceMarketDataProvider,
)
from portfolio_tracker.portfolio_math import PortfolioMathError, valuate_portfolio

logger = logging.getLogger(__name__)


@runtime_checkable
class _SupportsMarketDataUpdate(Protocol):
    """Protocole interne pour les stores supportant une mise à jour marché atomique."""

    def update_market_data(
        self,
        stock: StockData,
        *,
        updated_at: datetime | None = None,
    ) -> CatalogEntry: ...

MONTHLY_JOB_SECRET_ENV_VAR = "MONTHLY_JOB_SECRET"
MONTHLY_JOB_SECRET_HEADER = "X-Job-Secret"
MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR = "MONTHLY_JOB_OIDC_AUDIENCE"
CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR = "CATALOG_REFRESH_OIDC_AUDIENCE"
MONTHLY_JOB_OIDC_EMAIL_ENV_VAR = "MONTHLY_JOB_OIDC_EMAIL"
ENABLE_DOCS_ENV_VAR = "PORTFOLIO_ENABLE_DOCS"
LOG_LEVEL_ENV_VAR = "PORTFOLIO_LOG_LEVEL"
CLOUD_RUN_SERVICE_ENV_VAR = "K_SERVICE"
CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR = "PORTFOLIO_CATALOG_MAX_AGE_DAYS"
CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR = "PORTFOLIO_CATALOG_PRICE_DELTA_PCT"
CATALOG_GEMINI_MAX_AGE_DAYS = 7
CATALOG_GEMINI_PRICE_DELTA_PCT = 5.0
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' https://accounts.google.com/gsi/client; "
    "frame-src https://accounts.google.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://accounts.google.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "connect-src 'self' https://accounts.google.com; "
    "img-src 'self' data:; "
    "frame-ancestors 'none'"
)
AI_COOLDOWN_SECONDS_ENV_VAR = "PORTFOLIO_AI_COOLDOWN_SECONDS"
DEFAULT_AI_COOLDOWN_SECONDS = 30.0
AUTH_RATE_LIMIT_MAX_ENV_VAR = "PORTFOLIO_AUTH_RATE_LIMIT_MAX"
AUTH_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR = "PORTFOLIO_AUTH_RATE_LIMIT_WINDOW_SECONDS"
DEFAULT_AUTH_RATE_LIMIT_MAX = 10
DEFAULT_AUTH_RATE_LIMIT_WINDOW_SECONDS = 60.0
SEARCH_RATE_LIMIT_MAX_ENV_VAR = "PORTFOLIO_SEARCH_RATE_LIMIT_MAX"
SEARCH_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR = "PORTFOLIO_SEARCH_RATE_LIMIT_WINDOW_SECONDS"
DEFAULT_SEARCH_RATE_LIMIT_MAX = 20
DEFAULT_SEARCH_RATE_LIMIT_WINDOW_SECONDS = 60.0
PORTFOLIO_RATE_LIMIT_MAX_ENV_VAR = "PORTFOLIO_READ_RATE_LIMIT_MAX"
PORTFOLIO_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR = "PORTFOLIO_READ_RATE_LIMIT_WINDOW_SECONDS"
DEFAULT_PORTFOLIO_RATE_LIMIT_MAX = 30
DEFAULT_PORTFOLIO_RATE_LIMIT_WINDOW_SECONDS = 60.0
GOOGLE_OAUTH_CLIENT_ID_ENV_VAR = "GOOGLE_OAUTH_CLIENT_ID"
PWA_SESSION_SECRET_ENV_VAR = "PWA_SESSION_SECRET"
MIN_PWA_SESSION_SECRET_LENGTH = 32
PWA_INVITE_CODE_ENV_VAR = "PWA_INVITE_CODE"
PWA_MAX_PROFILES_ENV_VAR = "PWA_MAX_PROFILES"
DEFAULT_PWA_MAX_PROFILES = 5
PWA_SESSION_COOKIE_NAME = "pt_session"
PWA_SESSION_TTL_SECONDS = 7 * 24 * 3600
PORTFOLIO_FRONTEND_DIR_ENV_VAR = "PORTFOLIO_FRONTEND_DIR"
TICKER_INDEX_PATH = Path(__file__).resolve().parent / "data" / "ticker_index.json"
TICKER_INDEX_CACHE_TTL_SECONDS = 3600.0
ZERO_SHARES_EPSILON = 1e-9
MAX_OPTIMISTIC_SAVE_RETRIES = 3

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


def _resolve_non_negative_float(
    value: float | None,
    *,
    env_var: str,
    default: float,
) -> float:
    """Résout une durée en secondes finie >= 0 depuis un paramètre explicite ou l'environnement."""
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{env_var} doit être un nombre fini >= 0 (reçu : {value!r}).")
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0.0:
            raise ValueError(f"{env_var} doit être un nombre fini >= 0 (reçu : {value!r}).")
        return seconds

    raw_seconds = os.environ.get(env_var, "").strip()
    if not raw_seconds:
        return default

    try:
        seconds = float(raw_seconds)
    except ValueError as exc:
        raise ValueError(
            f"{env_var} doit être un nombre fini >= 0 (reçu : {raw_seconds!r})."
        ) from exc

    if not math.isfinite(seconds) or seconds < 0.0:
        raise ValueError(f"{env_var} doit être un nombre fini >= 0 (reçu : {raw_seconds!r}).")
    return seconds


def resolve_ai_cooldown_seconds(cooldown_seconds: float | None = None) -> float:
    """Résout le délai minimal (en secondes) entre deux commandes IA par utilisateur."""
    return _resolve_non_negative_float(
        cooldown_seconds,
        env_var=AI_COOLDOWN_SECONDS_ENV_VAR,
        default=DEFAULT_AI_COOLDOWN_SECONDS,
    )


def _resolve_non_negative_int(
    value: int | None,
    *,
    env_var: str,
    default: int,
) -> int:
    """Résout un entier >= 0 depuis un paramètre explicite ou l'environnement."""
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{env_var} doit être un entier >= 0 (reçu : {value!r}).")
        return value

    raw_value = os.environ.get(env_var, "").strip()
    if not raw_value:
        return default

    try:
        parsed = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{env_var} doit être un entier >= 0 (reçu : {raw_value!r}).") from exc

    if parsed < 0:
        raise ValueError(f"{env_var} doit être un entier >= 0 (reçu : {raw_value!r}).")
    return parsed


def resolve_auth_rate_limit_max(max_requests: int | None = None) -> int:
    """Résout le nombre maximal de requêtes d'authentification par fenêtre et par IP."""
    return _resolve_non_negative_int(
        max_requests,
        env_var=AUTH_RATE_LIMIT_MAX_ENV_VAR,
        default=DEFAULT_AUTH_RATE_LIMIT_MAX,
    )


def resolve_auth_rate_limit_window_seconds(window_seconds: float | None = None) -> float:
    """Résout la durée (en secondes) de la fenêtre glissante pour l'authentification."""
    return _resolve_non_negative_float(
        window_seconds,
        env_var=AUTH_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
        default=DEFAULT_AUTH_RATE_LIMIT_WINDOW_SECONDS,
    )


def resolve_search_rate_limit_max(max_requests: int | None = None) -> int:
    """Résout le nombre maximal de recherches d'actions par fenêtre et par profil."""
    return _resolve_non_negative_int(
        max_requests,
        env_var=SEARCH_RATE_LIMIT_MAX_ENV_VAR,
        default=DEFAULT_SEARCH_RATE_LIMIT_MAX,
    )


def resolve_search_rate_limit_window_seconds(window_seconds: float | None = None) -> float:
    """Résout la durée (en secondes) de la fenêtre glissante pour la recherche d'actions."""
    return _resolve_non_negative_float(
        window_seconds,
        env_var=SEARCH_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
        default=DEFAULT_SEARCH_RATE_LIMIT_WINDOW_SECONDS,
    )


def resolve_portfolio_rate_limit_max(max_requests: int | None = None) -> int:
    """Résout le nombre maximal de lectures du portefeuille par fenêtre et par profil."""
    return _resolve_non_negative_int(
        max_requests,
        env_var=PORTFOLIO_RATE_LIMIT_MAX_ENV_VAR,
        default=DEFAULT_PORTFOLIO_RATE_LIMIT_MAX,
    )


def resolve_portfolio_rate_limit_window_seconds(window_seconds: float | None = None) -> float:
    """Résout la durée (en secondes) de la fenêtre glissante pour GET /api/portfolio."""
    return _resolve_non_negative_float(
        window_seconds,
        env_var=PORTFOLIO_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
        default=DEFAULT_PORTFOLIO_RATE_LIMIT_WINDOW_SECONDS,
    )


def _has_valid_price(stock: StockData) -> bool:
    """Indique si le titre possède un cours fini et positif ou nul."""
    return stock.price is not None and math.isfinite(stock.price) and stock.price >= 0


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

    if existing is None or existing.evaluation is None:
        return True, "missing"

    # Normalisation UTC pour comparer sans erreur des datetimes naïfs ou avec fuseau.
    eval_timestamp = existing.evaluation_updated_at or existing.updated_at
    if _to_utc(now) - _to_utc(eval_timestamp) >= timedelta(days=resolved_max_age_days):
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


class _TrackedMarketDataProvider:
    """Enveloppe de MarketDataProvider journalisant les appels yfinance réels (hors cache)."""

    def __init__(
        self,
        inner: MarketDataProvider,
        *,
        operation: str,
        actor_type: ApiUsageActorType,
        actor_id: str,
        record_usage: Callable[..., None],
    ) -> None:
        self._inner = inner
        self._operation = operation
        self._actor_type = actor_type
        self._actor_id = actor_id
        self._record_usage = record_usage

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        normalized = symbol.strip().upper()
        symbols = [normalized] if normalized else []
        started = time.perf_counter()
        try:
            stock = self._inner.get(symbol, force_refresh=force_refresh)
        except Exception as exc:
            duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
            self._record_usage(
                provider="yfinance",
                operation=self._operation,
                actor_type=self._actor_type,
                actor_id=self._actor_id,
                symbols=symbols,
                status="error",
                error_type=type(exc).__name__,
                error_message=str(exc),
                duration_ms=duration_ms,
            )
            raise

        cache_hit_fn = getattr(self._inner, "last_call_was_cache_hit", None)
        if callable(cache_hit_fn) and cache_hit_fn():
            return stock

        duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        self._record_usage(
            provider="yfinance",
            operation=self._operation,
            actor_type=self._actor_type,
            actor_id=self._actor_id,
            symbols=symbols,
            status="success",
            duration_ms=duration_ms,
        )
        return stock


def _dispatch_refresh_alerts(
    *,
    profiles: Sequence[PortfolioProfile],
    previous_entries: Mapping[str, CatalogEntry | None],
    current_entries: Mapping[str, CatalogEntry],
    get_alert_state_store: Callable[[], AlertStateStore],
    get_alert_inbox_store: Callable[[], AlertInboxStore] | None = None,
) -> dict[str, Any]:
    """Évalue et enregistre l'état des alertes passives par profil sans faire échouer le job."""
    triggered_count = 0
    skipped_count = 0
    alert_errors: list[str] = []

    if not current_entries:
        return {"sent": 0, "triggered": triggered_count, "skipped": skipped_count, "errors": alert_errors}

    now = datetime.now(UTC)
    resolved_alert_store: AlertStateStore | None = None
    resolved_inbox_store: AlertInboxStore | None = None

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

            resolved_alert_store.save_state(profile.id, updated_state)
            if get_alert_inbox_store is not None:
                if resolved_inbox_store is None:
                    resolved_inbox_store = get_alert_inbox_store()
                resolved_inbox_store.append_alerts(profile.id, triggered, now=now)
            triggered_count += len(triggered)
        except Exception as exc:
            logger.warning(
                "Échec d'évaluation des alertes passives pour le profil %s (%s) : %s",
                profile.id,
                type(exc).__name__,
                exc,
            )
            alert_errors.append(f"{profile.id}: échec d'évaluation des alertes")

    return {"sent": 0, "triggered": triggered_count, "skipped": skipped_count, "errors": alert_errors}


def resolve_pwa_max_profiles(max_profiles: int | None = None) -> int:
    """Résout le plafond maximal de profils PWA depuis l'argument, l'env ou le défaut."""
    if max_profiles is not None:
        if isinstance(max_profiles, bool) or not isinstance(max_profiles, int) or max_profiles <= 0:
            raise ValueError(
                f"{PWA_MAX_PROFILES_ENV_VAR} doit être un entier strictement positif "
                f"(reçu : {max_profiles!r})."
            )
        return max_profiles

    raw_max = os.environ.get(PWA_MAX_PROFILES_ENV_VAR, "").strip()
    if not raw_max:
        return DEFAULT_PWA_MAX_PROFILES
    try:
        parsed = int(raw_max)
    except ValueError as exc:
        raise ValueError(
            f"{PWA_MAX_PROFILES_ENV_VAR} doit être un entier strictement positif "
            f"(reçu : {raw_max!r})."
        ) from exc
    if parsed <= 0:
        raise ValueError(
            f"{PWA_MAX_PROFILES_ENV_VAR} doit être un entier strictement positif "
            f"(reçu : {raw_max!r})."
        )
    return parsed


def _resolve_frontend_dir(frontend_dir: str | Path | None = None) -> Path | None:
    """Retourne le dossier de build frontend s'il existe avec index.html, sinon None."""
    if frontend_dir is not None:
        candidate = Path(frontend_dir)
    else:
        raw_env = os.environ.get(PORTFOLIO_FRONTEND_DIR_ENV_VAR, "").strip()
        candidate = Path(raw_env) if raw_env else Path(__file__).resolve().parents[2] / "frontend" / "dist"
    resolved = candidate.resolve()
    if resolved.is_dir() and (resolved / "index.html").is_file():
        return resolved
    return None


def _normalize_origin_url(raw_url: str) -> tuple[str, str, int | None] | None:
    """Extrait (schéma, hôte, port) normalisé d'une URL Origin/Referer, ou None si invalide."""
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    return (scheme, hostname, port)


def _is_cloud_run_runtime() -> bool:
    """Indique si l'application s'exécute sur Cloud Run (K_SERVICE défini)."""
    return bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())


def _is_https_request(request: Request) -> bool:
    """Détermine si la requête cliente est servie en HTTPS."""
    if request.url.scheme.lower() == "https":
        return True
    if _is_cloud_run_runtime():
        forwarded_proto = (
            request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        )
        return forwarded_proto == "https"
    return False


def _is_same_origin_api_request(request: Request) -> bool:
    """Vérifie Origin/Referer sur les requêtes mutantes /api/* pour bloquer le CSRF."""
    if request.method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return True
    if not request.url.path.startswith("/api/"):
        return True

    if "origin" in request.headers:
        candidate_raw = request.headers["origin"]
    elif "referer" in request.headers:
        candidate_raw = request.headers["referer"]
    else:
        return False

    candidate_origin = _normalize_origin_url(candidate_raw)
    if candidate_origin is None:
        return False

    # Les en-têtes X-Forwarded-* ne sont fiables que derrière le proxy Cloud Run (K_SERVICE).
    trust_proxy_headers = _is_cloud_run_runtime()
    forwarded_proto = (
        request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        if trust_proxy_headers
        else ""
    )
    expected_scheme = forwarded_proto or request.url.scheme.lower()
    forwarded_host = (
        request.headers.get("x-forwarded-host", "").split(",", 1)[0].strip().lower()
        if trust_proxy_headers
        else ""
    )
    host_header = request.headers.get("host", "").split(",", 1)[0].strip().lower()
    expected_host = forwarded_host or host_header or (request.url.netloc or "").lower()
    expected_origin = _normalize_origin_url(f"{expected_scheme}://{expected_host}")
    if expected_origin is None:
        return False
    return candidate_origin == expected_origin


def _is_secure_cookie_request(request: Request) -> bool:
    """Détermine si le cookie de session doit porter l'attribut Secure (True hors localhost)."""
    forwarded_proto = (
        request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    )
    if forwarded_proto == "https" or request.url.scheme == "https":
        return True
    hostname = (request.url.hostname or "").strip().lower()
    if hostname in {"localhost", "127.0.0.1", "::1", "testserver", ""}:
        return False
    return True


def _sign_session_token(
    profile_id: str,
    secret: str,
    *,
    now: float | None = None,
    ttl_seconds: int = PWA_SESSION_TTL_SECONDS,
) -> str:
    """Signe un jeton de session HMAC-SHA256 contenant l'identifiant de profil et son expiration."""
    issued_at = int(time.time() if now is None else now)
    payload = json.dumps(
        {"pid": profile_id, "exp": issued_at + ttl_seconds},
        separators=(",", ":"),
    ).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    signature = hmac.new(
        secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    sig_b64 = base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")
    return f"{payload_b64}.{sig_b64}"


def _verify_session_token(
    token: str,
    secret: str,
    *,
    now: float | None = None,
) -> str | None:
    """Vérifie la signature HMAC-SHA256 et l'expiration d'un jeton de session."""
    if not token or not secret or "." not in token:
        return None
    payload_b64, _, sig_b64 = token.partition(".")
    if not payload_b64 or not sig_b64:
        return None
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).rstrip(b"=").decode("ascii")
    if not _constant_time_equals(sig_b64, expected_b64):
        return None
    try:
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    exp = data.get("exp")
    if not isinstance(pid, str) or not pid.strip():
        return None
    if isinstance(exp, bool) or not isinstance(exp, int):
        return None
    current_ts = int(time.time() if now is None else now)
    if exp <= current_ts:
        return None
    return pid


def _generate_unique_profile_id(name: str, email: str, existing_ids: set[str]) -> str:
    """Génère un identifiant slug unique côté serveur pour un nouveau profil."""
    raw_base = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not raw_base:
        raw_base = re.sub(r"[^a-z0-9]+", "-", email.split("@", 1)[0].lower()).strip("-")
    base = (raw_base or "user")[:32].strip("-") or "user"
    if base not in existing_ids:
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing_ids:
        suffix += 1
    return f"{base}-{suffix}"


def _serialize_profile(profile: PortfolioProfile) -> dict[str, Any]:
    """Sérialise un profil sans exposer les autres profils ni les données internes."""
    return {
        "id": profile.id,
        "name": profile.name,
        "email": profile.email,
        "strategy": profile.strategy,
        "max_position_pct": profile.max_position_pct,
        "base_currency": profile.base_currency,
        "account_type": profile.account_type,
        "include_etfs": profile.include_etfs,
        "alerts": profile.alerts.model_dump(mode="json"),
    }


def _serialize_catalog_eval_summary(entry: CatalogEntry | None) -> dict[str, Any] | None:
    """Sérialise le résumé d'évaluation catalogue pour les listes de positions."""
    if entry is None or entry.evaluation is None:
        return None
    eval_timestamp = entry.evaluation_updated_at or entry.updated_at
    return {
        "verdict": entry.evaluation.verdict,
        "score": entry.evaluation.score,
        "breakdown": (
            entry.evaluation.breakdown.model_dump(mode="json")
            if entry.evaluation.breakdown is not None
            else None
        ),
        "comment": entry.evaluation.comment,
        "summary": entry.evaluation.summary,
        "updated_at": eval_timestamp.isoformat(),
    }


def _load_static_ticker_index(index_path: Path = TICKER_INDEX_PATH) -> list[dict[str, str]]:
    """Charge l'index statique embarqué des tickers (Actions & ETF)."""
    if not index_path.is_file():
        logger.warning("Index statique des tickers introuvable : %s", index_path)
        return []
    try:
        raw = json.loads(index_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Impossible de charger l'index statique des tickers : %s", exc)
        return []
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        symbol = str(item.get("s", "")).strip().upper()
        name = str(item.get("n", "")).strip()
        if not symbol or not name:
            continue
        entries.append(
            {
                "s": symbol,
                "n": name,
                "e": str(item.get("e", "")).strip(),
                "t": str(item.get("t", "EQUITY")).strip() or "EQUITY",
            }
        )
    return entries


class _GoogleAuthRequest(BaseModel):
    id_token: str

    @field_validator("id_token", mode="before")
    @classmethod
    def _require_token(cls, value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("id_token ne peut pas être vide.")
        return value.strip()


class _RegisterRequest(BaseModel):
    id_token: str
    name: str = Field(max_length=80)
    strategy: str = Field(max_length=500)
    max_position_pct: float = Field(default=25.0, gt=0, le=100)
    base_currency: str | None = None
    account_type: AccountType = "CTO_PEA"
    include_etfs: bool = True
    invite_code: str | None = None

    @field_validator("id_token", "name", "strategy", mode="before")
    @classmethod
    def _require_non_empty(cls, value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Ce champ ne peut pas être vide.")
        return value.strip()

    @field_validator("max_position_pct", mode="before")
    @classmethod
    def _reject_bool_pct(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("max_position_pct doit être un nombre.")
        return value


class _PositionTradeRequest(BaseModel):
    symbol: str
    quantity: float = Field(gt=0)

    @field_validator("symbol", mode="before")
    @classmethod
    def _validate_sym(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")

    @field_validator("quantity", mode="before")
    @classmethod
    def _validate_qty(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("quantity doit être un nombre strictement positif.")
        if isinstance(value, (int, float)) and not math.isfinite(float(value)):
            raise ValueError("quantity doit être un nombre fini.")
        return value


class _WatchRequest(BaseModel):
    symbol: str

    @field_validator("symbol", mode="before")
    @classmethod
    def _validate_sym(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")


class _AdviseRequest(BaseModel):
    budget_amount: float | None = Field(default=None, gt=0)

    @field_validator("budget_amount", mode="before")
    @classmethod
    def _validate_budget(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("budget_amount doit être un nombre.")
        if isinstance(value, (int, float)) and not math.isfinite(float(value)):
            raise ValueError("budget_amount doit être un nombre fini.")
        return value


class _ProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    strategy: str | None = Field(default=None, max_length=500)
    max_position_pct: float | None = Field(default=None, gt=0, le=100)
    base_currency: str | None = None
    account_type: AccountType | None = None
    include_etfs: bool | None = None

    @field_validator("name", "strategy", mode="before")
    @classmethod
    def _require_non_empty_if_provided(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Ce champ ne peut pas être vide.")
        return value.strip()

    @field_validator("max_position_pct", mode="before")
    @classmethod
    def _reject_bool_pct(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("max_position_pct doit être un nombre.")
        return value


class _AlertSettingsUpdateRequest(BaseModel):
    enabled: bool | None = None
    notify_rebalance: bool | None = None
    notify_watch: bool | None = None
    score_drop_threshold: int | None = Field(default=None, ge=1, le=100)
    cooldown_hours: int | None = Field(default=None, ge=0)

    @field_validator("score_drop_threshold", "cooldown_hours", mode="before")
    @classmethod
    def _reject_bool_numbers(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("Ce paramètre doit être un nombre.")
        return value


class _AlertAckRequest(BaseModel):
    alert_ids: list[str] | None = None


class _ProfileAiCooldown:
    """Limiteur de débit IA thread-safe isolé par identifiant de profil."""

    def __init__(
        self,
        get_cooldown_seconds: Callable[[], float],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._get_cooldown_seconds = get_cooldown_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._last_call: dict[str, float] = {}

    def acquire(self, profile_id: str) -> float | None:
        """Tente de réserver un créneau IA ; retourne le délai d'attente en secondes si refusé."""
        cooldown = self._get_cooldown_seconds()
        now = self._clock()
        with self._lock:
            if profile_id in self._in_flight:
                return max(1.0, cooldown)
            if cooldown > 0:
                last = self._last_call.get(profile_id)
                if last is not None:
                    elapsed = now - last
                    if elapsed < cooldown:
                        return max(1.0, cooldown - elapsed)
            self._in_flight.add(profile_id)
            return None

    def release(self, profile_id: str, *, record_success: bool) -> None:
        now = self._clock()
        with self._lock:
            self._in_flight.discard(profile_id)
            if record_success:
                self._last_call[profile_id] = now


def _extract_client_ip(request: Request) -> str:
    """Extrait l'adresse IP client depuis X-Forwarded-For ou request.client.host."""
    forwarded_for = request.headers.get("x-forwarded-for", "").strip()
    if forwarded_for:
        # Cloud Run / GFE ajoute l'IP réelle en fin d'en-tête ; les valeurs en tête sont spoofables.
        for segment in reversed(forwarded_for.split(",")):
            ip = segment.strip()
            if ip:
                return ip
    if request.client is not None and request.client.host:
        host = request.client.host.strip()
        if host:
            return host
    return "unknown"


class _SlidingWindowRateLimiter:
    """Limiteur de débit thread-safe à fenêtre glissante par clé (ex. IP client)."""

    def __init__(
        self,
        get_max_requests: Callable[[], int],
        get_window_seconds: Callable[[], float],
        *,
        clock: Callable[[], float] = time.monotonic,
        max_entries: int = 4096,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries doit être >= 1.")
        self._get_max_requests = get_max_requests
        self._get_window_seconds = get_window_seconds
        self._clock = clock
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def _evict_expired_locked(self, cutoff: float) -> None:
        """Purge les clés dont tous les horodatages sont expirés."""
        expired_keys: list[str] = []
        for entry_key, entry_timestamps in self._hits.items():
            while entry_timestamps and entry_timestamps[0] <= cutoff:
                entry_timestamps.popleft()
            if not entry_timestamps:
                expired_keys.append(entry_key)
        for entry_key in expired_keys:
            del self._hits[entry_key]

    def check_and_record(self, key: str) -> float | None:
        """Enregistre une requête ou retourne le délai Retry-After (en s) si dépassé."""
        max_requests = self._get_max_requests()
        window_seconds = self._get_window_seconds()
        if max_requests <= 0 or window_seconds <= 0.0:
            return None

        now = self._clock()
        cutoff = now - window_seconds
        with self._lock:
            timestamps = self._hits.get(key)
            if timestamps is not None:
                while timestamps and timestamps[0] <= cutoff:
                    timestamps.popleft()
                if not timestamps:
                    self._hits.pop(key, None)
                    timestamps = None

            if timestamps is not None:
                self._hits.move_to_end(key)
                if len(timestamps) >= max_requests:
                    wait_seconds = timestamps[0] + window_seconds - now
                    return max(1.0, wait_seconds)
            else:
                if len(self._hits) >= self._max_entries:
                    self._evict_expired_locked(cutoff)
                while len(self._hits) >= self._max_entries:
                    self._hits.popitem(last=False)
                timestamps = deque()
                self._hits[key] = timestamps

            timestamps.append(now)
            return None


def create_app(
    *,
    store: PortfolioStore | None = None,
    catalog_store: StockCatalogStore | None = None,
    alert_state_store: AlertStateStore | None = None,
    alert_inbox_store: AlertInboxStore | None = None,
    api_usage_store: ApiUsageStore | None = None,
    market_data: MarketDataProvider | None = None,
    evaluator: StockEvaluator | None = None,
    suggester: StockSuggester | None = None,
    advisor: StockAdvisor | None = None,
    monthly_job_secret: str | None = None,
    monthly_job_oidc_audience: str | None = None,
    catalog_refresh_oidc_audience: str | None = None,
    monthly_job_oidc_email: str | None = None,
    oidc_verifier: OidcTokenVerifier | None = None,
    catalog_max_age: timedelta | None = None,
    ai_cooldown_seconds: float | None = None,
    enable_docs: bool | None = None,
    google_oauth_client_id: str | None = None,
    pwa_session_secret: str | None = None,
    pwa_invite_code: str | None = None,
    pwa_max_profiles: int | None = None,
    auth_rate_limit_max: int | None = None,
    auth_rate_limit_window_seconds: float | None = None,
    search_rate_limit_max: int | None = None,
    search_rate_limit_window_seconds: float | None = None,
    portfolio_rate_limit_max: int | None = None,
    portfolio_rate_limit_window_seconds: float | None = None,
    frontend_dir: str | Path | None = None,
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

    @application.middleware("http")
    async def add_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Applique la protection CSRF sur /api/* et ajoute les en-têtes de sécurité HTTP."""
        if not _is_same_origin_api_request(request):
            response: Response = JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "Origine de requête non autorisée."},
            )
        else:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store, private")
        if _is_https_request(request):
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response

    cached_store: PortfolioStore | None = store
    cached_catalog_store: StockCatalogStore | None = catalog_store
    cached_alert_state_store: AlertStateStore | None = alert_state_store
    cached_alert_inbox_store: AlertInboxStore | None = alert_inbox_store
    cached_api_usage_store: ApiUsageStore | None = api_usage_store
    cached_market_data: MarketDataProvider | None = market_data
    cached_evaluator: StockEvaluator | None = evaluator
    cached_suggester: StockSuggester | None = suggester
    cached_advisor: StockAdvisor | None = advisor
    cached_gemini_fallback: Any = None
    deps_lock = threading.RLock()
    monthly_run_lock = threading.Lock()
    catalog_refresh_lock = threading.Lock()
    ticker_index_lock = threading.Lock()
    ticker_index_cache: tuple[float, list[dict[str, str]]] | None = None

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

    def _get_alert_inbox_store() -> AlertInboxStore:
        nonlocal cached_alert_inbox_store
        with deps_lock:
            if cached_alert_inbox_store is None:
                cached_alert_inbox_store = create_alert_inbox_store()
            return cached_alert_inbox_store

    def _get_api_usage_store() -> ApiUsageStore:
        nonlocal cached_api_usage_store
        with deps_lock:
            if cached_api_usage_store is None:
                cached_api_usage_store = create_api_usage_store()
            return cached_api_usage_store

    def _record_api_usage(
        *,
        provider: ApiUsageProvider,
        operation: str,
        actor_type: ApiUsageActorType,
        actor_id: str,
        symbols: Sequence[str],
        status: ApiUsageStatus,
        duration_ms: int,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = datetime.now(UTC)
        try:
            log = ApiUsageLog(
                timestamp=now,
                provider=provider,
                operation=operation,
                actor_type=actor_type,
                actor_id=actor_id,
                symbols=list(symbols),
                status=status,
                error_type=error_type,
                error_message=sanitize_usage_error_message(error_message),
                duration_ms=max(0, duration_ms),
                expire_at=now + timedelta(days=DEFAULT_API_USAGE_TTL_DAYS),
            )
            _get_api_usage_store().record_call(log)
        except Exception as exc:
            logger.warning(
                "Impossible d'enregistrer le log de télémétrie API (%s) : %s",
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )

    def _track_market_data(
        *,
        operation: str,
        actor_type: ApiUsageActorType,
        actor_id: str,
        provider: MarketDataProvider | None = None,
    ) -> MarketDataProvider:
        inner = provider if provider is not None else _get_market_data()
        return _TrackedMarketDataProvider(
            inner,
            operation=operation,
            actor_type=actor_type,
            actor_id=actor_id,
            record_usage=_record_api_usage,
        )

    def _call_with_usage_tracking(
        *,
        provider: ApiUsageProvider,
        operation: str,
        actor_type: ApiUsageActorType,
        actor_id: str,
        symbols: Sequence[str],
        fn: Callable[[], Any],
    ) -> Any:
        started = time.perf_counter()
        try:
            result = fn()
        except Exception as exc:
            duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
            _record_api_usage(
                provider=provider,
                operation=operation,
                actor_type=actor_type,
                actor_id=actor_id,
                symbols=symbols,
                status="error",
                error_type=type(exc).__name__,
                error_message=str(exc),
                duration_ms=duration_ms,
            )
            raise
        duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        _record_api_usage(
            provider=provider,
            operation=operation,
            actor_type=actor_type,
            actor_id=actor_id,
            symbols=symbols,
            status="success",
            duration_ms=duration_ms,
        )
        return result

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

    def _get_auth_rate_limit_max() -> int:
        return resolve_auth_rate_limit_max(auth_rate_limit_max)

    def _get_auth_rate_limit_window_seconds() -> float:
        return resolve_auth_rate_limit_window_seconds(auth_rate_limit_window_seconds)

    def _get_search_rate_limit_max() -> int:
        return resolve_search_rate_limit_max(search_rate_limit_max)

    def _get_search_rate_limit_window_seconds() -> float:
        return resolve_search_rate_limit_window_seconds(search_rate_limit_window_seconds)

    def _get_portfolio_rate_limit_max() -> int:
        return resolve_portfolio_rate_limit_max(portfolio_rate_limit_max)

    def _get_portfolio_rate_limit_window_seconds() -> float:
        return resolve_portfolio_rate_limit_window_seconds(portfolio_rate_limit_window_seconds)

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

    @application.get("/health")
    def health() -> dict[str, str]:
        """Sonde de santé Cloud Run."""
        return {"status": "ok"}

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
            resolved_market_data = (
                _track_market_data(
                    operation="catalog_refresh",
                    actor_type="job",
                    actor_id="job:refresh-catalog",
                )
                if active_symbols
                else None
            )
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
                    if not _has_valid_price(fresh_stock):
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
                        market_updated_at=now,
                        evaluation_updated_at=existing.evaluation_updated_at,
                    )
                    gemini_skipped += 1
                    continue

                try:
                    evaluation = _call_with_usage_tracking(
                        provider="gemini",
                        operation="catalog_refresh",
                        actor_type="job",
                        actor_id="job:refresh-catalog",
                        symbols=[symbol],
                        fn=lambda: resolved_evaluator.evaluate(fresh_stock),
                    )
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
                        market_updated_at=now,
                        evaluation_updated_at=now,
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
            get_alert_inbox_store=_get_alert_inbox_store,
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
        """Exécute l'analyse mensuelle de tous les profils et met à jour le catalogue."""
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
            resolved_market_data = _track_market_data(
                operation="monthly_run",
                actor_type="job",
                actor_id="job:monthly-run",
            )
            resolved_evaluator = _get_evaluator()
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
                        if not _has_valid_price(stock):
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
                valuate_portfolio(valuation_profile, valuation_provider)

                for symbol in symbols:
                    if symbol in symbol_errors:
                        continue
                    existing_entry = profile_entries.get(symbol)
                    if existing_entry is not None and existing_entry.evaluation is not None:
                        evaluations.append(existing_entry.evaluation)
                        continue

                    stock = profile_stocks[symbol]
                    try:
                        evaluation = _call_with_usage_tracking(
                            provider="gemini",
                            operation="monthly_run",
                            actor_type="job",
                            actor_id="job:monthly-run",
                            symbols=[symbol],
                            fn=lambda: resolved_evaluator.evaluate(stock),
                        )
                        eval_now = datetime.now(UTC)
                        new_entry = CatalogEntry(
                            symbol=symbol,
                            stock=stock,
                            evaluation=evaluation,
                            updated_at=eval_now,
                            market_updated_at=eval_now,
                            evaluation_updated_at=eval_now,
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
                            break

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

    # ------------------------------------------------------------------
    # API REST PWA (/api/*) & Auth Google Sign-In
    # ------------------------------------------------------------------
    ai_cooldown = _ProfileAiCooldown(_get_ai_cooldown_seconds)
    auth_rate_limiter = _SlidingWindowRateLimiter(
        _get_auth_rate_limit_max,
        _get_auth_rate_limit_window_seconds,
    )
    search_rate_limiter = _SlidingWindowRateLimiter(
        _get_search_rate_limit_max,
        _get_search_rate_limit_window_seconds,
    )
    portfolio_rate_limiter = _SlidingWindowRateLimiter(
        _get_portfolio_rate_limit_max,
        _get_portfolio_rate_limit_window_seconds,
    )

    def _enforce_rate_limit(
        limiter: _SlidingWindowRateLimiter,
        key: str,
        message_prefix: str,
    ) -> None:
        wait_seconds = limiter.check_and_record(key)
        if wait_seconds is not None:
            retry_after = max(1, math.ceil(wait_seconds))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"{message_prefix} Réessayez dans {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    def _enforce_auth_rate_limit(request: Request) -> None:
        _enforce_rate_limit(
            auth_rate_limiter,
            _extract_client_ip(request),
            "Trop de tentatives d'authentification.",
        )

    def _enforce_search_rate_limit(profile: PortfolioProfile) -> None:
        _enforce_rate_limit(
            search_rate_limiter,
            profile.id,
            "Trop de recherches d'actions.",
        )

    def _enforce_portfolio_rate_limit(profile: PortfolioProfile) -> None:
        _enforce_rate_limit(
            portfolio_rate_limiter,
            profile.id,
            "Trop de rafraîchissements du portefeuille.",
        )

    def _get_google_oauth_client_id() -> str:
        if google_oauth_client_id is not None:
            return google_oauth_client_id.strip()
        return os.environ.get(GOOGLE_OAUTH_CLIENT_ID_ENV_VAR, "").strip()

    def _get_pwa_session_secret() -> str:
        if pwa_session_secret is not None:
            return pwa_session_secret.strip()
        return os.environ.get(PWA_SESSION_SECRET_ENV_VAR, "").strip()

    def _get_pwa_invite_code() -> str:
        if pwa_invite_code is not None:
            return pwa_invite_code.strip()
        return os.environ.get(PWA_INVITE_CODE_ENV_VAR, "").strip()

    def _get_pwa_max_profiles() -> int:
        return resolve_pwa_max_profiles(pwa_max_profiles)

    def _verify_google_id_token(raw_token: str) -> str:
        client_id = _get_google_oauth_client_id()
        if not client_id:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentification Google non configurée.",
            )
        verifier = oidc_verifier or _verify_google_oidc_token
        try:
            claims = verifier(raw_token, client_id)
        except Exception as exc:
            logger.warning("Jeton Google Sign-In refusé (%s).", type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Jeton Google invalide ou expiré.",
            ) from exc

        issuer = claims.get("iss")
        email = claims.get("email")
        email_verified = claims.get("email_verified")
        if (
            (issuer is not None and issuer not in _GOOGLE_OIDC_ISSUERS)
            or email_verified is not True
            or not isinstance(email, str)
            or not email.strip()
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Adresse e-mail Google non vérifiée ou invalide.",
            )
        return email.strip().lower()

    def _ensure_valid_session_secret_length(secret: str) -> None:
        if secret and len(secret) < MIN_PWA_SESSION_SECRET_LENGTH:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"Secret de session PWA trop court "
                    f"(minimum {MIN_PWA_SESSION_SECRET_LENGTH} caractères)."
                ),
            )

    def _set_session_cookie(response: Response, request: Request, profile_id: str) -> None:
        secret = _get_pwa_session_secret()
        if not secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Secret de session PWA non configuré.",
            )
        _ensure_valid_session_secret_length(secret)
        signed = _sign_session_token(profile_id, secret)
        response.set_cookie(
            key=PWA_SESSION_COOKIE_NAME,
            value=signed,
            max_age=PWA_SESSION_TTL_SECONDS,
            httponly=True,
            secure=_is_secure_cookie_request(request),
            samesite="lax",
            path="/",
        )

    def _get_authenticated_profile(request: Request) -> PortfolioProfile:
        secret = _get_pwa_session_secret()
        _ensure_valid_session_secret_length(secret)
        cookie_token = request.cookies.get(PWA_SESSION_COOKIE_NAME, "")
        if not secret or not cookie_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentification requise.",
            )
        profile_id = _verify_session_token(cookie_token, secret)
        if profile_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session invalide ou expirée.",
            )
        store_instance = _get_store()
        if isinstance(store_instance, FirestorePortfolioStore):
            try:
                profile = store_instance.get_profile(profile_id)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Profil introuvable pour cette session.",
                ) from exc
            except FirestoreStoreError as exc:
                logger.error("Erreur Firestore (get_profile) : %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
            except Exception as exc:
                logger.error(
                    "Impossible de charger le profil Firestore (%s) : %s",
                    type(exc).__name__,
                    exc,
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
        else:
            try:
                config, _ = store_instance.load_preferences()
            except Exception as exc:
                logger.error(
                    "Impossible de charger preferences.json (%s) : %s",
                    type(exc).__name__,
                    exc,
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc

            profile = next((item for item in config.profiles if item.id == profile_id), None)

        if profile is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Profil introuvable pour cette session.",
            )
        return profile

    def _mutate_authenticated_profile(
        profile_id: str,
        mutate: Callable[[PortfolioProfile, PreferencesConfig], PortfolioProfile],
        *,
        action_label: str,
    ) -> PortfolioProfile:
        store_instance = _get_store()
        if isinstance(store_instance, FirestorePortfolioStore):
            try:
                return store_instance.mutate_profile(
                    profile_id,
                    lambda current: mutate(current, PreferencesConfig(profiles=[current])),
                )
            except HTTPException:
                raise
            except FirestoreNotFoundError as exc:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Profil introuvable pour cette session.",
                ) from exc
            except (FirestoreConflictError, ValidationError) as exc:
                logger.warning(
                    "Conflit ou validation lors de la sauvegarde (%s) : %s",
                    action_label,
                    exc,
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Conflit ou données invalides lors de la sauvegarde.",
                ) from exc
            except FirestoreStoreError as exc:
                logger.error("Erreur Firestore (%s) : %s", action_label, exc)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Impossible d'enregistrer les modifications.",
                ) from exc
            except Exception as exc:
                logger.error("Erreur lors de la sauvegarde (%s) : %s", action_label, exc)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Impossible d'enregistrer les modifications.",
                ) from exc

        for attempt in range(MAX_OPTIMISTIC_SAVE_RETRIES + 1):
            try:
                config, version_token = store_instance.load_preferences()
            except Exception as exc:
                logger.error(
                    "Erreur de chargement preferences.json (%s) : %s",
                    action_label,
                    exc,
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Impossible de charger les préférences.",
                ) from exc

            current_profile = next((item for item in config.profiles if item.id == profile_id), None)
            if current_profile is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Profil introuvable pour cette session.",
                )

            updated_profile = mutate(current_profile, config)
            new_profiles = [
                updated_profile if item.id == profile_id else item for item in config.profiles
            ]
            try:
                updated_config = PreferencesConfig(profiles=new_profiles)
            except ValidationError as exc:
                logger.warning(
                    "Validation des préférences impossible (%s) : %s",
                    action_label,
                    exc,
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Données de profil invalides.",
                ) from exc

            try:
                store_instance.save_preferences(updated_config, version_token=version_token)
                return updated_profile
            except GcsPreconditionError as exc:
                if attempt >= MAX_OPTIMISTIC_SAVE_RETRIES:
                    logger.error(
                        "Conflit GCS persistant après %s (%s).",
                        action_label,
                        exc,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Conflit concurrentiel lors de la sauvegarde. Réessayez.",
                    ) from exc
                continue
            except Exception as exc:
                logger.error("Erreur lors de la sauvegarde (%s) : %s", action_label, exc)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Impossible d'enregistrer les modifications.",
                ) from exc

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Conflit concurrentiel lors de la sauvegarde.",
        )

    def _get_catalog_entry_safe(symbol: str) -> CatalogEntry | None:
        try:
            return _get_catalog_store().get_entry(symbol)
        except Exception as exc:
            logger.warning(
                "Lecture catalogue impossible pour %s (%s) : %s",
                symbol,
                type(exc).__name__,
                exc,
            )
            return None

    def _get_merged_ticker_index() -> list[dict[str, str]]:
        """Retourne l'index statique fusionné avec le catalogue (cache mémoire TTL 1h)."""
        nonlocal ticker_index_cache
        now_monotonic = time.monotonic()
        with ticker_index_lock:
            if ticker_index_cache is not None:
                cached_at, cached_items = ticker_index_cache
                if now_monotonic - cached_at < TICKER_INDEX_CACHE_TTL_SECONDS:
                    return cached_items

            static_entries = _load_static_ticker_index()
            seen_symbols = {item["s"] for item in static_entries}
            merged = list(static_entries)
            catalog_read_ok = True

            def _append_catalog_entry(sym: str, entry: CatalogEntry) -> None:
                seen_symbols.add(sym)
                merged.append(
                    {
                        "s": sym,
                        "n": entry.stock.name,
                        "e": "",
                        "t": entry.stock.quote_type or "EQUITY",
                    }
                )

            catalog_store = _get_catalog_store()
            list_entries = getattr(catalog_store, "list_entries", None)
            if callable(list_entries):
                # Lecture groupée en un seul stream Firestore pour éviter le schéma N+1.
                try:
                    catalog_entries = list_entries()
                except Exception as exc:
                    catalog_read_ok = False
                    logger.warning(
                        "Impossible de lister le catalogue pour l'index tickers (%s) : %s",
                        type(exc).__name__,
                        exc,
                    )
                    catalog_entries = []

                for entry in sorted(
                    catalog_entries,
                    key=lambda item: item.symbol.strip().upper(),
                ):
                    sym = entry.symbol.strip().upper()
                    if not sym or sym in seen_symbols:
                        continue
                    _append_catalog_entry(sym, entry)
            else:
                try:
                    catalog_symbols = catalog_store.list_symbols()
                except Exception as exc:
                    catalog_read_ok = False
                    logger.warning(
                        "Impossible de lister le catalogue pour l'index tickers (%s) : %s",
                        type(exc).__name__,
                        exc,
                    )
                    catalog_symbols = set()

                for raw_sym in sorted(catalog_symbols):
                    sym = raw_sym.strip().upper()
                    if not sym or sym in seen_symbols:
                        continue
                    entry = _get_catalog_entry_safe(sym)
                    if entry is None:
                        continue
                    _append_catalog_entry(sym, entry)

            if catalog_read_ok:
                ticker_index_cache = (now_monotonic, merged)
            return merged

    def _build_api_advice_context(
        profile: PortfolioProfile,
        *,
        include_analysis: bool,
        market_data: MarketDataProvider | None = None,
    ) -> tuple[list[SuggestPositionContext], list[SuggestPositionContext]]:
        held_positions = [
            pos for pos in profile.snapshot.positions if pos.shares >= ZERO_SHARES_EPSILON
        ]
        watchlist_positions = [
            pos for pos in profile.snapshot.positions if pos.shares < ZERO_SHARES_EPSILON
        ]

        catalog_entries: dict[str, CatalogEntry | None] = {}
        cached_stocks: dict[str, StockData] = {}
        for pos in profile.snapshot.positions:
            sym = pos.symbol.strip().upper()
            entry = _get_catalog_entry_safe(sym)
            catalog_entries[sym] = entry
            if entry is not None:
                cached_stocks[sym] = entry.stock

        weights_by_symbol: dict[str, float] = {}
        if held_positions:
            held_profile = profile.model_copy(
                update={
                    "snapshot": profile.snapshot.model_copy(update={"positions": held_positions})
                }
            )
            provider = _CatalogBackedMarketDataProvider(
                cached_stocks,
                market_data if market_data is not None else _get_market_data(),
            )
            try:
                valuation = valuate_portfolio(held_profile, provider)
            except Exception as exc:
                logger.warning(
                    "Valorisation impossible pour contexte IA (%s) : %s",
                    profile.id,
                    exc,
                )
            else:
                weights_by_symbol = {
                    line.symbol.strip().upper(): line.weight_pct for line in valuation.lines
                }

        def _make_ctx(pos: PortfolioPosition, weight_pct: float | None) -> SuggestPositionContext:
            sym = pos.symbol.strip().upper()
            entry = catalog_entries.get(sym)
            stock = entry.stock if entry is not None else cached_stocks.get(sym)
            entry_eval = entry.evaluation if entry is not None else None
            return SuggestPositionContext(
                symbol=sym,
                weight_pct=weight_pct,
                sector=stock.sector if stock is not None else None,
                country=stock.country if stock is not None else None,
                currency=stock.currency if stock is not None else None,
                score=entry_eval.score if entry_eval is not None else None,
                verdict=(
                    entry_eval.verdict if (include_analysis and entry_eval is not None) else None
                ),
                summary=(
                    entry_eval.summary if (include_analysis and entry_eval is not None) else None
                ),
                quote_type=stock.quote_type if stock is not None else None,
            )

        return (
            [_make_ctx(p, weights_by_symbol.get(p.symbol.strip().upper())) for p in held_positions],
            [_make_ctx(p, None) for p in watchlist_positions],
        )

    @application.get("/api/auth/config")
    def api_auth_config() -> dict[str, str | None]:
        """Retourne la configuration OAuth publique nécessaire au frontend."""
        return {"google_client_id": _get_google_oauth_client_id() or None}

    @application.post("/api/auth/google")
    def api_auth_google(
        payload: _GoogleAuthRequest,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        """Authentifie un utilisateur via Google Sign-In et pose un cookie HttpOnly si inscrit."""
        _enforce_auth_rate_limit(request)
        token_email = _verify_google_id_token(payload.id_token)
        store_instance = _get_store()
        if isinstance(store_instance, FirestorePortfolioStore):
            try:
                profile = store_instance.get_profile_by_email(token_email)
            except FirestoreStoreError as exc:
                logger.error("Erreur Firestore (get_profile_by_email) : %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
            except Exception as exc:
                logger.error(
                    "Impossible de rechercher le profil Firestore (%s) : %s",
                    type(exc).__name__,
                    exc,
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
        else:
            try:
                config, _ = store_instance.load_preferences()
            except Exception as exc:
                logger.error(
                    "Impossible de charger preferences.json (%s) : %s",
                    type(exc).__name__,
                    exc,
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc

            profile = next((item for item in config.profiles if item.email == token_email), None)
        if profile is None:
            return {"status": "needs_registration", "email": token_email}

        _set_session_cookie(response, request, profile.id)
        return {"status": "authenticated", "profile": _serialize_profile(profile)}

    @application.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
    def api_auth_register(
        payload: _RegisterRequest,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        """Crée un profil PWA vérifié par Google Sign-In avec code d'invitation et plafond."""
        _enforce_auth_rate_limit(request)
        token_email = _verify_google_id_token(payload.id_token)

        expected_invite = _get_pwa_invite_code()
        if not expected_invite and os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Inscription fermée : code d'invitation non configuré.",
            )
        if expected_invite:
            provided_invite = (payload.invite_code or "").strip()
            if not provided_invite or not _constant_time_equals(provided_invite, expected_invite):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Code d'invitation invalide.",
                )

        try:
            max_profiles = _get_pwa_max_profiles()
        except ValueError as exc:
            logger.error("Configuration PWA_MAX_PROFILES invalide : %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Configuration serveur invalide.",
            ) from exc

        store_instance = _get_store()
        created_profile: PortfolioProfile | None = None
        if isinstance(store_instance, FirestorePortfolioStore):
            try:
                created_profile = store_instance.register_profile(
                    name=payload.name,
                    email=token_email,
                    strategy=payload.strategy,
                    max_position_pct=payload.max_position_pct,
                    base_currency=payload.base_currency,
                    account_type=payload.account_type,
                    include_etfs=payload.include_etfs,
                    max_profiles=max_profiles,
                    id_generator=lambda existing_ids: _generate_unique_profile_id(
                        payload.name, token_email, existing_ids
                    ),
                )
            except FirestoreConflictError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Un profil existe déjà pour cette adresse e-mail.",
                ) from exc
            except FirestoreLimitError as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Nombre maximal de profils atteint.",
                ) from exc
            except ValidationError as exc:
                logger.warning("Validation du profil impossible (register) : %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Données d'inscription invalides.",
                ) from exc
            except FirestoreStoreError as exc:
                logger.error("Erreur Firestore (register) : %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
            except Exception as exc:
                logger.error("Erreur lors de la sauvegarde (register) : %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Impossible de créer le profil.",
                ) from exc
        else:
            for attempt in range(MAX_OPTIMISTIC_SAVE_RETRIES + 1):
                try:
                    config, version_token = store_instance.load_preferences()
                except Exception as exc:
                    logger.error("Erreur chargement preferences.json (register) : %s", exc)
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="Stockage des préférences indisponible.",
                    ) from exc

                if any(item.email == token_email for item in config.profiles):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Un profil existe déjà pour cette adresse e-mail.",
                    )
                if len(config.profiles) >= max_profiles:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Nombre maximal de profils atteint.",
                    )

                existing_ids = {item.id for item in config.profiles}
                new_id = _generate_unique_profile_id(payload.name, token_email, existing_ids)
                try:
                    candidate = PortfolioProfile(
                        id=new_id,
                        name=payload.name,
                        email=token_email,
                        strategy=payload.strategy,
                        max_position_pct=payload.max_position_pct,
                        base_currency=payload.base_currency,
                        account_type=payload.account_type,
                        include_etfs=payload.include_etfs,
                        alerts=AlertSettings(),
                        snapshot=PortfolioSnapshot(updated_at=datetime.now(UTC)),
                    )
                    updated_config = PreferencesConfig(profiles=[*config.profiles, candidate])
                except ValidationError as exc:
                    logger.warning("Validation du profil impossible (register) : %s", exc)
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail="Données d'inscription invalides.",
                    ) from exc

                try:
                    store_instance.save_preferences(updated_config, version_token=version_token)
                    created_profile = candidate
                    break
                except GcsPreconditionError as exc:
                    if attempt >= MAX_OPTIMISTIC_SAVE_RETRIES:
                        logger.error("Conflit GCS persistant lors de l'inscription : %s", exc)
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Conflit concurrentiel lors de la création du compte. Réessayez.",
                        ) from exc
                    continue
                except Exception as exc:
                    logger.error("Erreur lors de la sauvegarde (register) : %s", exc)
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail="Impossible de créer le profil.",
                    ) from exc

        assert created_profile is not None
        _set_session_cookie(response, request, created_profile.id)
        return {"status": "authenticated", "profile": _serialize_profile(created_profile)}

    @application.post("/api/auth/logout")
    def api_auth_logout(request: Request, response: Response) -> dict[str, str]:
        """Supprime le cookie de session PWA."""
        response.delete_cookie(
            key=PWA_SESSION_COOKIE_NAME,
            httponly=True,
            secure=_is_secure_cookie_request(request),
            samesite="lax",
            path="/",
        )
        return {"status": "logged_out"}

    @application.get("/api/me")
    def api_me(profile: PortfolioProfile = Depends(_get_authenticated_profile)) -> dict[str, Any]:
        """Retourne le profil authentifié courant."""
        return _serialize_profile(profile)

    @application.get("/api/portfolio")
    def api_portfolio(
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Retourne la valorisation déterministe, les positions, la watchlist et le catalogue."""
        _enforce_portfolio_rate_limit(profile)
        catalog_entries: dict[str, CatalogEntry | None] = {}
        resolved_stocks: dict[str, StockData] = {}
        for pos in profile.snapshot.positions:
            sym = pos.symbol.strip().upper()
            entry = _get_catalog_entry_safe(sym)
            catalog_entries[sym] = entry
            if entry is not None:
                resolved_stocks[sym] = entry.stock

        held_positions = [
            pos for pos in profile.snapshot.positions if pos.shares >= ZERO_SHARES_EPSILON
        ]
        watchlist_positions = [
            pos for pos in profile.snapshot.positions if pos.shares < ZERO_SHARES_EPSILON
        ]

        market_provider = _track_market_data(
            operation="quote",
            actor_type="user",
            actor_id=profile.id,
        )
        for pos in held_positions:
            sym = pos.symbol.strip().upper()
            if sym in resolved_stocks:
                stock = resolved_stocks[sym]
                if _has_valid_price(stock):
                    continue
            try:
                fresh_stock = market_provider.get(sym)
            except Exception as exc:
                logger.warning("Cours indisponible pour %s (api_portfolio) : %s", sym, exc)
                continue
            if _has_valid_price(fresh_stock):
                resolved_stocks[sym] = fresh_stock

        valid_held = [
            pos for pos in held_positions if pos.symbol.strip().upper() in resolved_stocks
        ]
        valuation: PortfolioValuation | None = None
        if valid_held or not held_positions:
            valuation_profile = profile.model_copy(
                update={
                    "snapshot": profile.snapshot.model_copy(update={"positions": valid_held})
                }
            )
            try:
                valuation = valuate_portfolio(
                    valuation_profile,
                    _CatalogBackedMarketDataProvider(resolved_stocks, market_provider),
                )
            except Exception as exc:
                logger.warning(
                    "Valorisation impossible pour %s (api_portfolio) : %s",
                    profile.id,
                    exc,
                )

        lines_by_symbol = (
            {line.symbol.strip().upper(): line for line in valuation.lines}
            if valuation is not None
            else {}
        )

        positions_out: list[dict[str, Any]] = []
        for pos in held_positions:
            sym = pos.symbol.strip().upper()
            entry = catalog_entries.get(sym)
            pos_stock: StockData | None = resolved_stocks.get(sym) or (
                entry.stock if entry is not None else None
            )
            line = lines_by_symbol.get(sym)
            positions_out.append(
                {
                    "symbol": sym,
                    "name": pos_stock.name if pos_stock is not None else sym,
                    "quote_type": pos_stock.quote_type if pos_stock is not None else None,
                    "shares": pos.shares,
                    "avg_cost": pos.avg_cost,
                    "price": (
                        line.price
                        if line is not None
                        else (pos_stock.price if pos_stock is not None else None)
                    ),
                    "currency": pos_stock.currency if pos_stock is not None else None,
                    "market_value": line.market_value if line is not None else None,
                    "weight_pct": line.weight_pct if line is not None else None,
                    "exceeds_max_weight": line.exceeds_max_weight if line is not None else False,
                    "sector": pos_stock.sector if pos_stock is not None else None,
                    "evaluation": _serialize_catalog_eval_summary(entry),
                }
            )

        watchlist_out: list[dict[str, Any]] = []
        for pos in watchlist_positions:
            sym = pos.symbol.strip().upper()
            entry = catalog_entries.get(sym)
            watch_stock: StockData | None = resolved_stocks.get(sym) or (
                entry.stock if entry is not None else None
            )
            watchlist_out.append(
                {
                    "symbol": sym,
                    "name": watch_stock.name if watch_stock is not None else sym,
                    "quote_type": watch_stock.quote_type if watch_stock is not None else None,
                    "shares": 0.0,
                    "price": watch_stock.price if watch_stock is not None else None,
                    "currency": watch_stock.currency if watch_stock is not None else None,
                    "sector": watch_stock.sector if watch_stock is not None else None,
                    "evaluation": _serialize_catalog_eval_summary(entry),
                }
            )

        return {
            "profile_id": profile.id,
            "total_equity_value": valuation.total_equity_value if valuation is not None else 0.0,
            "cash": valuation.cash if valuation is not None else profile.snapshot.cash,
            "total_value": valuation.total_value if valuation is not None else profile.snapshot.cash,
            "currency": valuation.currency if valuation is not None else profile.base_currency,
            "updated_at": profile.snapshot.updated_at.isoformat(),
            "positions": positions_out,
            "watchlist": watchlist_out,
        }

    @application.post("/api/positions/buy")
    def api_positions_buy(
        payload: _PositionTradeRequest,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Enregistre un achat de titre pour le profil authentifié."""
        symbol = payload.symbol
        quantity = payload.quantity
        result_position: PortfolioPosition | None = None

        def _apply(current: PortfolioProfile, _cfg: PreferencesConfig) -> PortfolioProfile:
            nonlocal result_position
            new_positions: list[PortfolioPosition] = []
            updated_existing = False
            for pos in current.snapshot.positions:
                if pos.symbol == symbol:
                    updated = PortfolioPosition(
                        symbol=pos.symbol,
                        shares=pos.shares + quantity,
                        avg_cost=pos.avg_cost,
                    )
                    new_positions.append(updated)
                    result_position = updated
                    updated_existing = True
                else:
                    new_positions.append(pos)
            if not updated_existing:
                created = PortfolioPosition(symbol=symbol, shares=quantity)
                new_positions.append(created)
                result_position = created
            snapshot = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=new_positions,
                cash=current.snapshot.cash,
            )
            return current.model_copy(update={"snapshot": snapshot})

        _mutate_authenticated_profile(profile.id, _apply, action_label="api_buy")
        assert result_position is not None
        return {
            "status": "ok",
            "message": f"Achat enregistré : +{quantity:g} {symbol}",
            "position": result_position.model_dump(mode="json"),
        }

    @application.post("/api/positions/sell")
    def api_positions_sell(
        payload: _PositionTradeRequest,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Enregistre une vente de titre pour le profil authentifié."""
        symbol = payload.symbol
        quantity = payload.quantity
        result_position: PortfolioPosition | None = None

        def _apply(current: PortfolioProfile, _cfg: PreferencesConfig) -> PortfolioProfile:
            nonlocal result_position
            existing = next(
                (pos for pos in current.snapshot.positions if pos.symbol == symbol),
                None,
            )
            if existing is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Impossible de vendre {symbol} : position absente du portefeuille.",
                )
            if existing.shares < ZERO_SHARES_EPSILON:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Impossible de vendre {symbol} : aucune action détenue (en watchlist).",
                )
            if quantity > existing.shares:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Quantité insuffisante pour {symbol} (détenu : {existing.shares:g}).",
                )

            remaining = existing.shares - quantity
            sold_out = remaining < ZERO_SHARES_EPSILON
            new_positions: list[PortfolioPosition] = []
            for pos in current.snapshot.positions:
                if pos.symbol == symbol:
                    updated = (
                        PortfolioPosition(symbol=pos.symbol, shares=0.0, avg_cost=None)
                        if sold_out
                        else PortfolioPosition(
                            symbol=pos.symbol,
                            shares=remaining,
                            avg_cost=pos.avg_cost,
                        )
                    )
                    new_positions.append(updated)
                    result_position = updated
                else:
                    new_positions.append(pos)

            snapshot = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=new_positions,
                cash=current.snapshot.cash,
            )
            return current.model_copy(update={"snapshot": snapshot})

        _mutate_authenticated_profile(profile.id, _apply, action_label="api_sell")
        assert result_position is not None
        return {
            "status": "ok",
            "message": f"Vente enregistrée : -{quantity:g} {symbol}",
            "position": result_position.model_dump(mode="json"),
        }

    @application.post("/api/positions/watch")
    def api_positions_watch(
        payload: _WatchRequest,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Ajoute un titre à la watchlist du profil authentifié."""
        symbol = payload.symbol
        result_position: PortfolioPosition | None = None

        def _apply(current: PortfolioProfile, _cfg: PreferencesConfig) -> PortfolioProfile:
            nonlocal result_position
            existing = next(
                (pos for pos in current.snapshot.positions if pos.symbol == symbol),
                None,
            )
            if existing is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"{symbol} est déjà présent dans votre portefeuille ou watchlist.",
                )
            added = PortfolioPosition(symbol=symbol, shares=0.0)
            result_position = added
            snapshot = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=[*current.snapshot.positions, added],
                cash=current.snapshot.cash,
            )
            return current.model_copy(update={"snapshot": snapshot})

        _mutate_authenticated_profile(profile.id, _apply, action_label="api_watch")
        assert result_position is not None
        return {
            "status": "ok",
            "message": f"{symbol} ajouté à la watchlist.",
            "position": result_position.model_dump(mode="json"),
        }

    @application.delete("/api/positions/{symbol}")
    def api_positions_delete(
        symbol: str,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, str]:
        """Retire un titre de la watchlist (interdit si des actions sont détenues)."""
        try:
            normalized = normalize_symbol(symbol, field_name="symbol")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        def _apply(current: PortfolioProfile, _cfg: PreferencesConfig) -> PortfolioProfile:
            existing = next(
                (pos for pos in current.snapshot.positions if pos.symbol == normalized),
                None,
            )
            if existing is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"{normalized} absent du portefeuille et de la watchlist.",
                )
            if existing.shares >= ZERO_SHARES_EPSILON:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Impossible de retirer {normalized} : vous détenez encore {existing.shares:g} actions.",
                )
            snapshot = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=[
                    pos for pos in current.snapshot.positions if pos.symbol != normalized
                ],
                cash=current.snapshot.cash,
            )
            return current.model_copy(update={"snapshot": snapshot})

        _mutate_authenticated_profile(profile.id, _apply, action_label="api_remove")
        return {
            "status": "ok",
            "message": f"{normalized} retiré de la watchlist.",
            "symbol": normalized,
        }

    _AiResultT = TypeVar("_AiResultT")

    def _acquire_ai_cooldown_or_429(profile_id: str) -> None:
        wait_seconds = ai_cooldown.acquire(profile_id)
        if wait_seconds is not None:
            retry_after = max(1, math.ceil(wait_seconds))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Commande IA en cooldown. Réessayez dans {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    def _run_with_ai_cooldown(
        profile_id: str,
        fn: Callable[[], _AiResultT],
    ) -> _AiResultT:
        _acquire_ai_cooldown_or_429(profile_id)
        record_success = False
        try:
            result = fn()
            record_success = True
            return result
        finally:
            ai_cooldown.release(profile_id, record_success=record_success)

    def _call_gemini_for_user(
        *,
        profile_id: str,
        operation: str,
        symbols: Sequence[str],
        fn: Callable[[], _AiResultT],
    ) -> _AiResultT:
        try:
            return _call_with_usage_tracking(
                provider="gemini",
                operation=operation,
                actor_type="user",
                actor_id=profile_id,
                symbols=symbols,
                fn=fn,
            )
        except Exception as exc:
            status_code = (
                status.HTTP_503_SERVICE_UNAVAILABLE
                if is_gemini_auth_error(exc)
                else status.HTTP_502_BAD_GATEWAY
            )
            raise HTTPException(
                status_code=status_code,
                detail=format_safe_symbol_error(exc),
            ) from exc

    @application.get("/api/tickers/index")
    def api_tickers_index(
        response: Response,
        _profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> list[dict[str, str]]:
        """Retourne l'index statique fusionné avec le catalogue pour l'autocomplétion."""
        response.headers["Cache-Control"] = "private, max-age=3600"
        return _get_merged_ticker_index()

    @application.post("/api/stocks/{symbol}/search")
    def api_search_stock(
        symbol: str,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Recherche les données marché à jour via yfinance sans appeler Gemini ni consommer le cooldown IA."""
        _enforce_search_rate_limit(profile)
        try:
            normalized = normalize_symbol(symbol, field_name="symbol")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        try:
            fresh_stock = _track_market_data(
                operation="search",
                actor_type="user",
                actor_id=profile.id,
            ).get(normalized)
        except StockNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=format_safe_symbol_error(exc),
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=format_safe_symbol_error(exc),
            ) from exc

        now = datetime.now(UTC)
        catalog_store = _get_catalog_store()
        entry: CatalogEntry | None = None
        try:
            if isinstance(catalog_store, _SupportsMarketDataUpdate):
                # Mise à jour atomique/transactionnelle pour ne pas écraser une évaluation concurrente.
                entry = catalog_store.update_market_data(fresh_stock, updated_at=now)
            else:
                existing = _get_catalog_entry_safe(normalized)
                entry = merge_catalog_market_data(existing, fresh_stock, updated_at=now)
                catalog_store.save_entry(entry)
        except Exception as exc:
            logger.warning("Impossible de mettre en cache %s : %s", normalized, exc)
            existing = _get_catalog_entry_safe(normalized)
            entry = merge_catalog_market_data(existing, fresh_stock, updated_at=now)

        market_updated_at = entry.market_updated_at or now
        existing_eval = entry.evaluation
        eval_updated_at: datetime | None = (
            (entry.evaluation_updated_at or entry.updated_at)
            if existing_eval is not None
            else None
        )

        return {
            "symbol": normalized,
            "stock": entry.stock.model_dump(mode="json"),
            "market_updated_at": market_updated_at.isoformat(),
            "evaluation": existing_eval.model_dump(mode="json") if existing_eval is not None else None,
            "evaluation_updated_at": (
                eval_updated_at.isoformat() if eval_updated_at is not None else None
            ),
        }

    @application.post("/api/eval/{symbol}")
    def api_eval_symbol(
        symbol: str,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Évalue un titre (priorité catalogue frais, sinon yfinance + Gemini + cache)."""
        try:
            normalized = normalize_symbol(symbol, field_name="symbol")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        now = datetime.now(UTC)
        max_age = _get_catalog_max_age()
        existing = _get_catalog_entry_safe(normalized)
        if existing is not None and is_catalog_entry_fresh(existing, now=now, max_age=max_age):
            assert existing.evaluation is not None
            eval_timestamp = existing.evaluation_updated_at or existing.updated_at
            return {
                "symbol": normalized,
                "cached": True,
                "updated_at": eval_timestamp.isoformat(),
                "stock": existing.stock.model_dump(mode="json"),
                "evaluation": existing.evaluation.model_dump(mode="json"),
            }

        try:
            stock = _track_market_data(
                operation="quote",
                actor_type="user",
                actor_id=profile.id,
            ).get(normalized)
        except StockNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=format_safe_symbol_error(exc),
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=format_safe_symbol_error(exc),
            ) from exc

        try:
            resolved_evaluator = _get_evaluator()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=format_safe_symbol_error(exc),
            ) from exc

        def _run_eval() -> dict[str, Any]:
            evaluation = _call_gemini_for_user(
                profile_id=profile.id,
                operation="evaluate",
                symbols=[normalized],
                fn=lambda: resolved_evaluator.evaluate(stock),
            )

            entry = CatalogEntry(
                symbol=normalized,
                stock=stock,
                evaluation=evaluation,
                updated_at=now,
                market_updated_at=now,
                evaluation_updated_at=now,
            )
            try:
                _get_catalog_store().save_entry(entry)
            except Exception as exc:
                logger.warning("Impossible de mettre en cache %s : %s", normalized, exc)

            return {
                "symbol": normalized,
                "cached": False,
                "updated_at": entry.updated_at.isoformat(),
                "stock": stock.model_dump(mode="json"),
                "evaluation": evaluation.model_dump(mode="json"),
            }

        return _run_with_ai_cooldown(profile.id, _run_eval)

    @application.post("/api/suggest")
    def api_suggest(
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Génère 3 idées de diversification avec cooldown IA isolé par profil."""
        try:
            resolved_suggester = _get_suggester()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=format_safe_symbol_error(exc),
            ) from exc
        if resolved_suggester is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Suggestions indisponibles : fournisseur Gemini non configuré.",
            )

        def _run_suggest() -> dict[str, Any]:
            held_contexts, watchlist_contexts = _build_api_advice_context(
                profile,
                include_analysis=False,
                market_data=_track_market_data(
                    operation="quote",
                    actor_type="user",
                    actor_id=profile.id,
                ),
            )
            context_symbols = list(
                dict.fromkeys(
                    item.symbol for item in (*held_contexts, *watchlist_contexts)
                )
            )
            suggestions = _call_gemini_for_user(
                profile_id=profile.id,
                operation="suggest",
                symbols=context_symbols,
                fn=lambda: resolved_suggester.suggest_diversification(
                    held_positions=held_contexts,
                    watchlist_positions=watchlist_contexts,
                    strategy=profile.strategy,
                    max_position_pct=profile.max_position_pct,
                    include_etfs=profile.include_etfs,
                ),
            )
            return suggestions.model_dump(mode="json")

        return _run_with_ai_cooldown(profile.id, _run_suggest)

    @application.post("/api/advise")
    def api_advise(
        payload: _AdviseRequest | None = Body(default=None),
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Génère un diagnostic et un plan d'action IA avec cooldown isolé par profil."""
        try:
            resolved_advisor = _get_advisor()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=format_safe_symbol_error(exc),
            ) from exc
        if resolved_advisor is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Conseils indisponibles : fournisseur Gemini non configuré.",
            )

        budget_amount = payload.budget_amount if payload is not None else None

        def _run_advise() -> dict[str, Any]:
            held_contexts, watchlist_contexts = _build_api_advice_context(
                profile,
                include_analysis=True,
                market_data=_track_market_data(
                    operation="quote",
                    actor_type="user",
                    actor_id=profile.id,
                ),
            )
            context_symbols = list(
                dict.fromkeys(
                    item.symbol for item in (*held_contexts, *watchlist_contexts)
                )
            )
            advice = _call_gemini_for_user(
                profile_id=profile.id,
                operation="advise",
                symbols=context_symbols,
                fn=lambda: resolved_advisor.advise_portfolio(
                    held_positions=held_contexts,
                    watchlist_positions=watchlist_contexts,
                    strategy=profile.strategy,
                    max_position_pct=profile.max_position_pct,
                    budget_amount=budget_amount,
                    include_etfs=profile.include_etfs,
                    account_type=profile.account_type,
                ),
            )
            return advice.model_dump(mode="json")

        return _run_with_ai_cooldown(profile.id, _run_advise)

    @application.patch("/api/profile")
    def api_profile_update(
        payload: _ProfileUpdateRequest,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Met à jour les réglages du profil authentifié."""
        updates = payload.model_dump(exclude_unset=True)
        if not updates:
            return _serialize_profile(profile)

        def _apply(current: PortfolioProfile, _cfg: PreferencesConfig) -> PortfolioProfile:
            merged = current.model_dump()
            merged.update(updates)
            try:
                return PortfolioProfile.model_validate(merged)
            except ValidationError as exc:
                logger.warning("Validation du profil impossible (api_profile) : %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Paramètres de profil invalides.",
                ) from exc

        updated = _mutate_authenticated_profile(profile.id, _apply, action_label="api_profile")
        return _serialize_profile(updated)

    @application.patch("/api/profile/alerts")
    def api_profile_alerts_update(
        payload: _AlertSettingsUpdateRequest,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Met à jour les paramètres d'alertes passives du profil authentifié."""
        updates = payload.model_dump(exclude_unset=True)
        if not updates:
            return profile.alerts.model_dump(mode="json")

        def _apply(current: PortfolioProfile, _cfg: PreferencesConfig) -> PortfolioProfile:
            merged_alerts = current.alerts.model_dump()
            merged_alerts.update(updates)
            try:
                validated_alerts = AlertSettings.model_validate(merged_alerts)
            except ValidationError as exc:
                logger.warning("Validation des alertes impossible (api_profile_alerts) : %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Paramètres d'alertes invalides.",
                ) from exc
            return current.model_copy(update={"alerts": validated_alerts})

        updated = _mutate_authenticated_profile(
            profile.id, _apply, action_label="api_profile_alerts"
        )
        return updated.alerts.model_dump(mode="json")

    _AlertInboxResultT = TypeVar("_AlertInboxResultT")

    def _call_alert_inbox(
        action: Callable[[AlertInboxStore], _AlertInboxResultT],
        *,
        action_label: str,
    ) -> _AlertInboxResultT:
        try:
            return action(_get_alert_inbox_store())
        except HTTPException:
            raise
        except FirestoreStoreError as exc:
            logger.error("Erreur Firestore (%s) : %s", action_label, exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stockage des alertes indisponible.",
            ) from exc
        except Exception as exc:
            logger.error(
                "Erreur stockage des alertes (%s, %s) : %s",
                action_label,
                type(exc).__name__,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stockage des alertes indisponible.",
            ) from exc

    @application.get("/api/alerts")
    def api_alerts_list(
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Retourne les alertes passives non lues du profil authentifié."""
        alerts = _call_alert_inbox(
            lambda store: store.list_unread(profile.id),
            action_label="api_alerts_list",
        )
        return {
            "alerts": [
                {
                    "id": item.id,
                    "symbol": item.symbol,
                    "kind": item.kind,
                    "title": item.title,
                    "detail": item.detail,
                    "created_at": item.created_at.isoformat(),
                }
                for item in alerts
            ]
        }

    @application.post("/api/alerts/ack")
    def api_alerts_ack(
        payload: _AlertAckRequest | None = None,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, int]:
        """Acquitte tout ou partie des alertes non lues du profil authentifié."""
        alert_ids = payload.alert_ids if payload is not None else None
        acked, remaining = _call_alert_inbox(
            lambda store: store.ack_alerts(profile.id, alert_ids),
            action_label="api_alerts_ack",
        )
        return {"acked": acked, "remaining": remaining}

    # ------------------------------------------------------------------
    # Service statique SPA conditionnel (Spec 16)
    # ------------------------------------------------------------------
    resolved_frontend_dir = _resolve_frontend_dir(frontend_dir)
    if resolved_frontend_dir is not None:
        assets_dir = resolved_frontend_dir / "assets"
        if assets_dir.is_dir():
            application.mount(
                "/assets",
                StaticFiles(directory=str(assets_dir)),
                name="frontend-assets",
            )
        index_html = resolved_frontend_dir / "index.html"

        no_cache_filenames = {"index.html", "sw.js", "manifest.webmanifest"}

        def _build_spa_file_response(file_path: Path) -> FileResponse:
            headers = (
                {"Cache-Control": "no-cache, no-store, must-revalidate"}
                if file_path.name in no_cache_filenames
                else None
            )
            return FileResponse(file_path, headers=headers)

        @application.get("/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str) -> FileResponse:
            normalized = full_path.lstrip("/")
            if (
                normalized == "health"
                or normalized == "api"
                or normalized.startswith("api/")
                or normalized == "jobs"
                or normalized.startswith("jobs/")
            ):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Ressource introuvable.",
                )
            if normalized:
                candidate = (resolved_frontend_dir / normalized).resolve()
                if candidate.is_relative_to(resolved_frontend_dir) and candidate.is_file():
                    return _build_spa_file_response(candidate)
            return _build_spa_file_response(index_html)

    return application


app = create_app()
