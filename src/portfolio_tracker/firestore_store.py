"""Stockage Google Cloud Firestore (mode Native) pour profils, catalogue et alertes."""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError

from portfolio_tracker.contracts import (
    MAX_POSITION_SHARES,
    AccountType,
    AlertHistoryEntry,
    AlertSettings,
    AlertStateStore,
    ApiUsageLog,
    ApiUsageStore,
    CatalogEntry,
    EvaluationBaseline,
    MonthlyAiQuotaUsage,
    MonthlyQuotaStore,
    PendingAlert,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PortfolioStore,
    PreferencesConfig,
    QuotaStatus,
    StockAlert,
    StockCatalogStore,
    StockData,
    StockEvaluation,
    merge_catalog_market_data,
    normalize_symbol,
)

FIRESTORE_PROJECT_ENV_VAR = "PORTFOLIO_FIRESTORE_PROJECT"
GOOGLE_CLOUD_PROJECT_ENV_VAR = "GOOGLE_CLOUD_PROJECT"
FIRESTORE_DATABASE_ENV_VAR = "PORTFOLIO_FIRESTORE_DATABASE"
CLOUD_RUN_SERVICE_ENV_VAR = "K_SERVICE"

DEFAULT_PROFILES_COLLECTION = "profiles"
DEFAULT_CATALOG_COLLECTION = "catalog"
DEFAULT_ALERT_STATES_COLLECTION = "alert_states"
DEFAULT_ALERT_INBOX_COLLECTION = "alert_inbox"
DEFAULT_ALERT_INBOX_LIMIT = 20
DEFAULT_API_USAGE_LOGS_COLLECTION = "api_usage_logs"
DEFAULT_API_USAGE_TTL_DAYS = 90
DEFAULT_ADVISORY_STATES_COLLECTION = "advisory_states"
DEFAULT_ADVISORY_STATS_COLLECTION = "advisory_stats"
ADVISORY_LOCK_TTL_SECONDS = 180
DEFAULT_MONTHLY_AI_QUOTA_ENV_VAR = "DEFAULT_MONTHLY_AI_QUOTA"
DEFAULT_MONTHLY_AI_QUOTA = 20
DEFAULT_AI_QUOTA_SUBCOLLECTION = "ai_quota"
DEFAULT_MONTHLY_ADVISORY_QUOTA_ENV_VAR = "DEFAULT_MONTHLY_ADVISORY_QUOTA"
DEFAULT_MONTHLY_ADVISORY_QUOTA = 5
DEFAULT_ADVISORY_QUOTA_SUBCOLLECTION = "advisory_quota"
DEFAULT_FIRESTORE_TIMEOUT_SECONDS = 10.0
FIRESTORE_MAX_BATCH_OPERATIONS = 500

