"""Évaluation passive d'alertes d'évolution et historique global des déclenchements."""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from portfolio_tracker.contracts import (
    AlertHistoryEntry,
    AlertStateStore,
    CatalogEntry,
    MarketDataProvider,
    PendingAlert,
    PortfolioHealthSummary,
    PortfolioProfile,
    PortfolioSnapshot,
    StockAlert,
    StockData,
    UpcomingEarning,
)
from portfolio_tracker.firestore_store import (
    CLOUD_RUN_SERVICE_ENV_VAR,
    FirestoreAlertStateStore,
    resolve_firestore_project_id,
)
from portfolio_tracker.json_store import JsonStoreError, _reject_non_finite_json_constant
from portfolio_tracker.portfolio_math import (
    normalize_price_and_currency,
    valuate_snapshot,
)

logger = logging.getLogger(__name__)

ALERTS_STATE_DIR_ENV_VAR = "PORTFOLIO_ALERTS_STATE_DIR"
DEFAULT_ALERT_HISTORY_FILENAME = "history.json"
DEFAULT_WEEKLY_DIGEST_FILENAME = "weekly_digest.json"


def _to_utc(dt: datetime) -> datetime:
    """Normalise un datetime en UTC (les datetimes naïfs sont interprétés comme UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _resolve_default_alerts_state_dir() -> Path:
    """Résout le dossier local des états d'alertes depuis l'env, le dépôt ou le CWD."""
    env_override = os.environ.get(ALERTS_STATE_DIR_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()

    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "pyproject.toml").is_file():
        return repo_root / "data" / "alerts" / "state"
    return Path.cwd() / "data" / "alerts" / "state"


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
    previous_weight_pct: float | None,
    profile: PortfolioProfile,
    previous: CatalogEntry | None,
    current: CatalogEntry,
) -> StockAlert | None:
    """Évalue la règle REBALANCE sur position détenue (franchissement de seuil ou passage à VENDRE)."""
    if not is_holder or not profile.alerts.notify_rebalance:
        return None

    was_overweight = (
        previous_weight_pct is not None and previous_weight_pct > profile.max_position_pct
    )
    is_overweight = (
        weight_pct is not None
        and weight_pct > profile.max_position_pct
        and not was_overweight
    )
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
    previous_weights_by_symbol: Mapping[str, float] | None = None,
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
    if previous_weights_by_symbol is not None:
        resolved_previous_weights = previous_weights_by_symbol
    elif weights_by_symbol is None:
        non_null_previous = {
            symbol: entry
            for symbol, entry in previous_entries.items()
            if entry is not None
        }
        held_positions = [p for p in profile.snapshot.positions if p.shares > 0]
        if held_positions and any(p.symbol in non_null_previous for p in held_positions):
            previous_entries_filled = {
                **{
                    p.symbol: current_entries[p.symbol]
                    for p in held_positions
                    if p.symbol in current_entries
                },
                **non_null_previous,
            }
            computed_previous = compute_profile_weights(
                profile,
                previous_entries_filled,
                market_data=market_data,
            )
            resolved_previous_weights = {
                symbol: weight
                for symbol, weight in computed_previous.items()
                if symbol in non_null_previous
            }
        else:
            resolved_previous_weights = {}
    else:
        resolved_previous_weights = {}

    alerts: list[StockAlert] = []
    for position in profile.snapshot.positions:
        symbol = position.symbol
        current = current_entries.get(symbol)
        if current is None:
            continue

        is_holder = position.shares > 0
        weight_pct = resolved_weights.get(symbol)
        previous_weight_pct = resolved_previous_weights.get(symbol)
        previous = previous_entries.get(symbol)

        rebalance_alert = _evaluate_rebalance_alert(
            symbol=symbol,
            is_holder=is_holder,
            weight_pct=weight_pct,
            previous_weight_pct=previous_weight_pct,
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


DEFAULT_MAX_ALERT_HISTORY_ENTRIES = 1000


class JsonAlertStateStore(AlertStateStore):
    """Historique global JSON local atomique des alertes déclenchées (non trié par profil)."""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        max_entries: int = DEFAULT_MAX_ALERT_HISTORY_ENTRIES,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
            raise ValueError("max_entries doit être un entier strictement positif.")
        self._directory = (
            directory if directory is not None else _resolve_default_alerts_state_dir()
        )
        self._max_entries = max_entries
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        return self._directory

    def _history_path(self) -> Path:
        return self._directory / DEFAULT_ALERT_HISTORY_FILENAME

    def _load_unlocked(self, path: Path) -> list[AlertHistoryEntry]:
        if not path.exists():
            return []
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise JsonStoreError(
                f"Impossible de lire l'historique d'alertes {path} : {exc}"
            ) from exc
        try:
            payload = json.loads(raw, parse_constant=_reject_non_finite_json_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            raise JsonStoreError(
                f"Contenu JSON invalide dans {path} : {exc}"
            ) from exc
        if not isinstance(payload, list):
            raise JsonStoreError(
                f"Historique d'alertes invalide dans {path} : liste JSON attendu."
            )
        return [AlertHistoryEntry.model_validate(item) for item in payload]

    def record_alerts(
        self,
        alerts: Sequence[StockAlert],
        *,
        now: datetime | None = None,
    ) -> list[AlertHistoryEntry]:
        """Ajoute chaque alerte déclenchée dans `history.json` sans clé de profil."""
        if not alerts:
            return []
        timestamp = _to_utc(now) if now is not None else datetime.now(UTC)
        new_entries = [
            AlertHistoryEntry(
                id=uuid.uuid4().hex,
                symbol=alert.symbol,
                kind=alert.kind,
                title=alert.title,
                detail=alert.detail,
                triggered_at=timestamp,
            )
            for alert in alerts
        ]
        path = self._history_path()
        with self._lock:
            existing = self._load_unlocked(path)
            merged = existing + new_entries
            if len(merged) > self._max_entries:
                merged.sort(key=lambda item: item.triggered_at)
                merged = merged[-self._max_entries :]
            serialized = (
                json.dumps(
                    [entry.model_dump(mode="json") for entry in merged],
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            )
            tmp_path: str | None = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_path = tempfile.mkstemp(
                    dir=path.parent,
                    prefix=f".{path.name}.",
                    suffix=".tmp",
                )
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(serialized)
                os.replace(tmp_path, path)
                tmp_path = None
            except OSError as exc:
                raise JsonStoreError(
                    f"Impossible d'enregistrer l'historique d'alertes {path} : {exc}"
                ) from exc
            finally:
                if tmp_path is not None and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        return new_entries

    def list_history(self, *, limit: int = 100) -> list[AlertHistoryEntry]:
        """Retourne l'historique global des alertes déclenchées, du plus récent au plus ancien."""
        if limit <= 0:
            return []
        path = self._history_path()
        with self._lock:
            entries = self._load_unlocked(path)
        entries.sort(key=lambda item: item.triggered_at, reverse=True)
        return entries[:limit]

    def _weekly_digest_path(self) -> Path:
        return self._directory / DEFAULT_WEEKLY_DIGEST_FILENAME

    def _load_weekly_digest_unlocked(self, path: Path) -> dict[str, dict[str, Any]]:
        if not path.exists():
            return {}
        try:
            raw = path.read_text(encoding="utf-8")
            payload = json.loads(raw, parse_constant=_reject_non_finite_json_constant)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise JsonStoreError(
                f"Impossible de lire l'état du digest hebdomadaire {path} : {exc}"
            ) from exc
        if not isinstance(payload, dict):
            return {}
        return {str(k): v for k, v in payload.items() if isinstance(v, dict)}

    def get_weekly_digest_state(self, profile_id: str) -> tuple[int | None, datetime | None]:
        """Retourne ``(last_weekly_score, last_weekly_score_at)`` pour un profil."""
        path = self._weekly_digest_path()
        with self._lock:
            data = self._load_weekly_digest_unlocked(path)
        entry = data.get(profile_id)
        if not entry:
            return None, None
        raw_score = entry.get("last_weekly_score")
        score = (
            raw_score
            if isinstance(raw_score, int) and not isinstance(raw_score, bool)
            else None
        )
        raw_at = entry.get("last_weekly_score_at")
        score_at: datetime | None = None
        if isinstance(raw_at, str):
            try:
                score_at = _to_utc(datetime.fromisoformat(raw_at))
            except ValueError:
                score_at = None
        return score, score_at

    def save_weekly_digest_state(
        self,
        profile_id: str,
        score: int | None,
        *,
        now: datetime | None = None,
    ) -> None:
        """Persiste le score hebdomadaire et sa date pour un profil."""
        timestamp = _to_utc(now) if now is not None else datetime.now(UTC)
        path = self._weekly_digest_path()
        with self._lock:
            data = self._load_weekly_digest_unlocked(path)
            data[profile_id] = {
                "last_weekly_score": score,
                "last_weekly_score_at": timestamp.isoformat(),
            }
            serialized = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
            tmp_path: str | None = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_path = tempfile.mkstemp(
                    dir=path.parent,
                    prefix=f".{path.name}.",
                    suffix=".tmp",
                )
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(serialized)
                os.replace(tmp_path, path)
                tmp_path = None
            except OSError as exc:
                raise JsonStoreError(
                    f"Impossible d'enregistrer l'état du digest hebdomadaire {path} : {exc}"
                ) from exc
            finally:
                if tmp_path is not None and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass


def build_weekly_digest_payload(
    *,
    health: PortfolioHealthSummary | None,
    upcoming_earnings_7d: Sequence[UpcomingEarning],
    recent_alerts: Sequence[AlertHistoryEntry | PendingAlert],
    max_alerts_in_body: int = 3,
) -> tuple[str, str]:
    """Construit le titre et le corps courts d'une notification Web Push de digest hebdomadaire."""
    if health is not None:
        if health.weekly_delta is not None:
            title = f"Bilan hebdo · Santé {health.score}/100 ({health.weekly_delta:+d})"
        else:
            title = f"Bilan hebdo · Santé {health.score}/100"
    else:
        title = "Bilan hebdo"

    body_parts: list[str] = []
    if upcoming_earnings_7d:
        earnings_labels = [
            f"{item.symbol} ({'Aujourd\'hui' if item.days_until == 0 else f'J-{item.days_until}'})"
            for item in upcoming_earnings_7d[:5]
        ]
        suffix = "…" if len(upcoming_earnings_7d) > 5 else ""
        body_parts.append(f"Résultats : {', '.join(earnings_labels)}{suffix}")

    if recent_alerts:
        alert_labels = [f"{item.symbol} ({item.title})" for item in recent_alerts[:max_alerts_in_body]]
        extra_count = len(recent_alerts) - max_alerts_in_body
        extra_suffix = f" (+{extra_count} autre{'s' if extra_count > 1 else ''})" if extra_count > 0 else ""
        body_parts.append(f"Alertes : {', '.join(alert_labels)}{extra_suffix}")

    total_points = len(upcoming_earnings_7d) + len(recent_alerts)
    if total_points > 0:
        cta = f"Voir les {total_points} point{'s' if total_points > 1 else ''} à vérifier"
    else:
        cta = "Tout est calme cette semaine."
    body_parts.append(cta)

    return title, " · ".join(body_parts)


def create_alert_state_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    directory: Path | None = None,
    client: Any | None = None,
    require_firestore: bool | None = None,
) -> AlertStateStore:
    """Sélectionne FirestoreAlertStateStore par défaut sur Cloud Run ou si un projet GCP est configuré."""
    resolved_project = resolve_firestore_project_id(project_id)
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())

    if resolved_project or require_firestore is True:
        return FirestoreAlertStateStore(
            project_id=resolved_project,
            database=database,
            client=client,
        )

    if is_cloud_run and directory is None:
        return FirestoreAlertStateStore(
            project_id=None,
            database=database,
            client=client,
        )

    return JsonAlertStateStore(directory=directory)
