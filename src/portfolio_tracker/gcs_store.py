import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from portfolio_tracker.contracts import PortfolioStore, PreferencesConfig
from portfolio_tracker.firestore_store import (
    FirestorePortfolioStore,
    resolve_firestore_project_id,
)
from portfolio_tracker.json_store import JsonPortfolioStore

GCS_BUCKET_ENV_VAR = "PORTFOLIO_GCS_BUCKET"
GCS_OBJECT_ENV_VAR = "PORTFOLIO_GCS_OBJECT"
CLOUD_RUN_SERVICE_ENV_VAR = "K_SERVICE"
DEFAULT_GCS_OBJECT_NAME = "preferences.json"
DEFAULT_GCS_TIMEOUT_SECONDS = 15.0

try:
    from google.api_core.exceptions import (
        GoogleAPIError,
        NotFound,
        PreconditionFailed,
    )
except ImportError:  # pragma: no cover - permet l'import sans google-cloud-storage installé

    class GoogleAPIError(Exception):  # type: ignore[no-redef]
        """Repli minimal lorsque google-api-core n'est pas installé."""

    class NotFound(GoogleAPIError):  # type: ignore[no-redef]
        """Repli minimal pour HTTP 404 NotFound."""

    class PreconditionFailed(GoogleAPIError):  # type: ignore[no-redef]
        """Repli minimal pour HTTP 412 PreconditionFailed."""


class GcsStoreError(Exception):
    """Erreur de lecture, d'écriture, d'authentification ou de validation du stockage GCS."""


class GcsPreconditionError(GcsStoreError):
    """Erreur levée lors d'un conflit de concurrence optimiste GCS (HTTP 412)."""


def _call_gcs_with_timeout(
    fn: Callable[..., Any],
    *args: Any,
    timeout: float = DEFAULT_GCS_TIMEOUT_SECONDS,
    **kwargs: Any,
) -> Any:
    """Appelle une méthode GCS avec timeout explicite (repli si mock sans timeout)."""
    try:
        return fn(*args, timeout=timeout, **kwargs)
    except TypeError as exc:
        if "timeout" not in str(exc):
            raise
        return fn(*args, **kwargs)


def _reject_non_finite_json_constant(value: str) -> Any:
    """Rejette NaN/Infinity dans preferences.json."""
    raise ValueError(f"Constante JSON non finie refusée : {value}")


def _require_non_empty_name(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} doit être une chaîne de caractères non vide.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} ne peut pas être vide.")
    return cleaned


def _parse_generation_match(version_token: str | int | None) -> int:
    """Valide et convertit version_token en génération GCS entière >= 0."""
    if version_token is None:
        raise ValueError(
            "version_token est requis pour garantir la précondition optimiste GCS "
            "(utilisez 0 pour une création initiale)."
        )
    # En Python, bool hérite de int : True/False ne doivent pas être acceptés comme générations.
    if isinstance(version_token, bool):
        raise ValueError("version_token doit être un entier >= 0, pas un booléen.")
    if isinstance(version_token, int):
        generation = version_token
    elif isinstance(version_token, str):
        cleaned = version_token.strip()
        if not cleaned or not (cleaned.isascii() and cleaned.isdigit()):
            raise ValueError(
                f"version_token invalide : {version_token!r} (entier >= 0 attendu)."
            )
        generation = int(cleaned)
    else:
        raise ValueError(
            f"version_token invalide : type {type(version_token).__name__} non supporté."
        )

    if generation < 0:
        raise ValueError(
            f"version_token doit être supérieur ou égal à 0 (reçu : {generation})."
        )
    return generation


def _parse_blob_generation(raw_generation: Any, *, uri: str) -> int:
    """Vérifie que la génération retournée par GCS est un entier >= 0 valide."""
    if raw_generation is None or isinstance(raw_generation, bool):
        raise GcsStoreError(
            f"Métadonnée 'generation' absente ou invalide pour {uri} : {raw_generation!r}"
        )
    try:
        generation = int(raw_generation)
    except (TypeError, ValueError) as exc:
        raise GcsStoreError(
            f"Métadonnée 'generation' invalide pour {uri} : {raw_generation!r}"
        ) from exc
    if generation < 0:
        raise GcsStoreError(
            f"Métadonnée 'generation' négative pour {uri} : {generation}"
        )
    return generation


def _build_default_storage_client() -> Any:
    """Instancie paresseusement le client Google Cloud Storage via ADC."""
    try:
        from google.cloud import storage
    except ImportError as exc:
        raise GcsStoreError(
            "Le package 'google-cloud-storage' est requis pour utiliser GcsPortfolioStore."
        ) from exc

    try:
        return storage.Client()
    except Exception as exc:
        raise GcsStoreError(
            f"Impossible d'initialiser le client Google Cloud Storage : {exc}"
        ) from exc