logger = logging.getLogger(__name__)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_KEY]"),
    (
        re.compile(
            r"([?&](?:key|api_key|apikey|token|secret|access_token)=)[^&\s\"'<>]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"((?:api_key|apikey|x-goog-api-key|secret|password|token)\s*[:=]\s*[\"']?)[^\s\"',;}{]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
)

_ZERO_SHARES_EPSILON = 1e-9
_PROFILE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")

try:
    from google.api_core.exceptions import GoogleAPIError
except ImportError:  # pragma: no cover - permet l'import sans google-api-core installé

    class GoogleAPIError(Exception):  # type: ignore[no-redef]
        """Repli minimal lorsque google-api-core n'est pas installé."""


class FirestoreStoreError(Exception):
    """Erreur de lecture, d'écriture, d'authentification ou de validation Firestore."""


class FirestoreConflictError(FirestoreStoreError):
    """Erreur levée en cas de conflit d'unicité ou de concurrence Firestore."""


class FirestoreLimitError(FirestoreStoreError):
    """Erreur levée lorsque le plafond de profils autorisés est atteint."""


class FirestoreNotFoundError(FirestoreStoreError):
    """Erreur levée lorsqu'un document ou une ressource attendue est introuvable."""


def _to_utc(dt: datetime) -> datetime:
    """Normalise un datetime en UTC (les datetimes naïfs sont interprétés comme UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _require_non_empty_name(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} doit être une chaîne de caractères non vide.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} ne peut pas être vide.")
    return cleaned


def _validate_profile_id(profile_id: Any) -> str:
    cleaned = _require_non_empty_name(profile_id, field_name="profile_id")
    if _PROFILE_ID_PATTERN.fullmatch(cleaned) is None or ".." in cleaned:
        raise ValueError(f"profile_id invalide pour Firestore : {profile_id!r}.")
    return cleaned


def _validate_positive_quantity(quantity: Any) -> float:
    if isinstance(quantity, bool) or not isinstance(quantity, (int, float)):
        raise ValueError("La quantité doit être un nombre strictement positif.")
    value = float(quantity)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("La quantité doit être un nombre fini strictement positif.")
    return value


def resolve_firestore_project_id(project_id: str | None = None) -> str | None:
    """Résout le projet GCP Firestore depuis l'argument ou les variables d'environnement."""
    if project_id is not None and project_id.strip():
        return project_id.strip()
    for env_var in (FIRESTORE_PROJECT_ENV_VAR, GOOGLE_CLOUD_PROJECT_ENV_VAR):
        raw = os.environ.get(env_var, "").strip()
        if raw:
            return raw
    return None


def resolve_firestore_database(database: str | None = None) -> str | None:
    """Résout le nom de base Firestore depuis l'argument ou l'environnement."""
    if database is not None and database.strip():
        return database.strip()
    raw = os.environ.get(FIRESTORE_DATABASE_ENV_VAR, "").strip()
    return raw or None


def _build_default_firestore_client(
    *,
    project_id: str | None = None,
    database: str | None = None,
) -> Any:
    """Instancie paresseusement le client Google Cloud Firestore via ADC."""
    try:
        from google.cloud import firestore
    except ImportError as exc:
        raise FirestoreStoreError(
            "Le package 'google-cloud-firestore' est requis pour utiliser Firestore."
        ) from exc

    kwargs: dict[str, Any] = {}
    if project_id:
        kwargs["project"] = project_id
    if database:
        kwargs["database"] = database

    try:
        return firestore.Client(**kwargs)
    except Exception as exc:
        raise FirestoreStoreError(
            f"Impossible d'initialiser le client Google Cloud Firestore : {exc}"
        ) from exc


def _run_transaction(
    client: Any,
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Exécute une fonction dans une transaction Firestore (compatible client réel et mock)."""
    transaction = client.transaction()
    # Sur un vrai client google-cloud-firestore, @firestore.transactional gère _begin/_commit et les retries.
    if hasattr(transaction, "_begin") and hasattr(transaction, "_commit"):
        try:
            from google.cloud import firestore
        except ImportError:  # pragma: no cover
            return fn(transaction, *args, **kwargs)
        transactional_fn = firestore.transactional(fn)
        return transactional_fn(transaction, *args, **kwargs)
    return fn(transaction, *args, **kwargs)


def _call_with_timeout(
    fn: Callable[..., Any],
    *args: Any,
    timeout: float = DEFAULT_FIRESTORE_TIMEOUT_SECONDS,
    **kwargs: Any,
) -> Any:
    """Appelle une méthode Firestore avec timeout explicite (repli si mock sans timeout)."""
    try:
        return fn(*args, timeout=timeout, **kwargs)
    except TypeError as exc:
        if "timeout" not in str(exc):
            raise
        return fn(*args, **kwargs)


def _stream_in_transaction(collection_ref: Any, transaction: Any) -> list[Any]:
    """Lit les documents d'une collection dans une transaction Firestore."""
    try:
        return list(_call_with_timeout(collection_ref.stream, transaction=transaction))
    except TypeError:
        return list(_call_with_timeout(collection_ref.stream))


def _get_doc_in_transaction(doc_ref: Any, transaction: Any) -> Any:
    """Lit un document dans une transaction Firestore."""
    try:
        return _call_with_timeout(doc_ref.get, transaction=transaction)
    except TypeError:
        return _call_with_timeout(doc_ref.get)


def _serialize_profile_doc(profile: PortfolioProfile) -> dict[str, Any]:
    """Sérialise un PortfolioProfile en document Firestore conforme à la spec 17."""
    data = profile.model_dump(mode="json")
    if data.get("email") is not None:
        data["email"] = str(data["email"]).strip().lower()
    return data


def _deserialize_profile_doc(data: Any, *, doc_id: str) -> PortfolioProfile:
    """Valide un document Firestore en PortfolioProfile."""
    if not isinstance(data, Mapping):
        raise FirestoreStoreError(
            f"Document profil invalide dans Firestore ('{doc_id}') : dictionnaire attendu."
        )
    payload = dict(data)
    payload.setdefault("id", doc_id)
    try:
        return PortfolioProfile.model_validate(payload)
    except ValidationError as exc:
        raise FirestoreStoreError(
            f"Profil invalide dans Firestore ('{doc_id}') : {exc}"
        ) from exc


def _default_profile_id_generator(
    name: str,
    email: str,
    existing_ids: set[str],
) -> str:
    """Génère un identifiant de profil unique et sûr pour Firestore."""
    base_source = name.strip() or email.split("@", 1)[0]
    slug = re.sub(r"[^a-z0-9]+", "-", base_source.lower()).strip("-")[:24] or "user"
    if slug not in existing_ids:
        return slug
    for idx in range(2, 1000):
        candidate = f"{slug}-{idx}"
        if candidate not in existing_ids:
            return candidate
    return f"{slug}-{uuid.uuid4().hex[:8]}"


class _BaseFirestoreStore:
    """Socle commun pour les dépôts Firestore (client paresseux thread-safe et accès collection)."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str,
        client: Any | None = None,
    ) -> None:
        self._project_id = resolve_firestore_project_id(project_id)
        self._database = resolve_firestore_database(database)
        self._collection_name = _require_non_empty_name(
            collection_name,
            field_name="collection_name",
        )
        self._client = client
        self._client_lock = threading.Lock()

    @property
    def project_id(self) -> str | None:
        return self._project_id

    @property
    def collection_name(self) -> str:
        return self._collection_name

    def _get_client(self) -> Any:
        if self._client is None:
            # Verrouillage double-check pour éviter plusieurs firestore.Client() lors d'un cold start.
            with self._client_lock:
                if self._client is None:
                    self._client = _build_default_firestore_client(
                        project_id=self._project_id,
                        database=self._database,
                    )
        return self._client

    def _collection(self) -> Any:
        client = self._get_client()
        try:
            return client.collection(self._collection_name)
        except FirestoreStoreError:
            raise
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'accéder à la collection Firestore '{self._collection_name}' : {exc}"
            ) from exc

    def _save_doc_transactional(self, doc_ref: Any, payload: dict[str, Any]) -> None:
        client = self._get_client()
        # Évite une ré-entrance infinie ou un double comptage si un mock injecte une écriture dans transaction().
        if callable(getattr(client, "transaction", None)) and not getattr(
            client, "injected", False
        ):

            def _tx_save(transaction: Any) -> None:
                transaction.set(doc_ref, payload)

            _run_transaction(client, _tx_save)
            return
        _call_with_timeout(doc_ref.set, payload)


class FirestorePortfolioStore(_BaseFirestoreStore, PortfolioStore):
    """Stockage Firestore (collection `profiles`) implémentant `PortfolioStore` et transactions."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = DEFAULT_PROFILES_COLLECTION,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=collection_name,
            client=client,
        )
        self._write_lock = threading.Lock()

    def load_preferences(self) -> tuple[PreferencesConfig, str | int | None]:
        """Charge tous les profils depuis Firestore (version_token toujours None)."""
        collection_ref = self._collection()
        try:
            snapshots = list(_call_with_timeout(collection_ref.stream))
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la lecture des profils : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire les profils Firestore : {exc}"
            ) from exc

        profiles: list[PortfolioProfile] = []
        for snapshot in snapshots:
            if not getattr(snapshot, "exists", True):
                continue
            doc_id = str(getattr(snapshot, "id", ""))
            profiles.append(_deserialize_profile_doc(snapshot.to_dict(), doc_id=doc_id))

        profiles.sort(key=lambda item: item.id)
        try:
            config = PreferencesConfig(profiles=profiles)
        except ValidationError as exc:
            raise FirestoreStoreError(
                f"Configuration multi-profils invalide dans Firestore : {exc}"
            ) from exc
        return config, None

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        """Écrase les profils dans Firestore et supprime les documents devenus obsolètes."""
        # Firestore isole chaque profil par document ; version_token (GCS) est ignoré.
        _ = version_token
        validated_profiles = [
            (_validate_profile_id(profile.id), profile) for profile in config.profiles
        ]
        collection_ref = self._collection()
        client = self._get_client()
        try:
            with self._write_lock:
                existing_ids = {
                    str(getattr(snap, "id", ""))
                    for snap in _call_with_timeout(collection_ref.stream)
                    if getattr(snap, "exists", True)
                }
                target_ids = {pid for pid, _ in validated_profiles}
                stale_ids = sorted(sid for sid in (existing_ids - target_ids) if sid)

                operations: list[tuple[str, Any, dict[str, Any] | None]] = [
                    ("set", collection_ref.document(pid), _serialize_profile_doc(profile))
                    for pid, profile in validated_profiles
                ]
                operations.extend(
                    ("delete", collection_ref.document(stale_id), None)
                    for stale_id in stale_ids
                )
                if not operations:
                    return

                batch_factory = getattr(client, "batch", None)
                if callable(batch_factory):
                    # Découpe par tranches de 500 opérations max (limite Firestore WriteBatch).
                    for start in range(0, len(operations), FIRESTORE_MAX_BATCH_OPERATIONS):
                        chunk = operations[start : start + FIRESTORE_MAX_BATCH_OPERATIONS]
                        batch = batch_factory()
                        for op_kind, doc_ref, payload in chunk:
                            if op_kind == "set":
                                batch.set(doc_ref, payload)
                            else:
                                batch.delete(doc_ref)
                        _call_with_timeout(batch.commit)
                else:
                    for op_kind, doc_ref, payload in operations:
                        if op_kind == "set":
                            _call_with_timeout(doc_ref.set, payload)
                        else:
                            _call_with_timeout(doc_ref.delete)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la sauvegarde des profils : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'enregistrer les profils Firestore : {exc}"
            ) from exc

    def get_profile(self, profile_id: str) -> PortfolioProfile | None:
        """Lit un profil par son identifiant de document, ou None s'il n'existe pas."""
        validated_id = _validate_profile_id(profile_id)
        doc_ref = self._collection().document(validated_id)
        try:
            snapshot = _call_with_timeout(doc_ref.get)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la lecture du profil '{validated_id}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire le profil '{validated_id}' : {exc}"
            ) from exc

        if not getattr(snapshot, "exists", False):
            return None
        return _deserialize_profile_doc(snapshot.to_dict(), doc_id=validated_id)

    def get_profile_by_email(self, email: str) -> PortfolioProfile | None:
        """Recherche un profil par adresse e-mail normalisée en minuscules."""
        normalized_email = _require_non_empty_name(email, field_name="email").lower()
        collection_ref = self._collection()
        where_fn = getattr(collection_ref, "where", None)
        if not callable(where_fn):
            # Repli pour les doublures minimales qui n'implémentent pas .where().
            config, _ = self.load_preferences()
            return next((item for item in config.profiles if item.email == normalized_email), None)

        try:
            query = where_fn("email", "==", normalized_email)
            limit_fn = getattr(query, "limit", None)
            if callable(limit_fn):
                query = limit_fn(1)
            snapshots = list(_call_with_timeout(query.stream))
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la recherche du profil par e-mail : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de rechercher le profil par e-mail dans Firestore : {exc}"
            ) from exc

        for snapshot in snapshots:
            if not getattr(snapshot, "exists", True):
                continue
            doc_id = str(getattr(snapshot, "id", ""))
            return _deserialize_profile_doc(snapshot.to_dict(), doc_id=doc_id)
        return None

    def save_profile(self, profile: PortfolioProfile) -> None:
        """Enregistre ou remplace un document profil dans Firestore via transaction."""
        validated_id = _validate_profile_id(profile.id)
        doc_ref = self._collection().document(validated_id)
        payload = _serialize_profile_doc(profile)
        try:
            self._save_doc_transactional(doc_ref, payload)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de l'écriture du profil '{validated_id}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'enregistrer le profil '{validated_id}' : {exc}"
            ) from exc

    def delete_profile(self, profile_id: str) -> None:
        """Supprime le document profil correspondant dans Firestore."""
        validated_id = _validate_profile_id(profile_id)
        doc_ref = self._collection().document(validated_id)
        try:
            _call_with_timeout(doc_ref.delete)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la suppression du profil '{validated_id}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de supprimer le profil '{validated_id}' : {exc}"
            ) from exc

    def register_profile(
        self,
        *,
        name: str,
        email: str,
        strategy: str,
        max_position_pct: float = 25.0,
        base_currency: str | None = None,
        account_type: AccountType = "CTO_PEA",
        include_etfs: bool = True,
        max_profiles: int = 5,
        id_generator: Callable[[set[str]], str] | None = None,
    ) -> PortfolioProfile:
        """Crée un profil de façon atomique via transaction (unicité email + plafond)."""
        if max_profiles <= 0:
            raise ValueError("max_profiles doit être un entier strictement positif.")
        normalized_email = _require_non_empty_name(email, field_name="email").lower()
        client = self._get_client()
        collection_ref = self._collection()

        def _tx_register(transaction: Any) -> PortfolioProfile:
            snapshots = _stream_in_transaction(collection_ref, transaction)
            existing_profiles: list[PortfolioProfile] = []
            for snapshot in snapshots:
                if not getattr(snapshot, "exists", True):
                    continue
                doc_id = str(getattr(snapshot, "id", ""))
                existing_profiles.append(
                    _deserialize_profile_doc(snapshot.to_dict(), doc_id=doc_id)
                )

            if any(item.email == normalized_email for item in existing_profiles):
                raise FirestoreConflictError(
                    "Un profil existe déjà pour cette adresse e-mail."
                )
            if len(existing_profiles) >= max_profiles:
                raise FirestoreLimitError("Nombre maximal de profils atteint.")

            existing_ids = {item.id for item in existing_profiles}
            raw_new_id = (
                id_generator(existing_ids)
                if id_generator is not None
                else _default_profile_id_generator(name, normalized_email, existing_ids)
            )
            new_id = _validate_profile_id(raw_new_id)
            candidate = PortfolioProfile(
                id=new_id,
                name=name,
                email=normalized_email,
                strategy=strategy,
                max_position_pct=max_position_pct,
                base_currency=base_currency,
                account_type=account_type,
                include_etfs=include_etfs,
                alerts=AlertSettings(),
                snapshot=PortfolioSnapshot(updated_at=datetime.now(UTC)),
            )
            transaction.set(
                collection_ref.document(candidate.id),
                _serialize_profile_doc(candidate),
            )
            return candidate

        try:
            return _run_transaction(client, _tx_register)
        except (FirestoreStoreError, ValueError, ValidationError):
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur transactionnelle Firestore lors de l'inscription : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de créer le profil dans Firestore : {exc}"
            ) from exc

    def mutate_profile(
        self,
        profile_id: str,
        mutate: Callable[[PortfolioProfile], PortfolioProfile],
    ) -> PortfolioProfile:
        """Applique une mutation atomique sur un profil via transaction Firestore."""
        validated_id = _validate_profile_id(profile_id)
        client = self._get_client()
        doc_ref = self._collection().document(validated_id)

        def _tx_mutate(transaction: Any) -> PortfolioProfile:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            if not getattr(snapshot, "exists", False):
                raise FirestoreNotFoundError(
                    f"Profil introuvable pour cette session : '{validated_id}'."
                )
            current = _deserialize_profile_doc(snapshot.to_dict(), doc_id=validated_id)
            updated = mutate(current)
            if updated.id != validated_id:
                raise FirestoreStoreError(
                    "La mutation ne peut pas modifier l'identifiant du profil."
                )
            transaction.set(doc_ref, _serialize_profile_doc(updated))
            return updated

        try:
            return _run_transaction(client, _tx_mutate)
        except (FirestoreStoreError, ValueError, ValidationError):
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur transactionnelle Firestore sur '{validated_id}' : {exc}"
            ) from exc
        except Exception as exc:
            # Laisse remonter les HTTPException FastAPI levées dans les callbacks métier.
            if type(exc).__name__ == "HTTPException":
                raise
            raise FirestoreStoreError(
                f"Impossible de mettre à jour le profil '{validated_id}' : {exc}"
            ) from exc

    def buy(self, profile_id: str, symbol: str, quantity: float) -> PortfolioProfile:
        """Achète une quantité d'un titre dans une transaction Firestore."""
        normalized_symbol = normalize_symbol(symbol, field_name="symbol")
        qty = _validate_positive_quantity(quantity)

        def _apply(current: PortfolioProfile) -> PortfolioProfile:
            new_positions: list[PortfolioPosition] = []
            updated_existing = False
            for pos in current.snapshot.positions:
                if pos.symbol == normalized_symbol:
                    new_shares = pos.shares + qty
                    if new_shares > MAX_POSITION_SHARES:
                        raise ValueError(
                            f"Quantité maximale dépassée pour {normalized_symbol} "
                            f"(plafond : {MAX_POSITION_SHARES})."
                        )
                    new_positions.append(
                        PortfolioPosition(
                            symbol=pos.symbol,
                            shares=new_shares,
                            avg_cost=pos.avg_cost,
                        )
                    )
                    updated_existing = True
                else:
                    new_positions.append(pos)
            if not updated_existing:
                new_positions.append(PortfolioPosition(symbol=normalized_symbol, shares=qty))
            snapshot = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=new_positions,
                cash=current.snapshot.cash,
            )
            return current.model_copy(update={"snapshot": snapshot})

        return self.mutate_profile(profile_id, _apply)

    def sell(self, profile_id: str, symbol: str, quantity: float) -> PortfolioProfile:
        """Vend une quantité d'un titre détenu dans une transaction Firestore."""
        normalized_symbol = normalize_symbol(symbol, field_name="symbol")
        qty = _validate_positive_quantity(quantity)

        def _apply(current: PortfolioProfile) -> PortfolioProfile:
            existing = next(
                (pos for pos in current.snapshot.positions if pos.symbol == normalized_symbol),
                None,
            )
            if existing is None:
                raise ValueError(
                    f"Impossible de vendre {normalized_symbol} : position absente du portefeuille."
                )
            if existing.shares < _ZERO_SHARES_EPSILON:
                raise ValueError(
                    f"Impossible de vendre {normalized_symbol} : aucune action détenue (en watchlist)."
                )
            if qty > existing.shares:
                raise ValueError(
                    f"Quantité insuffisante pour {normalized_symbol} (détenu : {existing.shares:g})."
                )

            remaining = existing.shares - qty
            sold_out = remaining < _ZERO_SHARES_EPSILON
            new_positions: list[PortfolioPosition] = []
            for pos in current.snapshot.positions:
                if pos.symbol == normalized_symbol:
                    new_positions.append(
                        PortfolioPosition(symbol=pos.symbol, shares=0.0, avg_cost=None)
                        if sold_out
                        else PortfolioPosition(
                            symbol=pos.symbol,
                            shares=remaining,
                            avg_cost=pos.avg_cost,
                        )
                    )
                else:
                    new_positions.append(pos)

            snapshot = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=new_positions,
                cash=current.snapshot.cash,
            )
            return current.model_copy(update={"snapshot": snapshot})

        return self.mutate_profile(profile_id, _apply)

    def watch(self, profile_id: str, symbol: str) -> PortfolioProfile:
        """Ajoute un titre à la watchlist dans une transaction Firestore."""
        normalized_symbol = normalize_symbol(symbol, field_name="symbol")

        def _apply(current: PortfolioProfile) -> PortfolioProfile:
            if any(pos.symbol == normalized_symbol for pos in current.snapshot.positions):
                raise FirestoreConflictError(
                    f"{normalized_symbol} est déjà présent dans votre portefeuille ou watchlist."
                )
            added = PortfolioPosition(symbol=normalized_symbol, shares=0.0)
            snapshot = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=[*current.snapshot.positions, added],
                cash=current.snapshot.cash,
            )
            return current.model_copy(update={"snapshot": snapshot})

        return self.mutate_profile(profile_id, _apply)

    def remove(self, profile_id: str, symbol: str) -> PortfolioProfile:
        """Retire un titre de la watchlist dans une transaction Firestore."""
        normalized_symbol = normalize_symbol(symbol, field_name="symbol")

        def _apply(current: PortfolioProfile) -> PortfolioProfile:
            existing = next(
                (pos for pos in current.snapshot.positions if pos.symbol == normalized_symbol),
                None,
            )
            if existing is None:
                raise FirestoreNotFoundError(
                    f"{normalized_symbol} absent du portefeuille et de la watchlist."
                )
            if existing.shares >= _ZERO_SHARES_EPSILON:
                raise ValueError(
                    f"Impossible de retirer {normalized_symbol} : "
                    f"vous détenez encore {existing.shares:g} actions."
                )
            snapshot = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=[
                    pos for pos in current.snapshot.positions if pos.symbol != normalized_symbol
                ],
                cash=current.snapshot.cash,
            )
            return current.model_copy(update={"snapshot": snapshot})

        return self.mutate_profile(profile_id, _apply)


