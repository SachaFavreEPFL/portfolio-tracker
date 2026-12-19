"""Évaluation passive d'alertes d'évolution, anti-spam et stockage d'état par profil."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from portfolio_tracker.contracts import (
    AlertKind,
    AlertStateStore,
    CatalogEntry,
    MarketDataProvider,
    PortfolioProfile,
    PortfolioSnapshot,
    StockAlert,
    StockData,
)
from portfolio_tracker.firestore_store import (
    FirestoreAlertStateStore,
    resolve_firestore_project_id,
)
from portfolio_tracker.gcs_store import (
    CLOUD_RUN_SERVICE_ENV_VAR,
    GCS_BUCKET_ENV_VAR,
    GcsStoreError,
    GoogleAPIError,
    NotFound,
    _build_default_storage_client,
    _reject_non_finite_json_constant,
    _require_non_empty_name,
)
from portfolio_tracker.json_store import JsonStoreError
from portfolio_tracker.portfolio_math import (
    normalize_price_and_currency,
    valuate_snapshot,
)

logger = logging.getLogger(__name__)

ALERTS_STATE_DIR_ENV_VAR = "PORTFOLIO_ALERTS_STATE_DIR"
GCS_ALERTS_PREFIX_ENV_VAR = "PORTFOLIO_GCS_ALERTS_PREFIX"
DEFAULT_GCS_ALERTS_PREFIX = "alerts/state"
_PROFILE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")


def _to_utc(dt: datetime) -> datetime:
    """Normalise un datetime en UTC (les datetimes naïfs sont interprétés comme UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _validate_profile_id(profile_id: Any) -> str:
    """Valide un identifiant de profil pour le stockage local et GCS."""
    cleaned = _require_non_empty_name(profile_id, field_name="profile_id")
    if _PROFILE_ID_PATTERN.fullmatch(cleaned) is None or ".." in cleaned:
        raise ValueError(f"profile_id invalide pour le stockage d'alertes : {profile_id!r}.")
    return cleaned


def _normalize_gcs_prefix(prefix: Any) -> str:
    """Normalise un préfixe GCS sans slash de début/fin ni segments relatifs."""
    cleaned = _require_non_empty_name(prefix, field_name="prefix").strip("/")
    if not cleaned:
        raise ValueError("prefix ne peut pas être vide.")
    segments = cleaned.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError(f"prefix GCS invalide : '{prefix}'.")
    return "/".join(segments)


def _resolve_default_alerts_state_dir() -> Path:
    """Résout le dossier local des états d'alertes depuis l'env, le dépôt ou le CWD."""
    env_override = os.environ.get(ALERTS_STATE_DIR_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()

    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "pyproject.toml").is_file():
        return repo_root / "data" / "alerts" / "state"
    return Path.cwd() / "data" / "alerts" / "state"


def alert_cooldown_key(symbol: str, kind: AlertKind, *, reason: str | None = None) -> str:
    """Retourne la clé canonique de cooldown pour un couple (symbole, type d'alerte)."""
    base = f"{symbol.strip().upper()}:{kind}"
    if reason:
        return f"{base}:{reason}"
    return base


def _alert_cooldown_reason(alert: StockAlert) -> str | None:
    """Distingue les causes de REBALANCE pour qu'un passage à VENDRE ne soit pas masqué."""
    if alert.kind != "REBALANCE":
        return None
    has_sell = "VENDRE" in alert.title
    if alert.title.startswith("Rééquilibrage recommandé"):
        return "OVERWEIGHT_SELL"
    if has_sell:
        return "SELL"
    return "OVERWEIGHT"


class _CatalogFallbackMarketDataProvider:
    """Fournisseur adossé aux entrées catalogue courantes avec repli vers market_data (FX)."""

    def __init__(
        self,
        current_entries: Mapping[str, CatalogEntry],
        fallback: MarketDataProvider,
    ) -> None:
        self._current_entries = current_entries
        self._fallback = fallback

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        entry = self._current_entries.get(symbol)
        if entry is not None:
            return entry.stock
        return self._fallback.get(symbol, force_refresh=force_refresh)


def compute_profile_weights(
    profile: PortfolioProfile,
    current_entries: Mapping[str, CatalogEntry],
    market_data: MarketDataProvider | None = None,
) -> dict[str, float]:
    """Calcule de façon déterministe le poids (%) de chaque position détenue depuis le catalogue."""
    held_positions = [position for position in profile.snapshot.positions if position.shares > 0]
    if market_data is not None and held_positions:
        provider = _CatalogFallbackMarketDataProvider(current_entries, market_data)
        held_snapshot = PortfolioSnapshot(
            updated_at=profile.snapshot.updated_at,
            positions=held_positions,
            cash=profile.snapshot.cash,
        )
        try:
            valuation = valuate_snapshot(
                held_snapshot,
                provider,
                profile_id=profile.id,
                max_position_pct=profile.max_position_pct,
                base_currency=profile.base_currency,
            )
        except Exception as exc:
            logger.warning(
                "Impossible de valoriser le portefeuille '%s' avec conversion FX : %s. "
                "Repli sur le calcul de poids sans conversion.",
                profile.id,
                exc,
            )
        else:
            if valuation.total_value <= 0:
                return {}
            return {
                line.symbol: line.weight_pct
                for line in valuation.lines
                if line.shares > 0
            }

    market_values: dict[str, float] = {}
    currencies: set[str] = set()
    missing_currency_symbols: list[str] = []
    for position in profile.snapshot.positions:
        if position.shares <= 0:
            continue
        entry = current_entries.get(position.symbol)
        if entry is None:
            logger.warning(
                "Calcul de poids sans conversion FX ignoré pour '%s' : "
                "entrée catalogue manquante pour '%s'.",
                profile.id,
                position.symbol,
            )
            return {}
        raw_price = entry.stock.price
        if raw_price is None or not math.isfinite(raw_price) or raw_price <= 0:
            logger.warning(
                "Calcul de poids sans conversion FX ignoré pour '%s' : "
                "prix manquant ou invalide pour '%s'.",
                profile.id,
                position.symbol,
            )
            return {}
        normalized_price, normalized_currency = normalize_price_and_currency(
            raw_price, entry.stock.currency
        )
        if normalized_currency:
            currencies.add(normalized_currency.upper())
        else:
            missing_currency_symbols.append(position.symbol)
        market_values[position.symbol] = position.shares * normalized_price

    # Sans conversion FX, refuser de mélanger plusieurs devises (positions entre elles
    # ou positions vs cash en base_currency) pour éviter de fausses alertes REBALANCE.
    if len(currencies) > 1:
        logger.warning(
            "Calcul de poids sans conversion FX ignoré pour '%s' : devises mixtes (%s).",
            profile.id,
            ", ".join(sorted(currencies)),
        )
        return {}
    normalized_base = profile.base_currency.strip().upper() if profile.base_currency else None
    if missing_currency_symbols and (currencies or (profile.snapshot.cash > 0 and normalized_base)):
        logger.warning(
            "Calcul de poids sans conversion FX ignoré pour '%s' : "
            "devise manquante pour %s.",
            profile.id,
            ", ".join(sorted(missing_currency_symbols)),
        )
        return {}
    if profile.snapshot.cash > 0 and normalized_base and currencies and currencies != {normalized_base}:
        logger.warning(
            "Calcul de poids sans conversion FX ignoré pour '%s' : "
            "devise des positions (%s) incompatible avec cash en %s.",
            profile.id,
            ", ".join(sorted(currencies)),
            normalized_base,
        )
        return {}

    total_value = sum(market_values.values()) + profile.snapshot.cash
    if total_value <= 0:
        return {}
    return {
        symbol: (value / total_value) * 100.0
        for symbol, value in market_values.items()
    }


def _evaluate_rebalance_alert(
    *,
    symbol: str,
    is_holder: bool,
    weight_pct: float | None,
    profile: PortfolioProfile,
    previous: CatalogEntry | None,
    current: CatalogEntry,
) -> StockAlert | None:
    """Évalue la règle REBALANCE sur position détenue (surpondération ou passage à VENDRE)."""
    if not is_holder or not profile.alerts.notify_rebalance:
        return None

    is_overweight = weight_pct is not None and weight_pct > profile.max_position_pct
    prev_eval = previous.evaluation if previous is not None else None
    curr_eval = current.evaluation
    became_sell = (
        prev_eval is not None
        and curr_eval is not None
        and prev_eval.verdict != "VENDRE"
        and curr_eval.verdict == "VENDRE"
    )

    if is_overweight and became_sell:
        assert weight_pct is not None
        assert prev_eval is not None and curr_eval is not None
        return StockAlert(
            symbol=symbol,
            kind="REBALANCE",
            title=f"Rééquilibrage recommandé ({weight_pct:.1f}% · VENDRE)",
            detail=(
                f"Poids de {weight_pct:.1f}% > {profile.max_position_pct:.1f}% "
                f"et verdict passé de {prev_eval.verdict} à VENDRE ({curr_eval.score}/100)."
            ),
        )

    if is_overweight:
        assert weight_pct is not None
        return StockAlert(
            symbol=symbol,
            kind="REBALANCE",
            title=f"Position surpondérée ({weight_pct:.1f}%)",
            detail=(
                f"Poids de {weight_pct:.1f}% supérieur à la limite "
                f"de {profile.max_position_pct:.1f}%."
            ),
        )

    if became_sell:
        assert prev_eval is not None and curr_eval is not None
        return StockAlert(
            symbol=symbol,
            kind="REBALANCE",
            title="Passage à VENDRE",
            detail=f"Verdict passé de {prev_eval.verdict} à VENDRE ({curr_eval.score}/100).",
        )

    return None


def _evaluate_watch_alert(
    *,
    symbol: str,
    is_holder: bool,
    profile: PortfolioProfile,
    previous: CatalogEntry | None,
    current: CatalogEntry,
) -> StockAlert | None:
    """Évalue la règle WATCH (dégradation sur position détenue ou passage à ACHAT en watchlist)."""
    settings = profile.alerts
    if not settings.notify_watch or previous is None:
        return None

    prev_eval = previous.evaluation
    curr_eval = current.evaluation
    if prev_eval is None or curr_eval is None:
        return None

    if is_holder:
        downgraded_to_hold = prev_eval.verdict == "ACHAT" and curr_eval.verdict == "CONSERVER"
        score_drop = prev_eval.score - curr_eval.score
        became_sell = prev_eval.verdict != "VENDRE" and curr_eval.verdict == "VENDRE"
        # Évite le doublon uniquement si REBALANCE est réellement activée.
        suppressed_by_rebalance = became_sell and settings.notify_rebalance
        significant_score_drop = (
            score_drop >= settings.score_drop_threshold and not suppressed_by_rebalance
        )

        if downgraded_to_hold and significant_score_drop:
            return StockAlert(
                symbol=symbol,
                kind="WATCH",
                title=f"Dégradation à CONSERVER (-{score_drop} pts)",
                detail=(
                    f"Verdict passé de ACHAT à CONSERVER et note passée de "
                    f"{prev_eval.score}/100 à {curr_eval.score}/100."
                ),
            )
        if downgraded_to_hold:
            return StockAlert(
                symbol=symbol,
                kind="WATCH",
                title="Dégradation à CONSERVER",
                detail=f"Verdict passé de ACHAT à CONSERVER ({curr_eval.score}/100).",
            )
        if significant_score_drop:
            return StockAlert(
                symbol=symbol,
                kind="WATCH",
                title=f"Forte baisse de note (-{score_drop} pts)",
                detail=f"Note passée de {prev_eval.score}/100 à {curr_eval.score}/100.",
            )
        return None

    if prev_eval.verdict in ("CONSERVER", "VENDRE") and curr_eval.verdict == "ACHAT":
        return StockAlert(
            symbol=symbol,
            kind="WATCH",
            title="Passage à ACHAT",
            detail=f"Verdict passé de {prev_eval.verdict} à ACHAT ({curr_eval.score}/100).",
        )

    return None


def evaluate_profile_alerts(
    profile: PortfolioProfile,
    *,
    previous_entries: Mapping[str, CatalogEntry | None],
    current_entries: Mapping[str, CatalogEntry],
    weights_by_symbol: Mapping[str, float] | None = None,
    market_data: MarketDataProvider | None = None,
) -> list[StockAlert]:
    """Évalue les règles REBALANCE et WATCH pour un profil donné."""
    if not profile.alerts.enabled:
        return []
    if not profile.alerts.notify_rebalance and not profile.alerts.notify_watch:
        return []

    resolved_weights = (
        weights_by_symbol
        if weights_by_symbol is not None
        else compute_profile_weights(profile, current_entries, market_data=market_data)
    )

    alerts: list[StockAlert] = []
    for position in profile.snapshot.positions:
        symbol = position.symbol
        current = current_entries.get(symbol)
        if current is None:
            continue

        is_holder = position.shares > 0
        weight_pct = resolved_weights.get(symbol)
        previous = previous_entries.get(symbol)

        rebalance_alert = _evaluate_rebalance_alert(
            symbol=symbol,
            is_holder=is_holder,
            weight_pct=weight_pct,
            profile=profile,
            previous=previous,
            current=current,
        )
        if rebalance_alert is not None:
            alerts.append(rebalance_alert)

        watch_alert = _evaluate_watch_alert(
            symbol=symbol,
            is_holder=is_holder,
            profile=profile,
            previous=previous,
            current=current,
        )
        if watch_alert is not None:
            alerts.append(watch_alert)

    return alerts


def filter_alerts_by_cooldown(
    alerts: Sequence[StockAlert],
    *,
    state: Mapping[str, datetime],
    cooldown_hours: int,
    now: datetime,
) -> tuple[list[StockAlert], dict[str, datetime]]:
    """Filtre les alertes déjà envoyées pendant la fenêtre de cooldown et met à jour l'état."""
    now_utc = _to_utc(now)
    updated_state = {key: _to_utc(ts) for key, ts in state.items()}
    cooldown_delta = timedelta(hours=cooldown_hours)
    triggered: list[StockAlert] = []

    for alert in alerts:
        key = alert_cooldown_key(alert.symbol, alert.kind, reason=_alert_cooldown_reason(alert))
        last_sent = updated_state.get(key)
        if cooldown_hours > 0 and last_sent is not None:
            if (now_utc - last_sent) < cooldown_delta:
                continue
        triggered.append(alert)
        updated_state[key] = now_utc

    return triggered, updated_state


def _serialize_alert_state(
    state: Mapping[str, datetime],
    *,
    error_cls: type[Exception],
) -> str:
    serialized = {
        key: _to_utc(ts).isoformat()
        for key, ts in sorted(state.items())
    }
    try:
        return json.dumps(serialized, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except (TypeError, ValueError) as exc:
        raise error_cls(f"Impossible de sérialiser l'état d'alertes : {exc}") from exc


def _deserialize_alert_state(
    raw: str,
    *,
    source_label: str,
    error_cls: type[Exception],
) -> dict[str, datetime]:
    try:
        payload = json.loads(raw, parse_constant=_reject_non_finite_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise error_cls(f"Contenu JSON invalide dans {source_label} : {exc}") from exc

    if not isinstance(payload, dict):
        raise error_cls(f"État d'alertes invalide dans {source_label} : objet JSON attendu.")

    parsed: dict[str, datetime] = {}
    for raw_key, raw_ts in payload.items():
        if not isinstance(raw_key, str) or not isinstance(raw_ts, str):
            raise error_cls(f"Entrée d'état invalide dans {source_label} pour {raw_key!r}.")
        try:
            dt = datetime.fromisoformat(raw_ts)
        except ValueError as exc:
            raise error_cls(
                f"Horodatage invalide dans {source_label} pour {raw_key!r} : {raw_ts!r}."
            ) from exc
        parsed[raw_key] = _to_utc(dt)
    return parsed


class JsonAlertStateStore(AlertStateStore):
    """Stockage JSON local atomique de l'historique d'envoi d'alertes par profil."""

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = (
            directory if directory is not None else _resolve_default_alerts_state_dir()
        )
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        return self._directory

    def _state_path(self, profile_id: str) -> Path:
        validated = _validate_profile_id(profile_id)
        return self._directory / f"{validated}.json"

    def load_state(self, profile_id: str) -> dict[str, datetime]:
        path = self._state_path(profile_id)
        with self._lock:
            if not path.exists():
                return {}
            try:
                raw = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise JsonStoreError(
                    f"Impossible de lire l'état d'alertes {path} : {exc}"
                ) from exc
        return _deserialize_alert_state(raw, source_label=str(path), error_cls=JsonStoreError)

    def save_state(self, profile_id: str, state: Mapping[str, datetime]) -> None:
        path = self._state_path(profile_id)
        payload = _serialize_alert_state(state, error_cls=JsonStoreError)
        with self._lock:
            tmp_path: str | None = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_path = tempfile.mkstemp(
                    dir=path.parent,
                    prefix=f".{path.name}.",
                    suffix=".tmp",
                )
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp_path, path)
                tmp_path = None
            except OSError as exc:
                raise JsonStoreError(
                    f"Impossible d'enregistrer l'état d'alertes {path} : {exc}"
                ) from exc
            finally:
                if tmp_path is not None and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass


class GcsAlertStateStore(AlertStateStore):
    """Stockage GCS de l'historique d'envoi d'alertes (alerts/state/<profile_id>.json)."""

    def __init__(
        self,
        bucket_name: str,
        prefix: str = DEFAULT_GCS_ALERTS_PREFIX,
        *,
        client: Any | None = None,
    ) -> None:
        self._bucket_name = _require_non_empty_name(bucket_name, field_name="bucket_name")
        self._prefix = _normalize_gcs_prefix(prefix)
        self._client = client
        self._client_lock = threading.Lock()

    def _get_client(self) -> Any:
        with self._client_lock:
            if self._client is None:
                self._client = _build_default_storage_client()
            return self._client

    def _get_bucket(self) -> Any:
        return self._get_client().bucket(self._bucket_name)

    def _object_name(self, profile_id: str) -> str:
        validated = _validate_profile_id(profile_id)
        return f"{self._prefix}/{validated}.json"

    def _uri(self, object_name: str) -> str:
        return f"gs://{self._bucket_name}/{object_name}"

    def load_state(self, profile_id: str) -> dict[str, datetime]:
        object_name = self._object_name(profile_id)
        uri = self._uri(object_name)
        try:
            blob = self._get_bucket().blob(object_name)
            raw = blob.download_as_text(encoding="utf-8")
        except NotFound:
            return {}
        except GcsStoreError:
            raise
        except GoogleAPIError as exc:
            raise GcsStoreError(
                f"Erreur Google Cloud Storage lors de la lecture de {uri} : {exc}"
            ) from exc
        except UnicodeDecodeError as exc:
            raise GcsStoreError(f"Encodage UTF-8 invalide dans {uri} : {exc}") from exc
        except Exception as exc:
            raise GcsStoreError(f"Impossible de lire {uri} : {exc}") from exc

        return _deserialize_alert_state(raw, source_label=uri, error_cls=GcsStoreError)

    def save_state(self, profile_id: str, state: Mapping[str, datetime]) -> None:
        object_name = self._object_name(profile_id)
        uri = self._uri(object_name)
        payload = _serialize_alert_state(state, error_cls=GcsStoreError)
        try:
            blob = self._get_bucket().blob(object_name)
            blob.upload_from_string(payload, content_type="application/json; charset=utf-8")
        except GcsStoreError:
            raise
        except GoogleAPIError as exc:
            raise GcsStoreError(
                f"Erreur Google Cloud Storage lors de l'écriture de {uri} : {exc}"
            ) from exc
        except Exception as exc:
            raise GcsStoreError(f"Impossible d'enregistrer {uri} : {exc}") from exc


def create_alert_state_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    bucket_name: str | None = None,
    prefix: str | None = None,
    directory: Path | None = None,
    client: Any | None = None,
    require_gcs: bool | None = None,
    require_firestore: bool | None = None,
) -> AlertStateStore:
    """Sélectionne FirestoreAlertStateStore par défaut sur Cloud Run ou si un projet GCP est configuré."""
    resolved_project = resolve_firestore_project_id(project_id)
    resolved_bucket = (
        bucket_name.strip()
        if bucket_name is not None and bucket_name.strip()
        else os.environ.get(GCS_BUCKET_ENV_VAR, "").strip()
    )
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())

    if require_gcs is True:
        if resolved_bucket:
            resolved_prefix = (
                prefix.strip()
                if prefix is not None and prefix.strip()
                else os.environ.get(GCS_ALERTS_PREFIX_ENV_VAR, "").strip()
                or DEFAULT_GCS_ALERTS_PREFIX
            )
            return GcsAlertStateStore(
                bucket_name=resolved_bucket,
                prefix=resolved_prefix,
                client=client,
            )
        if directory is None:
            raise GcsStoreError(
                f"{GCS_BUCKET_ENV_VAR} est obligatoire lorsque require_gcs=True."
            )
        return JsonAlertStateStore(directory=directory)

    if resolved_project or require_firestore is True:
        return FirestoreAlertStateStore(
            project_id=resolved_project,
            database=database,
            client=client,
        )

    if resolved_bucket:
        resolved_prefix = (
            prefix.strip()
            if prefix is not None and prefix.strip()
            else os.environ.get(GCS_ALERTS_PREFIX_ENV_VAR, "").strip()
            or DEFAULT_GCS_ALERTS_PREFIX
        )
        return GcsAlertStateStore(
            bucket_name=resolved_bucket,
            prefix=resolved_prefix,
            client=client,
        )

    if is_cloud_run and directory is None and require_gcs is not False:
        return FirestoreAlertStateStore(
            project_id=None,
            database=database,
            client=client,
        )

    return JsonAlertStateStore(directory=directory)
