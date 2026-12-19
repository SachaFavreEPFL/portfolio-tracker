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
    StockEvaluation,
    merge_catalog_market_data,
    normalize_symbol,
)
from portfolio_tracker.firestore_store import (
    FirestoreCatalogStore,
    merge_catalog_evaluation,
    resolve_firestore_project_id,
)
from portfolio_tracker.gcs_store import (
    CLOUD_RUN_SERVICE_ENV_VAR,
    GCS_BUCKET_ENV_VAR,
    GcsPreconditionError,
    GcsStoreError,
    GoogleAPIError,
    NotFound,
    PreconditionFailed,
    _build_default_storage_client,
    _call_gcs_with_timeout,
    _reject_non_finite_json_constant,
    _require_non_empty_name,
)
from portfolio_tracker.json_store import JsonStoreError

GCS_CATALOG_PREFIX_ENV_VAR = "PORTFOLIO_GCS_CATALOG_PREFIX"
DEFAULT_GCS_CATALOG_PREFIX = "catalog"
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
) -> bool:
    """Retourne True si l'entrée catalogue contient une évaluation IA fraîche."""
    if max_age <= timedelta(0):
        raise ValueError("max_age doit être strictement positif.")
    if entry.evaluation is None:
        return False
    eval_timestamp = entry.evaluation_updated_at or entry.updated_at
    age = _to_utc(now) - _to_utc(eval_timestamp)
    return timedelta(0) <= age < max_age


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


def _normalize_gcs_prefix(prefix: Any) -> str:
    """Normalise un préfixe GCS (sans slash de début/fin et sans segments relatifs)."""
    cleaned = _require_non_empty_name(prefix, field_name="prefix").strip("/")
    if not cleaned:
        raise ValueError("prefix ne peut pas être vide.")
    segments = cleaned.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError(f"prefix GCS invalide : '{prefix}'.")
    return "/".join(segments)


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


def _resolve_blob_generation(blob: Any) -> int | None:
    """Lit la génération courante d'un blob GCS (0 si absent, None si mock sans reload)."""
    if not hasattr(blob, "reload"):
        return None
    try:
        _call_gcs_with_timeout(blob.reload)
    except NotFound:
        return 0
    raw_gen = getattr(blob, "generation", None)
    if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen >= 0:
        return raw_gen
    return None