def _serialize_catalog_entry(entry: CatalogEntry, *, symbol: str) -> dict[str, Any]:
    """Sérialise une entrée catalogue en payload Firestore."""
    updated_utc = _to_utc(entry.updated_at)
    return {
        "symbol": symbol,
        "stock": entry.stock.model_dump(mode="json"),
        "evaluation": (
            entry.evaluation.model_dump(mode="json")
            if entry.evaluation is not None
            else None
        ),
        "evaluation_baseline": (
            entry.evaluation_baseline.model_dump(mode="json")
            if entry.evaluation_baseline is not None
            else None
        ),
        "updated_at": updated_utc,
        "market_updated_at": (
            _to_utc(entry.market_updated_at)
            if entry.market_updated_at is not None
            else updated_utc
        ),
        "evaluation_updated_at": (
            _to_utc(entry.evaluation_updated_at)
            if entry.evaluation_updated_at is not None
            else (updated_utc if entry.evaluation is not None else None)
        ),
    }


def _deserialize_catalog_entry(data: Any, *, symbol: str) -> CatalogEntry:
    if not isinstance(data, Mapping):
        raise FirestoreStoreError(
            f"Document catalogue invalide dans Firestore ('{symbol}') : dictionnaire attendu."
        )
    payload = dict(data)
    payload.setdefault("symbol", symbol)
    try:
        return CatalogEntry.model_validate(payload)
    except ValidationError as exc:
        raise FirestoreStoreError(
            f"Entrée de catalogue invalide dans Firestore ('{symbol}') : {exc}"
        ) from exc


def merge_catalog_evaluation(
    existing: CatalogEntry | None,
    stock: StockData,
    evaluation: StockEvaluation,
    *,
    market_updated_at: datetime,
    updated_at: datetime,
) -> CatalogEntry:
    """Met à jour l'évaluation IA en préservant des données marché concurrentes plus récentes."""
    normalized = normalize_symbol(stock.symbol, field_name="symbol")
    normalized_stock = (
        stock if stock.symbol == normalized else stock.model_copy(update={"symbol": normalized})
    )
    candidate_market_ts = _to_utc(market_updated_at)
    eval_updated_ts = _to_utc(updated_at)

    selected_stock = normalized_stock
    selected_market_ts = candidate_market_ts
    if existing is not None:
        existing_market_ts = _to_utc(existing.market_updated_at or existing.updated_at)
        if existing_market_ts > candidate_market_ts:
            selected_stock = existing.stock
            selected_market_ts = existing_market_ts

    return CatalogEntry(
        symbol=normalized,
        stock=selected_stock,
        evaluation=evaluation,
        evaluation_baseline=EvaluationBaseline.from_stock(normalized_stock),
        updated_at=eval_updated_ts,
        market_updated_at=selected_market_ts,
        evaluation_updated_at=eval_updated_ts,
    )


class FirestoreCatalogStore(_BaseFirestoreStore, StockCatalogStore):
    """Stockage Firestore (collection `catalog`) implémentant `StockCatalogStore`."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = DEFAULT_CATALOG_COLLECTION,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=collection_name,
            client=client,
        )

    def get_entry(self, symbol: str) -> CatalogEntry | None:
        """Retourne l'entrée du catalogue pour un symbole normalisé, ou None."""
        normalized = normalize_symbol(symbol, field_name="symbol")
        doc_ref = self._collection().document(normalized)
        try:
            snapshot = _call_with_timeout(doc_ref.get)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la lecture du catalogue '{normalized}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire l'entrée catalogue '{normalized}' : {exc}"
            ) from exc

        if not getattr(snapshot, "exists", False):
            return None
        return _deserialize_catalog_entry(snapshot.to_dict(), symbol=normalized)

    def save_entry(self, entry: CatalogEntry) -> None:
        """Enregistre une entrée du catalogue via transaction Firestore."""
        normalized = normalize_symbol(entry.symbol, field_name="symbol")
        payload = _serialize_catalog_entry(entry, symbol=normalized)
        doc_ref = self._collection().document(normalized)
        try:
            self._save_doc_transactional(doc_ref, payload)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de l'écriture du catalogue '{normalized}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'enregistrer l'entrée catalogue '{normalized}' : {exc}"
            ) from exc

    def update_market_data(
        self,
        stock: StockData,
        *,
        updated_at: datetime | None = None,
    ) -> CatalogEntry:
        """Met à jour les données marché d'un titre dans une transaction Firestore.

        Préserve `evaluation` et `evaluation_updated_at` existants en base pour éviter
        qu'une recherche marché concurrente n'écrase une évaluation IA récente.
        """
        normalized = normalize_symbol(stock.symbol, field_name="symbol")
        now_utc = _to_utc(updated_at) if updated_at is not None else datetime.now(UTC)
        client = self._get_client()
        doc_ref = self._collection().document(normalized)

        def _tx_update(transaction: Any) -> CatalogEntry:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            existing = (
                _deserialize_catalog_entry(snapshot.to_dict(), symbol=normalized)
                if getattr(snapshot, "exists", False)
                else None
            )
            entry = merge_catalog_market_data(existing, stock, updated_at=now_utc)
            transaction.set(doc_ref, _serialize_catalog_entry(entry, symbol=normalized))
            return entry

        try:
            result: CatalogEntry = _run_transaction(client, _tx_update)
            return result
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur transactionnelle Firestore lors de la mise à jour marché '{normalized}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de mettre à jour les données marché '{normalized}' : {exc}"
            ) from exc

    def update_evaluation(
        self,
        stock: StockData,
        evaluation: StockEvaluation,
        *,
        market_updated_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> CatalogEntry:
        """Met à jour l'évaluation IA d'un titre dans une transaction Firestore.

        Préserve `existing.stock` et `existing.market_updated_at` si une donnée marché
        plus récente a été écrite concurremment depuis la lecture préalable.
        """
        normalized = normalize_symbol(stock.symbol, field_name="symbol")
        now_utc = _to_utc(updated_at) if updated_at is not None else datetime.now(UTC)
        candidate_market_ts = (
            _to_utc(market_updated_at) if market_updated_at is not None else now_utc
        )
        client = self._get_client()
        doc_ref = self._collection().document(normalized)

        def _tx_update(transaction: Any) -> CatalogEntry:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            existing = (
                _deserialize_catalog_entry(snapshot.to_dict(), symbol=normalized)
                if getattr(snapshot, "exists", False)
                else None
            )
            entry = merge_catalog_evaluation(
                existing,
                stock,
                evaluation,
                market_updated_at=candidate_market_ts,
                updated_at=now_utc,
            )
            transaction.set(doc_ref, _serialize_catalog_entry(entry, symbol=normalized))
            return entry

        try:
            result: CatalogEntry = _run_transaction(client, _tx_update)
            return result
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur transactionnelle Firestore lors de la mise à jour d'évaluation '{normalized}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de mettre à jour l'évaluation '{normalized}' : {exc}"
            ) from exc

    def delete_entry(self, symbol: str) -> None:
        """Supprime une entrée du catalogue par son symbole."""
        normalized = normalize_symbol(symbol, field_name="symbol")
        doc_ref = self._collection().document(normalized)
        try:
            _call_with_timeout(doc_ref.delete)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la suppression du catalogue '{normalized}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de supprimer l'entrée catalogue '{normalized}' : {exc}"
            ) from exc

    def list_symbols(self) -> set[str]:
        """Retourne l'ensemble des symboles valides présents dans le catalogue."""
        collection_ref = self._collection()
        try:
            snapshots = list(_call_with_timeout(collection_ref.stream))
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors du listage du catalogue : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lister le catalogue Firestore : {exc}"
            ) from exc

        symbols: set[str] = set()
        for snapshot in snapshots:
            if not getattr(snapshot, "exists", True):
                continue
            raw_symbol = str(getattr(snapshot, "id", ""))
            try:
                symbols.add(normalize_symbol(raw_symbol, field_name="symbol"))
            except ValueError:
                continue
        return symbols

    def get_entries(self, symbols: Sequence[str]) -> dict[str, CatalogEntry]:
        """Lit de façon ciblée et groupée les seules entrées du catalogue demandées."""
        normalized_symbols: list[str] = []
        seen: set[str] = set()
        for raw_symbol in symbols:
            normalized = normalize_symbol(raw_symbol, field_name="symbol")
            if normalized not in seen:
                seen.add(normalized)
                normalized_symbols.append(normalized)
        if not normalized_symbols:
            return {}

        collection_ref = self._collection()
        doc_refs = [collection_ref.document(sym) for sym in normalized_symbols]
        client = self._get_client()
        get_all_fn = getattr(client, "get_all", None)
        try:
            if callable(get_all_fn):
                snapshots = list(_call_with_timeout(get_all_fn, doc_refs))
            else:
                snapshots = [_call_with_timeout(ref.get) for ref in doc_refs]
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la lecture groupée du catalogue : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire les entrées ciblées du catalogue Firestore : {exc}"
            ) from exc

        entries: dict[str, CatalogEntry] = {}
        for snapshot in snapshots:
            if not getattr(snapshot, "exists", False):
                continue
            raw_symbol = str(getattr(snapshot, "id", ""))
            entry = _deserialize_catalog_entry(snapshot.to_dict(), symbol=raw_symbol)
            entries[entry.symbol.strip().upper()] = entry
        return entries

    def list_entries(self) -> list[CatalogEntry]:
        """Retourne toutes les entrées du catalogue triées par symbole."""
        collection_ref = self._collection()
        try:
            snapshots = list(_call_with_timeout(collection_ref.stream))
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors du listage des entrées catalogue : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lister les entrées du catalogue Firestore : {exc}"
            ) from exc

        entries: list[CatalogEntry] = []
        for snapshot in snapshots:
            if not getattr(snapshot, "exists", True):
                continue
            raw_symbol = str(getattr(snapshot, "id", ""))
            entries.append(_deserialize_catalog_entry(snapshot.to_dict(), symbol=raw_symbol))
        entries.sort(key=lambda item: item.symbol)
        return entries


