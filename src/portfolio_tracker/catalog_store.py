"""Stockage local JSON du catalogue d'actions et fabrique Firestore/JSON."""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from portfolio_tracker.contracts import (
    CatalogEntry,
    StockCatalogStore,
    StockData,
    merge_catalog_market_data,
    normalize_symbol,
)
from portfolio_tracker.firestore_store import (
    CLOUD_RUN_SERVICE_ENV_VAR,
    FirestoreCatalogStore,
    resolve_firestore_project_id,
)
from portfolio_tracker.json_store import JsonStoreError, _reject_non_finite_json_constant

CATALOG_DIR_ENV_VAR = "PORTFOLIO_CATALOG_DIR"
DEFAULT_CATALOG_MAX_AGE = timedelta(days=7)
CATALOG_MAX_AGE_HOURS_ENV_VAR = "PORTFOLIO_CATALOG_MAX_AGE_HOURS"


def _to_utc(dt: datetime) -> datetime:
    """Normalise un datetime en UTC (les datetimes naïfs sont interprétés comme UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def resolve_catalog_max_age(max_age: timedelta | None = None) -> timedelta:
    """Résout le TTL maximal d'une entrée catalogue depuis l'argument, l'env ou la valeur par défaut."""
    if max_age is not None:
        if max_age <= timedelta(0):
            raise ValueError("max_age doit être strictement positif.")
        return max_age

    raw_hours = os.environ.get(CATALOG_MAX_AGE_HOURS_ENV_VAR, "").strip()
    if not raw_hours:
        return DEFAULT_CATALOG_MAX_AGE

    try:
        hours = float(raw_hours)
    except ValueError as exc:
        raise ValueError(
            f"{CATALOG_MAX_AGE_HOURS_ENV_VAR} doit être un nombre fini strictement positif "
            f"(reçu : {raw_hours!r})."
        ) from exc

    if not math.isfinite(hours) or hours <= 0:
        raise ValueError(
            f"{CATALOG_MAX_AGE_HOURS_ENV_VAR} doit être un nombre fini strictement positif "
            f"(reçu : {raw_hours!r})."
        )

    try:
        return timedelta(hours=hours)
    except OverflowError as exc:
        raise ValueError(
            f"{CATALOG_MAX_AGE_HOURS_ENV_VAR} dépasse la durée maximale supportée "
            f"(reçu : {raw_hours!r})."
        ) from exc


def is_catalog_entry_fresh(
    entry: CatalogEntry,
    *,
    now: datetime,
    max_age: timedelta,
    etf_max_age: timedelta | None = None,
) -> bool:
    """Retourne True si l'entrée catalogue contient une évaluation IA fraîche."""
    if max_age <= timedelta(0):
        raise ValueError("max_age doit être strictement positif.")
    if etf_max_age is not None and etf_max_age <= timedelta(0):
        raise ValueError("etf_max_age doit être strictement positif.")
    if entry.evaluation is None:
        return False
    effective_max_age = (
        etf_max_age
        if (etf_max_age is not None and entry.stock.quote_type == "ETF")
        else max_age
    )
    eval_timestamp = entry.evaluation_updated_at or entry.updated_at
    age = _to_utc(now) - _to_utc(eval_timestamp)
    return timedelta(0) <= age < effective_max_age


def _resolve_default_catalog_dir() -> Path:
    """Résout le dossier local du catalogue depuis l'env, la racine du dépôt ou le CWD."""
    env_override = os.environ.get(CATALOG_DIR_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()

    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "pyproject.toml").is_file():
        return repo_root / "data" / "catalog"
    return Path.cwd() / "data" / "catalog"


def _validate_catalog_symbol(symbol: Any) -> str:
    """Normalise et valide un symbole pour le stockage catalogue (sans '.' en début ni '..')."""
    return normalize_symbol(symbol, field_name="symbol")


