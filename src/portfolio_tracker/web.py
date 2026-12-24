"""Service web FastAPI pour Cloud Run (API PWA et jobs Cloud Scheduler)."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast, runtime_checkable

from fastapi import (
    BackgroundTasks,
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
from portfolio_tracker._web_security import (
    _GOOGLE_OIDC_ISSUERS as _GOOGLE_OIDC_ISSUERS,
)
from portfolio_tracker._web_security import (
    _GOOGLE_OIDC_REQUEST as _GOOGLE_OIDC_REQUEST,
)
from portfolio_tracker._web_security import (
    _TRUTHY_ENV_VALUES as _TRUTHY_ENV_VALUES,
)
from portfolio_tracker._web_security import (
    _VALID_LOG_LEVELS as _VALID_LOG_LEVELS,
)
from portfolio_tracker._web_security import (
    AI_COOLDOWN_SECONDS_ENV_VAR as AI_COOLDOWN_SECONDS_ENV_VAR,
)
from portfolio_tracker._web_security import (
    AUTH_RATE_LIMIT_MAX_ENV_VAR as AUTH_RATE_LIMIT_MAX_ENV_VAR,
)
from portfolio_tracker._web_security import (
    AUTH_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR as AUTH_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
)
from portfolio_tracker._web_security import (
    CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR as CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR,
)
from portfolio_tracker._web_security import (
    CLOUD_RUN_SERVICE_ENV_VAR as CLOUD_RUN_SERVICE_ENV_VAR,
)
from portfolio_tracker._web_security import (
    CONTENT_SECURITY_POLICY as CONTENT_SECURITY_POLICY,
)
from portfolio_tracker._web_security import (
    DEFAULT_AI_COOLDOWN_SECONDS as DEFAULT_AI_COOLDOWN_SECONDS,
)
from portfolio_tracker._web_security import (
    DEFAULT_AUTH_RATE_LIMIT_MAX as DEFAULT_AUTH_RATE_LIMIT_MAX,
)
from portfolio_tracker._web_security import (
    DEFAULT_AUTH_RATE_LIMIT_WINDOW_SECONDS as DEFAULT_AUTH_RATE_LIMIT_WINDOW_SECONDS,
)
from portfolio_tracker._web_security import (
    DEFAULT_PORTFOLIO_RATE_LIMIT_MAX as DEFAULT_PORTFOLIO_RATE_LIMIT_MAX,
)
from portfolio_tracker._web_security import (
    DEFAULT_PORTFOLIO_RATE_LIMIT_WINDOW_SECONDS as DEFAULT_PORTFOLIO_RATE_LIMIT_WINDOW_SECONDS,
)
from portfolio_tracker._web_security import (
    DEFAULT_PWA_MAX_PROFILES as DEFAULT_PWA_MAX_PROFILES,
)
from portfolio_tracker._web_security import (
    DEFAULT_SEARCH_RATE_LIMIT_MAX as DEFAULT_SEARCH_RATE_LIMIT_MAX,
)
from portfolio_tracker._web_security import (
    DEFAULT_SEARCH_RATE_LIMIT_WINDOW_SECONDS as DEFAULT_SEARCH_RATE_LIMIT_WINDOW_SECONDS,
)
from portfolio_tracker._web_security import (
    ENABLE_DOCS_ENV_VAR as ENABLE_DOCS_ENV_VAR,
)
from portfolio_tracker._web_security import (
    GOOGLE_OAUTH_CLIENT_ID_ENV_VAR as GOOGLE_OAUTH_CLIENT_ID_ENV_VAR,
)
from portfolio_tracker._web_security import (
    IMPORT_RATE_LIMIT_MAX_ENV_VAR as IMPORT_RATE_LIMIT_MAX_ENV_VAR,
)
from portfolio_tracker._web_security import (
    IMPORT_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR as IMPORT_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
)
from portfolio_tracker._web_security import (
    LOG_LEVEL_ENV_VAR as LOG_LEVEL_ENV_VAR,
)
from portfolio_tracker._web_security import (
    MIN_PWA_SESSION_SECRET_LENGTH as MIN_PWA_SESSION_SECRET_LENGTH,
)
from portfolio_tracker._web_security import (
    MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR as MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR,
)
from portfolio_tracker._web_security import (
    MONTHLY_JOB_OIDC_EMAIL_ENV_VAR as MONTHLY_JOB_OIDC_EMAIL_ENV_VAR,
)
from portfolio_tracker._web_security import (
    MONTHLY_JOB_SECRET_ENV_VAR as MONTHLY_JOB_SECRET_ENV_VAR,
)
from portfolio_tracker._web_security import (
    MONTHLY_JOB_SECRET_HEADER as MONTHLY_JOB_SECRET_HEADER,
)
from portfolio_tracker._web_security import (
    OIDC_CERTS_DEFAULT_CACHE_TTL_SECONDS as OIDC_CERTS_DEFAULT_CACHE_TTL_SECONDS,
)
from portfolio_tracker._web_security import (
    OIDC_CERTS_FETCH_TIMEOUT_SECONDS as OIDC_CERTS_FETCH_TIMEOUT_SECONDS,
)
from portfolio_tracker._web_security import (
    OIDC_CERTS_MAX_CACHE_ENTRIES as OIDC_CERTS_MAX_CACHE_ENTRIES,
)
from portfolio_tracker._web_security import (
    OIDC_CERTS_MAX_CACHE_TTL_SECONDS as OIDC_CERTS_MAX_CACHE_TTL_SECONDS,
)
from portfolio_tracker._web_security import (
    PORTFOLIO_RATE_LIMIT_MAX_ENV_VAR as PORTFOLIO_RATE_LIMIT_MAX_ENV_VAR,
)
from portfolio_tracker._web_security import (
    PORTFOLIO_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR as PORTFOLIO_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
)
from portfolio_tracker._web_security import (
    PWA_INVITE_CODE_ENV_VAR as PWA_INVITE_CODE_ENV_VAR,
)
from portfolio_tracker._web_security import (
    PWA_MAX_PROFILES_ENV_VAR as PWA_MAX_PROFILES_ENV_VAR,
)
from portfolio_tracker._web_security import (
    PWA_SESSION_COOKIE_NAME as PWA_SESSION_COOKIE_NAME,
)
from portfolio_tracker._web_security import (
    PWA_SESSION_SECRET_ENV_VAR as PWA_SESSION_SECRET_ENV_VAR,
)
from portfolio_tracker._web_security import (
    PWA_SESSION_TTL_SECONDS as PWA_SESSION_TTL_SECONDS,
)
from portfolio_tracker._web_security import (
    SEARCH_RATE_LIMIT_MAX_ENV_VAR as SEARCH_RATE_LIMIT_MAX_ENV_VAR,
)
from portfolio_tracker._web_security import (
    SEARCH_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR as SEARCH_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
)
from portfolio_tracker._web_security import (
    OidcTokenVerifier as OidcTokenVerifier,
)
from portfolio_tracker._web_security import (
    _CachedGoogleAuthRequest as _CachedGoogleAuthRequest,
)
from portfolio_tracker._web_security import (
    _CloudLoggingJsonFormatter as _CloudLoggingJsonFormatter,
)
from portfolio_tracker._web_security import (
    _constant_time_equals as _constant_time_equals,
)
from portfolio_tracker._web_security import (
    _extract_bearer_token as _extract_bearer_token,
)
from portfolio_tracker._web_security import (
    _extract_client_ip as _extract_client_ip,
)
from portfolio_tracker._web_security import (
    _is_cloud_run_runtime as _is_cloud_run_runtime,
)
from portfolio_tracker._web_security import (
    _is_env_truthy as _is_env_truthy,
)
from portfolio_tracker._web_security import (
    _is_https_request as _is_https_request,
)
from portfolio_tracker._web_security import (
    _is_same_origin_api_request as _is_same_origin_api_request,
)
from portfolio_tracker._web_security import (
    _is_secure_cookie_request as _is_secure_cookie_request,
)
from portfolio_tracker._web_security import (
    _normalize_origin_url as _normalize_origin_url,
)
from portfolio_tracker._web_security import (
    _parse_cache_control_max_age as _parse_cache_control_max_age,
)
from portfolio_tracker._web_security import (
    _ProfileAiCooldown as _ProfileAiCooldown,
)
from portfolio_tracker._web_security import (
    _resolve_non_negative_float as _resolve_non_negative_float,
)
from portfolio_tracker._web_security import (
    _resolve_non_negative_int as _resolve_non_negative_int,
)
from portfolio_tracker._web_security import (
    _sign_session_token as _sign_session_token,
)
from portfolio_tracker._web_security import (
    _SlidingWindowRateLimiter as _SlidingWindowRateLimiter,
)
from portfolio_tracker._web_security import (
    _verify_google_oidc_token as _verify_google_oidc_token,
)
from portfolio_tracker._web_security import (
    _verify_session_token as _verify_session_token,
)
from portfolio_tracker._web_security import (
    _WebStreamHandler as _WebStreamHandler,
)
from portfolio_tracker._web_security import (
    configure_web_logging as configure_web_logging,
)
from portfolio_tracker._web_security import (
    resolve_ai_cooldown_seconds as resolve_ai_cooldown_seconds,
)
from portfolio_tracker._web_security import (
    resolve_auth_rate_limit_max as resolve_auth_rate_limit_max,
)
from portfolio_tracker._web_security import (
    resolve_auth_rate_limit_window_seconds as resolve_auth_rate_limit_window_seconds,
)
from portfolio_tracker._web_security import (
    resolve_import_rate_limit_max as resolve_import_rate_limit_max,
)
from portfolio_tracker._web_security import (
    resolve_import_rate_limit_window_seconds as resolve_import_rate_limit_window_seconds,
)
from portfolio_tracker._web_security import (
    resolve_portfolio_rate_limit_max as resolve_portfolio_rate_limit_max,
)
from portfolio_tracker._web_security import (
    resolve_portfolio_rate_limit_window_seconds as resolve_portfolio_rate_limit_window_seconds,
)
from portfolio_tracker._web_security import (
    resolve_position_eval_rate_limit_max as resolve_position_eval_rate_limit_max,
)
from portfolio_tracker._web_security import (
    resolve_position_eval_rate_limit_window_seconds as resolve_position_eval_rate_limit_window_seconds,
)
from portfolio_tracker._web_security import (
    resolve_pwa_max_profiles as resolve_pwa_max_profiles,
)
from portfolio_tracker._web_security import (
    resolve_search_rate_limit_max as resolve_search_rate_limit_max,
)
from portfolio_tracker._web_security import (
    resolve_search_rate_limit_window_seconds as resolve_search_rate_limit_window_seconds,
)
from portfolio_tracker.alerts import (
    build_weekly_digest_payload,
    create_alert_state_store,
    evaluate_profile_alerts,
)
from portfolio_tracker.catalog_store import (
    _to_utc,
    create_catalog_store,
    is_catalog_entry_fresh,
    resolve_catalog_max_age,
)
from portfolio_tracker.contracts import (
    ADVISE_BUY_ACTIONS,
    MAX_CATALOG_ENTRIES,
    MAX_PORTFOLIO_POSITIONS,
    MAX_POSITION_SHARES,
    AccountType,
    AlertKind,
    AlertSettings,
    AlertStateStore,
    ApiUsageActorType,
    ApiUsageLog,
    ApiUsageProvider,
    ApiUsageStatus,
    ApiUsageStore,
    CatalogEntry,
    EvaluationBaseline,
    ImportCommitRequest,
    ImportCommitResponse,
    ImportPreviewRequest,
    ImportPreviewResponse,
    ImportSymbolResult,
    MarketDataProvider,
    MonthlyAiQuotaUsage,
    MonthlyQuotaStore,
    PortfolioAdviceItem,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PortfolioStore,
    PortfolioValuation,
    PreferencesConfig,
    PushSubscriptionKeys,
    PushSubscriptionRecord,
    PushSubscriptionStore,
    QuotaStatus,
    RawExtractedPosition,
    StockAdvisor,
    StockAlert,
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
    DEFAULT_ADVISORY_QUOTA_SUBCOLLECTION,
    DEFAULT_API_USAGE_TTL_DAYS,
    AdvisoryKind,
    AdvisoryStateStore,
    AdvisoryStatsStore,
    AlertInboxStore,
    FirestoreConflictError,
    FirestoreLimitError,
    FirestoreMonthlyQuotaStore,
    FirestoreNotFoundError,
    FirestorePortfolioStore,
    FirestoreStoreError,
    InMemoryMonthlyQuotaStore,
    build_quota_status,
    create_advisory_state_store,
    create_advisory_stats_store,
    create_alert_inbox_store,
    create_api_usage_store,
    create_monthly_quota_store,
    create_portfolio_store,
    current_month_utc,
    is_advisory_lock_active,
    next_month_reset_utc,
    resolve_default_monthly_advisory_quota,
    resolve_default_monthly_ai_quota,
    sanitize_usage_error_message,
)
from portfolio_tracker.json_store import StorePreconditionError
from portfolio_tracker.market_data import (
    MarketDataError,
    StockNotFoundError,
    YFinanceMarketDataProvider,
)
from portfolio_tracker.portfolio_import import (
    GeminiScreenshotExtractor,
    PortfolioImportError,
    PortfolioScreenshotExtractor,
    apply_import_commit,
    build_import_preview,
    candidate_resolution_key,
    resolve_ticker_deterministic,
    validate_and_decode_image,
)
from portfolio_tracker.portfolio_math import (
    PortfolioMathError,
    compute_portfolio_health,
    compute_upcoming_earnings,
    valuate_portfolio,
)
from portfolio_tracker.web_push import (
    PushSenderFn,
    build_subscription_id,
    create_push_subscription_store,
    resolve_web_push_config,
    send_push_to_profile,
    validate_push_endpoint,
)

MAX_SYNC_EVAL_PER_IMPORT = 10
MAX_BACKGROUND_EVAL_PER_IMPORT = 10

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


@runtime_checkable
class _SupportsEvaluationUpdate(Protocol):
    """Protocole interne pour les stores supportant une mise à jour d'évaluation atomique."""

    def update_evaluation(
        self,
        stock: StockData,
        evaluation: StockEvaluation,
        *,
        market_updated_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> CatalogEntry: ...

CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR = "PORTFOLIO_CATALOG_MAX_AGE_DAYS"
CATALOG_GEMINI_ETF_MAX_AGE_DAYS_ENV_VAR = "PORTFOLIO_CATALOG_ETF_MAX_AGE_DAYS"
CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR = "PORTFOLIO_CATALOG_PRICE_DELTA_PCT"
CATALOG_GEMINI_FORWARD_PE_DELTA_PCT_ENV_VAR = "PORTFOLIO_CATALOG_FORWARD_PE_DELTA_PCT"
CATALOG_GEMINI_GROWTH_DELTA_PTS_ENV_VAR = "PORTFOLIO_CATALOG_GROWTH_DELTA_PTS"
CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS_ENV_VAR = "PORTFOLIO_CATALOG_MIN_EVAL_INTERVAL_HOURS"
CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT_ENV_VAR = "PORTFOLIO_CATALOG_CRASH_PRICE_DELTA_PCT"
CATALOG_GEMINI_MAX_AGE_DAYS = 15
CATALOG_GEMINI_ETF_MAX_AGE_DAYS = 60
CATALOG_GEMINI_PRICE_DELTA_PCT = 5.0
CATALOG_GEMINI_FORWARD_PE_DELTA_PCT = 15.0
CATALOG_GEMINI_GROWTH_DELTA_PTS = 5.0
CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS = 24.0
CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT = 15.0
MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR = "MARKET_REFRESH_COOLDOWN_SECONDS"
DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS = 1800
MAX_CATALOG_ENTRIES_ENV_VAR = "PORTFOLIO_MAX_CATALOG_ENTRIES"
PORTFOLIO_FRONTEND_DIR_ENV_VAR = "PORTFOLIO_FRONTEND_DIR"
TICKER_INDEX_PATH = Path(__file__).resolve().parent / "data" / "ticker_index.json"
TICKER_INDEX_CACHE_TTL_SECONDS = 3600.0
ZERO_SHARES_EPSILON = 1e-9
MAX_OPTIMISTIC_SAVE_RETRIES = 3

MONTHLY_DEPENDENCIES_ERROR_MESSAGE = "Configuration du service incomplète ou invalide."
MONTHLY_RUN_IN_PROGRESS_MESSAGE = "Exécution mensuelle déjà en cours."
CATALOG_REFRESH_IN_PROGRESS_MESSAGE = "Rafraîchissement du catalogue déjà en cours."
WEEKLY_DIGEST_IN_PROGRESS_MESSAGE = "Envoi du digest hebdomadaire déjà en cours."
CATALOG_DELETE_ERROR_MESSAGE = "Erreur lors de la suppression de l'entrée catalogue."
CATALOG_SAVE_ERROR_MESSAGE = "Erreur lors de l'enregistrement de l'entrée catalogue."
SYMBOL_EVALUATION_ERROR_MESSAGE = "Erreur lors de l'évaluation du titre."
PROFILE_PROCESSING_ERROR_MESSAGE = "Erreur lors du traitement du profil."


def resolve_max_catalog_entries(max_entries: int | None = None) -> int:
    """Résout le plafond maximal d'entrées du catalogue global depuis l'argument, l'env ou le défaut."""
    resolved = _resolve_non_negative_int(
        max_entries,
        env_var=MAX_CATALOG_ENTRIES_ENV_VAR,
        default=MAX_CATALOG_ENTRIES,
    )
    if resolved <= 0:
        raise ValueError(
            f"{MAX_CATALOG_ENTRIES_ENV_VAR} doit être un entier strictement positif "
            f"(reçu : {resolved!r})."
        )
    return resolved


def _resolve_positive_days(
    value: int | None,
    *,
    env_var: str,
    default: int,
) -> int:
    """Résout un TTL entier strictement positif (en jours) depuis l'argument, l'env ou le défaut."""
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(
                f"{env_var} doit être un entier strictement positif (reçu : {value!r})."
            )
        try:
            timedelta(days=value)
        except OverflowError as exc:
            raise ValueError(
                f"{env_var} dépasse la durée maximale supportée (reçu : {value!r})."
            ) from exc
        return value

    raw_days = os.environ.get(env_var, "").strip()
    if not raw_days:
        return default

    try:
        days = int(raw_days)
    except ValueError as exc:
        raise ValueError(
            f"{env_var} doit être un entier strictement positif (reçu : {raw_days!r})."
        ) from exc

    if days <= 0:
        raise ValueError(
            f"{env_var} doit être un entier strictement positif (reçu : {raw_days!r})."
        )

    try:
        timedelta(days=days)
    except OverflowError as exc:
        raise ValueError(
            f"{env_var} dépasse la durée maximale supportée (reçu : {raw_days!r})."
        ) from exc

    return days


def _resolve_non_negative_threshold(
    value: float | None,
    *,
    env_var: str,
    default: float,
) -> float:
    """Résout un seuil flottant fini >= 0 depuis l'argument, l'env ou le défaut."""
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"{env_var} doit être un nombre fini >= 0 (reçu : {value!r})."
            )
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0.0:
            raise ValueError(
                f"{env_var} doit être un nombre fini >= 0 (reçu : {value!r})."
            )
        return parsed

    raw_value = os.environ.get(env_var, "").strip()
    if not raw_value:
        return default

    try:
        parsed = float(raw_value)
    except ValueError as exc:
        raise ValueError(
            f"{env_var} doit être un nombre fini >= 0 (reçu : {raw_value!r})."
        ) from exc

    if not math.isfinite(parsed) or parsed < 0.0:
        raise ValueError(
            f"{env_var} doit être un nombre fini >= 0 (reçu : {raw_value!r})."
        )

    return parsed