DEFAULT_ALERT_STATE_TTL_DAYS = 180


class FirestoreAlertStateStore(_BaseFirestoreStore, AlertStateStore):
    """Historique global Firestore (collection `alert_states`) des alertes déclenchées.

    Les documents ne sont plus indexés par profil : chaque déclenchement est
    enregistré sous son propre identifiant avec son horodatage UTC.
    """

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = DEFAULT_ALERT_STATES_COLLECTION,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=collection_name,
            client=client,
        )

    def record_alerts(
        self,
        alerts: Sequence[StockAlert],
        *,
        now: datetime | None = None,
    ) -> list[AlertHistoryEntry]:
        """Enregistre chaque alerte déclenchée dans `alert_states` sans clé de profil."""
        if not alerts:
            return []
        timestamp = _to_utc(now) if now is not None else datetime.now(UTC)
        recorded: list[AlertHistoryEntry] = []
        col = self._collection()
        for alert in alerts:
            entry = AlertHistoryEntry(
                id=uuid.uuid4().hex,
                symbol=alert.symbol,
                kind=alert.kind,
                title=alert.title,
                detail=alert.detail,
                triggered_at=timestamp,
            )
            payload = {
                "id": entry.id,
                "symbol": entry.symbol,
                "kind": entry.kind,
                "title": entry.title,
                "detail": entry.detail,
                "triggered_at": entry.triggered_at,
                "expire_at": entry.triggered_at + timedelta(days=DEFAULT_ALERT_STATE_TTL_DAYS),
            }
            doc_ref = col.document(entry.id)
            try:
                _call_with_timeout(doc_ref.set, payload)
            except FirestoreStoreError:
                raise
            except GoogleAPIError as exc:
                raise FirestoreStoreError(
                    f"Erreur Firestore lors de l'écriture dans alert_states/{entry.id} : {exc}"
                ) from exc
            except Exception as exc:
                raise FirestoreStoreError(
                    f"Impossible d'enregistrer dans alert_states/{entry.id} : {exc}"
                ) from exc
            recorded.append(entry)
        return recorded

    def list_history(self, *, limit: int = 100) -> list[AlertHistoryEntry]:
        """Retourne l'historique global des alertes déclenchées, du plus récent au plus ancien."""
        if limit <= 0:
            return []
        try:
            query = (
                self._collection()
                .order_by("triggered_at", direction="DESCENDING")
                .limit(limit)
            )
            snapshots = _call_with_timeout(lambda: list(query.stream()))
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la lecture de alert_states : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire alert_states : {exc}"
            ) from exc

        entries: list[AlertHistoryEntry] = []
        for snapshot in snapshots:
            raw = snapshot.to_dict()
            if not isinstance(raw, Mapping):
                continue
            payload = dict(raw)
            payload.setdefault("id", getattr(snapshot, "id", ""))
            raw_ts = payload.get("triggered_at")
            if isinstance(raw_ts, str):
                try:
                    payload["triggered_at"] = _to_utc(datetime.fromisoformat(raw_ts))
                except ValueError:
                    continue
            elif isinstance(raw_ts, datetime):
                payload["triggered_at"] = _to_utc(raw_ts)
            try:
                entries.append(AlertHistoryEntry.model_validate(payload))
            except ValidationError:
                # Ignore les anciens documents par profil qui n'ont pas le schéma d'historique.
                continue

        entries.sort(key=lambda item: item.triggered_at, reverse=True)
        return entries[:limit]

    def _weekly_digest_doc_id(self, profile_id: str) -> str:
        return f"weekly_digest_{_validate_profile_id(profile_id)}"

    def get_weekly_digest_state(self, profile_id: str) -> tuple[int | None, datetime | None]:
        """Retourne ``(last_weekly_score, last_weekly_score_at)`` depuis `alert_states`."""
        doc_ref = self._collection().document(self._weekly_digest_doc_id(profile_id))
        try:
            snapshot = _call_with_timeout(doc_ref.get)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la lecture du digest '{profile_id}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire l'état du digest '{profile_id}' : {exc}"
            ) from exc
        if not getattr(snapshot, "exists", False):
            return None, None
        raw = snapshot.to_dict()
        if not isinstance(raw, Mapping):
            return None, None
        raw_score = raw.get("last_weekly_score")
        score = (
            raw_score
            if isinstance(raw_score, int) and not isinstance(raw_score, bool)
            else None
        )
        raw_at = raw.get("last_weekly_score_at")
        score_at: datetime | None = None
        if isinstance(raw_at, datetime):
            score_at = _to_utc(raw_at)
        elif isinstance(raw_at, str):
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
        """Enregistre le dernier score hebdomadaire dans `alert_states`."""
        timestamp = _to_utc(now) if now is not None else datetime.now(UTC)
        doc_id = self._weekly_digest_doc_id(profile_id)
        doc_ref = self._collection().document(doc_id)
        payload = {
            "profile_id": _validate_profile_id(profile_id),
            "last_weekly_score": score,
            "last_weekly_score_at": timestamp,
        }
        try:
            _call_with_timeout(doc_ref.set, payload)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de l'écriture dans alert_states/{doc_id} : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'enregistrer dans alert_states/{doc_id} : {exc}"
            ) from exc


class AlertInboxStore(Protocol):
    """Contrat de lecture/écriture des alertes non lues d'un profil."""

    def list_unread(self, profile_id: str) -> list[PendingAlert]: ...

    def append_alerts(
        self,
        profile_id: str,
        alerts: Sequence[StockAlert],
        *,
        now: datetime | None = None,
    ) -> list[PendingAlert]: ...

    def ack_alerts(
        self,
        profile_id: str,
        alert_ids: Sequence[str] | None = None,
    ) -> tuple[int, int]: ...


def _validate_alert_inbox_limit(max_alerts: int) -> int:
    if isinstance(max_alerts, bool) or not isinstance(max_alerts, int) or max_alerts <= 0:
        raise ValueError("max_alerts doit être un entier strictement positif.")
    return max_alerts


def _serialize_pending_alert(alert: PendingAlert) -> dict[str, Any]:
    return {
        "id": alert.id,
        "symbol": alert.symbol,
        "kind": alert.kind,
        "title": alert.title,
        "detail": alert.detail,
        "created_at": _to_utc(alert.created_at),
    }


def _parse_alert_inbox_doc(
    data: Any,
    *,
    profile_id: str,
    max_alerts: int,
) -> list[PendingAlert]:
    if data is None:
        return []
    if not isinstance(data, Mapping):
        raise FirestoreStoreError(
            f"Boîte d'alertes invalide dans alert_inbox/{profile_id} : dictionnaire attendu."
        )
    raw_alerts = data.get("alerts")
    if raw_alerts is None:
        return []
    if not isinstance(raw_alerts, list):
        raise FirestoreStoreError(
            f"Boîte d'alertes invalide dans alert_inbox/{profile_id} : liste attendue pour 'alerts'."
        )

    parsed: list[PendingAlert] = []
    for item in raw_alerts:
        if not isinstance(item, Mapping):
            raise FirestoreStoreError(
                f"Entrée d'alerte invalide dans alert_inbox/{profile_id} : dictionnaire attendu."
            )
        normalized_item = dict(item)
        # contracts.PendingAlert définit une valeur par défaut pour created_at :
        # on l'exige ici explicitement pour rejeter les documents Firestore incomplets.
        raw_created_at = normalized_item.get("created_at")
        if isinstance(raw_created_at, datetime):
            normalized_item["created_at"] = _to_utc(raw_created_at)
        elif isinstance(raw_created_at, str):
            try:
                normalized_item["created_at"] = _to_utc(datetime.fromisoformat(raw_created_at))
            except ValueError as exc:
                raise FirestoreStoreError(
                    f"Alerte invalide dans alert_inbox/{profile_id} : "
                    f"created_at ISO invalide ({exc})."
                ) from exc
        else:
            raise FirestoreStoreError(
                f"Alerte invalide dans alert_inbox/{profile_id} : "
                "created_at doit être un horodatage ISO ou datetime."
            )
        try:
            parsed.append(PendingAlert.model_validate(normalized_item))
        except ValidationError as exc:
            raise FirestoreStoreError(
                f"Alerte invalide dans alert_inbox/{profile_id} : {exc}"
            ) from exc

    parsed.sort(key=lambda item: item.created_at, reverse=True)
    return parsed[:max_alerts]


