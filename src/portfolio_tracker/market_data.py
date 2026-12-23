import json
import logging
import math
import os
import sys
import tempfile
import threading
import time
import urllib.error
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from portfolio_tracker.contracts import EtfDetails, EtfHolding, QuoteType, StockData

logger = logging.getLogger(__name__)

CACHE_PATH_ENV_VAR = "PORTFOLIO_TRACKER_CACHE_PATH"
DEFAULT_CACHE_TTL = timedelta(hours=24)
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SECONDS = 1.0
# Légèrement supérieur au timeout interne de yfinance (30s) pour laisser les sockets se fermer proprement.
DEFAULT_TIMEOUT_SECONDS = 35.0
DEFAULT_MAX_STALLED_WORKERS = 6
DEFAULT_MAX_CACHE_ENTRIES = 200
MAX_TIMEOUT_RETRIES_PER_SYMBOL = 1


def _resolve_default_cache_path() -> Path:
    """Résout le chemin du cache depuis l'environnement, le dépôt source ou le dossier courant."""
    env_override = os.environ.get(CACHE_PATH_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()

    repo_root = Path(__file__).resolve().parents[2]
    # En installation editable depuis le dépôt, on conserve le dossier cache/ à la racine du projet.
    if (repo_root / "pyproject.toml").is_file():
        return repo_root / "cache" / "stocks_cache.json"
    return Path.cwd() / "cache" / "stocks_cache.json"


DEFAULT_CACHE_PATH = _resolve_default_cache_path()


class MarketDataError(Exception):
    """Erreur générale lors de la récupération des données boursières."""


class StockNotFoundError(MarketDataError):
    """Levée lorsqu'un symbole boursier est vide ou introuvable."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _default_ticker_factory(symbol: str) -> Any:
    """Importe yfinance paresseusement afin d'alléger le cold start Cloud Run."""
    import yfinance as yf

    _ensure_yfinance_exceptions_visible(yf)
    return yf.Ticker(symbol)


class YFinanceMarketDataProvider:
    """Récupère les données financières via yfinance avec mise en cache JSON locale."""

    def __init__(
        self,
        cache_path: Path | None = None,
        ticker_factory: Callable[[str], Any] | None = None,
        cache_ttl: timedelta = DEFAULT_CACHE_TTL,
        clock: Callable[[], datetime] = _utc_now,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_stalled_workers: int = DEFAULT_MAX_STALLED_WORKERS,
        max_cache_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not isinstance(cache_ttl, timedelta) or cache_ttl < timedelta(0):
            raise MarketDataError("cache_ttl doit être une durée supérieure ou égale à 0.")
        if isinstance(max_retries, bool) or max_retries < 0:
            raise MarketDataError("max_retries doit être un entier supérieur ou égal à 0.")
        if (
            isinstance(backoff_seconds, bool)
            or not math.isfinite(backoff_seconds)
            or backoff_seconds < 0
        ):
            raise MarketDataError(
                "backoff_seconds doit être un nombre fini supérieur ou égal à 0."
            )
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise MarketDataError("timeout doit être un nombre fini strictement positif.")
        if isinstance(max_stalled_workers, bool) or max_stalled_workers < 1:
            raise MarketDataError("max_stalled_workers doit être un entier supérieur ou égal à 1.")
        if isinstance(max_cache_entries, bool) or max_cache_entries < 1:
            raise MarketDataError("max_cache_entries doit être un entier supérieur ou égal à 1.")
        self._cache_path = cache_path if cache_path is not None else _resolve_default_cache_path()
        self._ticker_factory: Callable[[str], Any] = (
            ticker_factory if ticker_factory is not None else _default_ticker_factory
        )
        self._cache_ttl = cache_ttl
        self._clock = clock
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._timeout = float(timeout)
        self._max_stalled_workers = max_stalled_workers
        self._max_cache_entries = max_cache_entries
        self._stalled_threads: list[threading.Thread] = []
        self._stalled_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._last_cache_state = threading.local()
        self._sleep = sleep
        _ensure_yfinance_exceptions_visible()

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        normalized = symbol.strip().upper()
        if not normalized:
            raise StockNotFoundError("Le symbole boursier ne peut pas être vide.")

        now = self._clock()
        # Normalise en UTC si une horloge personnalisée renvoie un datetime naïf.
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        if not force_refresh:
            with self._cache_lock:
                cache = self._load_cache()
            if normalized in cache:
                cached_stock = self._read_fresh_entry(cache[normalized], now)
                if cached_stock is not None:
                    self._last_cache_state.hit = True
                    logger.debug("Cache hit pour %s.", normalized)
                    return cached_stock

        self._last_cache_state.hit = False
        logger.info("Récupération yfinance pour %s (force_refresh=%s).", normalized, force_refresh)
        stock = self._fetch_from_yfinance(normalized)
        with self._cache_lock:
            latest_cache, can_save = self._read_cache()
            if can_save:
                # Replace la clé en fin de dictionnaire pour que le titre le plus récent prime à horodatage égal.
                latest_cache.pop(normalized, None)
                latest_cache[normalized] = {
                    "fetched_at": now.isoformat(),
                    "data": stock.model_dump(mode="json"),
                }
                self._save_cache(latest_cache, now=now)
        return stock

    def last_call_was_cache_hit(self) -> bool:
        """Indique si le dernier appel sur le thread courant a été servi depuis le cache local."""
        return bool(getattr(self._last_cache_state, "hit", False))

    def _parse_entry_fetched_at(self, entry: Any) -> datetime | None:
        if not isinstance(entry, dict):
            return None
        fetched_at_raw = entry.get("fetched_at")
        data = entry.get("data")
        if not isinstance(fetched_at_raw, str) or not isinstance(data, dict):
            return None
        try:
            fetched_at = datetime.fromisoformat(fetched_at_raw)
        except ValueError:
            return None
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=UTC)
        return fetched_at

    def _read_fresh_entry(self, entry: Any, now: datetime) -> StockData | None:
        fetched_at = self._parse_entry_fetched_at(entry)
        if fetched_at is None:
            return None
        age = now - fetched_at
        # Rejette les dates futures (dérive d'horloge) autant que les entrées expirées.
        if age < timedelta(0) or age >= self._cache_ttl:
            return None
        try:
            return StockData.model_validate(entry["data"])
        except ValidationError:
            return None

    def _prune_cache(self, cache: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Purge les entrées expirées/invalides et évince les plus anciennes au-delà du plafond."""
        fresh_entries: list[tuple[datetime, int, str, Any]] = []
        for idx, (symbol, entry) in enumerate(cache.items()):
            fetched_at = self._parse_entry_fetched_at(entry)
            if fetched_at is None:
                continue
            # Ne purge pas les entrées plus récentes que `now` : un thread concurrent ayant démarré
            # légèrement plus tard peut avoir enregistré son entrée avant l'acquisition du verrou.
            if now - fetched_at >= self._cache_ttl:
                continue
            fresh_entries.append((fetched_at, idx, symbol, entry))

        if len(fresh_entries) > self._max_cache_entries:
            # Conserve les entrées les plus récentes (puis ordre d'insertion en cas d'horodatage identique).
            fresh_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
            fresh_entries = fresh_entries[: self._max_cache_entries]
            fresh_entries.sort(key=lambda item: item[1])

        return {symbol: entry for _, _, symbol, entry in fresh_entries}

    def _active_stalled_count(self) -> int:
        with self._stalled_lock:
            self._stalled_threads = [t for t in self._stalled_threads if t.is_alive()]
            return len(self._stalled_threads)

    def _record_stalled_thread(self, thread: threading.Thread) -> None:
        with self._stalled_lock:
            self._stalled_threads = [t for t in self._stalled_threads if t.is_alive()]
            self._stalled_threads.append(thread)

    def _run_with_timeout(self, fn: Callable[[], Any]) -> Any:
        stalled_count = self._active_stalled_count()
        if stalled_count >= self._max_stalled_workers:
            raise MarketDataError(
                f"Trop d'appels yfinance déjà bloqués en arrière-plan "
                f"({stalled_count}/{self._max_stalled_workers})."
            )
        return _call_with_timeout(
            fn,
            self._timeout,
            on_timeout=self._record_stalled_thread,
        )

    def _fetch_from_yfinance(self, symbol: str) -> StockData:
        _ensure_yfinance_exceptions_visible()
        raw_info: Any = None
        ticker_obj: Any = None
        timeout_retries_used = 0
        max_timeout_retries = min(self._max_retries, MAX_TIMEOUT_RETRIES_PER_SYMBOL)
        for attempt in range(self._max_retries + 1):
            try:
                def _load_ticker_info() -> tuple[Any, Any]:
                    ticker = self._ticker_factory(symbol)
                    return ticker, ticker.info

                ticker_obj, raw_info = self._run_with_timeout(_load_ticker_info)
                break
            except MarketDataError:
                raise
            except (TypeError, AttributeError, KeyError) as exc:
                # Les erreurs de programmation ou de structure interne ne sont pas transitoires.
                raise MarketDataError(
                    f"Erreur lors de la récupération de {symbol} : {exc}"
                ) from exc
            except TimeoutError as exc:
                # Plafonne les retries après timeout pour éviter qu'un seul ticker lent ne sature tous les workers.
                can_retry_timeout = (
                    attempt < self._max_retries
                    and timeout_retries_used < max_timeout_retries
                    and self._active_stalled_count() < self._max_stalled_workers
                )
                if can_retry_timeout:
                    timeout_retries_used += 1
                    delay = self._backoff_seconds * (2**attempt)
                    logger.warning(
                        "Timeout yfinance (%ss) pour %s (tentative %d/%d), nouvelle tentative dans %.1fs.",
                        self._timeout,
                        symbol,
                        attempt + 1,
                        self._max_retries + 1,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                raise MarketDataError(
                    f"Délai d'attente dépassé ({self._timeout}s) lors de la récupération de {symbol}."
                ) from exc
            except Exception as exc:
                status_code = _extract_http_status_code(exc)
                if status_code == 404:
                    raise StockNotFoundError(
                        f"Aucune donnée trouvée pour le symbole {symbol}."
                    ) from exc
                if status_code is not None and 400 <= status_code < 500 and status_code != 429:
                    raise MarketDataError(
                        f"Erreur HTTP {status_code} lors de la récupération de {symbol} : {exc}"
                    ) from exc
                if attempt < self._max_retries:
                    delay = self._backoff_seconds * (2**attempt)
                    logger.warning(
                        "Erreur lors de la récupération yfinance de %s (tentative %d/%d) : %s — nouvelle tentative dans %.1fs.",
                        symbol,
                        attempt + 1,
                        self._max_retries + 1,
                        exc,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                raise MarketDataError(
                    f"Erreur lors de la récupération de {symbol} : {exc}"
                ) from exc

        if raw_info is None:
            info: dict[str, Any] = {}
        elif not isinstance(raw_info, dict):
            raise MarketDataError(
                f"Format de données inattendu pour {symbol} : {type(raw_info).__name__}."
            )
        else:
            info = raw_info

        price = _extract_price(info)
        name = _extract_name(info)
        # yfinance renvoie souvent un dict quasi vide (ou un nom blanc) pour un ticker inconnu au lieu de lever une erreur.
        if price is None and not name:
            raise StockNotFoundError(f"Aucune donnée trouvée pour le symbole {symbol}.")

        quote_type = _extract_quote_type(info.get("quoteType"))
        etf_details: EtfDetails | None = None
        if quote_type == "ETF" and ticker_obj is not None:
            try:
                etf_details = self._run_with_timeout(
                    lambda: _extract_etf_details(ticker_obj, info)
                )
            except Exception as exc:
                # Best-effort : une absence ou erreur funds_data ne doit jamais bloquer la cotation.
                logger.debug(
                    "Impossible d'extraire funds_data pour l'ETF %s : %s", symbol, exc
                )

        try:
            return StockData(
                symbol=symbol,
                name=name or symbol,
                currency=info.get("currency"),
                price=price,
                fifty_two_week_low=_to_float(info.get("fiftyTwoWeekLow")),
                fifty_two_week_high=_to_float(info.get("fiftyTwoWeekHigh")),
                market_cap=_to_float(info.get("marketCap")),
                trailing_pe=_to_float(info.get("trailingPE")),
                forward_pe=_to_float(info.get("forwardPE")),
                debt_to_equity=_to_float(info.get("debtToEquity")),
                profit_margins=_to_float(info.get("profitMargins")),
                revenue_growth=_to_float(info.get("revenueGrowth")),
                recommendation_key=info.get("recommendationKey"),
                sector=_extract_optional_text(info.get("sector")),
                country=_extract_optional_text(info.get("country")),
                free_cash_flow=_to_float(info.get("freeCashflow")),
                operating_cash_flow=_to_float(info.get("operatingCashflow")),
                return_on_equity=_to_float(info.get("returnOnEquity")),
                earnings_growth=_to_float(info.get("earningsGrowth")),
                earnings_date=_extract_earnings_date(info),
                quote_type=quote_type,
                etf_details=etf_details,
            )
        except ValidationError as exc:
            raise MarketDataError(
                f"Données invalides reçues pour {symbol} : {exc}"
            ) from exc

    def _read_cache(self) -> tuple[dict[str, Any], bool]:
        if not self._cache_path.exists():
            return {}, True
        try:
            raw_text = self._cache_path.read_text(encoding="utf-8")
        except OSError as exc:
            # Ne pas écraser un cache existant simplement illisible temporairement.
            logger.warning("Impossible de charger le cache %s : %s", self._cache_path, exc)
            return {}, False
        except UnicodeDecodeError as exc:
            logger.warning("Impossible de charger le cache %s : %s", self._cache_path, exc)
            return {}, True
        try:
            data = json.loads(raw_text, parse_constant=_reject_non_finite_json_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning("Impossible de charger le cache %s : %s", self._cache_path, exc)
            return {}, True
        if not isinstance(data, dict):
            logger.warning("Format de cache invalide dans %s (objet JSON attendu).", self._cache_path)
            return {}, True
        return data, True

    def _load_cache(self) -> dict[str, Any]:
        cache, _ = self._read_cache()
        return cache

    def _save_cache(self, cache: dict[str, Any], *, now: datetime | None = None) -> None:
        effective_now = now if now is not None else self._clock()
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=UTC)
        bounded_cache = self._prune_cache(cache, effective_now)
        try:
            payload = json.dumps(bounded_cache, indent=2, ensure_ascii=False, allow_nan=False)
        except ValueError as exc:
            logger.warning("Impossible d'enregistrer le cache %s : %s", self._cache_path, exc)
            return
        tmp_path: str | None = None
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            # Écriture dans un fichier temporaire du même dossier puis remplacement atomique.
            fd, tmp_path = tempfile.mkstemp(
                dir=self._cache_path.parent,
                prefix=f".{self._cache_path.name}.",
                suffix=".tmp",
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_path, self._cache_path)
        except OSError as exc:
            # Le cache reste une optimisation : un échec disque ne doit pas bloquer get().
            logger.warning("Impossible d'enregistrer le cache %s : %s", self._cache_path, exc)
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def _reject_non_finite_json_constant(value: str) -> Any:
    """Rejette NaN/Infinity dans le cache JSON afin de déclencher une auto-réparation."""
    raise ValueError(f"Constante JSON non finie refusée : {value}")


def _extract_optional_text(value: Any) -> str | None:
    """Retourne une chaîne non vide nettoyée, ou None si absente ou invalide."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


_ETF_SECTOR_LABELS: dict[str, str] = {
    "realestate": "Real Estate",
    "real_estate": "Real Estate",
    "consumer_cyclical": "Consumer Cyclical",
    "basic_materials": "Basic Materials",
    "consumer_defensive": "Consumer Defensive",
    "technology": "Technology",
    "communication_services": "Communication Services",
    "financial_services": "Financial Services",
    "utilities": "Utilities",
    "industrials": "Industrials",
    "energy": "Energy",
    "healthcare": "Healthcare",
}
_MAX_ETF_TOP_HOLDINGS = 10


def _normalize_etf_sector_label(raw_key: str) -> str:
    cleaned = raw_key.strip()
    mapped = _ETF_SECTOR_LABELS.get(cleaned.lower())
    if mapped is not None:
        return mapped
    return cleaned.replace("_", " ").title()


def _extract_etf_sector_weights(funds_data: Any) -> dict[str, float]:
    try:
        raw_sectors = getattr(funds_data, "sector_weightings", None)
    except Exception:
        return {}
    if not isinstance(raw_sectors, Mapping):
        return {}
    weights: dict[str, float] = {}
    for raw_key, raw_val in raw_sectors.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            continue
        val = _to_float(raw_val)
        if val is None or val <= 0:
            continue
        # yfinance renvoie des fractions (0.0 à 1.0) ; si > 1.0, on suppose déjà un pourcentage.
        pct = round(val * 100.0 if val <= 1.0 else val, 2)
        if 0.0 < pct <= 100.0:
            weights[_normalize_etf_sector_label(raw_key)] = pct
    return dict(sorted(weights.items(), key=lambda item: (-item[1], item[0])))


def _extract_etf_top_holdings(funds_data: Any) -> list[EtfHolding]:
    try:
        df = getattr(funds_data, "top_holdings", None)
    except Exception:
        return []
    if df is None or not hasattr(df, "iterrows"):
        return []
    holdings: list[EtfHolding] = []
    try:
        for idx, row in df.iterrows():
            if len(holdings) >= _MAX_ETF_TOP_HOLDINGS:
                break
            raw_name = row.get("Name") if hasattr(row, "get") else None
            raw_pct = row.get("Holding Percent") if hasattr(row, "get") else None
            name = _extract_optional_text(raw_name)
            pct_raw = _to_float(raw_pct)
            if not name or pct_raw is None or pct_raw <= 0:
                continue
            pct = round(pct_raw * 100.0 if pct_raw <= 1.0 else pct_raw, 2)
            if not (0.0 < pct <= 100.0):
                continue
            symbol = str(idx).strip().upper() if idx is not None else None
            holdings.append(
                EtfHolding(symbol=symbol or None, name=name, weight_pct=pct)
            )
    except Exception:
        return []
    return holdings


def _extract_etf_expense_ratio_pct(funds_data: Any, info: Mapping[str, Any]) -> float | None:
    if funds_data is not None:
        try:
            ops = getattr(funds_data, "fund_operations", None)
            if ops is not None and hasattr(ops, "loc") and hasattr(ops, "index"):
                if "Annual Report Expense Ratio" in ops.index:
                    row = ops.loc["Annual Report Expense Ratio"]
                    raw_val = row.iloc[0] if hasattr(row, "iloc") else row
                    val = _to_float(raw_val)
                    if val is not None and val >= 0:
                        pct = round(val * 100.0 if val < 0.1 else val, 4)
                        if 0.0 <= pct <= 10.0:
                            return pct
        except Exception:
            pass
    # annualReportExpenseRatio est une fraction (0.0015 = 0.15%) ; netExpenseRatio est souvent en % (0.15).
    annual_raw = _to_float(info.get("annualReportExpenseRatio"))
    if annual_raw is not None and annual_raw >= 0:
        pct = round(annual_raw * 100.0 if annual_raw < 0.1 else annual_raw, 4)
        if 0.0 <= pct <= 10.0:
            return pct
    net_raw = _to_float(info.get("netExpenseRatio"))
    if net_raw is not None and 0.0 <= net_raw <= 10.0:
        return round(net_raw, 4)
    return None


def _extract_etf_details(ticker: Any, info: Mapping[str, Any]) -> EtfDetails | None:
    """Extrait les données ETF (secteurs, top holdings, TER, encours) en best-effort."""
    try:
        funds_data = getattr(ticker, "funds_data", None)
    except Exception:
        funds_data = None

    sector_weights = _extract_etf_sector_weights(funds_data) if funds_data is not None else {}
    top_holdings = _extract_etf_top_holdings(funds_data) if funds_data is not None else []
    expense_ratio_pct = _extract_etf_expense_ratio_pct(funds_data, info)
    total_assets_raw = _to_float(info.get("totalAssets"))
    total_assets = total_assets_raw if (total_assets_raw is not None and total_assets_raw >= 0) else None

    if not sector_weights and not top_holdings and expense_ratio_pct is None and total_assets is None:
        return None

    return EtfDetails(
        sector_weights=sector_weights,
        top_holdings=top_holdings,
        expense_ratio_pct=expense_ratio_pct,
        total_assets=total_assets,
    )


def _extract_quote_type(value: Any) -> QuoteType | None:
    """Normalise quoteType yfinance en 'EQUITY' ou 'ETF', sinon None."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper()
    if normalized == "EQUITY":
        return "EQUITY"
    if normalized == "ETF":
        return "ETF"
    return None


def _extract_name(info: dict[str, Any]) -> Any:
    """Retourne le nom court ou long en ignorant les chaînes vides/blanches."""
    for key in ("shortName", "longName"):
        raw = info.get(key)
        if raw is None:
            continue
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned:
                return cleaned
            continue
        return raw
    return None


def _extract_price(info: dict[str, Any]) -> float | None:
    # Ordre de repli : cours temps réel/régulier, valeur liquidative (ETF), puis clôture veille.
    # Un cours nul ou négatif est ignoré afin de permettre le repli vers un champ valide.
    for key in ("currentPrice", "regularMarketPrice", "navPrice", "previousClose"):
        value = _to_float(info.get(key))
        if value is not None and value > 0:
            return value
    return None


def _to_float(value: Any) -> float | None:
    # Exclut les booléens (sous-classe de int en Python) et les valeurs NaN/Inf non sérialisables en JSON standard.
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _extract_earnings_date(info: Mapping[str, Any]) -> datetime | None:
    """Extrait la date de résultats en UTC depuis ticker.info (best-effort, sans appel réseau)."""
    for key in ("earningsTimestamp", "earningsTimestampStart"):
        raw = info.get(key)
        ts = _to_float(raw)
        if ts is None or ts <= 0:
            continue
        try:
            return datetime.fromtimestamp(ts, tz=UTC)
        except (OverflowError, OSError, ValueError):
            continue
    return None


def _call_with_timeout(
    fn: Callable[[], Any],
    timeout: float,
    *,
    on_timeout: Callable[[threading.Thread], None] | None = None,
) -> Any:
    """Exécute un appel bloquant yfinance dans un thread daemon sans bloquer la sortie sur timeout."""
    done = threading.Event()
    outcome: list[Any] = []
    error: list[BaseException] = []

    def _worker() -> None:
        try:
            outcome.append(fn())
        except BaseException as exc:
            error.append(exc)
        finally:
            done.set()

    # Thread daemon : un appel réseau figé ne doit pas bloquer atexit à la fermeture du processus.
    thread = threading.Thread(target=_worker, name="yfinance-fetch", daemon=True)
    thread.start()
    if not done.wait(timeout=timeout):
        if on_timeout is not None:
            on_timeout(thread)
        raise TimeoutError(f"Délai d'attente dépassé ({timeout}s).")
    if error:
        raise error[0]
    return outcome[0]


def _ensure_yfinance_exceptions_visible(yf_module: Any | None = None) -> None:
    """Désactive hide_exceptions dans yfinance (>=1.x) sans forcer l'import du module."""
    module = yf_module if yf_module is not None else sys.modules.get("yfinance")
    if module is None:
        return
    config = getattr(module, "config", None)
    debug_cfg = getattr(config, "debug", None)
    if debug_cfg is not None and getattr(debug_cfg, "hide_exceptions", False):
        debug_cfg.hide_exceptions = False


def _extract_http_status_code(exc: BaseException) -> int | None:
    """Extrait un code HTTP depuis urllib, requests, curl_cffi ou yfinance sans coupler au backend."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code
    yf_module = sys.modules.get("yfinance")
    rate_limit_cls = (
        getattr(getattr(yf_module, "exceptions", None), "YFRateLimitError", None)
        if yf_module is not None
        else None
    )
    if isinstance(rate_limit_cls, type) and isinstance(exc, rate_limit_cls):
        return 429
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        return status_code
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599:
        return code
    return None
