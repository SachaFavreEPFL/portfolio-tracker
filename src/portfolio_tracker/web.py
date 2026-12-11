"""Service web FastAPI pour Cloud Run (webhook Telegram et job mensuel Cloud Scheduler)."""

from __future__ import annotations

import hmac
import inspect
import json
import logging
import os
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol, TextIO, cast

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from portfolio_tracker._evaluation import (
    build_portfolio_context,
    collect_profile_symbols,
    evaluate_stock_with_context,
    format_safe_symbol_error,
    is_gemini_auth_error,
)
from portfolio_tracker.contracts import (
    MarketDataProvider,
    PortfolioProfile,
    PortfolioStore,
    PortfolioValuation,
    StockEvaluation,
    StockEvaluator,
)
from portfolio_tracker.evaluator import EvaluationError, GeminiStockEvaluator
from portfolio_tracker.gcs_store import create_portfolio_store
from portfolio_tracker.market_data import YFinanceMarketDataProvider
from portfolio_tracker.portfolio_math import valuate_portfolio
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
MONTHLY_JOB_OIDC_EMAIL_ENV_VAR = "MONTHLY_JOB_OIDC_EMAIL"
ENABLE_DOCS_ENV_VAR = "PORTFOLIO_ENABLE_DOCS"
WEBHOOK_BACKGROUND_EVAL_ENV_VAR = "PORTFOLIO_WEBHOOK_BACKGROUND_EVAL"
LOG_LEVEL_ENV_VAR = "PORTFOLIO_LOG_LEVEL"
CLOUD_RUN_SERVICE_ENV_VAR = "K_SERVICE"

MAX_WEBHOOK_BODY_BYTES = 1024 * 1024
MAX_PROCESSED_UPDATE_IDS = 1000
OIDC_CERTS_DEFAULT_CACHE_TTL_SECONDS = 300.0
OIDC_CERTS_MAX_CACHE_TTL_SECONDS = 3600.0
OIDC_CERTS_FETCH_TIMEOUT_SECONDS = 10.0
_GOOGLE_OIDC_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})

MONTHLY_DEPENDENCIES_ERROR_MESSAGE = "Configuration du service incomplète ou invalide."
MONTHLY_RUN_IN_PROGRESS_MESSAGE = "Exécution mensuelle déjà en cours."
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
    ) -> None:
        self._transport = transport
        self._clock = clock
        self._default_ttl_seconds = default_ttl_seconds
        self._max_ttl_seconds = max_ttl_seconds
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}

    def _get_transport(self) -> Callable[..., Any]:
        if self._transport is None:
            from google.auth.transport import requests as google_auth_requests

            self._transport = google_auth_requests.Request()
        return self._transport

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
                if cached is not None and now < cached[0]:
                    return cached[1]

        with self._lock:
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
                expires_at = self._clock() + ttl
                with self._lock:
                    self._cache[url] = (expires_at, response)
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


def create_app(
    *,
    store: PortfolioStore | None = None,
    market_data: MarketDataProvider | None = None,
    evaluator: StockEvaluator | None = None,
    telegram_client: TelegramMessenger | None = None,
    webhook_secret: str | None = None,
    monthly_job_secret: str | None = None,
    monthly_job_oidc_audience: str | None = None,
    monthly_job_oidc_email: str | None = None,
    oidc_verifier: OidcTokenVerifier | None = None,
    command_handler: TelegramUpdateHandler | None = None,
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
    cached_market_data: MarketDataProvider | None = market_data
    cached_evaluator: StockEvaluator | None = evaluator
    cached_telegram_client: TelegramMessenger | None = telegram_client
    cached_command_handler: TelegramUpdateHandler | None = command_handler
    command_handler_has_evaluator = command_handler is not None or evaluator is not None
    deps_lock = threading.RLock()
    monthly_run_lock = threading.Lock()
    processed_update_ids: OrderedDict[int, None] = OrderedDict()
    update_ids_lock = threading.Lock()

    def _get_store() -> PortfolioStore:
        nonlocal cached_store
        with deps_lock:
            if cached_store is None:
                cached_store = create_portfolio_store()
            return cached_store

    def _get_market_data() -> MarketDataProvider:
        nonlocal cached_market_data
        with deps_lock:
            if cached_market_data is None:
                cached_market_data = YFinanceMarketDataProvider()
            return cached_market_data

    def _get_evaluator() -> StockEvaluator:
        nonlocal cached_evaluator
        with deps_lock:
            if cached_evaluator is None:
                cached_evaluator = GeminiStockEvaluator()
            return cached_evaluator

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

    def _get_monthly_job_oidc_email() -> str:
        if monthly_job_oidc_email is not None:
            return monthly_job_oidc_email.strip()
        return os.environ.get(MONTHLY_JOB_OIDC_EMAIL_ENV_VAR, "").strip()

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

    def _verify_monthly_job_auth(
        job_secret: str | None = Header(default=None, alias=MONTHLY_JOB_SECRET_HEADER),
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> None:
        """Vérifie l'authentification de /jobs/monthly-run (OIDC Google et/ou X-Job-Secret)."""
        expected_secret = _get_monthly_job_secret()
        expected_audience = _get_monthly_job_oidc_audience()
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
                    MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR,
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
            try:
                claims = verifier(bearer_token, expected_audience)
            except Exception as exc:
                logger.warning(
                    "Validation OIDC refusée sur /jobs/monthly-run (%s).",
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
                logger.warning("Claims OIDC non autorisés sur /jobs/monthly-run.")
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Accès refusé.",
                )

    def _get_command_handler() -> TelegramUpdateHandler:
        nonlocal cached_command_handler, command_handler_has_evaluator
        with deps_lock:
            if cached_command_handler is not None and (
                command_handler is not None or command_handler_has_evaluator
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

            if cached_command_handler is not None and resolved_evaluator is None:
                return cached_command_handler

            kwargs: dict[str, Any] = {}
            if "market_data" in init_params:
                kwargs["market_data"] = _get_market_data()
            if "evaluator" in init_params:
                kwargs["evaluator"] = resolved_evaluator
            cached_command_handler = TelegramCommandHandler(_get_store(), **kwargs)
            command_handler_has_evaluator = (
                "evaluator" not in init_params or resolved_evaluator is not None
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
    ) -> None:
        reply = handler.handle_update(payload)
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

        ack_fn = getattr(handler, "get_ack_message", None)
        ack_message = ack_fn(payload) if callable(ack_fn) else None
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
                background_tasks.add_task(_process_and_reply, handler, payload, chat_id)
                return {"ok": True}

        _process_and_reply(handler, payload, chat_id)
        return {"ok": True}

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

        for profile in config.profiles:
            symbol_errors: dict[str, str] = {}
            telegram_symbol_errors: list[tuple[str, str]] = []
            fatal_eval_error: str | None = None
            evaluations: list[StockEvaluation] = []
            try:
                valuation = valuate_portfolio(profile, resolved_market_data)
                symbols = collect_profile_symbols(profile)

                for symbol in symbols:
                    try:
                        stock = resolved_market_data.get(symbol)
                        context = build_portfolio_context(profile, valuation, symbol)
                        evaluation = evaluate_stock_with_context(
                            resolved_evaluator,
                            stock,
                            context,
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