def _build_pending_alerts(
    alerts: Sequence[StockAlert],
    *,
    now: datetime | None,
) -> list[PendingAlert]:
    timestamp = _to_utc(now if now is not None else datetime.now(UTC))
    return [
        PendingAlert(
            id=uuid.uuid4().hex,
            symbol=alert.symbol,
            kind=alert.kind,
            title=alert.title,
            detail=alert.detail,
            created_at=timestamp,
        )
        for alert in alerts
    ]


class FirestoreAlertInboxStore(_BaseFirestoreStore, AlertInboxStore):
    """Stockage Firestore (collection `alert_inbox`) des alertes non lues par profil."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = DEFAULT_ALERT_INBOX_COLLECTION,
        max_alerts: int = DEFAULT_ALERT_INBOX_LIMIT,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=collection_name,
            client=client,
        )
        self._max_alerts = _validate_alert_inbox_limit(max_alerts)

    @property
    def max_alerts(self) -> int:
        return self._max_alerts

    def list_unread(self, profile_id: str) -> list[PendingAlert]:
        """Retourne les alertes non lues d'un profil (les plus récentes en premier)."""
        validated_id = _validate_profile_id(profile_id)
        doc_ref = self._collection().document(validated_id)
        try:
            snapshot = _call_with_timeout(doc_ref.get)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la lecture de alert_inbox/{validated_id} : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire alert_inbox/{validated_id} : {exc}"
            ) from exc

        if not getattr(snapshot, "exists", False):
            return []
        return _parse_alert_inbox_doc(
            snapshot.to_dict(),
            profile_id=validated_id,
            max_alerts=self._max_alerts,
        )

    def append_alerts(
        self,
        profile_id: str,
        alerts: Sequence[StockAlert],
        *,
        now: datetime | None = None,
    ) -> list[PendingAlert]:
        """Ajoute des alertes non lues en conservant au plus `max_alerts` entrées récentes."""
        validated_id = _validate_profile_id(profile_id)
        if not alerts:
            return []

        new_items = _build_pending_alerts(alerts, now=now)
        client = self._get_client()
        doc_ref = self._collection().document(validated_id)

        def _tx_append(transaction: Any) -> list[PendingAlert]:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            existing = (
                _parse_alert_inbox_doc(
                    snapshot.to_dict(),
                    profile_id=validated_id,
                    max_alerts=self._max_alerts,
                )
                if getattr(snapshot, "exists", False)
                else []
            )
            combined = new_items + existing
            combined.sort(key=lambda item: item.created_at, reverse=True)
            bounded = combined[: self._max_alerts]
            transaction.set(
                doc_ref,
                {"alerts": [_serialize_pending_alert(item) for item in bounded]},
            )
            return new_items

        try:
            return _run_transaction(client, _tx_append)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de l'écriture de alert_inbox/{validated_id} : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'enregistrer alert_inbox/{validated_id} : {exc}"
            ) from exc

    def ack_alerts(
        self,
        profile_id: str,
        alert_ids: Sequence[str] | None = None,
    ) -> tuple[int, int]:
        """Acquitte tout ou partie des alertes d'un profil ; retourne `(acked, remaining)`."""
        validated_id = _validate_profile_id(profile_id)
        target_ids: set[str] | None = None
        if alert_ids is not None:
            target_ids = {str(aid).strip() for aid in alert_ids if str(aid).strip()}

        client = self._get_client()
        doc_ref = self._collection().document(validated_id)

        def _tx_ack(transaction: Any) -> tuple[int, int]:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            if not getattr(snapshot, "exists", False):
                return 0, 0
            existing = _parse_alert_inbox_doc(
                snapshot.to_dict(),
                profile_id=validated_id,
                max_alerts=self._max_alerts,
            )
            if not existing:
                return 0, 0
            if target_ids is None:
                acked = len(existing)
                remaining: list[PendingAlert] = []
            else:
                if not target_ids:
                    return 0, len(existing)
                remaining = [item for item in existing if item.id not in target_ids]
                acked = len(existing) - len(remaining)
            if acked > 0:
                transaction.set(
                    doc_ref,
                    {"alerts": [_serialize_pending_alert(item) for item in remaining]},
                )
            return acked, len(remaining)

        try:
            return _run_transaction(client, _tx_ack)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de l'acquittement de alert_inbox/{validated_id} : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'acquitter alert_inbox/{validated_id} : {exc}"
            ) from exc


class InMemoryAlertInboxStore(AlertInboxStore):
    """Stockage mémoire thread-safe des alertes non lues par profil (local et tests)."""

    def __init__(self, *, max_alerts: int = DEFAULT_ALERT_INBOX_LIMIT) -> None:
        self._max_alerts = _validate_alert_inbox_limit(max_alerts)
        self._lock = threading.Lock()
        self._items: dict[str, list[PendingAlert]] = {}

    @property
    def max_alerts(self) -> int:
        return self._max_alerts

    def list_unread(self, profile_id: str) -> list[PendingAlert]:
        validated_id = _validate_profile_id(profile_id)
        with self._lock:
            return list(self._items.get(validated_id, []))

    def append_alerts(
        self,
        profile_id: str,
        alerts: Sequence[StockAlert],
        *,
        now: datetime | None = None,
    ) -> list[PendingAlert]:
        validated_id = _validate_profile_id(profile_id)
        if not alerts:
            return []
        new_items = _build_pending_alerts(alerts, now=now)
        with self._lock:
            existing = list(self._items.get(validated_id, []))
            combined = new_items + existing
            combined.sort(key=lambda item: item.created_at, reverse=True)
            self._items[validated_id] = combined[: self._max_alerts]
        return new_items

    def ack_alerts(
        self,
        profile_id: str,
        alert_ids: Sequence[str] | None = None,
    ) -> tuple[int, int]:
        validated_id = _validate_profile_id(profile_id)
        target_ids: set[str] | None = None
        if alert_ids is not None:
            target_ids = {str(aid).strip() for aid in alert_ids if str(aid).strip()}

        with self._lock:
            existing = list(self._items.get(validated_id, []))
            if not existing:
                return 0, 0
            if target_ids is None:
                self._items[validated_id] = []
                return len(existing), 0
            if not target_ids:
                return 0, len(existing)
            remaining = [item for item in existing if item.id not in target_ids]
            acked = len(existing) - len(remaining)
            if acked > 0:
                self._items[validated_id] = remaining
            return acked, len(remaining)


def create_alert_inbox_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    collection_name: str = DEFAULT_ALERT_INBOX_COLLECTION,
    max_alerts: int = DEFAULT_ALERT_INBOX_LIMIT,
    client: Any | None = None,
    require_firestore: bool | None = None,
) -> AlertInboxStore:
    """Sélectionne FirestoreAlertInboxStore sur Cloud Run / GCP configuré, sinon InMemoryAlertInboxStore."""
    resolved_project = resolve_firestore_project_id(project_id)
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())
    if resolved_project or is_cloud_run or require_firestore is True:
        return FirestoreAlertInboxStore(
            project_id=resolved_project,
            database=database,
            collection_name=collection_name,
            max_alerts=max_alerts,
            client=client,
        )
    return InMemoryAlertInboxStore(max_alerts=max_alerts)


def sanitize_usage_error_message(
    message: str | None,
    *,
    max_length: int = 500,
) -> str | None:
    """Nettoie un message d'erreur pour ne jamais persister de clé API ni de secret."""
    if message is None:
        return None
    cleaned = message.strip()
    if not cleaned:
        return None
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    if len(cleaned) > max_length:
        return f"{cleaned[: max_length - 3]}..."
    return cleaned


class FirestoreApiUsageStore(_BaseFirestoreStore, ApiUsageStore):
    """Stockage Firestore (collection `api_usage_logs`) en écriture best-effort."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = DEFAULT_API_USAGE_LOGS_COLLECTION,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=collection_name,
            client=client,
        )

    def record_call(self, log: ApiUsageLog) -> None:
        """Enregistre un appel API externe dans Firestore sans jamais faire échouer l'appelant."""
        try:
            payload: dict[str, Any] = {
                "timestamp": _to_utc(log.timestamp),
                "provider": log.provider,
                "operation": log.operation,
                "actor_type": log.actor_type,
                "actor_id": log.actor_id,
                "symbols": list(log.symbols),
                "status": log.status,
                "error_type": log.error_type,
                "error_message": sanitize_usage_error_message(log.error_message),
                "duration_ms": log.duration_ms,
                "expire_at": _to_utc(log.expire_at),
            }
            doc_ref = self._collection().document()
            _call_with_timeout(doc_ref.set, payload)
        except Exception as exc:
            logger.warning(
                "Échec best-effort de télémétrie API dans %s (%s) : %s",
                self._collection_name,
                type(exc).__name__,
                sanitize_usage_error_message(str(exc)),
            )