class GcsPortfolioStore(PortfolioStore):
    """Stockage Google Cloud Storage avec verrouillage optimiste par génération."""

    def __init__(
        self,
        bucket_name: str,
        object_name: str = DEFAULT_GCS_OBJECT_NAME,
        client: Any | None = None,
    ) -> None:
        self._bucket_name = _require_non_empty_name(bucket_name, field_name="bucket_name")
        self._object_name = _require_non_empty_name(object_name, field_name="object_name")
        self._client = client
        self._client_lock = threading.Lock()

    @property
    def bucket_name(self) -> str:
        return self._bucket_name

    @property
    def object_name(self) -> str:
        return self._object_name

    @property
    def _uri(self) -> str:
        return f"gs://{self._bucket_name}/{self._object_name}"

    def _get_client(self) -> Any:
        if self._client is None:
            # Verrouillage double-check pour éviter plusieurs storage.Client() lors d'un démarrage à froid concurrent.
            with self._client_lock:
                if self._client is None:
                    self._client = _build_default_storage_client()
        return self._client

    def _get_blob(self) -> Any:
        client = self._get_client()
        try:
            bucket = client.bucket(self._bucket_name)
            return bucket.blob(self._object_name)
        except GcsStoreError:
            raise
        except Exception as exc:
            raise GcsStoreError(
                f"Impossible d'accéder à l'objet GCS {self._uri} : {exc}"
            ) from exc

    def load_preferences(self) -> tuple[PreferencesConfig, int]:
        blob = self._get_blob()
        try:
            # reload() récupère les métadonnées (notamment blob.generation) avant le téléchargement.
            _call_gcs_with_timeout(blob.reload)
            generation = _parse_blob_generation(blob.generation, uri=self._uri)
            raw = _call_gcs_with_timeout(
                blob.download_as_text,
                encoding="utf-8",
                if_generation_match=generation,
            )
        except NotFound:
            return PreferencesConfig(profiles=[]), 0
        except PreconditionFailed as exc:
            raise GcsPreconditionError(
                f"Conflit de lecture (HTTP 412) sur {self._uri} : "
                "l'objet a été modifié pendant son téléchargement."
            ) from exc
        except GcsStoreError:
            raise
        except GoogleAPIError as exc:
            raise GcsStoreError(
                f"Erreur Google Cloud Storage lors de la lecture de {self._uri} : {exc}"
            ) from exc
        except Exception as exc:
            raise GcsStoreError(
                f"Impossible de lire {self._uri} : {exc}"
            ) from exc

        try:
            payload = json.loads(raw, parse_constant=_reject_non_finite_json_constant)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise GcsStoreError(
                f"Contenu JSON invalide dans {self._uri} : {exc}"
            ) from exc

        try:
            config = PreferencesConfig.model_validate(payload)
        except ValidationError as exc:
            raise GcsStoreError(
                f"Configuration invalide dans {self._uri} : {exc}"
            ) from exc

        return config, generation

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        generation_match = _parse_generation_match(version_token)
        try:
            payload = (
                json.dumps(
                    config.model_dump(mode="json"),
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            )
        except (TypeError, ValueError) as exc:
            raise GcsStoreError(
                f"Impossible de sérialiser la configuration en JSON : {exc}"
            ) from exc

        blob = self._get_blob()
        try:
            _call_gcs_with_timeout(
                blob.upload_from_string,
                payload,
                content_type="application/json",
                if_generation_match=generation_match,
            )
        except PreconditionFailed as exc:
            raise GcsPreconditionError(
                f"Conflit de version (HTTP 412) lors de l'écriture de {self._uri} "
                f"avec if_generation_match={generation_match} : "
                "l'objet a été modifié par une autre opération."
            ) from exc
        except GcsStoreError:
            raise
        except GoogleAPIError as exc:
            raise GcsStoreError(
                f"Erreur Google Cloud Storage lors de l'écriture de {self._uri} : {exc}"
            ) from exc
        except Exception as exc:
            raise GcsStoreError(
                f"Impossible d'enregistrer {self._uri} : {exc}"
            ) from exc


def create_portfolio_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    bucket_name: str | None = None,
    object_name: str | None = None,
    json_path: Path | None = None,
    client: Any | None = None,
    require_gcs: bool | None = None,
    require_firestore: bool | None = None,
) -> PortfolioStore:
    """Sélectionne FirestorePortfolioStore par défaut sur Cloud Run ou si un projet GCP est configuré.

    Conserve le support de GcsPortfolioStore (pour migration/rétrocompatibilité) si
    PORTFOLIO_GCS_BUCKET est défini sans projet Firestore, et JsonPortfolioStore en local/tests.
    Sur Cloud Run (détecté via K_SERVICE), interdit tout repli silencieux vers JSON local
    lorsqu'aucun json_path explicite n'est fourni.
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
            resolved_object = (
                object_name.strip()
                if object_name is not None and object_name.strip()
                else os.environ.get(GCS_OBJECT_ENV_VAR, "").strip() or DEFAULT_GCS_OBJECT_NAME
            )
            return GcsPortfolioStore(
                bucket_name=resolved_bucket,
                object_name=resolved_object,
                client=client,
            )
        if json_path is None:
            raise GcsStoreError(
                f"{GCS_BUCKET_ENV_VAR} est obligatoire lorsque require_gcs=True."
            )
        return JsonPortfolioStore(path=json_path)

    if resolved_project or require_firestore is True:
        return FirestorePortfolioStore(
            project_id=resolved_project,
            database=database,
            client=client,
        )

    if resolved_bucket:
        resolved_object = (
            object_name.strip()
            if object_name is not None and object_name.strip()
            else os.environ.get(GCS_OBJECT_ENV_VAR, "").strip() or DEFAULT_GCS_OBJECT_NAME
        )
        return GcsPortfolioStore(
            bucket_name=resolved_bucket,
            object_name=resolved_object,
            client=client,
        )

    if is_cloud_run and json_path is None and require_gcs is not False:
        return FirestorePortfolioStore(
            project_id=None,
            database=database,
            client=client,
        )

    return JsonPortfolioStore(path=json_path)