def resolve_catalog_gemini_max_age_days(max_age_days: int | None = None) -> int:
    """Résout le TTL maximal (en jours) avant réévaluation Gemini pour les actions."""
    return _resolve_positive_days(
        max_age_days,
        env_var=CATALOG_GEMINI_MAX_AGE_DAYS_ENV_VAR,
        default=CATALOG_GEMINI_MAX_AGE_DAYS,
    )


def resolve_catalog_gemini_etf_max_age_days(etf_max_age_days: int | None = None) -> int:
    """Résout le TTL maximal (en jours) avant réévaluation Gemini pour les ETF."""
    return _resolve_positive_days(
        etf_max_age_days,
        env_var=CATALOG_GEMINI_ETF_MAX_AGE_DAYS_ENV_VAR,
        default=CATALOG_GEMINI_ETF_MAX_AGE_DAYS,
    )


def resolve_catalog_gemini_price_delta_pct(price_delta_pct: float | None = None) -> float:
    """Résout le seuil de variation de cours (%) déclenchant Gemini."""
    return _resolve_non_negative_threshold(
        price_delta_pct,
        env_var=CATALOG_GEMINI_PRICE_DELTA_PCT_ENV_VAR,
        default=CATALOG_GEMINI_PRICE_DELTA_PCT,
    )


def resolve_catalog_gemini_forward_pe_delta_pct(
    forward_pe_delta_pct: float | None = None,
) -> float:
    """Résout le seuil de variation relative du PER fwd (%) déclenchant Gemini."""
    return _resolve_non_negative_threshold(
        forward_pe_delta_pct,
        env_var=CATALOG_GEMINI_FORWARD_PE_DELTA_PCT_ENV_VAR,
        default=CATALOG_GEMINI_FORWARD_PE_DELTA_PCT,
    )


def resolve_catalog_gemini_growth_delta_pts(growth_delta_pts: float | None = None) -> float:
    """Résout le seuil de variation absolue de croissance (points de %) déclenchant Gemini."""
    return _resolve_non_negative_threshold(
        growth_delta_pts,
        env_var=CATALOG_GEMINI_GROWTH_DELTA_PTS_ENV_VAR,
        default=CATALOG_GEMINI_GROWTH_DELTA_PTS,
    )


def resolve_catalog_gemini_min_eval_interval_hours(
    min_eval_interval_hours: float | None = None,
) -> float:
    """Résout le cooldown minimal (en heures) entre deux réévaluations IA déclenchées par le marché."""
    return _resolve_non_negative_threshold(
        min_eval_interval_hours,
        env_var=CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS_ENV_VAR,
        default=CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS,
    )


def resolve_catalog_gemini_crash_price_delta_pct(
    crash_price_delta_pct: float | None = None,
) -> float:
    """Résout le seuil de variation de cours (%) contournant le cooldown IA en cas de krach."""
    return _resolve_non_negative_threshold(
        crash_price_delta_pct,
        env_var=CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT_ENV_VAR,
        default=CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT,
    )


def resolve_market_refresh_cooldown_seconds(cooldown_seconds: int | None = None) -> int:
    """Résout le cooldown minimal (en secondes) entre deux appels yfinance pour une même action."""
    return _resolve_non_negative_int(
        cooldown_seconds,
        env_var=MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR,
        default=DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS,
    )


def _has_valid_price(stock: StockData) -> bool:
    """Indique si le titre possède un cours fini et positif ou nul."""
    return stock.price is not None and math.isfinite(stock.price) and stock.price >= 0


def _is_market_data_fresh(
    entry: CatalogEntry | None,
    *,
    now: datetime,
    cooldown_seconds: int,
) -> bool:
    """Indique si les données marché d'une entrée catalogue sont valides et dans la fenêtre de cooldown."""
    if entry is None or not _has_valid_price(entry.stock):
        return False
    if cooldown_seconds <= 0:
        return False
    # Repli sur updated_at pour les entrées legacy sans market_updated_at distinct.
    market_timestamp = entry.market_updated_at or entry.updated_at
    return _to_utc(now) - _to_utc(market_timestamp) < timedelta(seconds=cooldown_seconds)


def _persist_market_data_entry(
    catalog_store: StockCatalogStore,
    *,
    fresh_stock: StockData,
    existing: CatalogEntry | None,
    now: datetime,
) -> CatalogEntry:
    """Persiste uniquement les données marché en préservant une éventuelle évaluation Gemini."""
    if isinstance(catalog_store, _SupportsMarketDataUpdate):
        # Mise à jour atomique/transactionnelle pour ne pas écraser une évaluation concurrente.
        return catalog_store.update_market_data(fresh_stock, updated_at=now)
    entry = merge_catalog_market_data(existing, fresh_stock, updated_at=now)
    catalog_store.save_entry(entry)
    return entry


