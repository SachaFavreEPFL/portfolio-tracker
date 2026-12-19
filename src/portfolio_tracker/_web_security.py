"""Utilitaires de sécurité, authentification, CSRF, rate limiting et logging pour le service web."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from typing import Any, TextIO, cast
from urllib.parse import urlsplit

from fastapi import Request

MONTHLY_JOB_SECRET_ENV_VAR = "MONTHLY_JOB_SECRET"
MONTHLY_JOB_SECRET_HEADER = "X-Job-Secret"
MONTHLY_JOB_OIDC_AUDIENCE_ENV_VAR = "MONTHLY_JOB_OIDC_AUDIENCE"
CATALOG_REFRESH_OIDC_AUDIENCE_ENV_VAR = "CATALOG_REFRESH_OIDC_AUDIENCE"
MONTHLY_JOB_OIDC_EMAIL_ENV_VAR = "MONTHLY_JOB_OIDC_EMAIL"
ENABLE_DOCS_ENV_VAR = "PORTFOLIO_ENABLE_DOCS"
LOG_LEVEL_ENV_VAR = "PORTFOLIO_LOG_LEVEL"
CLOUD_RUN_SERVICE_ENV_VAR = "K_SERVICE"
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
IMPORT_RATE_LIMIT_MAX_ENV_VAR = "PORTFOLIO_IMPORT_RATE_LIMIT_MAX"
IMPORT_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR = "PORTFOLIO_IMPORT_RATE_LIMIT_WINDOW_SECONDS"
DEFAULT_IMPORT_RATE_LIMIT_MAX = 5
DEFAULT_IMPORT_RATE_LIMIT_WINDOW_SECONDS = 3600.0
POSITION_EVAL_RATE_LIMIT_MAX_ENV_VAR = "PORTFOLIO_POSITION_EVAL_RATE_LIMIT_MAX"
POSITION_EVAL_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR = (
    "PORTFOLIO_POSITION_EVAL_RATE_LIMIT_WINDOW_SECONDS"
)
DEFAULT_POSITION_EVAL_RATE_LIMIT_MAX = 10
DEFAULT_POSITION_EVAL_RATE_LIMIT_WINDOW_SECONDS = 3600.0
GOOGLE_OAUTH_CLIENT_ID_ENV_VAR = "GOOGLE_OAUTH_CLIENT_ID"
PWA_SESSION_SECRET_ENV_VAR = "PWA_SESSION_SECRET"
MIN_PWA_SESSION_SECRET_LENGTH = 32
PWA_INVITE_CODE_ENV_VAR = "PWA_INVITE_CODE"
PWA_MAX_PROFILES_ENV_VAR = "PWA_MAX_PROFILES"
DEFAULT_PWA_MAX_PROFILES = 5
PWA_SESSION_COOKIE_NAME = "pt_session"
PWA_SESSION_TTL_SECONDS = 7 * 24 * 3600

OIDC_CERTS_DEFAULT_CACHE_TTL_SECONDS = 300.0
OIDC_CERTS_MAX_CACHE_TTL_SECONDS = 3600.0
OIDC_CERTS_FETCH_TIMEOUT_SECONDS = 10.0
OIDC_CERTS_MAX_CACHE_ENTRIES = 16
_GOOGLE_OIDC_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})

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


def resolve_import_rate_limit_max(max_requests: int | None = None) -> int:
    """Résout le nombre maximal d'imports par capture par fenêtre et par profil."""
    return _resolve_non_negative_int(
        max_requests,
        env_var=IMPORT_RATE_LIMIT_MAX_ENV_VAR,
        default=DEFAULT_IMPORT_RATE_LIMIT_MAX,
    )


def resolve_import_rate_limit_window_seconds(window_seconds: float | None = None) -> float:
    """Résout la durée (en secondes) de la fenêtre glissante pour l'import par capture."""
    return _resolve_non_negative_float(
        window_seconds,
        env_var=IMPORT_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
        default=DEFAULT_IMPORT_RATE_LIMIT_WINDOW_SECONDS,
    )


def resolve_position_eval_rate_limit_max(max_requests: int | None = None) -> int:
    """Résout le nombre maximal d'évaluations IA initiales déclenchées via achat/watchlist."""
    return _resolve_non_negative_int(
        max_requests,
        env_var=POSITION_EVAL_RATE_LIMIT_MAX_ENV_VAR,
        default=DEFAULT_POSITION_EVAL_RATE_LIMIT_MAX,
    )


def resolve_position_eval_rate_limit_window_seconds(window_seconds: float | None = None) -> float:
    """Résout la durée (en secondes) de la fenêtre glissante des évaluations achat/watchlist."""
    return _resolve_non_negative_float(
        window_seconds,
        env_var=POSITION_EVAL_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
        default=DEFAULT_POSITION_EVAL_RATE_LIMIT_WINDOW_SECONDS,
    )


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
        if _is_cloud_run_runtime()
        else ""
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
    if not token or not secret or "." not in token or not token.isascii():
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
    """Extrait l'adresse IP client (X-Forwarded-For sur Cloud Run uniquement)."""
    if _is_cloud_run_runtime():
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