class InMemoryApiUsageStore(ApiUsageStore):
    """Stockage mémoire thread-safe des logs d'usage API (local et tests)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._logs: list[ApiUsageLog] = []

    @property
    def logs(self) -> list[ApiUsageLog]:
        with self._lock:
            return list(self._logs)

    def clear(self) -> None:
        with self._lock:
            self._logs.clear()

    def record_call(self, log: ApiUsageLog) -> None:
        sanitized = (
            log.model_copy(
                update={"error_message": sanitize_usage_error_message(log.error_message)}
            )
            if log.error_message is not None
            else log
        )
        with self._lock:
            self._logs.append(sanitized)


def create_api_usage_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    collection_name: str = DEFAULT_API_USAGE_LOGS_COLLECTION,
    client: Any | None = None,
    require_firestore: bool | None = None,
) -> ApiUsageStore:
    """Sélectionne FirestoreApiUsageStore sur Cloud Run / GCP configuré, sinon InMemoryApiUsageStore."""
    resolved_project = resolve_firestore_project_id(project_id)
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())
    if resolved_project or is_cloud_run or require_firestore is True:
        return FirestoreApiUsageStore(
            project_id=resolved_project,
            database=database,
            collection_name=collection_name,
            client=client,
        )
    return InMemoryApiUsageStore()


AdvisoryKind = Literal["suggest", "advise"]


class AdvisoryState(BaseModel):
    """État persisté (sans versionning) des dernières analyses IA et verrous par profil."""

    model_config = ConfigDict(frozen=True)

    suggestions: dict[str, Any] | None = None
    suggestions_updated_at: datetime | None = None
    suggest_in_progress_since: datetime | None = None
    suggest_lock_token: str | None = None
    advice: dict[str, Any] | None = None
    advice_updated_at: datetime | None = None
    advise_in_progress_since: datetime | None = None
    advise_lock_token: str | None = None


def _advisory_field_names(kind: AdvisoryKind) -> tuple[str, str, str]:
    if kind == "suggest":
        return ("suggestions", "suggestions_updated_at", "suggest_in_progress_since")
    if kind == "advise":
        return ("advice", "advice_updated_at", "advise_in_progress_since")
    raise ValueError(f"Type d'analyse invalide : {kind!r}.")


def _advisory_lock_token_field(kind: AdvisoryKind) -> str:
    if kind == "suggest":
        return "suggest_lock_token"
    if kind == "advise":
        return "advise_lock_token"
    raise ValueError(f"Type d'analyse invalide : {kind!r}.")


def is_advisory_lock_active(
    started_at: datetime | None,
    *,
    now: datetime | None = None,
    ttl_seconds: int = ADVISORY_LOCK_TTL_SECONDS,
) -> bool:
    """Retourne True si un verrou « en cours » est présent et n'a pas expiré."""
    if started_at is None:
        return False
    ref_now = _to_utc(now if now is not None else datetime.now(UTC))
    started_utc = _to_utc(started_at)
    return (ref_now - started_utc).total_seconds() < ttl_seconds


def _parse_optional_timestamp(raw_ts: Any) -> datetime | None:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, datetime):
        return _to_utc(raw_ts)
    if isinstance(raw_ts, str):
        cleaned = raw_ts.strip()
        if not cleaned:
            return None
        try:
            return _to_utc(datetime.fromisoformat(cleaned.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _deserialize_advisory_state(data: Any) -> AdvisoryState:
    if not isinstance(data, Mapping):
        return AdvisoryState()
    raw_suggestions = data.get("suggestions")
    raw_advice = data.get("advice")
    raw_suggest_token = data.get("suggest_lock_token")
    raw_advise_token = data.get("advise_lock_token")
    return AdvisoryState(
        suggestions=dict(raw_suggestions) if isinstance(raw_suggestions, Mapping) else None,
        suggestions_updated_at=_parse_optional_timestamp(data.get("suggestions_updated_at")),
        suggest_in_progress_since=_parse_optional_timestamp(data.get("suggest_in_progress_since")),
        suggest_lock_token=raw_suggest_token if isinstance(raw_suggest_token, str) else None,
        advice=dict(raw_advice) if isinstance(raw_advice, Mapping) else None,
        advice_updated_at=_parse_optional_timestamp(data.get("advice_updated_at")),
        advise_in_progress_since=_parse_optional_timestamp(data.get("advise_in_progress_since")),
        advise_lock_token=raw_advise_token if isinstance(raw_advise_token, str) else None,
    )


class AdvisoryStateStore(Protocol):
    """Contrat de stockage des derniers résultats suggest/advise et de leur verrou en cours."""

    def get_state(self, profile_id: str) -> AdvisoryState:
        """Retourne l'état courant des analyses IA pour un profil."""
        ...

    def try_acquire_lock(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        *,
        now: datetime | None = None,
        ttl_seconds: int = ADVISORY_LOCK_TTL_SECONDS,
        lock_token: str | None = None,
    ) -> bool:
        """Acquiert atomiquement le verrou d'exécution si aucun autre appel actif n'est en cours."""
        ...

    def save_result(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        payload: dict[str, Any],
        *,
        now: datetime | None = None,
        lock_token: str | None = None,
    ) -> AdvisoryState:
        """Écrase le dernier résultat pour `kind` et libère le verrou correspondant."""
        ...

    def release_lock(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        *,
        lock_token: str | None = None,
    ) -> None:
        """Libère le verrou `in_progress` pour `kind` (best-effort en cas d'échec)."""
        ...


class FirestoreAdvisoryStateStore(_BaseFirestoreStore, AdvisoryStateStore):
    """Stockage Firestore (collection `advisory_states`), 1 document écrasé par profil."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = DEFAULT_ADVISORY_STATES_COLLECTION,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=collection_name,
            client=client,
        )

    def get_state(self, profile_id: str) -> AdvisoryState:
        validated_id = _validate_profile_id(profile_id)
        doc_ref = self._collection().document(validated_id)
        try:
            snapshot = _call_with_timeout(doc_ref.get)
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Impossible de lire l'état des analyses pour '{validated_id}' : {exc}"
            ) from exc
        if not getattr(snapshot, "exists", False):
            return AdvisoryState()
        return _deserialize_advisory_state(snapshot.to_dict())

    def try_acquire_lock(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        *,
        now: datetime | None = None,
        ttl_seconds: int = ADVISORY_LOCK_TTL_SECONDS,
        lock_token: str | None = None,
    ) -> bool:
        validated_id = _validate_profile_id(profile_id)
        _, _, lock_field = _advisory_field_names(kind)
        token_field = _advisory_lock_token_field(kind)
        ref_now = _to_utc(now if now is not None else datetime.now(UTC))
        doc_ref = self._collection().document(validated_id)

        def _op(transaction: Any) -> bool:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            if getattr(snapshot, "exists", False):
                state = _deserialize_advisory_state(snapshot.to_dict())
                existing_lock = getattr(state, lock_field)
                if is_advisory_lock_active(existing_lock, now=ref_now, ttl_seconds=ttl_seconds):
                    return False
            transaction.set(
                doc_ref,
                {lock_field: ref_now, token_field: lock_token},
                merge=True,
            )
            return True

        try:
            return bool(_run_transaction(self._get_client(), _op))
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Impossible d'acquérir le verrou {kind} pour '{validated_id}' : {exc}"
            ) from exc

    def save_result(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        payload: dict[str, Any],
        *,
        now: datetime | None = None,
        lock_token: str | None = None,
    ) -> AdvisoryState:
        validated_id = _validate_profile_id(profile_id)
        result_field, updated_field, lock_field = _advisory_field_names(kind)
        token_field = _advisory_lock_token_field(kind)
        ref_now = _to_utc(now if now is not None else datetime.now(UTC))
        doc_ref = self._collection().document(validated_id)
        update_data: dict[str, Any] = {
            result_field: dict(payload),
            updated_field: ref_now,
            lock_field: None,
            token_field: None,
        }

        def _op(transaction: Any) -> AdvisoryState:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            current_state = (
                _deserialize_advisory_state(snapshot.to_dict())
                if getattr(snapshot, "exists", False)
                else AdvisoryState()
            )
            # Évite qu'une exécution lente (verrou expiré puis repris) n'écrase un état plus récent.
            if lock_token is not None and getattr(current_state, token_field) != lock_token:
                return current_state
            transaction.set(doc_ref, update_data, merge=True)
            return current_state.model_copy(update=update_data)

        try:
            result_state: AdvisoryState = _run_transaction(self._get_client(), _op)
            return result_state
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Impossible de sauvegarder le résultat {kind} pour '{validated_id}' : {exc}"
            ) from exc

    def release_lock(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        *,
        lock_token: str | None = None,
    ) -> None:
        validated_id = _validate_profile_id(profile_id)
        _, _, lock_field = _advisory_field_names(kind)
        token_field = _advisory_lock_token_field(kind)
        doc_ref = self._collection().document(validated_id)
        try:
            if lock_token is None:
                _call_with_timeout(
                    doc_ref.set,
                    {lock_field: None, token_field: None},
                    merge=True,
                )
                return

            def _op(transaction: Any) -> None:
                snapshot = _get_doc_in_transaction(doc_ref, transaction)
                if not getattr(snapshot, "exists", False):
                    return
                current_state = _deserialize_advisory_state(snapshot.to_dict())
                if getattr(current_state, token_field) != lock_token:
                    return
                transaction.set(
                    doc_ref,
                    {lock_field: None, token_field: None},
                    merge=True,
                )

            _run_transaction(self._get_client(), _op)
        except Exception as exc:
            logger.warning(
                "Échec best-effort de libération du verrou %s pour '%s' : %s",
                kind,
                validated_id,
                sanitize_usage_error_message(str(exc)),
            )


class InMemoryAdvisoryStateStore(AdvisoryStateStore):
    """Stockage mémoire thread-safe des états d'analyse IA (local et tests)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, AdvisoryState] = {}

    def get_state(self, profile_id: str) -> AdvisoryState:
        validated_id = _validate_profile_id(profile_id)
        with self._lock:
            return self._states.get(validated_id, AdvisoryState())

    def try_acquire_lock(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        *,
        now: datetime | None = None,
        ttl_seconds: int = ADVISORY_LOCK_TTL_SECONDS,
        lock_token: str | None = None,
    ) -> bool:
        validated_id = _validate_profile_id(profile_id)
        _, _, lock_field = _advisory_field_names(kind)
        token_field = _advisory_lock_token_field(kind)
        ref_now = _to_utc(now if now is not None else datetime.now(UTC))
        with self._lock:
            current = self._states.get(validated_id, AdvisoryState())
            existing_lock = getattr(current, lock_field)
            if is_advisory_lock_active(existing_lock, now=ref_now, ttl_seconds=ttl_seconds):
                return False
            self._states[validated_id] = current.model_copy(
                update={lock_field: ref_now, token_field: lock_token}
            )
            return True

    def save_result(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        payload: dict[str, Any],
        *,
        now: datetime | None = None,
        lock_token: str | None = None,
    ) -> AdvisoryState:
        validated_id = _validate_profile_id(profile_id)
        result_field, updated_field, lock_field = _advisory_field_names(kind)
        token_field = _advisory_lock_token_field(kind)
        ref_now = _to_utc(now if now is not None else datetime.now(UTC))
        with self._lock:
            current = self._states.get(validated_id, AdvisoryState())
            if lock_token is not None and getattr(current, token_field) != lock_token:
                return current
            updated = current.model_copy(
                update={
                    result_field: dict(payload),
                    updated_field: ref_now,
                    lock_field: None,
                    token_field: None,
                }
            )
            self._states[validated_id] = updated
            return updated

    def release_lock(
        self,
        profile_id: str,
        kind: AdvisoryKind,
        *,
        lock_token: str | None = None,
    ) -> None:
        validated_id = _validate_profile_id(profile_id)
        _, _, lock_field = _advisory_field_names(kind)
        token_field = _advisory_lock_token_field(kind)
        with self._lock:
            current = self._states.get(validated_id)
            if current is None:
                return
            if lock_token is not None and getattr(current, token_field) != lock_token:
                return
            self._states[validated_id] = current.model_copy(
                update={lock_field: None, token_field: None}
            )


def create_portfolio_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    json_path: Path | None = None,
    client: Any | None = None,
    require_firestore: bool | None = None,
) -> PortfolioStore:
    """Sélectionne FirestorePortfolioStore par défaut sur Cloud Run / GCP configuré, sinon JsonPortfolioStore."""
    from portfolio_tracker.json_store import JsonPortfolioStore

    resolved_project = resolve_firestore_project_id(project_id)
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())

    if resolved_project or require_firestore is True:
        return FirestorePortfolioStore(
            project_id=resolved_project,
            database=database,
            client=client,
        )

    if is_cloud_run and json_path is None:
        return FirestorePortfolioStore(
            project_id=None,
            database=database,
            client=client,
        )

    return JsonPortfolioStore(path=json_path)