def should_refresh_gemini(
    existing: CatalogEntry | None,
    fresh_stock: StockData,
    now: datetime,
    max_age_days: int = CATALOG_GEMINI_MAX_AGE_DAYS,
    etf_max_age_days: int = CATALOG_GEMINI_ETF_MAX_AGE_DAYS,
    price_delta_pct: float = CATALOG_GEMINI_PRICE_DELTA_PCT,
    forward_pe_delta_pct: float = CATALOG_GEMINI_FORWARD_PE_DELTA_PCT,
    growth_delta_pts: float = CATALOG_GEMINI_GROWTH_DELTA_PTS,
    min_eval_interval_hours: float = CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS,
    crash_price_delta_pct: float = CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT,
) -> tuple[bool, str]:
    """Détermine si un titre nécessite une réévaluation Gemini et retourne ``(needs_refresh, reason)``.

    Motifs possibles : ``"missing"``, ``"ttl_expired"``, ``"earnings_passed"``,
    ``"price_delta"``, ``"forward_pe_delta"``, ``"growth_delta"`` ou ``"fresh"``.
    """
    resolved_max_age_days = resolve_catalog_gemini_max_age_days(max_age_days)
    resolved_etf_max_age_days = resolve_catalog_gemini_etf_max_age_days(etf_max_age_days)
    resolved_price_delta_pct = resolve_catalog_gemini_price_delta_pct(price_delta_pct)
    resolved_forward_pe_delta_pct = resolve_catalog_gemini_forward_pe_delta_pct(
        forward_pe_delta_pct
    )
    resolved_growth_delta_pts = resolve_catalog_gemini_growth_delta_pts(growth_delta_pts)
    resolved_min_eval_interval_hours = resolve_catalog_gemini_min_eval_interval_hours(
        min_eval_interval_hours
    )
    resolved_crash_price_delta_pct = resolve_catalog_gemini_crash_price_delta_pct(
        crash_price_delta_pct
    )

    if existing is None or existing.evaluation is None:
        return True, "missing"

    effective_type = fresh_stock.quote_type or existing.stock.quote_type
    is_etf = effective_type == "ETF"
    effective_max_age_days = resolved_etf_max_age_days if is_etf else resolved_max_age_days

    # Normalisation UTC pour comparer sans erreur des datetimes naïfs ou avec fuseau.
    now_utc = _to_utc(now)
    eval_ts_utc = _to_utc(existing.evaluation_updated_at or existing.updated_at)
    if now_utc - eval_ts_utc >= timedelta(days=effective_max_age_days):
        return True, "ttl_expired"

    # Cooldown par titre pour éviter les allers-retours intraday (sauf krach >= crash_price_delta_pct ou earnings_passed).
    in_cooldown = (
        resolved_min_eval_interval_hours > 0.0
        and (now_utc - eval_ts_utc) < timedelta(hours=resolved_min_eval_interval_hours)
    )

    # Repli sur existing.stock pour les entrées antérieures à l'introduction d'evaluation_baseline.
    baseline = existing.evaluation_baseline or EvaluationBaseline.from_stock(existing.stock)

    if not is_etf:
        earnings_dt = baseline.earnings_date or fresh_stock.earnings_date
        if earnings_dt is not None:
            earnings_utc = _to_utc(earnings_dt)
            if eval_ts_utc < earnings_utc <= now_utc:
                return True, "earnings_passed"

    # Un cours de référence <= 0 ou non fini empêche le calcul d'un écart relatif valide.
    if (
        baseline.price is not None
        and fresh_stock.price is not None
        and baseline.price > 0
        and math.isfinite(baseline.price)
        and math.isfinite(fresh_stock.price)
    ):
        delta_pct = abs(fresh_stock.price - baseline.price) / baseline.price * 100.0
        if delta_pct >= resolved_crash_price_delta_pct:
            return True, "price_delta"
        if not in_cooldown and delta_pct >= resolved_price_delta_pct:
            return True, "price_delta"

    if not is_etf and not in_cooldown:
        if (
            baseline.forward_pe is not None
            and fresh_stock.forward_pe is not None
            and baseline.forward_pe > 0
            and fresh_stock.forward_pe > 0
            and math.isfinite(baseline.forward_pe)
            and math.isfinite(fresh_stock.forward_pe)
        ):
            pe_delta_pct = (
                abs(fresh_stock.forward_pe - baseline.forward_pe) / baseline.forward_pe * 100.0
            )
            if pe_delta_pct >= resolved_forward_pe_delta_pct:
                return True, "forward_pe_delta"

        for field_name in ("revenue_growth", "earnings_growth"):
            base_val = getattr(baseline, field_name)
            fresh_val = getattr(fresh_stock, field_name)
            if (
                base_val is not None
                and fresh_val is not None
                and math.isfinite(base_val)
                and math.isfinite(fresh_val)
                and abs(fresh_val - base_val) * 100.0 + 1e-9 >= resolved_growth_delta_pts
            ):
                return True, "growth_delta"

    return False, "fresh"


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
    get_push_subscription_store: Callable[[], PushSubscriptionStore] | None = None,
    push_sender: PushSenderFn | None = None,
    market_data: MarketDataProvider | None = None,
) -> dict[str, Any]:
    """Évalue et enregistre l'état des alertes passives par profil sans faire échouer le job."""
    triggered_count = 0
    skipped_count = 0
    push_sent_count = 0
    alert_errors: list[str] = []

    if not current_entries:
        return {
            "sent": push_sent_count,
            "triggered": triggered_count,
            "skipped": skipped_count,
            "errors": alert_errors,
        }

    now = datetime.now(UTC)
    resolved_alert_store: AlertStateStore | None = None
    resolved_inbox_store: AlertInboxStore | None = None
    resolved_push_store: PushSubscriptionStore | None = None
    push_config = resolve_web_push_config() if get_push_subscription_store is not None else None

    for profile in profiles:
        if not profile.alerts.enabled:
            skipped_count += 1
            continue

        candidates = evaluate_profile_alerts(
            profile,
            previous_entries=previous_entries,
            current_entries=current_entries,
            market_data=market_data,
        )
        if not candidates:
            continue

        try:
            if resolved_alert_store is None:
                resolved_alert_store = get_alert_state_store()
            triggered = candidates
            resolved_alert_store.record_alerts(triggered, now=now)
            if get_alert_inbox_store is not None:
                if resolved_inbox_store is None:
                    resolved_inbox_store = get_alert_inbox_store()
                resolved_inbox_store.append_alerts(profile.id, triggered, now=now)
            if get_push_subscription_store is not None and push_config is not None:
                if resolved_push_store is None:
                    resolved_push_store = get_push_subscription_store()
                if len(triggered) == 1:
                    first = triggered[0]
                    push_title = first.title
                    push_body = first.detail
                else:
                    push_title = f"{len(triggered)} nouvelles alertes portefeuille"
                    push_body = ", ".join(item.symbol for item in triggered[:5])
                sent_for_profile, _ = send_push_to_profile(
                    resolved_push_store,
                    profile.id,
                    title=push_title,
                    body=push_body,
                    url="/",
                    tag=f"portfolio-alerts-{profile.id}",
                    config=push_config,
                    sender=push_sender,
                )
                push_sent_count += sent_for_profile
            triggered_count += len(triggered)
        except Exception as exc:
            logger.warning(
                "Échec d'évaluation des alertes passives pour le profil %s (%s) : %s",
                profile.id,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            alert_errors.append(f"{profile.id}: échec d'évaluation des alertes")

    return {
        "sent": push_sent_count,
        "triggered": triggered_count,
        "skipped": skipped_count,
        "errors": alert_errors,
    }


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
        "monthly_ai_quota_limit": profile.monthly_ai_quota_limit,
        "monthly_advisory_quota_limit": profile.monthly_advisory_quota_limit,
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
        logger.warning("Impossible de charger l'index statique des tickers : %s", sanitize_usage_error_message(str(exc)))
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
    id_token: str = Field(max_length=8192)

    @field_validator("id_token", mode="before")
    @classmethod
    def _require_token(cls, value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("id_token ne peut pas être vide.")
        return value.strip()


class _RegisterRequest(BaseModel):
    id_token: str = Field(max_length=8192)
    name: str = Field(max_length=80)
    strategy: str = Field(max_length=500)
    max_position_pct: float = Field(default=25.0, gt=0, le=100)
    base_currency: str | None = Field(default=None, max_length=10)
    account_type: AccountType = "CTO_PEA"
    include_etfs: bool = True
    invite_code: str | None = Field(default=None, max_length=128)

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
    quantity: float = Field(gt=0, le=MAX_POSITION_SHARES)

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
    budget_amount: float | None = Field(default=None, gt=0, le=1_000_000_000)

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
    base_currency: str | None = Field(default=None, max_length=10)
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
    weekly_digest_enabled: bool | None = None
    score_drop_threshold: int | None = Field(default=None, ge=1, le=100)

    @field_validator("score_drop_threshold", mode="before")
    @classmethod
    def _reject_bool_numbers(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("Ce paramètre doit être un nombre.")
        return value


class _AlertAckRequest(BaseModel):
    alert_ids: list[str] | None = Field(default=None, max_length=100)


class _PushSubscriptionKeysRequest(BaseModel):
    p256dh: str = Field(min_length=1, max_length=512)
    auth: str = Field(min_length=1, max_length=256)


class _PushSubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2048)
    keys: _PushSubscriptionKeysRequest


class _PushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2048)


def create_app(
    *,
    store: PortfolioStore | None = None,
    catalog_store: StockCatalogStore | None = None,
    alert_state_store: AlertStateStore | None = None,
    alert_inbox_store: AlertInboxStore | None = None,
    push_subscription_store: PushSubscriptionStore | None = None,
    push_sender: PushSenderFn | None = None,
    api_usage_store: ApiUsageStore | None = None,
    advisory_state_store: AdvisoryStateStore | None = None,
    advisory_stats_store: AdvisoryStatsStore | None = None,
    monthly_quota_store: MonthlyQuotaStore | None = None,
    default_monthly_ai_quota: int | None = None,
    default_monthly_advisory_quota: int | None = None,
    advisory_quota_store: MonthlyQuotaStore | None = None,
    market_data: MarketDataProvider | None = None,
    evaluator: StockEvaluator | None = None,
    suggester: StockSuggester | None = None,
    advisor: StockAdvisor | None = None,
    screenshot_extractor: PortfolioScreenshotExtractor | None = None,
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
    import_rate_limit_max: int | None = None,
    import_rate_limit_window_seconds: float | None = None,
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

    MAX_API_REQUEST_BODY_BYTES = 256 * 1024
    MAX_IMPORT_REQUEST_BODY_BYTES = 10 * 1024 * 1024

    class _BodyTooLargeError(Exception):
        """Levée lorsqu'un corps HTTP dépasse la limite autorisée."""

    class _MaxBodySizeMiddleware:
        """Limite la taille des corps HTTP /api/* avant parsing JSON, auth ou rate limiting."""

        def __init__(self, app: Any) -> None:
            self._app = app

        async def __call__(
            self,
            scope: Any,
            receive: Any,
            send: Any,
        ) -> None:
            if scope.get("type") != "http":
                await self._app(scope, receive, send)
                return
            path = str(scope.get("path", ""))
            if not path.startswith("/api/"):
                await self._app(scope, receive, send)
                return
            max_bytes = (
                MAX_IMPORT_REQUEST_BODY_BYTES
                if path == "/api/portfolio/import/preview"
                else MAX_API_REQUEST_BODY_BYTES
            )
            for raw_key, raw_value in scope.get("headers") or ():
                if raw_key.lower() == b"content-length":
                    try:
                        content_length = int(raw_value.decode("ascii").strip())
                    except (UnicodeDecodeError, ValueError):
                        break
                    if content_length > max_bytes:
                        response = JSONResponse(
                            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                            content={"detail": "Corps de requête trop volumineux."},
                        )
                        await response(scope, receive, send)
                        return
                    break

            received_bytes = 0

            async def _limited_receive() -> dict[str, Any]:
                nonlocal received_bytes
                message = await receive()
                if message.get("type") == "http.request":
                    chunk = message.get("body", b"")
                    received_bytes += len(chunk)
                    if received_bytes > max_bytes:
                        raise _BodyTooLargeError
                return message

            try:
                await self._app(scope, _limited_receive, send)
            except _BodyTooLargeError:
                response = JSONResponse(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    content={"detail": "Corps de requête trop volumineux."},
                )
                await response(scope, receive, send)

    application.add_middleware(_MaxBodySizeMiddleware)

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
    cached_push_subscription_store: PushSubscriptionStore | None = push_subscription_store
    cached_api_usage_store: ApiUsageStore | None = api_usage_store
    cached_advisory_state_store: AdvisoryStateStore | None = advisory_state_store
    cached_advisory_stats_store: AdvisoryStatsStore | None = advisory_stats_store
    cached_advisory_quota_store: MonthlyQuotaStore | None = advisory_quota_store
    cached_monthly_quota_store: MonthlyQuotaStore | None = monthly_quota_store
    resolved_default_monthly_ai_quota = resolve_default_monthly_ai_quota(
        default_monthly_ai_quota
    )
    resolved_default_monthly_advisory_quota = resolve_default_monthly_advisory_quota(
        default_monthly_advisory_quota
    )
    cached_market_data: MarketDataProvider | None = market_data
    cached_evaluator: StockEvaluator | None = evaluator
    cached_suggester: StockSuggester | None = suggester
    cached_advisor: StockAdvisor | None = advisor
    cached_screenshot_extractor: PortfolioScreenshotExtractor | None = screenshot_extractor
    cached_gemini_fallback: Any = None
    deps_lock = threading.RLock()
    monthly_run_lock = threading.Lock()
    catalog_refresh_lock = threading.Lock()
    weekly_digest_lock = threading.Lock()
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

    def _get_push_subscription_store() -> PushSubscriptionStore:
        nonlocal cached_push_subscription_store
        with deps_lock:
            if cached_push_subscription_store is None:
                cached_push_subscription_store = create_push_subscription_store()
            return cached_push_subscription_store

    def _get_api_usage_store() -> ApiUsageStore:
        nonlocal cached_api_usage_store
        with deps_lock:
            if cached_api_usage_store is None:
                cached_api_usage_store = create_api_usage_store()
            return cached_api_usage_store

    def _get_advisory_state_store() -> AdvisoryStateStore:
        nonlocal cached_advisory_state_store
        with deps_lock:
            if cached_advisory_state_store is None:
                cached_advisory_state_store = create_advisory_state_store()
            return cached_advisory_state_store

    def _get_advisory_stats_store() -> AdvisoryStatsStore:
        nonlocal cached_advisory_stats_store
        with deps_lock:
            if cached_advisory_stats_store is None:
                cached_advisory_stats_store = create_advisory_stats_store()
            return cached_advisory_stats_store

    def _get_advisory_quota_store() -> MonthlyQuotaStore:
        nonlocal cached_advisory_quota_store
        with deps_lock:
            if cached_advisory_quota_store is None:
                cached_advisory_quota_store = create_monthly_quota_store(
                    subcollection_name=DEFAULT_ADVISORY_QUOTA_SUBCOLLECTION
                )
            return cached_advisory_quota_store

    def _effective_monthly_advisory_quota(profile: PortfolioProfile) -> int:
        if profile.monthly_advisory_quota_limit is not None:
            return profile.monthly_advisory_quota_limit
        return resolved_default_monthly_advisory_quota

    _advisory_slot_prefixes: dict[str, str] = {
        "suggest": "SG",
        "advise": "AD",
        "import_ocr": "OC",
    }

    def _claim_advisory_quota_slot(
        profile: PortfolioProfile,
        kind: str,
    ) -> tuple[str, str, bool]:
        ref_now = datetime.now(UTC)
        month = current_month_utc(ref_now)
        limit = _effective_monthly_advisory_quota(profile)
        prefix = _advisory_slot_prefixes.get(kind) or re.sub(
            r"[^A-Z0-9]", "", kind.upper()
        )[:2] or "AV"
        # Format strictement compatible SYMBOL_PATTERN (max 16 car., sans '_').
        slot = f"{prefix}-{ref_now.strftime('%d%H%M%S')}-{secrets.token_hex(2).upper()}"
        try:
            updated = _get_advisory_quota_store().try_claim_symbols(
                profile.id,
                month,
                [slot],
                limit=limit,
                now=ref_now,
            )
            if slot not in updated.symbols:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=(
                        f"Quota mensuel d'analyses IA atteint "
                        f"({limit}/mois : suggest, advise ou import OCR)."
                    ),
                )
            return month, slot, True
        except HTTPException:
            raise
        except FirestoreLimitError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Quota mensuel d'analyses IA atteint "
                    f"({limit}/mois : suggest, advise ou import OCR)."
                ),
            ) from exc
        except Exception as exc:
            logger.error(
                "Impossible de vérifier le quota advisory pour '%s' (%s) : %s",
                profile.id,
                kind,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Quota d'analyses IA temporairement indisponible.",
            ) from exc

    def _release_advisory_quota_slot(
        profile_id: str,
        month: str,
        slot: str,
        claimed: bool,
    ) -> None:
        if not claimed:
            return
        try:
            _get_advisory_quota_store().release_symbol(
                profile_id,
                month,
                slot,
                now=datetime.now(UTC),
            )
        except Exception:
            pass

    def _get_monthly_quota_store() -> MonthlyQuotaStore:
        nonlocal cached_monthly_quota_store
        with deps_lock:
            if cached_monthly_quota_store is None:
                cached_monthly_quota_store = create_monthly_quota_store()
            return cached_monthly_quota_store

    def _claim_single_symbol_atomic(
        quota_store: MonthlyQuotaStore,
        profile_id: str,
        month: str,
        symbol: str,
        *,
        limit: int,
        now: datetime,
    ) -> tuple[MonthlyAiQuotaUsage, bool]:
        if isinstance(quota_store, (InMemoryMonthlyQuotaStore, FirestoreMonthlyQuotaStore)):
            return quota_store.try_claim_symbol_with_status(
                profile_id,
                month,
                symbol,
                limit=limit,
                now=now,
            )
        existing_usage = quota_store.get_usage(profile_id, month)
        already_claimed = existing_usage is not None and symbol in existing_usage.symbols
        if already_claimed and existing_usage is not None:
            return existing_usage, False
        claimed_usage = quota_store.try_claim_symbols(
            profile_id,
            month,
            [symbol],
            limit=limit,
            now=now,
        )
        return claimed_usage, symbol in claimed_usage.symbols

    def _effective_monthly_ai_quota(profile: PortfolioProfile) -> int:
        if profile.monthly_ai_quota_limit is not None:
            return profile.monthly_ai_quota_limit
        return resolved_default_monthly_ai_quota

    def _get_quota_status_for_profile(
        profile: PortfolioProfile,
        *,
        now: datetime | None = None,
    ) -> QuotaStatus:
        ref_now = _to_utc(now if now is not None else datetime.now(UTC))
        month = current_month_utc(ref_now)
        limit = _effective_monthly_ai_quota(profile)
        usage = _get_monthly_quota_store().get_usage(profile.id, month)
        return build_quota_status(usage, limit=limit, now=ref_now)

    def _get_advisory_quota_status_for_profile(
        profile: PortfolioProfile,
        *,
        now: datetime | None = None,
    ) -> QuotaStatus:
        ref_now = _to_utc(now if now is not None else datetime.now(UTC))
        month = current_month_utc(ref_now)
        limit = _effective_monthly_advisory_quota(profile)
        usage = _get_advisory_quota_store().get_usage(profile.id, month)
        return build_quota_status(usage, limit=limit, now=ref_now)

    def _release_claimed_symbol_best_effort(
        profile_id: str,
        month: str,
        symbol: str,
    ) -> None:
        try:
            _get_monthly_quota_store().release_symbol(
                profile_id,
                month,
                symbol,
                now=datetime.now(UTC),
            )
        except Exception as exc:
            logger.warning(
                "Impossible de libérer le symbole %s du quota '%s/%s' : %s",
                symbol,
                profile_id,
                month,
                sanitize_usage_error_message(str(exc)),
            )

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

    def _get_import_rate_limit_max() -> int:
        return resolve_import_rate_limit_max(import_rate_limit_max)

    def _get_import_rate_limit_window_seconds() -> float:
        return resolve_import_rate_limit_window_seconds(import_rate_limit_window_seconds)

    def _get_position_eval_rate_limit_max() -> int:
        return resolve_position_eval_rate_limit_max()

    def _get_position_eval_rate_limit_window_seconds() -> float:
        return resolve_position_eval_rate_limit_window_seconds()

    def _get_screenshot_extractor() -> PortfolioScreenshotExtractor:
        nonlocal cached_screenshot_extractor
        with deps_lock:
            if cached_screenshot_extractor is None:
                cached_screenshot_extractor = GeminiScreenshotExtractor()
            return cached_screenshot_extractor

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

    def _ensure_symbol_market_data(
        symbol: str,
        *,
        actor_type: ApiUsageActorType,
        actor_id: str,
        operation: str = "market_refresh",
        catalog_store: StockCatalogStore | None = None,
        market_provider: MarketDataProvider | None = None,
        existing_entry: CatalogEntry | None = None,
        has_existing_entry: bool = False,
        now: datetime | None = None,
    ) -> tuple[CatalogEntry | None, bool]:
        """Garantit des données marché récentes pour un symbole avec cooldown par action.

        Retourne ``(entry, refreshed)`` où ``refreshed`` vaut ``True`` si yfinance a été appelé.
        """
        normalized = normalize_symbol(symbol, field_name="symbol")
        resolved_now = now if now is not None else datetime.now(UTC)
        try:
            cooldown_seconds = resolve_market_refresh_cooldown_seconds()
        except ValueError as cfg_exc:
            logger.warning(
                "Configuration %s invalide, défaut appliqué : %s",
                MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR,
                sanitize_usage_error_message(str(cfg_exc)),
            )
            cooldown_seconds = DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS

        resolved_catalog_store = catalog_store if catalog_store is not None else _get_catalog_store()
        if has_existing_entry:
            existing = existing_entry
        else:
            try:
                existing = resolved_catalog_store.get_entry(normalized)
            except Exception as exc:
                logger.warning(
                    "Impossible de lire le catalogue pour %s (%s) : %s",
                    normalized,
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )
                existing = None

        if _is_market_data_fresh(existing, now=resolved_now, cooldown_seconds=cooldown_seconds):
            return existing, False

        resolved_provider = (
            market_provider
            if market_provider is not None
            else _track_market_data(
                operation=operation,
                actor_type=actor_type,
                actor_id=actor_id,
            )
        )
        fresh_stock = resolved_provider.get(normalized, force_refresh=True)
        if not _has_valid_price(fresh_stock):
            raise MarketDataError(
                f"Cours indisponible ou invalide pour le symbole {normalized} : "
                f"{fresh_stock.price!r}."
            )

        entry: CatalogEntry
        try:
            # Inutile de scanner tout le catalogue si le symbole existe déjà.
            if existing is None:
                existing_symbols = {
                    item.strip().upper() for item in resolved_catalog_store.list_symbols()
                }
                try:
                    max_catalog_entries = resolve_max_catalog_entries()
                except ValueError as cfg_exc:
                    logger.warning(
                        "Configuration %s invalide, défaut appliqué : %s",
                        MAX_CATALOG_ENTRIES_ENV_VAR,
                        sanitize_usage_error_message(str(cfg_exc)),
                    )
                    max_catalog_entries = MAX_CATALOG_ENTRIES
                if (
                    normalized not in existing_symbols
                    and len(existing_symbols) >= max_catalog_entries
                ):
                    logger.warning(
                        "Plafond du catalogue atteint (%d/%d) : %s ne sera pas persisté.",
                        len(existing_symbols),
                        max_catalog_entries,
                        normalized,
                    )
                    entry = merge_catalog_market_data(None, fresh_stock, updated_at=resolved_now)
                else:
                    entry = _persist_market_data_entry(
                        resolved_catalog_store,
                        fresh_stock=fresh_stock,
                        existing=existing,
                        now=resolved_now,
                    )
            else:
                entry = _persist_market_data_entry(
                    resolved_catalog_store,
                    fresh_stock=fresh_stock,
                    existing=existing,
                    now=resolved_now,
                )
        except Exception as exc:
            logger.warning("Impossible de mettre en cache %s : %s", normalized, sanitize_usage_error_message(str(exc)))
            entry = merge_catalog_market_data(existing, fresh_stock, updated_at=resolved_now)

        return entry, True

    def _ensure_symbol_initial_evaluation(
        entry: CatalogEntry | None,
        *,
        symbol: str,
        actor_type: ApiUsageActorType,
        actor_id: str,
        operation: str = "position_add",
        catalog_store: StockCatalogStore | None = None,
        now: datetime | None = None,
    ) -> tuple[bool, str | None]:
        """Appelle Gemini en best-effort si l'entrée catalogue n'a pas encore d'évaluation.

        Retourne ``(evaluation_refreshed, evaluation_warning)``.
        """
        if entry is None or entry.evaluation is not None:
            return False, None
        if not _has_valid_price(entry.stock):
            return False, None

        resolved_now = now if now is not None else datetime.now(UTC)
        resolved_catalog_store = catalog_store if catalog_store is not None else _get_catalog_store()
        market_ts = entry.market_updated_at or entry.updated_at

        try:
            existing_symbols = {item.strip().upper() for item in resolved_catalog_store.list_symbols()}
            try:
                max_catalog_entries = resolve_max_catalog_entries()
            except ValueError as cfg_exc:
                logger.warning(
                    "Configuration %s invalide, défaut appliqué : %s",
                    MAX_CATALOG_ENTRIES_ENV_VAR,
                    sanitize_usage_error_message(str(cfg_exc)),
                )
                max_catalog_entries = MAX_CATALOG_ENTRIES
            if symbol not in existing_symbols and len(existing_symbols) >= max_catalog_entries:
                logger.warning(
                    "Plafond du catalogue atteint (%d/%d) : évaluation initiale de %s non persistée.",
                    len(existing_symbols),
                    max_catalog_entries,
                    symbol,
                )
                return False, None
        except Exception as exc:
            logger.warning(
                "Impossible de vérifier le plafond du catalogue pour %s (%s) : %s",
                symbol,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )

        try:
            resolved_evaluator = _get_evaluator()
            evaluation = _call_with_usage_tracking(
                provider="gemini",
                operation=operation,
                actor_type=actor_type,
                actor_id=actor_id,
                symbols=[symbol],
                fn=lambda: resolved_evaluator.evaluate(entry.stock),
            )
            if isinstance(resolved_catalog_store, _SupportsEvaluationUpdate):
                resolved_catalog_store.update_evaluation(
                    entry.stock,
                    evaluation,
                    market_updated_at=market_ts,
                    updated_at=resolved_now,
                )
            else:
                updated_entry = CatalogEntry(
                    symbol=symbol,
                    stock=entry.stock,
                    evaluation=evaluation,
                    evaluation_baseline=EvaluationBaseline.from_stock(entry.stock),
                    updated_at=resolved_now,
                    market_updated_at=market_ts,
                    evaluation_updated_at=resolved_now,
                )
                resolved_catalog_store.save_entry(updated_entry)
            return True, None
        except Exception as exc:
            warning = format_safe_symbol_error(exc)
            logger.warning(
                "Impossible d'évaluer initialement %s via Gemini (%s) : %s",
                symbol,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            return False, warning

    @application.post("/jobs/refresh-catalog", response_model=None)
    def refresh_catalog(
        include_gemini: bool = False,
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
            return _execute_refresh_catalog(include_gemini=include_gemini)
        finally:
            catalog_refresh_lock.release()

    def _read_weekly_digest_score(profile_id: str) -> int | None:
        try:
            state_store = _get_alert_state_store()
            getter = getattr(state_store, "get_weekly_digest_state", None)
            if not callable(getter):
                return None
            last_score, _ = getter(profile_id)
            return last_score if isinstance(last_score, int) and not isinstance(last_score, bool) else None
        except Exception as exc:
            logger.warning(
                "Impossible de lire le dernier score hebdomadaire pour %s (%s) : %s",
                profile_id,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            return None

    class _CatalogOnlyMarketDataProvider:
        """Fournisseur mémoire strict (aucun appel réseau) pour les jobs sans coût externe."""

        def __init__(self, stocks: Mapping[str, StockData]) -> None:
            self._stocks = stocks

        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            normalized = symbol.strip().upper()
            stock = self._stocks.get(normalized)
            if stock is None:
                raise MarketDataError(f"Données catalogue absentes pour {normalized}.")
            return stock

    @application.post("/jobs/weekly-digest", response_model=None)
    def weekly_digest_job(
        _auth: None = Depends(_verify_catalog_refresh_auth),
    ) -> dict[str, Any]:
        """Envoie le digest hebdomadaire par Web Push sans déclencher d'appel IA ni yfinance."""
        if not weekly_digest_lock.acquire(blocking=False):
            logger.warning(
                "Requête /jobs/weekly-digest refusée : un envoi est déjà en cours."
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=WEEKLY_DIGEST_IN_PROGRESS_MESSAGE,
            )

        try:
            return _execute_weekly_digest()
        finally:
            weekly_digest_lock.release()

    def _execute_weekly_digest() -> dict[str, Any]:
        try:
            config, _ = _get_store().load_preferences()
        except Exception as exc:
            logger.error(
                "Impossible de charger preferences.json (weekly-digest) : %s",
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Impossible de charger la configuration des portefeuilles.",
            ) from exc

        now_utc = datetime.now(UTC)
        cutoff_7d = now_utc - timedelta(days=7)

        all_symbols: set[str] = set()
        for prof in config.profiles:
            all_symbols.update(collect_profile_symbols(prof))

        catalog_entries: dict[str, CatalogEntry | None] = {}
        catalog_stocks: dict[str, StockData] = {}
        if all_symbols:
            try:
                catalog_store = _get_catalog_store()
                get_entries = getattr(catalog_store, "get_entries", None)
                if callable(get_entries):
                    loaded = get_entries(sorted(all_symbols))
                    for sym, entry in loaded.items():
                        norm = sym.strip().upper()
                        catalog_entries[norm] = entry
                        catalog_stocks[norm] = entry.stock
                else:
                    for sym in sorted(all_symbols):
                        entry = _get_catalog_entry_safe(sym)
                        catalog_entries[sym] = entry
                        if entry is not None:
                            catalog_stocks[sym] = entry.stock
            except Exception as exc:
                logger.warning(
                    "Lecture catalogue impossible (weekly-digest, %s) : %s",
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )

        recent_history: list[Any] = []
        alert_store = _get_alert_state_store()
        try:
            recent_history = [
                item
                for item in alert_store.list_history(limit=500)
                if _to_utc(item.triggered_at) >= cutoff_7d
            ]
        except Exception as exc:
            logger.warning(
                "Impossible de lire l'historique d'alertes (weekly-digest, %s) : %s",
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )

        push_store = _get_push_subscription_store()
        push_config = resolve_web_push_config()
        save_state = getattr(alert_store, "save_weekly_digest_state", None)
        catalog_only_provider = _CatalogOnlyMarketDataProvider(catalog_stocks)

        profiles_checked = 0
        profiles_sent = 0
        push_sent = 0
        push_removed = 0
        skipped_disabled = 0
        skipped_no_subscription = 0

        for prof in config.profiles:
            profiles_checked += 1
            if not prof.alerts.weekly_digest_enabled:
                skipped_disabled += 1
                continue

            held_positions = [
                pos for pos in prof.snapshot.positions if pos.shares >= ZERO_SHARES_EPSILON
            ]
            valid_held = [
                pos for pos in held_positions if pos.symbol.strip().upper() in catalog_stocks
            ]
            valuation: PortfolioValuation | None = None
            if valid_held:
                valuation_profile = prof.model_copy(
                    update={"snapshot": prof.snapshot.model_copy(update={"positions": valid_held})}
                )
                try:
                    valuation = valuate_portfolio(valuation_profile, catalog_only_provider)
                except Exception as exc:
                    logger.warning(
                        "Valorisation catalogue seule impossible pour %s (weekly-digest) : %s",
                        prof.id,
                        sanitize_usage_error_message(str(exc)),
                    )

            last_score = _read_weekly_digest_score(prof.id)
            raw_health = compute_portfolio_health(valuation, catalog_entries, weekly_delta=None)
            health = (
                raw_health.model_copy(
                    update={"weekly_delta": raw_health.score - last_score}
                )
                if raw_health is not None and last_score is not None
                else raw_health
            )

            upcoming_7d = compute_upcoming_earnings(
                prof,
                catalog_entries,
                now=now_utc,
                window_days=7,
            )
            profile_symbols = collect_profile_symbols(prof)
            profile_alerts = [
                item for item in recent_history if item.symbol.strip().upper() in profile_symbols
            ]
            title, body = build_weekly_digest_payload(
                health=health,
                upcoming_earnings_7d=upcoming_7d,
                recent_alerts=profile_alerts,
            )

            sent_count, removed_count = send_push_to_profile(
                push_store,
                prof.id,
                title=title,
                body=body,
                url="/",
                tag="weekly-digest",
                config=push_config,
                sender=push_sender,
            )
            push_sent += sent_count
            push_removed += removed_count
            if sent_count > 0:
                profiles_sent += 1
            else:
                skipped_no_subscription += 1

            if callable(save_state):
                try:
                    save_state(
                        prof.id,
                        health.score if health is not None else None,
                        now=now_utc,
                    )
                except Exception as exc:
                    logger.warning(
                        "Impossible de persister le score hebdomadaire pour %s (%s) : %s",
                        prof.id,
                        type(exc).__name__,
                        sanitize_usage_error_message(str(exc)),
                    )

        return {
            "status": "ok",
            "profiles_checked": profiles_checked,
            "profiles_sent": profiles_sent,
            "push_sent": push_sent,
            "push_removed": push_removed,
            "skipped_disabled": skipped_disabled,
            "skipped_no_subscription": skipped_no_subscription,
        }

    def _execute_refresh_catalog(include_gemini: bool = False) -> dict[str, Any] | JSONResponse:
        try:
            config, _ = _get_store().load_preferences()
        except Exception as exc:
            logger.error("Impossible de charger preferences.json : %s", sanitize_usage_error_message(str(exc)))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Impossible de charger la configuration des portefeuilles.",
            ) from exc

        active_symbols: set[str] = set()
        for profile in config.profiles:
            active_symbols.update(collect_profile_symbols(profile))

        try:
            max_age_days = resolve_catalog_gemini_max_age_days() if include_gemini else CATALOG_GEMINI_MAX_AGE_DAYS
            etf_max_age_days = (
                resolve_catalog_gemini_etf_max_age_days()
                if include_gemini
                else CATALOG_GEMINI_ETF_MAX_AGE_DAYS
            )
            price_delta_pct = (
                resolve_catalog_gemini_price_delta_pct() if include_gemini else CATALOG_GEMINI_PRICE_DELTA_PCT
            )
            forward_pe_delta_pct = (
                resolve_catalog_gemini_forward_pe_delta_pct()
                if include_gemini
                else CATALOG_GEMINI_FORWARD_PE_DELTA_PCT
            )
            growth_delta_pts = (
                resolve_catalog_gemini_growth_delta_pts()
                if include_gemini
                else CATALOG_GEMINI_GROWTH_DELTA_PTS
            )
            min_eval_interval_hours = (
                resolve_catalog_gemini_min_eval_interval_hours()
                if include_gemini
                else CATALOG_GEMINI_MIN_EVAL_INTERVAL_HOURS
            )
            crash_price_delta_pct = (
                resolve_catalog_gemini_crash_price_delta_pct()
                if include_gemini
                else CATALOG_GEMINI_CRASH_PRICE_DELTA_PCT
            )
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
            resolved_evaluator = _get_evaluator() if (include_gemini and active_symbols) else None
        except Exception as exc:
            logger.error(
                "Impossible d'initialiser les dépendances de /jobs/refresh-catalog (%s) : %s",
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=MONTHLY_DEPENDENCIES_ERROR_MESSAGE,
            ) from exc

        try:
            cooldown_seconds = resolve_market_refresh_cooldown_seconds()
        except ValueError as cfg_exc:
            logger.warning(
                "Configuration %s invalide, défaut appliqué : %s",
                MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR,
                sanitize_usage_error_message(str(cfg_exc)),
            )
            cooldown_seconds = DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS

        try:
            existing_symbols = resolved_catalog_store.list_symbols()
        except Exception as exc:
            logger.error(
                "Impossible de lister les entrées du catalogue (%s) : %s",
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Impossible de lister le catalogue d'actions.",
            ) from exc

        obsolete_symbols = sorted(existing_symbols - active_symbols)
        deleted: list[str] = []
        updated: list[str] = []
        market_updated: list[str] = []
        market_skipped_cooldown = 0
        gemini_updated: dict[str, int] = {
            "missing": 0,
            "ttl_expired": 0,
            "earnings_passed": 0,
            "price_delta": 0,
            "forward_pe_delta": 0,
            "growth_delta": 0,
        }
        gemini_skipped = 0
        succeeded_count = 0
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
                    sanitize_usage_error_message(str(exc)),
                )

        if active_symbols and resolved_market_data is not None and (not include_gemini or resolved_evaluator is not None):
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
                        sanitize_usage_error_message(str(exc)),
                    )
                    continue
                previous_entries[symbol] = existing

                market_was_refreshed = False
                if _is_market_data_fresh(existing, now=now, cooldown_seconds=cooldown_seconds):
                    assert existing is not None
                    market_skipped_cooldown += 1
                    daily_views[symbol] = existing
                    if not include_gemini:
                        succeeded_count += 1
                        continue
                    fresh_stock = existing.stock
                else:
                    try:
                        fresh_stock = resolved_market_data.get(symbol, force_refresh=True)
                        if not _has_valid_price(fresh_stock):
                            raise MarketDataError(
                                f"Cours indisponible ou invalide pour le symbole {symbol} : "
                                f"{fresh_stock.price!r}."
                            )
                        market_was_refreshed = True
                    except (StockNotFoundError, MarketDataError) as exc:
                        # Garde-fou anti-pollution : aucun appel Gemini ni écriture catalogue si yfinance échoue.
                        errors.append(f"{symbol}: {format_safe_symbol_error(exc)}")
                        logger.warning(
                            "Données marché indisponibles pour %s lors du rafraîchissement (%s) : %s",
                            symbol,
                            type(exc).__name__,
                            sanitize_usage_error_message(str(exc)),
                        )
                        continue
                    except Exception as exc:
                        errors.append(f"{symbol}: {format_safe_symbol_error(exc)}")
                        logger.warning(
                            "Erreur inattendue de données marché pour %s (%s) : %s",
                            symbol,
                            type(exc).__name__,
                            sanitize_usage_error_message(str(exc)),
                        )
                        continue

                if not include_gemini:
                    try:
                        persisted = _persist_market_data_entry(
                            resolved_catalog_store,
                            fresh_stock=fresh_stock,
                            existing=existing,
                            now=now,
                        )
                        market_updated.append(symbol)
                        daily_views[symbol] = persisted
                        succeeded_count += 1
                    except Exception as exc:
                        errors.append(f"{symbol}: {CATALOG_SAVE_ERROR_MESSAGE}")
                        logger.warning(
                            "Échec d'enregistrement des données marché pour %s (%s) : %s",
                            symbol,
                            type(exc).__name__,
                            sanitize_usage_error_message(str(exc)),
                        )
                    continue

                assert resolved_evaluator is not None
                needs_gemini, reason = should_refresh_gemini(
                    existing,
                    fresh_stock,
                    now=now,
                    max_age_days=max_age_days,
                    etf_max_age_days=etf_max_age_days,
                    price_delta_pct=price_delta_pct,
                    forward_pe_delta_pct=forward_pe_delta_pct,
                    growth_delta_pts=growth_delta_pts,
                    min_eval_interval_hours=min_eval_interval_hours,
                    crash_price_delta_pct=crash_price_delta_pct,
                )

                if not needs_gemini:
                    assert existing is not None
                    if market_was_refreshed:
                        try:
                            persisted = _persist_market_data_entry(
                                resolved_catalog_store,
                                fresh_stock=fresh_stock,
                                existing=existing,
                                now=now,
                            )
                            market_updated.append(symbol)
                            daily_views[symbol] = persisted
                            gemini_skipped += 1
                            succeeded_count += 1
                        except Exception as exc:
                            errors.append(f"{symbol}: {CATALOG_SAVE_ERROR_MESSAGE}")
                            logger.warning(
                                "Échec d'enregistrement des données marché pour %s (%s) : %s",
                                symbol,
                                type(exc).__name__,
                                sanitize_usage_error_message(str(exc)),
                            )
                    else:
                        daily_views[symbol] = existing
                        gemini_skipped += 1
                        succeeded_count += 1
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
                        sanitize_usage_error_message(str(exc)),
                    )
                    if is_gemini_auth_error(exc):
                        break
                    continue

                try:
                    market_ts = (
                        now
                        if market_was_refreshed or existing is None
                        else (existing.market_updated_at or existing.updated_at)
                    )
                    entry = CatalogEntry(
                        symbol=symbol,
                        stock=fresh_stock,
                        evaluation=evaluation,
                        evaluation_baseline=EvaluationBaseline.from_stock(fresh_stock),
                        updated_at=now,
                        market_updated_at=market_ts,
                        evaluation_updated_at=now,
                    )
                    if isinstance(resolved_catalog_store, _SupportsEvaluationUpdate):
                        entry = resolved_catalog_store.update_evaluation(
                            fresh_stock,
                            evaluation,
                            market_updated_at=market_ts,
                            updated_at=now,
                        )
                    else:
                        resolved_catalog_store.save_entry(entry)
                    updated.append(symbol)
                    if market_was_refreshed:
                        market_updated.append(symbol)
                    gemini_updated[reason] = gemini_updated.get(reason, 0) + 1
                    daily_views[symbol] = entry
                    succeeded_count += 1
                except Exception as exc:
                    errors.append(f"{symbol}: {CATALOG_SAVE_ERROR_MESSAGE}")
                    logger.warning(
                        "Échec d'enregistrement catalogue pour %s (%s) : %s",
                        symbol,
                        type(exc).__name__,
                        sanitize_usage_error_message(str(exc)),
                    )

        # Un run où tous les titres actifs sont "fresh" (cooldown ou gemini_skipped) reste un succès HTTP 200.
        all_active_failed = len(active_symbols) > 0 and succeeded_count == 0
        alerts_summary = _dispatch_refresh_alerts(
            profiles=config.profiles,
            previous_entries=previous_entries,
            current_entries=daily_views,
            get_alert_state_store=_get_alert_state_store,
            get_alert_inbox_store=_get_alert_inbox_store,
            get_push_subscription_store=_get_push_subscription_store,
            push_sender=push_sender,
            market_data=resolved_market_data,
        )
        payload: dict[str, Any] = {
            "status": "error" if all_active_failed else ("ok" if not errors else "partial_error"),
            "include_gemini": include_gemini,
            "active_count": len(active_symbols),
            "updated": updated,
            "market_updated": market_updated,
            "market_skipped_cooldown": market_skipped_cooldown,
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
            logger.error("Impossible de charger preferences.json : %s", sanitize_usage_error_message(str(exc)))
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
                sanitize_usage_error_message(str(exc)),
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
                                sanitize_usage_error_message(str(exc)),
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
                            sanitize_usage_error_message(str(exc)),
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
                            evaluation_baseline=EvaluationBaseline.from_stock(stock),
                            updated_at=eval_now,
                            market_updated_at=eval_now,
                            evaluation_updated_at=eval_now,
                        )
                        run_entries[symbol] = new_entry
                        try:
                            if isinstance(resolved_catalog_store, _SupportsEvaluationUpdate):
                                new_entry = resolved_catalog_store.update_evaluation(
                                    stock,
                                    evaluation,
                                    market_updated_at=eval_now,
                                    updated_at=eval_now,
                                )
                                run_entries[symbol] = new_entry
                            else:
                                resolved_catalog_store.save_entry(new_entry)
                        except Exception as save_exc:
                            logger.warning(
                                "Impossible d'enregistrer %s dans le catalogue (%s) : %s",
                                symbol,
                                type(save_exc).__name__,
                                sanitize_usage_error_message(str(save_exc)),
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
                            sanitize_usage_error_message(str(exc)),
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
                    sanitize_usage_error_message(str(exc)),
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
    import_rate_limiter = _SlidingWindowRateLimiter(
        _get_import_rate_limit_max,
        _get_import_rate_limit_window_seconds,
    )
    import_commit_rate_limiter = _SlidingWindowRateLimiter(
        _get_import_rate_limit_max,
        _get_import_rate_limit_window_seconds,
    )
    position_eval_rate_limiter = _SlidingWindowRateLimiter(
        _get_position_eval_rate_limit_max,
        _get_position_eval_rate_limit_window_seconds,
    )
    alerts_test_rate_limiter = _SlidingWindowRateLimiter(
        lambda: 5,
        lambda: 60.0,
    )
    push_subscribe_rate_limiter = _SlidingWindowRateLimiter(
        lambda: 15,
        lambda: 60.0,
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

    def _enforce_import_rate_limit(profile: PortfolioProfile) -> None:
        _enforce_rate_limit(
            import_rate_limiter,
            profile.id,
            "Trop d'imports de portefeuille.",
        )

    def _enforce_import_commit_rate_limit(profile: PortfolioProfile) -> None:
        _enforce_rate_limit(
            import_commit_rate_limiter,
            profile.id,
            "Trop d'imports de portefeuille.",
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
            issuer not in _GOOGLE_OIDC_ISSUERS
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

    def _load_preferences_or_503(
        store_instance: PortfolioStore,
        *,
        action_label: str,
        detail: str = "Stockage des préférences indisponible.",
    ) -> tuple[PreferencesConfig, str | int | None]:
        try:
            return store_instance.load_preferences()
        except Exception as exc:
            logger.error(
                "Impossible de charger preferences.json (%s, %s) : %s",
                action_label,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=detail,
            ) from exc

    def _load_profile_by_id(profile_id: str) -> PortfolioProfile | None:
        store_instance = _get_store()
        if isinstance(store_instance, FirestorePortfolioStore):
            try:
                return store_instance.get_profile(profile_id)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Profil introuvable pour cette session.",
                ) from exc
            except FirestoreStoreError as exc:
                logger.error("Erreur Firestore (get_profile) : %s", sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
            except Exception as exc:
                logger.error(
                    "Impossible de charger le profil Firestore (%s) : %s",
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
        config, _ = _load_preferences_or_503(store_instance, action_label="get_profile")
        return next((item for item in config.profiles if item.id == profile_id), None)

    def _load_profile_by_email(email: str) -> PortfolioProfile | None:
        store_instance = _get_store()
        if isinstance(store_instance, FirestorePortfolioStore):
            try:
                return store_instance.get_profile_by_email(email)
            except FirestoreStoreError as exc:
                logger.error("Erreur Firestore (get_profile_by_email) : %s", sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
            except Exception as exc:
                logger.error(
                    "Impossible de rechercher le profil Firestore (%s) : %s",
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
        config, _ = _load_preferences_or_503(store_instance, action_label="get_profile_by_email")
        return next((item for item in config.profiles if item.email == email), None)

    def _register_profile_in_store(
        payload: _RegisterRequest,
        token_email: str,
        max_profiles: int,
    ) -> PortfolioProfile:
        store_instance = _get_store()
        if isinstance(store_instance, FirestorePortfolioStore):
            try:
                return store_instance.register_profile(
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
                logger.warning("Validation du profil impossible (register) : %s", sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Données d'inscription invalides.",
                ) from exc
            except FirestoreStoreError as exc:
                logger.error("Erreur Firestore (register) : %s", sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Stockage des préférences indisponible.",
                ) from exc
            except Exception as exc:
                logger.error("Erreur lors de la sauvegarde (register) : %s", sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Impossible de créer le profil.",
                ) from exc

        for attempt in range(MAX_OPTIMISTIC_SAVE_RETRIES + 1):
            config, version_token = _load_preferences_or_503(
                store_instance,
                action_label="register",
            )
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
                logger.warning("Validation du profil impossible (register) : %s", sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Données d'inscription invalides.",
                ) from exc

            try:
                store_instance.save_preferences(updated_config, version_token=version_token)
                return candidate
            except StorePreconditionError as exc:
                if attempt >= MAX_OPTIMISTIC_SAVE_RETRIES:
                    logger.error("Conflit concurrentiel persistant lors de l'inscription : %s", sanitize_usage_error_message(str(exc)))
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Conflit concurrentiel lors de la création du compte. Réessayez.",
                    ) from exc
                continue
            except Exception as exc:
                logger.error("Erreur lors de la sauvegarde (register) : %s", sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Impossible de créer le profil.",
                ) from exc

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Conflit concurrentiel lors de la création du compte. Réessayez.",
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
        profile = _load_profile_by_id(profile_id)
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
                    sanitize_usage_error_message(str(exc)),
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Conflit ou données invalides lors de la sauvegarde.",
                ) from exc
            except FirestoreStoreError as exc:
                logger.error("Erreur Firestore (%s) : %s", action_label, sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Impossible d'enregistrer les modifications.",
                ) from exc
            except Exception as exc:
                logger.error("Erreur lors de la sauvegarde (%s) : %s", action_label, sanitize_usage_error_message(str(exc)))
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Impossible d'enregistrer les modifications.",
                ) from exc

        for attempt in range(MAX_OPTIMISTIC_SAVE_RETRIES + 1):
            config, version_token = _load_preferences_or_503(
                store_instance,
                action_label=action_label,
                detail="Impossible de charger les préférences.",
            )
            current_profile = next((item for item in config.profiles if item.id == profile_id), None)
            if current_profile is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Profil introuvable pour cette session.",
                )

            try:
                updated_profile = mutate(current_profile, config)
                new_profiles = [
                    updated_profile if item.id == profile_id else item for item in config.profiles
                ]
                updated_config = PreferencesConfig(profiles=new_profiles)
            except HTTPException:
                raise
            except ValidationError as exc:
                logger.warning(
                    "Validation des préférences impossible (%s) : %s",
                    action_label,
                    sanitize_usage_error_message(str(exc)),
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Données de profil invalides.",
                ) from exc

            try:
                store_instance.save_preferences(updated_config, version_token=version_token)
                return updated_profile
            except StorePreconditionError as exc:
                if attempt >= MAX_OPTIMISTIC_SAVE_RETRIES:
                    logger.error(
                        "Conflit concurrentiel persistant après %s (%s).",
                        action_label,
                        sanitize_usage_error_message(str(exc)),
                    )
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Conflit concurrentiel lors de la sauvegarde. Réessayez.",
                    ) from exc
                continue
            except Exception as exc:
                logger.error("Erreur lors de la sauvegarde (%s) : %s", action_label, sanitize_usage_error_message(str(exc)))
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
                sanitize_usage_error_message(str(exc)),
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
                        sanitize_usage_error_message(str(exc)),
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
                        sanitize_usage_error_message(str(exc)),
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

    def _round_indicative_amount(value: float) -> float | None:
        """Arrondit un montant indicatif pour éviter la fausse précision (dizaine si >= 100, unité sinon)."""
        if not math.isfinite(value):
            return None
        rounded = round(value / 10.0) * 10.0 if abs(value) >= 100.0 else float(round(value))
        if rounded == 0.0:
            return None
        return float(rounded)

    def _compute_estimated_amount_delta(
        item: PortfolioAdviceItem,
        *,
        budget_amount: float | None,
        valuation: PortfolioValuation | None,
        values_by_symbol: Mapping[str, float],
    ) -> float | None:
        """Calcule le montant indicatif signé (sans nombre d'actions) pour une recommandation."""
        sym = item.symbol.strip().upper()
        current_value = values_by_symbol.get(sym, 0.0)

        if item.action == "VENDRE" or item.target_weight_pct == 0.0:
            if valuation is None or sym not in values_by_symbol:
                return None
            delta_value = -current_value
        elif budget_amount is not None:
            if (
                item.action in ADVISE_BUY_ACTIONS
                and item.allocation_pct is not None
                and item.allocation_pct > 0
            ):
                delta_value = budget_amount * (item.allocation_pct / 100.0)
            else:
                return None
        else:
            if valuation is None or item.target_weight_pct is None or valuation.total_value <= 0:
                return None
            delta_value = valuation.total_value * (item.target_weight_pct / 100.0) - current_value

        if item.action in ("ALLEGER", "VENDRE") and delta_value >= 0:
            return None
        if item.action in ADVISE_BUY_ACTIONS and delta_value <= 0:
            return None

        return _round_indicative_amount(delta_value)

    def _build_api_advice_context_with_valuation(
        profile: PortfolioProfile,
        *,
        include_analysis: bool,
        market_data: MarketDataProvider | None = None,
    ) -> tuple[
        list[SuggestPositionContext],
        list[SuggestPositionContext],
        PortfolioValuation | None,
    ]:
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
        valuation: PortfolioValuation | None = None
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
                    sanitize_usage_error_message(str(exc)),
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
                etf_details=stock.etf_details if stock is not None else None,
            )

        return (
            [_make_ctx(p, weights_by_symbol.get(p.symbol.strip().upper())) for p in held_positions],
            [_make_ctx(p, None) for p in watchlist_positions],
            valuation,
        )

    def _build_api_advice_context(
        profile: PortfolioProfile,
        *,
        include_analysis: bool,
        market_data: MarketDataProvider | None = None,
    ) -> tuple[list[SuggestPositionContext], list[SuggestPositionContext]]:
        held_ctx, watchlist_ctx, _ = _build_api_advice_context_with_valuation(
            profile,
            include_analysis=include_analysis,
            market_data=market_data,
        )
        return held_ctx, watchlist_ctx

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
        profile = _load_profile_by_email(token_email)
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
            logger.error("Configuration PWA_MAX_PROFILES invalide : %s", sanitize_usage_error_message(str(exc)))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Configuration serveur invalide.",
            ) from exc

        created_profile = _register_profile_in_store(payload, token_email, max_profiles)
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

    @application.get("/api/quota")
    def api_quota(
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Retourne le statut du quota mensuel d'analyses IA du profil courant."""
        try:
            quota_status = _get_quota_status_for_profile(profile)
        except FirestoreStoreError as exc:
            logger.error(
                "Erreur lecture quota IA pour '%s' : %s",
                profile.id,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Quota d'analyses IA temporairement indisponible.",
            ) from exc
        payload = quota_status.model_dump(mode="json")
        try:
            advisory_status = _get_advisory_quota_status_for_profile(profile)
            payload["advisory"] = advisory_status.model_dump(mode="json")
        except Exception as exc:
            logger.warning(
                "Erreur lecture quota advisory IA pour '%s' : %s",
                profile.id,
                sanitize_usage_error_message(str(exc)),
            )
        return payload

    @application.get("/api/portfolio")
    def api_portfolio(
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Retourne la valorisation déterministe, les positions, la watchlist et le catalogue."""
        _enforce_portfolio_rate_limit(profile)
        catalog_entries: dict[str, CatalogEntry | None] = {}
        resolved_stocks: dict[str, StockData] = {}
        bulk_catalog_entries: dict[str, CatalogEntry] | None = None
        if profile.snapshot.positions:
            requested_symbols = list(
                dict.fromkeys(
                    pos.symbol.strip().upper()
                    for pos in profile.snapshot.positions
                    if pos.symbol.strip()
                )
            )
            try:
                catalog_store = _get_catalog_store()
                get_entries = getattr(catalog_store, "get_entries", None)
                list_entries = getattr(catalog_store, "list_entries", None)
                if callable(get_entries):
                    # Lecture ciblée des seuls symboles du portefeuille (évite un scan complet).
                    bulk_catalog_entries = {
                        sym.strip().upper(): entry
                        for sym, entry in get_entries(requested_symbols).items()
                    }
                elif callable(list_entries):
                    # Repli lecture groupée si le store ne fournit pas get_entries().
                    bulk_catalog_entries = {
                        entry.symbol.strip().upper(): entry for entry in list_entries()
                    }
            except Exception as exc:
                logger.warning(
                    "Lecture groupée du catalogue impossible (api_portfolio, %s) : %s",
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )
        for pos in profile.snapshot.positions:
            sym = pos.symbol.strip().upper()
            entry = (
                bulk_catalog_entries.get(sym)
                if bulk_catalog_entries is not None
                else _get_catalog_entry_safe(sym)
            )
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
                logger.warning("Cours indisponible pour %s (api_portfolio) : %s", sym, sanitize_usage_error_message(str(exc)))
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
                    sanitize_usage_error_message(str(exc)),
                )

        lines_by_symbol = (
            {line.symbol.strip().upper(): line for line in valuation.lines}
            if valuation is not None
            else {}
        )

        # Attribution déterministe des crédits : positions détenues par valeur décroissante,
        # puis watchlist (ordre alphabétique pour les égalités).
        held_claim_order = sorted(
            held_positions,
            key=lambda p: (
                0 if lines_by_symbol.get(p.symbol.strip().upper()) is not None else 1,
                -(
                    lines_by_symbol[p.symbol.strip().upper()].market_value
                    if lines_by_symbol.get(p.symbol.strip().upper()) is not None
                    else 0.0
                ),
                p.symbol.strip().upper(),
            ),
        )
        watchlist_claim_order = sorted(
            watchlist_positions,
            key=lambda p: p.symbol.strip().upper(),
        )
        ordered_claim_symbols = [
            sym
            for p in (*held_claim_order, *watchlist_claim_order)
            if (sym := p.symbol.strip().upper())
            and (entry := catalog_entries.get(sym)) is not None
            and entry.evaluation is not None
        ]
        now_utc = datetime.now(UTC)
        month = current_month_utc(now_utc)
        quota_limit = _effective_monthly_ai_quota(profile)
        allowed_symbols: set[str] = set()
        quota_exhausted = False
        try:
            usage = _get_monthly_quota_store().try_claim_symbols(
                profile.id,
                month,
                ordered_claim_symbols,
                limit=quota_limit,
                now=now_utc,
            )
            allowed_symbols = set(usage.symbols)
            quota_exhausted = len(allowed_symbols) >= quota_limit
        except Exception as exc:
            logger.warning(
                "Attribution du quota IA impossible (api_portfolio, %s) : %s",
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )

        positions_out: list[dict[str, Any]] = []
        for pos in held_positions:
            sym = pos.symbol.strip().upper()
            entry = catalog_entries.get(sym)
            pos_stock: StockData | None = resolved_stocks.get(sym) or (
                entry.stock if entry is not None else None
            )
            line = lines_by_symbol.get(sym)
            is_allowed = sym in allowed_symbols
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
                    "currency": (
                        valuation.currency
                        if (
                            line is not None
                            and valuation is not None
                            and valuation.currency is not None
                        )
                        else (pos_stock.currency if pos_stock is not None else None)
                    ),
                    "market_value": line.market_value if line is not None else None,
                    "weight_pct": line.weight_pct if line is not None else None,
                    "exceeds_max_weight": line.exceeds_max_weight if line is not None else False,
                    "sector": pos_stock.sector if pos_stock is not None else None,
                    "country": pos_stock.country if pos_stock is not None else None,
                    "native_currency": pos_stock.currency if pos_stock is not None else None,
                    "native_price": pos_stock.price if pos_stock is not None else None,
                    "fifty_two_week_low": (
                        pos_stock.fifty_two_week_low if pos_stock is not None else None
                    ),
                    "fifty_two_week_high": (
                        pos_stock.fifty_two_week_high if pos_stock is not None else None
                    ),
                    "evaluation": _serialize_catalog_eval_summary(entry) if is_allowed else None,
                    "quota_exceeded": (not is_allowed) and quota_exhausted,
                }
            )

        watchlist_out: list[dict[str, Any]] = []
        for pos in watchlist_positions:
            sym = pos.symbol.strip().upper()
            entry = catalog_entries.get(sym)
            watch_stock: StockData | None = resolved_stocks.get(sym) or (
                entry.stock if entry is not None else None
            )
            is_allowed = sym in allowed_symbols
            watchlist_out.append(
                {
                    "symbol": sym,
                    "name": watch_stock.name if watch_stock is not None else sym,
                    "quote_type": watch_stock.quote_type if watch_stock is not None else None,
                    "shares": 0.0,
                    "price": watch_stock.price if watch_stock is not None else None,
                    "currency": watch_stock.currency if watch_stock is not None else None,
                    "sector": watch_stock.sector if watch_stock is not None else None,
                    "fifty_two_week_low": (
                        watch_stock.fifty_two_week_low if watch_stock is not None else None
                    ),
                    "fifty_two_week_high": (
                        watch_stock.fifty_two_week_high if watch_stock is not None else None
                    ),
                    "evaluation": _serialize_catalog_eval_summary(entry) if is_allowed else None,
                    "quota_exceeded": (not is_allowed) and quota_exhausted,
                }
            )

        last_weekly_score = _read_weekly_digest_score(profile.id)
        raw_health = compute_portfolio_health(valuation, catalog_entries, weekly_delta=None)
        health = (
            raw_health.model_copy(update={"weekly_delta": raw_health.score - last_weekly_score})
            if raw_health is not None and last_weekly_score is not None
            else raw_health
        )
        upcoming_earnings = compute_upcoming_earnings(
            profile,
            catalog_entries,
            now=now_utc,
            window_days=30,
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
            "health": health.model_dump(mode="json") if health is not None else None,
            "upcoming_earnings": [item.model_dump(mode="json") for item in upcoming_earnings],
        }

    def _evaluate_imported_symbol(
        symbol: str,
        *,
        actor_id: str,
        quota_limit: int,
        existing_entry: CatalogEntry | None = None,
    ) -> ImportSymbolResult:
        """Évalue un symbole nouvellement importé et persiste son entrée catalogue."""
        resolved_catalog_store = _get_catalog_store()
        if existing_entry is None:
            try:
                existing_entry = resolved_catalog_store.get_entry(symbol)
            except Exception as exc:
                logger.warning(
                    "Impossible de consulter le catalogue pour %s lors de l'import (%s) : %s",
                    symbol,
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )
        if existing_entry is not None and existing_entry.evaluation is not None:
            return ImportSymbolResult(symbol=symbol, status="already_evaluated")

        if existing_entry is None:
            try:
                existing_symbols = {
                    item.strip().upper() for item in resolved_catalog_store.list_symbols()
                }
                try:
                    max_catalog_entries = resolve_max_catalog_entries()
                except ValueError as cfg_exc:
                    logger.warning(
                        "Configuration %s invalide, défaut appliqué : %s",
                        MAX_CATALOG_ENTRIES_ENV_VAR,
                        sanitize_usage_error_message(str(cfg_exc)),
                    )
                    max_catalog_entries = MAX_CATALOG_ENTRIES
                if symbol not in existing_symbols and len(existing_symbols) >= max_catalog_entries:
                    logger.warning(
                        "Plafond du catalogue atteint (%d/%d) : import de %s non évalué.",
                        len(existing_symbols),
                        max_catalog_entries,
                        symbol,
                    )
                    return ImportSymbolResult(
                        symbol=symbol,
                        status="failed",
                        error=f"Plafond du catalogue atteint ({max_catalog_entries}).",
                    )
            except Exception as exc:
                logger.warning(
                    "Impossible de vérifier le plafond du catalogue pour %s (%s) : %s",
                    symbol,
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )

        now = datetime.now(UTC)
        month = current_month_utc(now)
        claimed_by_this_request = False
        try:
            quota_store = _get_monthly_quota_store()
            claimed_usage, claimed_by_this_request = _claim_single_symbol_atomic(
                quota_store,
                actor_id,
                month,
                symbol,
                limit=quota_limit,
                now=now,
            )
            if symbol not in claimed_usage.symbols:
                logger.info(
                    "Évaluation différée pour %s lors de l'import : quota mensuel IA atteint (%d/%d).",
                    symbol,
                    len(claimed_usage.symbols),
                    quota_limit,
                )
                return ImportSymbolResult(symbol=symbol, status="pending")
        except Exception as exc:
            logger.warning(
                "Impossible de vérifier le quota IA pour %s lors de l'import (%s) : %s",
                symbol,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            return ImportSymbolResult(symbol=symbol, status="pending")

        try:
            market_provider = _track_market_data(
                operation="portfolio_import",
                actor_type="user",
                actor_id=actor_id,
            )
            stock = market_provider.get(symbol)
            resolved_evaluator = _get_evaluator()
            evaluation = _call_with_usage_tracking(
                provider="gemini",
                operation="portfolio_import",
                actor_type="user",
                actor_id=actor_id,
                symbols=[symbol],
                fn=lambda: resolved_evaluator.evaluate(stock),
            )
            entry = CatalogEntry(
                symbol=symbol,
                stock=stock,
                evaluation=evaluation,
                evaluation_baseline=EvaluationBaseline.from_stock(stock),
                updated_at=now,
                market_updated_at=now,
                evaluation_updated_at=now,
            )
            if isinstance(resolved_catalog_store, _SupportsEvaluationUpdate):
                resolved_catalog_store.update_evaluation(
                    stock,
                    evaluation,
                    market_updated_at=now,
                    updated_at=now,
                )
            else:
                resolved_catalog_store.save_entry(entry)
            return ImportSymbolResult(symbol=symbol, status="evaluated")
        except Exception as exc:
            if claimed_by_this_request:
                _release_claimed_symbol_best_effort(actor_id, month, symbol)
            log_error = (
                sanitize_usage_error_message(str(exc), max_length=200)
                or format_safe_symbol_error(exc)
            )
            client_error = format_safe_symbol_error(exc)
            logger.warning(
                "Échec d'évaluation automatique pour %s lors de l'import (%s) : %s",
                symbol,
                type(exc).__name__,
                log_error,
            )
            return ImportSymbolResult(
                symbol=symbol,
                status="failed",
                error=client_error,
            )

    @application.post(
        "/api/portfolio/import/preview",
        response_model=ImportPreviewResponse,
    )
    def api_portfolio_import_preview(
        payload: ImportPreviewRequest,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> ImportPreviewResponse:
        """Extrait et prévisualise les positions d'une capture d'écran sans écriture DB."""
        _enforce_import_rate_limit(profile)

        try:
            image_bytes = validate_and_decode_image(payload.image_base64, payload.mime_type)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        try:
            extractor = _get_screenshot_extractor()
        except Exception as exc:
            logger.warning(
                "Extracteur de capture indisponible pour %s (%s) : %s",
                profile.id,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc), max_length=300),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Service d'extraction indisponible.",
            ) from exc
        import_month, import_slot, import_quota_claimed = _claim_advisory_quota_slot(
            profile,
            "import_ocr",
        )

        try:
            extracted_rows: list[RawExtractedPosition] = _call_with_usage_tracking(
                provider="gemini",
                operation="portfolio_import_extract",
                actor_type="user",
                actor_id=profile.id,
                symbols=[],
                fn=lambda: extractor.extract_positions(image_bytes, payload.mime_type),
            )
        except PortfolioImportError as exc:
            _release_advisory_quota_slot(
                profile.id, import_month, import_slot, import_quota_claimed
            )
            log_detail = (
                sanitize_usage_error_message(str(exc), max_length=300)
                or "Service d'extraction indisponible."
            )
            lowered = log_detail.lower()
            is_unavailable = any(
                marker in lowered
                for marker in ("clé api", "api_key", "configur", "indisponible", "absent")
            )
            http_status = (
                status.HTTP_503_SERVICE_UNAVAILABLE
                if is_unavailable
                else status.HTTP_502_BAD_GATEWAY
            )
            client_detail = (
                "Service d'extraction indisponible."
                if is_unavailable
                else "Impossible d'analyser la capture d'écran."
            )
            logger.warning(
                "Échec d'extraction de capture pour %s (%s) : %s",
                profile.id,
                type(exc).__name__,
                log_detail,
            )
            raise HTTPException(status_code=http_status, detail=client_detail) from exc
        except Exception as exc:
            _release_advisory_quota_slot(
                profile.id, import_month, import_slot, import_quota_claimed
            )
            log_detail = (
                sanitize_usage_error_message(str(exc), max_length=300)
                or "Erreur lors de l'analyse de l'image."
            )
            logger.warning(
                "Erreur inattendue d'extraction de capture pour %s (%s) : %s",
                profile.id,
                type(exc).__name__,
                log_detail,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Impossible d'analyser la capture d'écran.",
            ) from exc

        try:
            _get_advisory_stats_store().increment("import_ocr", now=datetime.now(UTC))
        except Exception as exc:
            logger.warning(
                "Impossible d'incrémenter advisory_stats/import_ocr : %s",
                sanitize_usage_error_message(str(exc)),
            )

        index_entries = [
            {"symbol": item.get("s", ""), "name": item.get("n", "")}
            for item in _get_merged_ticker_index()
            if item.get("s")
        ]
        candidates: list[RawExtractedPosition] = []
        for row in extracted_rows:
            _sym, _name, row_status = resolve_ticker_deterministic(
                row.raw_symbol,
                row.raw_name,
                index_entries,
            )
            if row_status != "matched":
                candidates.append(row)

        fallback_resolutions: dict[str, str | None] = {}
        if candidates:
            try:
                raw_fallback = _call_with_usage_tracking(
                    provider="gemini",
                    operation="portfolio_import_resolve",
                    actor_type="user",
                    actor_id=profile.id,
                    symbols=[],
                    fn=lambda: extractor.resolve_ambiguous_symbols(candidates),
                )
                if isinstance(raw_fallback, Mapping):
                    for candidate in candidates:
                        key = candidate_resolution_key(candidate)
                        if key in raw_fallback:
                            fallback_resolutions[key] = raw_fallback[key]
            except Exception as exc:
                logger.warning(
                    "Échec du repli Gemini pour la résolution de tickers (%s, %s) : %s",
                    profile.id,
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )

        return build_import_preview(
            extracted_rows,
            profile.snapshot,
            index_entries,
            payload.mode,
            fallback_resolutions=fallback_resolutions or None,
        )

    @application.post(
        "/api/portfolio/import/commit",
        response_model=ImportCommitResponse,
    )
    def api_portfolio_import_commit(
        payload: ImportCommitRequest,
        background_tasks: BackgroundTasks,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> ImportCommitResponse:
        """Persiste atomiquement les positions importées puis évalue les nouveaux titres."""
        _enforce_import_commit_rate_limit(profile)
        now = datetime.now(UTC)
        new_symbols: list[str] = []
        updated_snapshot: PortfolioSnapshot | None = None

        def _apply(current: PortfolioProfile, _cfg: PreferencesConfig) -> PortfolioProfile:
            nonlocal new_symbols, updated_snapshot
            try:
                snapshot, added = apply_import_commit(
                    current.snapshot,
                    payload.positions,
                    payload.mode,
                    now=now,
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                ) from exc
            updated_snapshot = snapshot
            new_symbols = added
            return current.model_copy(update={"snapshot": snapshot})

        _mutate_authenticated_profile(
            profile.id,
            _apply,
            action_label="api_portfolio_import_commit",
        )
        assert updated_snapshot is not None

        resolved_catalog_store = _get_catalog_store()
        results: list[ImportSymbolResult] = []
        sync_eval_count = 0
        background_eval_count = 0

        for symbol in new_symbols:
            existing_entry: CatalogEntry | None = None
            try:
                existing_entry = resolved_catalog_store.get_entry(symbol)
            except Exception as exc:
                logger.warning(
                    "Impossible de lire l'entrée catalogue pour %s (%s) : %s",
                    symbol,
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )

            if existing_entry is not None and existing_entry.evaluation is not None:
                results.append(ImportSymbolResult(symbol=symbol, status="already_evaluated"))
                continue

            wait_seconds = position_eval_rate_limiter.check_and_record(profile.id)
            if wait_seconds is not None:
                logger.info(
                    "Évaluation différée pour %s lors de l'import : quota IA partagé atteint (retry dans %ds).",
                    symbol,
                    max(1, math.ceil(wait_seconds)),
                )
                results.append(ImportSymbolResult(symbol=symbol, status="pending"))
                continue

            if sync_eval_count < MAX_SYNC_EVAL_PER_IMPORT:
                sync_eval_count += 1
                results.append(
                    _evaluate_imported_symbol(
                        symbol,
                        actor_id=profile.id,
                        quota_limit=_effective_monthly_ai_quota(profile),
                        existing_entry=existing_entry,
                    )
                )
            elif background_eval_count < MAX_BACKGROUND_EVAL_PER_IMPORT:
                background_eval_count += 1
                background_tasks.add_task(
                    _evaluate_imported_symbol,
                    symbol,
                    actor_id=profile.id,
                    quota_limit=_effective_monthly_ai_quota(profile),
                    existing_entry=existing_entry,
                )
                results.append(ImportSymbolResult(symbol=symbol, status="pending"))
            else:
                logger.info(
                    "Évaluation différée pour %s : plafond par import atteint (%d sync + %d bg).",
                    symbol,
                    MAX_SYNC_EVAL_PER_IMPORT,
                    MAX_BACKGROUND_EVAL_PER_IMPORT,
                )
                results.append(ImportSymbolResult(symbol=symbol, status="pending"))

        return ImportCommitResponse(
            status="ok",
            mode=payload.mode,
            applied_count=len(payload.positions),
            total_positions=len(updated_snapshot.positions),
            results=results,
            updated_at=updated_snapshot.updated_at,
        )

    def _schedule_position_refresh(
        background_tasks: BackgroundTasks,
        symbol: str,
        *,
        actor_id: str,
        quota_limit: int,
        operation: str,
    ) -> tuple[bool, bool]:
        """Planifie en arrière-plan le refresh marché (CD 30 min) et l'évaluation initiale si nécessaires."""
        existing = _get_catalog_entry_safe(symbol)
        cooldown_seconds = resolve_market_refresh_cooldown_seconds()
        market_refresh_queued = not _is_market_data_fresh(
            existing,
            now=datetime.now(UTC),
            cooldown_seconds=cooldown_seconds,
        )
        if market_refresh_queued:
            # Limite aussi les refresh marché par profil pour éviter le contournement via watch/delete.
            market_wait_seconds = search_rate_limiter.check_and_record(actor_id)
            if market_wait_seconds is not None:
                logger.warning(
                    "Rafraîchissement marché ignoré pour %s (%s, %s) : limite atteinte (retry dans %ds).",
                    symbol,
                    operation,
                    actor_id,
                    max(1, math.ceil(market_wait_seconds)),
                )
                market_refresh_queued = False
        evaluation_queued = existing is None or existing.evaluation is None
        claimed_by_this_request = False
        claim_month = current_month_utc(datetime.now(UTC))
        if evaluation_queued:
            try:
                quota_store = _get_monthly_quota_store()
                claimed_usage, claimed_by_this_request = _claim_single_symbol_atomic(
                    quota_store,
                    actor_id,
                    claim_month,
                    symbol,
                    limit=quota_limit,
                    now=datetime.now(UTC),
                )
                if symbol not in claimed_usage.symbols:
                    logger.info(
                        "Évaluation initiale ignorée pour %s (%s, %s) : quota mensuel IA atteint (%d/%d).",
                        symbol,
                        operation,
                        actor_id,
                        len(claimed_usage.symbols),
                        quota_limit,
                    )
                    evaluation_queued = False
            except Exception as exc:
                logger.warning(
                    "Évaluation initiale ignorée pour %s (%s, %s) : erreur quota IA (%s) : %s",
                    symbol,
                    operation,
                    actor_id,
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )
                evaluation_queued = False

        if evaluation_queued:
            wait_seconds = position_eval_rate_limiter.check_and_record(actor_id)
            if wait_seconds is not None:
                if claimed_by_this_request:
                    _release_claimed_symbol_best_effort(actor_id, claim_month, symbol)
                    claimed_by_this_request = False
                logger.warning(
                    "Évaluation initiale ignorée pour %s (%s, %s) : limite atteinte (retry dans %ds).",
                    symbol,
                    operation,
                    actor_id,
                    max(1, math.ceil(wait_seconds)),
                )
                evaluation_queued = False
        if not market_refresh_queued and not evaluation_queued:
            return False, False

        def _task() -> None:
            catalog_entry: CatalogEntry | None = existing
            if market_refresh_queued:
                try:
                    catalog_entry, _ = _ensure_symbol_market_data(
                        symbol,
                        actor_type="user",
                        actor_id=actor_id,
                        operation=operation,
                        existing_entry=existing,
                        has_existing_entry=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "Impossible de rafraîchir les données marché pour %s (%s, %s) : %s",
                        symbol,
                        operation,
                        type(exc).__name__,
                        sanitize_usage_error_message(str(exc)),
                    )
            if evaluation_queued:
                eval_refreshed, _ = _ensure_symbol_initial_evaluation(
                    catalog_entry,
                    symbol=symbol,
                    actor_type="user",
                    actor_id=actor_id,
                    operation="position_add",
                )
                if not eval_refreshed and claimed_by_this_request:
                    _release_claimed_symbol_best_effort(actor_id, claim_month, symbol)

        background_tasks.add_task(_task)
        return market_refresh_queued, evaluation_queued

    @application.post("/api/positions/buy")
    def api_positions_buy(
        payload: _PositionTradeRequest,
        background_tasks: BackgroundTasks,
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
                    new_shares = pos.shares + quantity
                    if new_shares > MAX_POSITION_SHARES:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=(
                                f"Quantité maximale dépassée pour {symbol} "
                                f"(plafond : {MAX_POSITION_SHARES})."
                            ),
                        )
                    updated = PortfolioPosition(
                        symbol=pos.symbol,
                        shares=new_shares,
                        avg_cost=pos.avg_cost,
                    )
                    new_positions.append(updated)
                    result_position = updated
                    updated_existing = True
                else:
                    new_positions.append(pos)
            if not updated_existing:
                if len(current.snapshot.positions) >= MAX_PORTFOLIO_POSITIONS:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Nombre maximal de positions atteint ({MAX_PORTFOLIO_POSITIONS})."
                        ),
                    )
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
        market_refresh_queued, evaluation_queued = _schedule_position_refresh(
            background_tasks,
            symbol,
            actor_id=profile.id,
            quota_limit=_effective_monthly_ai_quota(profile),
            operation="position_buy",
        )
        response_payload: dict[str, Any] = {
            "status": "ok",
            "message": f"Achat enregistré : +{quantity:g} {symbol}",
            "position": result_position.model_dump(mode="json"),
            "market_refresh_queued": market_refresh_queued,
            "evaluation_queued": evaluation_queued,
        }
        return response_payload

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
        background_tasks: BackgroundTasks,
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
            if len(current.snapshot.positions) >= MAX_PORTFOLIO_POSITIONS:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Nombre maximal de positions atteint ({MAX_PORTFOLIO_POSITIONS}).",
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
        market_refresh_queued, evaluation_queued = _schedule_position_refresh(
            background_tasks,
            symbol,
            actor_id=profile.id,
            quota_limit=_effective_monthly_ai_quota(profile),
            operation="position_watch",
        )
        response_payload: dict[str, Any] = {
            "status": "ok",
            "message": f"{symbol} ajouté à la watchlist.",
            "position": result_position.model_dump(mode="json"),
            "market_refresh_queued": market_refresh_queued,
            "evaluation_queued": evaluation_queued,
        }
        return response_payload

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
        background_tasks: BackgroundTasks,
        defer_refresh: bool = False,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Recherche les données marché à jour via yfinance sans appeler Gemini ni consommer le cooldown IA.

        Avec ``defer_refresh=true``, si une entrée catalogue valide existe déjà, elle est renvoyée
        immédiatement et le rafraîchissement yfinance (s'il est périmé) s'exécute en tâche de fond.
        """
        _enforce_search_rate_limit(profile)
        try:
            normalized = normalize_symbol(symbol, field_name="symbol")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        now = datetime.now(UTC)
        catalog_store = _get_catalog_store()
        entry: CatalogEntry | None = None
        market_refreshed = False
        market_refresh_queued = False

        if defer_refresh:
            existing = _get_catalog_entry_safe(normalized)
            if existing is not None and _has_valid_price(existing.stock):
                entry = existing
                try:
                    cooldown_seconds = resolve_market_refresh_cooldown_seconds()
                except ValueError:
                    cooldown_seconds = DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS
                if not _is_market_data_fresh(existing, now=now, cooldown_seconds=cooldown_seconds):
                    market_refresh_queued = True

                    def _bg_refresh_market() -> None:
                        try:
                            _ensure_symbol_market_data(
                                normalized,
                                actor_type="user",
                                actor_id=profile.id,
                                operation="search",
                                catalog_store=catalog_store,
                                existing_entry=existing,
                                has_existing_entry=True,
                            )
                        except Exception as exc:
                            logger.warning(
                                "Rafraîchissement marché en fond échoué pour %s (%s) : %s",
                                normalized,
                                type(exc).__name__,
                                sanitize_usage_error_message(str(exc)),
                            )

                    background_tasks.add_task(_bg_refresh_market)

        if entry is None:
            try:
                entry, market_refreshed = _ensure_symbol_market_data(
                    normalized,
                    actor_type="user",
                    actor_id=profile.id,
                    operation="search",
                    catalog_store=catalog_store,
                    now=now,
                )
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

        assert entry is not None
        market_updated_at = entry.market_updated_at or entry.updated_at
        existing_eval = entry.evaluation
        if existing_eval is not None:
            month = current_month_utc(now)
            try:
                usage = _get_monthly_quota_store().get_usage(profile.id, month)
                if usage is None or normalized not in usage.symbols:
                    existing_eval = None
            except Exception as exc:
                logger.warning(
                    "Lecture du quota IA impossible (api_search_stock, %s) : %s",
                    type(exc).__name__,
                    sanitize_usage_error_message(str(exc)),
                )
                existing_eval = None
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
            "market_refreshed": market_refreshed,
            "market_refresh_queued": market_refresh_queued,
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
        month = current_month_utc(now)
        quota_limit = _effective_monthly_ai_quota(profile)
        claimed_by_this_request = False
        try:
            quota_store = _get_monthly_quota_store()
            claimed_usage, claimed_by_this_request = _claim_single_symbol_atomic(
                quota_store,
                profile.id,
                month,
                normalized,
                limit=quota_limit,
                now=now,
            )
            if normalized not in claimed_usage.symbols:
                reset_date = next_month_reset_utc(now).strftime("%d/%m/%Y")
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=(
                        f"Quota mensuel d'analyses IA atteint "
                        f"({len(claimed_usage.symbols)}/{quota_limit}). "
                        f"Réinitialisation le {reset_date}."
                    ),
                )
        except HTTPException:
            raise
        except FirestoreStoreError as exc:
            logger.error(
                "Erreur quota IA pour '%s' sur %s : %s",
                profile.id,
                normalized,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Quota d'analyses IA temporairement indisponible.",
            ) from exc

        def _resolve_gemini_refresh_kwargs() -> dict[str, Any]:
            return {
                "max_age_days": resolve_catalog_gemini_max_age_days(),
                "etf_max_age_days": resolve_catalog_gemini_etf_max_age_days(),
                "price_delta_pct": resolve_catalog_gemini_price_delta_pct(),
                "forward_pe_delta_pct": resolve_catalog_gemini_forward_pe_delta_pct(),
                "growth_delta_pts": resolve_catalog_gemini_growth_delta_pts(),
                "min_eval_interval_hours": resolve_catalog_gemini_min_eval_interval_hours(),
                "crash_price_delta_pct": resolve_catalog_gemini_crash_price_delta_pct(),
            }

        def _cached_eval_response(entry: CatalogEntry) -> dict[str, Any]:
            assert entry.evaluation is not None
            eval_timestamp = entry.evaluation_updated_at or entry.updated_at
            return {
                "symbol": normalized,
                "cached": True,
                "updated_at": eval_timestamp.isoformat(),
                "stock": entry.stock.model_dump(mode="json"),
                "evaluation": entry.evaluation.model_dump(mode="json"),
            }

        def _release_quota_if_claimed() -> None:
            if claimed_by_this_request:
                _release_claimed_symbol_best_effort(profile.id, month, normalized)

        try:
            cooldown_seconds = resolve_market_refresh_cooldown_seconds()
        except ValueError as cfg_exc:
            logger.warning(
                "Configuration %s invalide, défaut appliqué : %s",
                MARKET_REFRESH_COOLDOWN_SECONDS_ENV_VAR,
                sanitize_usage_error_message(str(cfg_exc)),
            )
            cooldown_seconds = DEFAULT_MARKET_REFRESH_COOLDOWN_SECONDS

        existing = _get_catalog_entry_safe(normalized)
        prefetched_stock: StockData | None = None
        prefetched_market_at: datetime | None = None
        rate_limit_checked = False
        refresh_kwargs = _resolve_gemini_refresh_kwargs()

        if existing is not None and existing.evaluation is not None:
            if _is_market_data_fresh(existing, now=now, cooldown_seconds=cooldown_seconds):
                needs_gemini, _reason = should_refresh_gemini(
                    existing,
                    existing.stock,
                    now=now,
                    **refresh_kwargs,
                )
                if not needs_gemini:
                    return _cached_eval_response(existing)
                prefetched_stock = existing.stock
                prefetched_market_at = existing.market_updated_at or existing.updated_at
            else:
                try:
                    _enforce_search_rate_limit(profile)
                    rate_limit_checked = True
                except Exception:
                    _release_quota_if_claimed()
                    raise
                try:
                    refreshed_entry, _market_refreshed = _ensure_symbol_market_data(
                        normalized,
                        actor_type="user",
                        actor_id=profile.id,
                        operation="quote",
                        existing_entry=existing,
                        has_existing_entry=True,
                        now=now,
                    )
                except StockNotFoundError as exc:
                    _release_quota_if_claimed()
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=format_safe_symbol_error(exc),
                    ) from exc
                except Exception as exc:
                    _release_quota_if_claimed()
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=format_safe_symbol_error(exc),
                    ) from exc
                assert refreshed_entry is not None
                needs_gemini, _reason = should_refresh_gemini(
                    existing,
                    refreshed_entry.stock,
                    now=now,
                    **refresh_kwargs,
                )
                if not needs_gemini:
                    return _cached_eval_response(refreshed_entry)
                prefetched_stock = refreshed_entry.stock
                prefetched_market_at = refreshed_entry.market_updated_at or refreshed_entry.updated_at

        if not rate_limit_checked:
            try:
                _enforce_search_rate_limit(profile)
            except Exception:
                _release_quota_if_claimed()
                raise

        def _run_eval() -> dict[str, Any]:
            if prefetched_stock is not None and prefetched_market_at is not None:
                stock = prefetched_stock
                market_fetched_at = prefetched_market_at
            else:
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
                market_fetched_at = datetime.now(UTC)

            try:
                resolved_evaluator = _get_evaluator()
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=format_safe_symbol_error(exc),
                ) from exc

            evaluation = _call_gemini_for_user(
                profile_id=profile.id,
                operation="evaluate",
                symbols=[normalized],
                fn=lambda: resolved_evaluator.evaluate(stock),
            )

            eval_updated_at = datetime.now(UTC)
            entry = CatalogEntry(
                symbol=normalized,
                stock=stock,
                evaluation=evaluation,
                evaluation_baseline=EvaluationBaseline.from_stock(stock),
                updated_at=eval_updated_at,
                market_updated_at=market_fetched_at,
                evaluation_updated_at=eval_updated_at,
            )
            saved_entry = entry
            try:
                catalog_store = _get_catalog_store()
                if isinstance(catalog_store, _SupportsEvaluationUpdate):
                    # Préserve toute donnée marché plus récente écrite concurremment pendant Gemini.
                    saved_entry = catalog_store.update_evaluation(
                        stock,
                        evaluation,
                        market_updated_at=market_fetched_at,
                        updated_at=eval_updated_at,
                    )
                else:
                    catalog_store.save_entry(entry)
            except Exception as exc:
                logger.warning("Impossible de mettre en cache %s : %s", normalized, sanitize_usage_error_message(str(exc)))

            return {
                "symbol": normalized,
                "cached": False,
                "updated_at": saved_entry.updated_at.isoformat(),
                "stock": saved_entry.stock.model_dump(mode="json"),
                "evaluation": evaluation.model_dump(mode="json"),
            }

        try:
            return _run_with_ai_cooldown(profile.id, _run_eval)
        except HTTPException:
            if claimed_by_this_request:
                _release_claimed_symbol_best_effort(profile.id, month, normalized)
            raise
        except Exception:
            if claimed_by_this_request:
                _release_claimed_symbol_best_effort(profile.id, month, normalized)
            raise

    def _ensure_portfolio_evaluated_for_advisory(profile: PortfolioProfile) -> None:
        """Bloque suggest/advise si une position détenue (dans le quota) n'a pas encore d'évaluation."""
        held_symbols = [
            pos.symbol.strip().upper()
            for pos in profile.snapshot.positions
            if pos.shares >= ZERO_SHARES_EPSILON
        ]
        if not held_symbols:
            return
        now = datetime.now(UTC)
        month = current_month_utc(now)
        quota_limit = _effective_monthly_ai_quota(profile)
        allowed_symbols: set[str] = set()
        quota_exhausted = False
        try:
            usage = _get_monthly_quota_store().get_usage(profile.id, month)
            allowed_symbols = set(usage.symbols) if usage is not None else set()
            quota_exhausted = len(allowed_symbols) >= quota_limit
        except Exception as exc:
            logger.warning(
                "Impossible de vérifier le quota IA (advisory, %s) : %s",
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )

        missing: list[str] = []
        seen: set[str] = set()
        for sym in held_symbols:
            if sym in seen:
                continue
            seen.add(sym)
            entry = _get_catalog_entry_safe(sym)
            if entry is None or entry.evaluation is None:
                if quota_exhausted and sym not in allowed_symbols:
                    continue
                missing.append(sym)
        if missing:
            preview = ", ".join(missing[:5])
            suffix = f" (+{len(missing) - 5} autre(s))" if len(missing) > 5 else ""
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Portefeuille en cours d'évaluation : veuillez attendre ou lancer "
                    f"l'évaluation des positions suivantes ({preview}{suffix}) avant d'utiliser cet outil."
                ),
            )

    def _run_with_advisory_persistence(
        profile: PortfolioProfile,
        kind: AdvisoryKind,
        conflict_detail: str,
        fn: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        profile_id = profile.id
        adv_store = _get_advisory_state_store()
        lock_token = secrets.token_hex(16)
        acquired = False
        try:
            acquired = adv_store.try_acquire_lock(
                profile_id,
                kind,
                lock_token=lock_token,
            )
        except Exception as exc:
            logger.warning(
                "Impossible d'acquérir le verrou d'analyse %s pour '%s' : %s",
                kind,
                profile_id,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Service d'analyse temporairement indisponible. Veuillez réessayer.",
            ) from exc
        else:
            if not acquired:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=conflict_detail,
                )

        quota_month, quota_slot, quota_claimed = "", "", False
        gemini_succeeded = False
        saved = False
        try:
            quota_month, quota_slot, quota_claimed = _claim_advisory_quota_slot(
                profile,
                kind,
            )
            result = _run_with_ai_cooldown(profile_id, fn)
            gemini_succeeded = True
            try:
                _get_advisory_stats_store().increment(kind, now=datetime.now(UTC))
            except Exception as exc:
                logger.warning(
                    "Impossible d'incrémenter advisory_stats/%s : %s",
                    kind,
                    sanitize_usage_error_message(str(exc)),
                )
            try:
                adv_store.save_result(
                    profile_id,
                    kind,
                    result,
                    lock_token=lock_token,
                )
                saved = True
            except Exception as exc:
                logger.warning(
                    "Impossible de sauvegarder le résultat %s pour '%s' : %s",
                    kind,
                    profile_id,
                    sanitize_usage_error_message(str(exc)),
                )
            return result
        finally:
            if not gemini_succeeded:
                _release_advisory_quota_slot(
                    profile_id, quota_month, quota_slot, quota_claimed
                )
            if acquired and not saved:
                adv_store.release_lock(
                    profile_id,
                    kind,
                    lock_token=lock_token,
                )

    @application.get("/api/advisory")
    def api_get_advisory(
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Retourne les dernières suggestions/diagnostic persistés et les verrous actifs."""
        try:
            state = _get_advisory_state_store().get_state(profile.id)
        except FirestoreStoreError as exc:
            logger.error("Erreur lecture advisory_states pour '%s' : %s", profile.id, sanitize_usage_error_message(str(exc)))
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="État des analyses temporairement indisponible.",
            ) from exc
        now = datetime.now(UTC)
        suggest_active = is_advisory_lock_active(state.suggest_in_progress_since, now=now)
        advise_active = is_advisory_lock_active(state.advise_in_progress_since, now=now)
        return {
            "suggestions": state.suggestions,
            "suggestions_updated_at": (
                state.suggestions_updated_at.isoformat()
                if state.suggestions_updated_at is not None
                else None
            ),
            "suggest_in_progress": suggest_active,
            "suggest_in_progress_since": (
                state.suggest_in_progress_since.isoformat()
                if suggest_active and state.suggest_in_progress_since is not None
                else None
            ),
            "advice": state.advice,
            "advice_updated_at": (
                state.advice_updated_at.isoformat()
                if state.advice_updated_at is not None
                else None
            ),
            "advise_in_progress": advise_active,
            "advise_in_progress_since": (
                state.advise_in_progress_since.isoformat()
                if advise_active and state.advise_in_progress_since is not None
                else None
            ),
        }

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
        _ensure_portfolio_evaluated_for_advisory(profile)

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

        return _run_with_advisory_persistence(
            profile,
            "suggest",
            "Une recherche de suggestions est déjà en cours (sur cet appareil ou un autre). Patientez quelques instants.",
            _run_suggest,
        )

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
        _ensure_portfolio_evaluated_for_advisory(profile)

        budget_amount = payload.budget_amount if payload is not None else None

        def _run_advise() -> dict[str, Any]:
            held_contexts, watchlist_contexts, valuation = _build_api_advice_context_with_valuation(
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
            values_by_symbol = (
                {line.symbol.strip().upper(): line.market_value for line in valuation.lines}
                if valuation is not None
                else {}
            )
            resolved_currency = (
                valuation.currency
                if (valuation is not None and valuation.currency is not None)
                else profile.base_currency
            )
            payload_out = advice.model_dump(mode="json")
            enriched_recommendations: list[dict[str, Any]] = []
            for item, raw_item in zip(
                advice.recommendations,
                payload_out["recommendations"],
                strict=True,
            ):
                estimated_delta = _compute_estimated_amount_delta(
                    item,
                    budget_amount=budget_amount,
                    valuation=valuation,
                    values_by_symbol=values_by_symbol,
                )
                enriched_recommendations.append(
                    {
                        **raw_item,
                        "estimated_amount_delta": estimated_delta,
                        "currency": resolved_currency,
                    }
                )
            payload_out["recommendations"] = enriched_recommendations
            return payload_out

        return _run_with_advisory_persistence(
            profile,
            "advise",
            "Un diagnostic est déjà en cours (sur cet appareil ou un autre). Patientez quelques instants.",
            _run_advise,
        )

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
                logger.warning("Validation du profil impossible (api_profile) : %s", sanitize_usage_error_message(str(exc)))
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
                logger.warning("Validation des alertes impossible (api_profile_alerts) : %s", sanitize_usage_error_message(str(exc)))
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
            logger.error("Erreur Firestore (%s) : %s", action_label, sanitize_usage_error_message(str(exc)))
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stockage des alertes indisponible.",
            ) from exc
        except Exception as exc:
            logger.error(
                "Erreur stockage des alertes (%s, %s) : %s",
                action_label,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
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

    @application.get("/api/push/public-key")
    def api_push_public_key(
        _profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Retourne la clé publique VAPID si les notifications Web Push sont configurées."""
        config = resolve_web_push_config()
        if config is None:
            return {"enabled": False, "public_key": None}
        return {"enabled": True, "public_key": config.public_key}

    @application.post("/api/push/subscribe")
    def api_push_subscribe(
        payload: _PushSubscribeRequest,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Enregistre ou met à jour un abonnement Web Push pour le profil authentifié."""
        _enforce_rate_limit(
            push_subscribe_rate_limiter,
            profile.id,
            "Trop de requêtes d'abonnement push.",
        )
        try:
            endpoint = validate_push_endpoint(payload.endpoint)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc

        now = datetime.now(UTC)
        record = PushSubscriptionRecord(
            id=build_subscription_id(endpoint),
            endpoint=endpoint,
            keys=PushSubscriptionKeys(p256dh=payload.keys.p256dh, auth=payload.keys.auth),
            created_at=now,
            updated_at=now,
        )
        try:
            saved = _get_push_subscription_store().upsert(profile.id, record)
        except Exception as exc:
            logger.error(
                "Erreur lors de l'enregistrement de l'abonnement push (%s) : %s",
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stockage des abonnements push indisponible.",
            ) from exc
        return {"subscribed": True, "id": saved.id}

    @application.post("/api/push/unsubscribe")
    def api_push_unsubscribe(
        payload: _PushUnsubscribeRequest,
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, bool]:
        """Supprime l'abonnement Web Push correspondant à l'endpoint fourni."""
        try:
            removed = _get_push_subscription_store().delete_by_endpoint(
                profile.id,
                payload.endpoint,
            )
        except Exception as exc:
            logger.error(
                "Erreur lors de la suppression de l'abonnement push (%s) : %s",
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Stockage des abonnements push indisponible.",
            ) from exc
        return {"removed": removed}

    @application.post("/api/alerts/test")
    def api_alerts_test(
        profile: PortfolioProfile = Depends(_get_authenticated_profile),
    ) -> dict[str, Any]:
        """Crée une alerte de test dans l'inbox et envoie une notification Web Push si active."""
        _enforce_rate_limit(
            alerts_test_rate_limiter,
            profile.id,
            "Trop d'alertes de test envoyées.",
        )
        alert_kind: AlertKind = (
            "REBALANCE" if profile.alerts.notify_rebalance else "WATCH"
        )
        test_alert = StockAlert(
            symbol="TEST",
            kind=alert_kind,
            title="Alerte de test",
            detail=(
                "Ceci est une notification de test pour vérifier l'affichage "
                "et l'acquittement de vos alertes."
            ),
        )
        created = _call_alert_inbox(
            lambda store: store.append_alerts(
                profile.id,
                [test_alert],
                now=datetime.now(UTC),
            ),
            action_label="api_alerts_test",
        )
        item = created[0]
        push_config = resolve_web_push_config()
        push_sent = 0
        push_removed = 0
        if push_config is not None:
            push_sent, push_removed = send_push_to_profile(
                _get_push_subscription_store(),
                profile.id,
                title=item.title,
                body=item.detail,
                url="/",
                tag="portfolio-tracker-test",
                config=push_config,
                sender=push_sender,
            )
        return {
            "alert": {
                "id": item.id,
                "symbol": item.symbol,
                "kind": item.kind,
                "title": item.title,
                "detail": item.detail,
                "created_at": item.created_at.isoformat(),
            },
            "push": {
                "enabled": push_config is not None,
                "sent": push_sent,
                "removed": push_removed,
            },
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

        no_cache_filenames = {"index.html", "sw.js", "sw-push.js", "manifest.webmanifest"}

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