class GcsCatalogStore(StockCatalogStore):
    """Stockage Google Cloud Storage du catalogue global (<prefix>/<SYMBOL>.json)."""

    def __init__(
        self,
        bucket_name: str,
        prefix: str = DEFAULT_GCS_CATALOG_PREFIX,
        client: Any | None = None,
    ) -> None:
        self._bucket_name = _require_non_empty_name(bucket_name, field_name="bucket_name")
        self._prefix = _normalize_gcs_prefix(prefix)
        self._client = client
        self._client_lock = threading.Lock()

    @property
    def bucket_name(self) -> str:
        return self._bucket_name

    @property
    def prefix(self) -> str:
        return self._prefix

    def _object_name(self, symbol: str) -> str:
        normalized = _validate_catalog_symbol(symbol)
        return f"{self._prefix}/{normalized}.json"

    def _uri(self, object_name: str) -> str:
        return f"gs://{self._bucket_name}/{object_name}"

    def _get_client(self) -> Any:
        if self._client is None:
            # Verrouillage double-check pour éviter plusieurs storage.Client() lors d'un démarrage à froid concurrent.
            with self._client_lock:
                if self._client is None:
                    self._client = _build_default_storage_client()
        return self._client

    def _get_bucket(self) -> Any:
        client = self._get_client()
        try:
            return client.bucket(self._bucket_name)
        except GcsStoreError:
            raise
        except Exception as exc:
            raise GcsStoreError(
                f"Impossible d'accéder au bucket GCS gs://{self._bucket_name} : {exc}"
            ) from exc

    def _get_blob(self, object_name: str) -> Any:
        bucket = self._get_bucket()
        try:
            return bucket.blob(object_name)
        except GcsStoreError:
            raise
        except Exception as exc:
            raise GcsStoreError(
                f"Impossible d'accéder à l'objet GCS {self._uri(object_name)} : {exc}"
            ) from exc

    def get_entry(self, symbol: str) -> CatalogEntry | None:
        object_name = self._object_name(symbol)
        uri = self._uri(object_name)
        blob = self._get_blob(object_name)
        try:
            raw = _call_gcs_with_timeout(blob.download_as_text, encoding="utf-8")
        except NotFound:
            return None
        except GcsStoreError:
            raise
        except GoogleAPIError as exc:
            raise GcsStoreError(
                f"Erreur Google Cloud Storage lors de la lecture de {uri} : {exc}"
            ) from exc
        except Exception as exc:
            raise GcsStoreError(f"Impossible de lire {uri} : {exc}") from exc

        return _deserialize_entry(raw, source=uri, error_cls=GcsStoreError)

    def save_entry(self, entry: CatalogEntry) -> None:
        """Enregistre une entrée du catalogue via CAS optimiste (if_generation_match) sur GCS."""
        object_name = self._object_name(entry.symbol)
        uri = self._uri(object_name)
        payload = _serialize_entry(entry, error_cls=GcsStoreError)
        max_attempts = 5

        for attempt in range(max_attempts):
            blob = self._get_blob(object_name)
            try:
                generation = _resolve_blob_generation(blob)
            except GcsStoreError:
                raise
            except GoogleAPIError as exc:
                raise GcsStoreError(
                    f"Erreur Google Cloud Storage lors de la lecture des métadonnées de {uri} : {exc}"
                ) from exc
            except Exception as exc:
                raise GcsStoreError(
                    f"Impossible de lire les métadonnées de {uri} : {exc}"
                ) from exc

            upload_kwargs: dict[str, Any] = {"content_type": "application/json"}
            if generation is not None:
                upload_kwargs["if_generation_match"] = generation
            try:
                _call_gcs_with_timeout(blob.upload_from_string, payload, **upload_kwargs)
                return
            except PreconditionFailed as exc:
                if attempt + 1 < max_attempts:
                    continue
                raise GcsPreconditionError(
                    f"Conflit de version (HTTP 412) lors de l'écriture de {uri} : {exc}"
                ) from exc
            except GcsStoreError:
                raise
            except GoogleAPIError as exc:
                raise GcsStoreError(
                    f"Erreur Google Cloud Storage lors de l'écriture de {uri} : {exc}"
                ) from exc
            except Exception as exc:
                raise GcsStoreError(f"Impossible d'enregistrer {uri} : {exc}") from exc

        raise GcsPreconditionError(f"Conflit de version persistant sur {uri}.")

    def update_market_data(
        self,
        stock: StockData,
        *,
        updated_at: datetime | None = None,
    ) -> CatalogEntry:
        """Met à jour les données marché via CAS optimiste (if_generation_match) sur GCS."""
        normalized = _validate_catalog_symbol(stock.symbol)
        now_utc = _to_utc(updated_at) if updated_at is not None else datetime.now(UTC)
        object_name = self._object_name(normalized)
        uri = self._uri(object_name)
        max_attempts = 5

        for attempt in range(max_attempts):
            blob = self._get_blob(object_name)
            generation: int | None = None
            existing: CatalogEntry | None = None
            try:
                if hasattr(blob, "reload"):
                    _call_gcs_with_timeout(blob.reload)
                    raw_gen = getattr(blob, "generation", None)
                    if (
                        isinstance(raw_gen, int)
                        and not isinstance(raw_gen, bool)
                        and raw_gen >= 0
                    ):
                        generation = raw_gen
                download_kwargs: dict[str, Any] = {"encoding": "utf-8"}
                if generation is not None:
                    download_kwargs["if_generation_match"] = generation
                raw = _call_gcs_with_timeout(blob.download_as_text, **download_kwargs)
                existing = _deserialize_entry(raw, source=uri, error_cls=GcsStoreError)
            except NotFound:
                generation = 0
                existing = None
            except PreconditionFailed as exc:
                if attempt + 1 < max_attempts:
                    continue
                raise GcsPreconditionError(
                    f"Conflit de version (HTTP 412) lors de la lecture de {uri} : {exc}"
                ) from exc
            except GcsStoreError:
                raise
            except GoogleAPIError as exc:
                raise GcsStoreError(
                    f"Erreur Google Cloud Storage lors de la lecture de {uri} : {exc}"
                ) from exc
            except Exception as exc:
                raise GcsStoreError(f"Impossible de lire {uri} : {exc}") from exc

            entry = merge_catalog_market_data(existing, stock, updated_at=now_utc)
            payload = _serialize_entry(entry, error_cls=GcsStoreError)
            upload_kwargs: dict[str, Any] = {"content_type": "application/json"}
            if generation is not None:
                upload_kwargs["if_generation_match"] = generation
            try:
                _call_gcs_with_timeout(blob.upload_from_string, payload, **upload_kwargs)
                return entry
            except PreconditionFailed as exc:
                if attempt + 1 < max_attempts:
                    continue
                raise GcsPreconditionError(
                    f"Conflit de version (HTTP 412) lors de l'écriture de {uri} : {exc}"
                ) from exc
            except GcsStoreError:
                raise
            except GoogleAPIError as exc:
                raise GcsStoreError(
                    f"Erreur Google Cloud Storage lors de l'écriture de {uri} : {exc}"
                ) from exc
            except Exception as exc:
                raise GcsStoreError(f"Impossible d'enregistrer {uri} : {exc}") from exc

        raise GcsPreconditionError(f"Conflit de version persistant sur {uri}.")

    def update_evaluation(
        self,
        stock: StockData,
        evaluation: StockEvaluation,
        *,
        market_updated_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> CatalogEntry:
        """Met à jour l'évaluation IA via CAS optimiste (if_generation_match) sur GCS."""
        normalized = _validate_catalog_symbol(stock.symbol)
        now_utc = _to_utc(updated_at) if updated_at is not None else datetime.now(UTC)
        candidate_market_ts = (
            _to_utc(market_updated_at) if market_updated_at is not None else now_utc
        )
        object_name = self._object_name(normalized)
        uri = self._uri(object_name)
        max_attempts = 5

        for attempt in range(max_attempts):
            blob = self._get_blob(object_name)
            generation: int | None = None
            existing: CatalogEntry | None = None
            try:
                if hasattr(blob, "reload"):
                    _call_gcs_with_timeout(blob.reload)
                    raw_gen = getattr(blob, "generation", None)
                    if (
                        isinstance(raw_gen, int)
                        and not isinstance(raw_gen, bool)
                        and raw_gen >= 0
                    ):
                        generation = raw_gen
                download_kwargs: dict[str, Any] = {"encoding": "utf-8"}
                if generation is not None:
                    download_kwargs["if_generation_match"] = generation
                raw = _call_gcs_with_timeout(blob.download_as_text, **download_kwargs)
                existing = _deserialize_entry(raw, source=uri, error_cls=GcsStoreError)
            except NotFound:
                generation = 0
                existing = None
            except PreconditionFailed as exc:
                if attempt + 1 < max_attempts:
                    continue
                raise GcsPreconditionError(
                    f"Conflit de version (HTTP 412) lors de la lecture de {uri} : {exc}"
                ) from exc
            except GcsStoreError:
                raise
            except GoogleAPIError as exc:
                raise GcsStoreError(
                    f"Erreur Google Cloud Storage lors de la lecture de {uri} : {exc}"
                ) from exc
            except Exception as exc:
                raise GcsStoreError(f"Impossible de lire {uri} : {exc}") from exc

            entry = merge_catalog_evaluation(
                existing,
                stock,
                evaluation,
                market_updated_at=candidate_market_ts,
                updated_at=now_utc,
            )
            payload = _serialize_entry(entry, error_cls=GcsStoreError)
            upload_kwargs: dict[str, Any] = {"content_type": "application/json"}
            if generation is not None:
                upload_kwargs["if_generation_match"] = generation
            try:
                _call_gcs_with_timeout(blob.upload_from_string, payload, **upload_kwargs)
                return entry
            except PreconditionFailed as exc:
                if attempt + 1 < max_attempts:
                    continue
                raise GcsPreconditionError(
                    f"Conflit de version (HTTP 412) lors de l'écriture de {uri} : {exc}"
                ) from exc
            except GcsStoreError:
                raise
            except GoogleAPIError as exc:
                raise GcsStoreError(
                    f"Erreur Google Cloud Storage lors de l'écriture de {uri} : {exc}"
                ) from exc
            except Exception as exc:
                raise GcsStoreError(f"Impossible d'enregistrer {uri} : {exc}") from exc

        raise GcsPreconditionError(f"Conflit de version persistant sur {uri}.")

    def delete_entry(self, symbol: str) -> None:
        object_name = self._object_name(symbol)
        uri = self._uri(object_name)
        blob = self._get_blob(object_name)
        try:
            _call_gcs_with_timeout(blob.delete)
        except NotFound:
            return
        except GcsStoreError:
            raise
        except GoogleAPIError as exc:
            raise GcsStoreError(
                f"Erreur Google Cloud Storage lors de la suppression de {uri} : {exc}"
            ) from exc
        except Exception as exc:
            raise GcsStoreError(f"Impossible de supprimer {uri} : {exc}") from exc

    def list_symbols(self) -> set[str]:
        list_prefix = f"{self._prefix}/"
        uri_prefix = self._uri(list_prefix)
        client = self._get_client()
        try:
            bucket = self._get_bucket()
            # Privilégie bucket.list_blobs, avec repli sur client.list_blobs pour les doublures minimales.
            if hasattr(bucket, "list_blobs"):
                blobs = bucket.list_blobs(prefix=list_prefix)
            else:
                blobs = client.list_blobs(self._bucket_name, prefix=list_prefix)
            blob_names = [blob.name for blob in blobs if isinstance(getattr(blob, "name", None), str)]
        except GcsStoreError:
            raise
        except GoogleAPIError as exc:
            raise GcsStoreError(
                f"Erreur Google Cloud Storage lors du listage de {uri_prefix} : {exc}"
            ) from exc
        except Exception as exc:
            raise GcsStoreError(f"Impossible de lister {uri_prefix} : {exc}") from exc

        symbols: set[str] = set()
        for name in blob_names:
            if not name.startswith(list_prefix) or not name.endswith(".json"):
                continue
            relative = name[len(list_prefix) :]
            if "/" in relative or relative.startswith("."):
                continue
            raw_symbol = relative[:-5]
            try:
                symbols.add(_validate_catalog_symbol(raw_symbol))
            except ValueError:
                continue
        return symbols


def create_catalog_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    bucket_name: str | None = None,
    prefix: str | None = None,
    directory: Path | None = None,
    client: Any | None = None,
    require_gcs: bool | None = None,
    require_firestore: bool | None = None,
) -> StockCatalogStore:
    """Sélectionne FirestoreCatalogStore par défaut sur Cloud Run ou si un projet GCP est configuré.

    Conserve GcsCatalogStore si PORTFOLIO_GCS_BUCKET est défini sans projet Firestore,
    et JsonCatalogStore en local/tests. Sur Cloud Run (K_SERVICE), interdit tout repli
    silencieux vers JSON local lorsqu'aucun directory explicite n'est fourni.
    """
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
                else os.environ.get(GCS_CATALOG_PREFIX_ENV_VAR, "").strip()
                or DEFAULT_GCS_CATALOG_PREFIX
            )
            return GcsCatalogStore(
                bucket_name=resolved_bucket,
                prefix=resolved_prefix,
                client=client,
            )
        if directory is None:
            raise GcsStoreError(
                f"{GCS_BUCKET_ENV_VAR} est obligatoire lorsque require_gcs=True."
            )
        return JsonCatalogStore(directory=directory)

    if resolved_project or require_firestore is True:
        return FirestoreCatalogStore(
            project_id=resolved_project,
            database=database,
            client=client,
        )

    if resolved_bucket:
        resolved_prefix = (
            prefix.strip()
            if prefix is not None and prefix.strip()
            else os.environ.get(GCS_CATALOG_PREFIX_ENV_VAR, "").strip()
            or DEFAULT_GCS_CATALOG_PREFIX
        )
        return GcsCatalogStore(
            bucket_name=resolved_bucket,
            prefix=resolved_prefix,
            client=client,
        )

    if is_cloud_run and directory is None and require_gcs is not False:
        return FirestoreCatalogStore(
            project_id=None,
            database=database,
            client=client,
        )

    return JsonCatalogStore(directory=directory)