def create_advisory_state_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    collection_name: str = DEFAULT_ADVISORY_STATES_COLLECTION,
    client: Any | None = None,
    require_firestore: bool | None = None,
) -> AdvisoryStateStore:
    """Sélectionne FirestoreAdvisoryStateStore sur Cloud Run / GCP configuré, sinon InMemoryAdvisoryStateStore."""
    resolved_project = resolve_firestore_project_id(project_id)
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())
    if resolved_project or is_cloud_run or require_firestore is True:
        return FirestoreAdvisoryStateStore(
            project_id=resolved_project,
            database=database,
            collection_name=collection_name,
            client=client,
        )
    return InMemoryAdvisoryStateStore()


_MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _validate_month(month: Any) -> str:
    if not isinstance(month, str):
        raise ValueError("month doit être une chaîne au format YYYY-MM.")
    cleaned = month.strip()
    if _MONTH_PATTERN.fullmatch(cleaned) is None:
        raise ValueError(f"month invalide : '{cleaned}' (format attendu : YYYY-MM).")
    return cleaned


def _validate_quota_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError(f"La limite de quota doit être un entier >= 0 (reçu : {limit!r}).")
    return limit


def resolve_default_monthly_ai_quota(value: int | None = None) -> int:
    """Résout le quota mensuel par défaut depuis l'argument, l'env ou la constante."""
    if value is not None:
        return _validate_quota_limit(value)
    raw = os.environ.get(DEFAULT_MONTHLY_AI_QUOTA_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_MONTHLY_AI_QUOTA
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{DEFAULT_MONTHLY_AI_QUOTA_ENV_VAR} doit être un entier >= 0 (reçu : {raw!r})."
        ) from exc
    if parsed < 0:
        raise ValueError(
            f"{DEFAULT_MONTHLY_AI_QUOTA_ENV_VAR} doit être un entier >= 0 (reçu : {raw!r})."
        )
    return parsed


def resolve_default_monthly_advisory_quota(value: int | None = None) -> int:
    """Résout le quota mensuel partagé (suggest, advise, import OCR) depuis l'argument, l'env ou la constante."""
    if value is not None:
        return _validate_quota_limit(value)
    raw = os.environ.get(DEFAULT_MONTHLY_ADVISORY_QUOTA_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_MONTHLY_ADVISORY_QUOTA
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{DEFAULT_MONTHLY_ADVISORY_QUOTA_ENV_VAR} doit être un entier >= 0 (reçu : {raw!r})."
        ) from exc
    if parsed < 0:
        raise ValueError(
            f"{DEFAULT_MONTHLY_ADVISORY_QUOTA_ENV_VAR} doit être un entier >= 0 (reçu : {raw!r})."
        )
    return parsed


def current_month_utc(now: datetime | None = None) -> str:
    """Retourne le mois calendaire courant en UTC au format YYYY-MM."""
    ref_now = _to_utc(now if now is not None else datetime.now(UTC))
    return f"{ref_now.year:04d}-{ref_now.month:02d}"


def next_month_reset_utc(now: datetime | None = None) -> datetime:
    """Retourne le 1er du mois suivant à 00:00 UTC."""
    ref_now = _to_utc(now if now is not None else datetime.now(UTC))
    if ref_now.month == 12:
        return datetime(ref_now.year + 1, 1, 1, 0, 0, tzinfo=UTC)
    return datetime(ref_now.year, ref_now.month + 1, 1, 0, 0, tzinfo=UTC)


def build_quota_status(
    usage: MonthlyAiQuotaUsage | None,
    *,
    limit: int,
    now: datetime | None = None,
) -> QuotaStatus:
    """Construit la vue QuotaStatus exposée par l'API à partir de l'usage courant."""
    validated_limit = _validate_quota_limit(limit)
    ref_now = _to_utc(now if now is not None else datetime.now(UTC))
    month = usage.month if usage is not None else current_month_utc(ref_now)
    symbols = list(usage.symbols) if usage is not None else []
    used = len(symbols)
    return QuotaStatus(
        month=month,
        limit=validated_limit,
        used=used,
        remaining=max(0, validated_limit - used),
        reset_at=next_month_reset_utc(ref_now),
        symbols=symbols,
    )