def _serialize_entry(entry: CatalogEntry, *, error_cls: type[Exception]) -> str:
    try:
        return (
            json.dumps(
                entry.model_dump(mode="json"),
                indent=2,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise error_cls(
            f"Impossible de sérialiser l'entrée de catalogue '{entry.symbol}' en JSON : {exc}"
        ) from exc


def _deserialize_entry(
    raw: str,
    *,
    source: str,
    error_cls: type[Exception],
) -> CatalogEntry:
    try:
        payload = json.loads(raw, parse_constant=_reject_non_finite_json_constant)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise error_cls(f"Contenu JSON invalide dans {source} : {exc}") from exc

    try:
        return CatalogEntry.model_validate(payload)
    except ValidationError as exc:
        raise error_cls(f"Entrée de catalogue invalide dans {source} : {exc}") from exc


class JsonCatalogStore(StockCatalogStore):
    """Stockage JSON local atomique du catalogue d'actions (un fichier <SYMBOL>.json par titre)."""

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = directory if directory is not None else _resolve_default_catalog_dir()
        # Verrou réentrant intra-processus pour sérialiser les lectures-modifications-écritures.
        self._lock = threading.RLock()

    @property
    def directory(self) -> Path:
        return self._directory

    def _entry_path(self, symbol: str) -> Path:
        normalized = _validate_catalog_symbol(symbol)
        base_dir = self._directory.resolve()
        candidate = (base_dir / f"{normalized}.json").resolve()
        if candidate.parent != base_dir or candidate.name != f"{normalized}.json":
            raise ValueError(f"Symbole invalide pour le stockage catalogue : '{symbol}'.")
        return candidate

    def get_entry(self, symbol: str) -> CatalogEntry | None:
        path = self._entry_path(symbol)
        if not path.exists():
            return None

        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise JsonStoreError(
                f"Impossible de lire l'entrée de catalogue {path} : {exc}"
            ) from exc

        return _deserialize_entry(raw, source=str(path), error_cls=JsonStoreError)

    def save_entry(self, entry: CatalogEntry) -> None:
        with self._lock:
            path = self._entry_path(entry.symbol)
            payload = _serialize_entry(entry, error_cls=JsonStoreError)

            tmp_path: str | None = None
            try:
                self._directory.mkdir(parents=True, exist_ok=True)
                # Écriture dans un fichier temporaire du même dossier puis remplacement atomique.
                fd, tmp_path = tempfile.mkstemp(
                    dir=self._directory,
                    prefix=f".{path.name}.",
                    suffix=".tmp",
                )
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp_path, path)
                tmp_path = None
            except OSError as exc:
                raise JsonStoreError(
                    f"Impossible d'enregistrer l'entrée de catalogue {path} : {exc}"
                ) from exc
            finally:
                if tmp_path is not None and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

    def update_market_data(
        self,
        stock: StockData,
        *,
        updated_at: datetime | None = None,
    ) -> CatalogEntry:
        """Met à jour les données marché d'un titre sous verrou en préservant l'évaluation."""
        normalized = _validate_catalog_symbol(stock.symbol)
        now_utc = _to_utc(updated_at) if updated_at is not None else datetime.now(UTC)
        with self._lock:
            existing = self.get_entry(normalized)
            entry = merge_catalog_market_data(existing, stock, updated_at=now_utc)
            self.save_entry(entry)
            return entry

    def delete_entry(self, symbol: str) -> None:
        with self._lock:
            path = self._entry_path(symbol)
            try:
                path.unlink()
            except FileNotFoundError:
                return
            except OSError as exc:
                raise JsonStoreError(
                    f"Impossible de supprimer l'entrée de catalogue {path} : {exc}"
                ) from exc

    def list_symbols(self) -> set[str]:
        if not self._directory.exists():
            return set()

        symbols: set[str] = set()
        try:
            entries = list(self._directory.iterdir())
        except OSError as exc:
            raise JsonStoreError(
                f"Impossible de lister le dossier catalogue {self._directory} : {exc}"
            ) from exc

        for item in entries:
            if not item.is_file():
                continue
            name = item.name
            if name.startswith(".") or not name.endswith(".json"):
                continue
            raw_symbol = name[:-5]
            try:
                symbols.add(_validate_catalog_symbol(raw_symbol))
            except ValueError:
                continue
        return symbols


def create_catalog_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    directory: Path | None = None,
    client: Any | None = None,
    require_firestore: bool | None = None,
) -> StockCatalogStore:
    """Sélectionne FirestoreCatalogStore par défaut sur Cloud Run / GCP configuré, sinon JsonCatalogStore."""
    resolved_project = resolve_firestore_project_id(project_id)
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())

    if resolved_project or require_firestore is True:
        return FirestoreCatalogStore(
            project_id=resolved_project,
            database=database,
            client=client,
        )

    if is_cloud_run and directory is None:
        return FirestoreCatalogStore(
            project_id=None,
            database=database,
            client=client,
        )

    return JsonCatalogStore(directory=directory)