def _normalize_ordered_symbols(symbols: Sequence[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in symbols:
        sym = normalize_symbol(raw, field_name="symbol")
        if sym not in seen:
            seen.add(sym)
            ordered.append(sym)
    return ordered


def _deserialize_quota_usage(
    data: Any,
    *,
    profile_id: str,
    month: str,
) -> MonthlyAiQuotaUsage | None:
    if not isinstance(data, Mapping):
        raise FirestoreStoreError(
            f"Document quota invalide dans Firestore ('{profile_id}/{month}') : dictionnaire attendu."
        )
    raw_updated_at = data.get("updated_at")
    updated_at = _parse_optional_timestamp(raw_updated_at) or datetime.now(UTC)
    payload = {
        "month": month,
        "symbols": data.get("symbols", []),
        "updated_at": updated_at,
    }
    try:
        return MonthlyAiQuotaUsage.model_validate(payload)
    except ValidationError as exc:
        raise FirestoreStoreError(
            f"Quota mensuel invalide dans Firestore ('{profile_id}/{month}') : {exc}"
        ) from exc


class InMemoryMonthlyQuotaStore(MonthlyQuotaStore):
    """Stockage mémoire thread-safe du quota mensuel d'analyses IA (local et tests)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._usages: dict[tuple[str, str], MonthlyAiQuotaUsage] = {}

    def get_usage(self, profile_id: str, month: str) -> MonthlyAiQuotaUsage | None:
        validated_id = _validate_profile_id(profile_id)
        validated_month = _validate_month(month)
        with self._lock:
            return self._usages.get((validated_id, validated_month))

    def try_claim_symbol_with_status(
        self,
        profile_id: str,
        month: str,
        symbol: str,
        *,
        limit: int,
        now: datetime,
    ) -> tuple[MonthlyAiQuotaUsage, bool]:
        """Tente d'attribuer un symbole de façon atomique et indique s'il a été nouvellement ajouté."""
        validated_id = _validate_profile_id(profile_id)
        validated_month = _validate_month(month)
        validated_limit = _validate_quota_limit(limit)
        now_utc = _to_utc(now)
        normalized_sym = normalize_symbol(symbol, field_name="symbol")

        with self._lock:
            key = (validated_id, validated_month)
            existing = self._usages.get(key)
            claimed: set[str] = set(existing.symbols) if existing is not None else set()
            if normalized_sym in claimed:
                assert existing is not None
                return existing, False
            if len(claimed) >= validated_limit:
                return (
                    existing
                    if existing is not None
                    else MonthlyAiQuotaUsage(
                        month=validated_month,
                        symbols=[],
                        updated_at=now_utc,
                    ),
                    False,
                )
            claimed.add(normalized_sym)
            updated = MonthlyAiQuotaUsage(
                month=validated_month,
                symbols=sorted(claimed),
                updated_at=now_utc,
            )
            self._usages[key] = updated
            return updated, True

    def try_claim_symbols(
        self,
        profile_id: str,
        month: str,
        symbols: Sequence[str],
        *,
        limit: int,
        now: datetime,
    ) -> MonthlyAiQuotaUsage:
        validated_id = _validate_profile_id(profile_id)
        validated_month = _validate_month(month)
        validated_limit = _validate_quota_limit(limit)
        now_utc = _to_utc(now)
        candidates = _normalize_ordered_symbols(symbols)

        with self._lock:
            key = (validated_id, validated_month)
            existing = self._usages.get(key)
            claimed: set[str] = set(existing.symbols) if existing is not None else set()
            changed = False
            for sym in candidates:
                if sym in claimed:
                    continue
                if len(claimed) >= validated_limit:
                    break
                claimed.add(sym)
                changed = True
            if existing is not None and not changed:
                return existing
            updated = MonthlyAiQuotaUsage(
                month=validated_month,
                symbols=sorted(claimed),
                updated_at=now_utc,
            )
            self._usages[key] = updated
            return updated

    def release_symbol(
        self,
        profile_id: str,
        month: str,
        symbol: str,
        *,
        now: datetime,
    ) -> MonthlyAiQuotaUsage | None:
        validated_id = _validate_profile_id(profile_id)
        validated_month = _validate_month(month)
        normalized_sym = normalize_symbol(symbol, field_name="symbol")
        now_utc = _to_utc(now)

        with self._lock:
            key = (validated_id, validated_month)
            existing = self._usages.get(key)
            if existing is None:
                return None
            if normalized_sym not in existing.symbols:
                return existing
            updated = MonthlyAiQuotaUsage(
                month=validated_month,
                symbols=[sym for sym in existing.symbols if sym != normalized_sym],
                updated_at=now_utc,
            )
            self._usages[key] = updated
            return updated

    def get_quota_status(
        self,
        profile_id: str,
        *,
        limit: int,
        now: datetime,
    ) -> QuotaStatus:
        month = current_month_utc(now)
        usage = self.get_usage(profile_id, month)
        return build_quota_status(usage, limit=limit, now=now)


class FirestoreMonthlyQuotaStore(_BaseFirestoreStore, MonthlyQuotaStore):
    """Stockage Firestore transactionnel (`profiles/{profile_id}/ai_quota/{YYYY-MM}`)."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = DEFAULT_PROFILES_COLLECTION,
        subcollection_name: str = DEFAULT_AI_QUOTA_SUBCOLLECTION,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=collection_name,
            client=client,
        )
        self._subcollection_name = _require_non_empty_name(
            subcollection_name,
            field_name="subcollection_name",
        )

    def _doc_ref(self, profile_id: str, month: str) -> Any:
        return (
            self._collection()
            .document(profile_id)
            .collection(self._subcollection_name)
            .document(month)
        )

    def get_usage(self, profile_id: str, month: str) -> MonthlyAiQuotaUsage | None:
        validated_id = _validate_profile_id(profile_id)
        validated_month = _validate_month(month)
        doc_ref = self._doc_ref(validated_id, validated_month)
        try:
            snapshot = _call_with_timeout(doc_ref.get)
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la lecture du quota '{validated_id}/{validated_month}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire le quota '{validated_id}/{validated_month}' : {exc}"
            ) from exc
        if not getattr(snapshot, "exists", False):
            return None
        return _deserialize_quota_usage(
            snapshot.to_dict(),
            profile_id=validated_id,
            month=validated_month,
        )

    def try_claim_symbol_with_status(
        self,
        profile_id: str,
        month: str,
        symbol: str,
        *,
        limit: int,
        now: datetime,
    ) -> tuple[MonthlyAiQuotaUsage, bool]:
        """Tente d'attribuer un symbole en transaction et indique s'il a été nouvellement ajouté."""
        validated_id = _validate_profile_id(profile_id)
        validated_month = _validate_month(month)
        validated_limit = _validate_quota_limit(limit)
        now_utc = _to_utc(now)
        normalized_sym = normalize_symbol(symbol, field_name="symbol")
        doc_ref = self._doc_ref(validated_id, validated_month)

        def _tx_claim(transaction: Any) -> tuple[MonthlyAiQuotaUsage, bool]:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            existing = (
                _deserialize_quota_usage(
                    snapshot.to_dict(),
                    profile_id=validated_id,
                    month=validated_month,
                )
                if getattr(snapshot, "exists", False)
                else None
            )
            claimed: set[str] = set(existing.symbols) if existing is not None else set()
            if normalized_sym in claimed:
                assert existing is not None
                return existing, False
            if len(claimed) >= validated_limit:
                return (
                    existing
                    if existing is not None
                    else MonthlyAiQuotaUsage(
                        month=validated_month,
                        symbols=[],
                        updated_at=now_utc,
                    ),
                    False,
                )
            claimed.add(normalized_sym)
            updated = MonthlyAiQuotaUsage(
                month=validated_month,
                symbols=sorted(claimed),
                updated_at=now_utc,
            )
            transaction.set(
                doc_ref,
                {
                    "month": updated.month,
                    "symbols": updated.symbols,
                    "updated_at": updated.updated_at,
                },
            )
            return updated, True

        try:
            result: tuple[MonthlyAiQuotaUsage, bool] = _run_transaction(
                self._get_client(),
                _tx_claim,
            )
            return result
        except FirestoreStoreError:
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur Firestore lors de la mise à jour du quota '{validated_id}/{validated_month}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de mettre à jour le quota '{validated_id}/{validated_month}' : {exc}"
            ) from exc

    def try_claim_symbols(
        self,
        profile_id: str,
        month: str,
        symbols: Sequence[str],
        *,
        limit: int,
        now: datetime,
    ) -> MonthlyAiQuotaUsage:
        validated_id = _validate_profile_id(profile_id)
        validated_month = _validate_month(month)
        validated_limit = _validate_quota_limit(limit)
        now_utc = _to_utc(now)
        candidates = _normalize_ordered_symbols(symbols)
        doc_ref = self._doc_ref(validated_id, validated_month)

        def _tx_claim(transaction: Any) -> MonthlyAiQuotaUsage:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            existing = (
                _deserialize_quota_usage(
                    snapshot.to_dict(),
                    profile_id=validated_id,
                    month=validated_month,
                )
                if getattr(snapshot, "exists", False)
                else None
            )
            claimed: set[str] = set(existing.symbols) if existing is not None else set()
            changed = False
            for sym in candidates:
                if sym in claimed:
                    continue
                if len(claimed) >= validated_limit:
                    break
                claimed.add(sym)
                changed = True
            if existing is not None and not changed:
                return existing
            updated = MonthlyAiQuotaUsage(
                month=validated_month,
                symbols=sorted(claimed),
                updated_at=now_utc,
            )
            transaction.set(
                doc_ref,
                {
                    "month": updated.month,
                    "symbols": updated.symbols,
                    "updated_at": updated.updated_at,
                },
            )
            return updated

        try:
            return _run_transaction(self._get_client(), _tx_claim)
        except (FirestoreStoreError, ValueError, ValidationError):
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur transactionnelle Firestore sur le quota '{validated_id}/{validated_month}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'attribuer le quota '{validated_id}/{validated_month}' : {exc}"
            ) from exc

    def release_symbol(
        self,
        profile_id: str,
        month: str,
        symbol: str,
        *,
        now: datetime,
    ) -> MonthlyAiQuotaUsage | None:
        validated_id = _validate_profile_id(profile_id)
        validated_month = _validate_month(month)
        normalized_sym = normalize_symbol(symbol, field_name="symbol")
        now_utc = _to_utc(now)
        doc_ref = self._doc_ref(validated_id, validated_month)

        def _tx_release(transaction: Any) -> MonthlyAiQuotaUsage | None:
            snapshot = _get_doc_in_transaction(doc_ref, transaction)
            if not getattr(snapshot, "exists", False):
                return None
            existing = _deserialize_quota_usage(
                snapshot.to_dict(),
                profile_id=validated_id,
                month=validated_month,
            )
            if existing is None or normalized_sym not in existing.symbols:
                return existing
            updated = MonthlyAiQuotaUsage(
                month=validated_month,
                symbols=[sym for sym in existing.symbols if sym != normalized_sym],
                updated_at=now_utc,
            )
            transaction.set(
                doc_ref,
                {
                    "month": updated.month,
                    "symbols": updated.symbols,
                    "updated_at": updated.updated_at,
                },
            )
            return updated

        try:
            return _run_transaction(self._get_client(), _tx_release)
        except (FirestoreStoreError, ValueError, ValidationError):
            raise
        except GoogleAPIError as exc:
            raise FirestoreStoreError(
                f"Erreur transactionnelle Firestore lors de la libération du quota '{validated_id}/{validated_month}' : {exc}"
            ) from exc
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de libérer le symbole '{normalized_sym}' du quota '{validated_id}/{validated_month}' : {exc}"
            ) from exc

    def get_quota_status(
        self,
        profile_id: str,
        *,
        limit: int,
        now: datetime,
    ) -> QuotaStatus:
        month = current_month_utc(now)
        usage = self.get_usage(profile_id, month)
        return build_quota_status(usage, limit=limit, now=now)


def create_monthly_quota_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    collection_name: str = DEFAULT_PROFILES_COLLECTION,
    subcollection_name: str = DEFAULT_AI_QUOTA_SUBCOLLECTION,
    client: Any | None = None,
    require_firestore: bool | None = None,
) -> MonthlyQuotaStore:
    """Sélectionne FirestoreMonthlyQuotaStore sur Cloud Run / GCP configuré, sinon InMemoryMonthlyQuotaStore."""
    resolved_project = resolve_firestore_project_id(project_id)
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())
    if resolved_project or is_cloud_run or require_firestore is True:
        return FirestoreMonthlyQuotaStore(
            project_id=resolved_project,
            database=database,
            collection_name=collection_name,
            subcollection_name=subcollection_name,
            client=client,
        )
    return InMemoryMonthlyQuotaStore()


AdvisoryStatsKind = Literal["suggest", "advise", "import_ocr"]


class AdvisoryStatsStore(Protocol):
    """Compteurs globaux anonymisés (sans `profile_id`) des appels `suggest`, `advise` et `import_ocr`."""

    def increment(self, kind: AdvisoryStatsKind, *, now: datetime | None = None) -> None: ...

    def get_stats(self) -> dict[AdvisoryStatsKind, dict[str, Any]]: ...


class FirestoreAdvisoryStatsStore(_BaseFirestoreStore, AdvisoryStatsStore):
    """Stockage Firestore (collection `advisory_stats`) avec les documents `suggest`, `advise` et `import_ocr`."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = DEFAULT_ADVISORY_STATS_COLLECTION,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=collection_name,
            client=client,
        )

    def increment(self, kind: AdvisoryStatsKind, *, now: datetime | None = None) -> None:
        timestamp = _to_utc(now) if now is not None else datetime.now(UTC)
        try:
            try:
                from google.cloud import firestore

                increment_val: Any = firestore.Increment(1)
            except ImportError:
                increment_val = 1
            self._collection().document(kind).set(
                {
                    "kind": kind,
                    "count": increment_val,
                    "last_triggered_at": timestamp,
                },
                merge=True,
            )
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'incrémenter advisory_stats/{kind} : {exc}"
            ) from exc

    def get_stats(self) -> dict[AdvisoryStatsKind, dict[str, Any]]:
        result: dict[AdvisoryStatsKind, dict[str, Any]] = {}
        try:
            for doc in self._collection().stream():
                raw = doc.to_dict()
                if not isinstance(raw, Mapping):
                    continue
                if doc.id in ("suggest", "advise", "import_ocr"):
                    result[doc.id] = {
                        "kind": doc.id,
                        "count": int(raw.get("count", 0) or 0),
                        "last_triggered_at": raw.get("last_triggered_at"),
                    }
            return result
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire advisory_stats : {exc}"
            ) from exc


class InMemoryAdvisoryStatsStore(AdvisoryStatsStore):
    """Compteurs mémoire des appels `suggest`, `advise` et `import_ocr` (tests et usage local)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[AdvisoryStatsKind, dict[str, Any]] = {}

    def increment(self, kind: AdvisoryStatsKind, *, now: datetime | None = None) -> None:
        timestamp = _to_utc(now) if now is not None else datetime.now(UTC)
        with self._lock:
            current = self._counts.get(kind)
            prev_count = int(current["count"]) if current is not None else 0
            self._counts[kind] = {
                "kind": kind,
                "count": prev_count + 1,
                "last_triggered_at": timestamp,
            }

    def get_stats(self) -> dict[AdvisoryStatsKind, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._counts.items()}


def create_advisory_stats_store(
    *,
    project_id: str | None = None,
    database: str | None = None,
    collection_name: str = DEFAULT_ADVISORY_STATS_COLLECTION,
    client: Any | None = None,
    require_firestore: bool | None = None,
) -> AdvisoryStatsStore:
    """Sélectionne FirestoreAdvisoryStatsStore sur Cloud Run / GCP configuré, sinon InMemoryAdvisoryStatsStore."""
    resolved_project = resolve_firestore_project_id(project_id)
    is_cloud_run = bool(os.environ.get(CLOUD_RUN_SERVICE_ENV_VAR, "").strip())
    if resolved_project or is_cloud_run or require_firestore is True:
        return FirestoreAdvisoryStatsStore(
            project_id=resolved_project,
            database=database,
            collection_name=collection_name,
            client=client,
        )
    return InMemoryAdvisoryStatsStore()
