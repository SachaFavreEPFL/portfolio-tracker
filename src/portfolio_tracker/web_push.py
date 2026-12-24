"""Support des notifications Web Push (VAPID) : configuration, stockage et envoi best-effort."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from portfolio_tracker._http import sanitize_error_message
from portfolio_tracker.contracts import (
    PushSubscriptionRecord,
    PushSubscriptionStore,
)
from portfolio_tracker.firestore_store import (
    DEFAULT_PROFILES_COLLECTION,
    FirestoreStoreError,
    _BaseFirestoreStore,
    _call_with_timeout,
    _get_doc_in_transaction,
    _run_transaction,
    _stream_in_transaction,
    _to_utc,
)

logger = logging.getLogger(__name__)

VAPID_PUBLIC_KEY_ENV_VAR = "VAPID_PUBLIC_KEY"
VAPID_PRIVATE_KEY_ENV_VAR = "VAPID_PRIVATE_KEY"
VAPID_SUBJECT_ENV_VAR = "VAPID_SUBJECT"

DEFAULT_PUSH_SUBSCRIPTIONS_SUBCOLLECTION = "push_subscriptions"
MAX_PUSH_ENDPOINT_LENGTH = 2048
MAX_PUSH_SUBSCRIPTIONS_PER_PROFILE = 10
DEFAULT_PUSH_TTL_SECONDS = 86_400
DEFAULT_PUSH_REQUEST_TIMEOUT_SECONDS = 10

_ALLOWED_PUSH_EXACT_HOSTS = frozenset(
    {
        "fcm.googleapis.com",
        "android.googleapis.com",
        "updates.push.services.mozilla.com",
    }
)
_ALLOWED_PUSH_HOST_SUFFIXES = (
    ".push.services.mozilla.com",
    ".push.apple.com",
    ".notify.windows.com",
    ".wns.windows.com",
)


@dataclass(frozen=True)
class WebPushConfig:
    """Configuration VAPID active pour l'envoi de notifications Web Push."""

    public_key: str
    private_key: str
    subject: str


def build_subscription_id(endpoint: str) -> str:
    """Calcule un identifiant stable et idempotent (SHA-256 tronqué) pour un endpoint push."""
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:24]


def _is_allowed_push_hostname(hostname: str) -> bool:
    if hostname in _ALLOWED_PUSH_EXACT_HOSTS:
        return True
    return any(hostname.endswith(suffix) for suffix in _ALLOWED_PUSH_HOST_SUFFIXES)


def validate_push_endpoint(endpoint: str) -> str:
    """Valide qu'un endpoint Web Push cible un service Push HTTPS autorisé et de taille bornée."""
    cleaned = endpoint.strip()
    if not cleaned:
        raise ValueError("L'endpoint Web Push ne peut pas être vide.")
    if len(cleaned) > MAX_PUSH_ENDPOINT_LENGTH:
        raise ValueError(
            f"L'endpoint Web Push dépasse la longueur maximale ({MAX_PUSH_ENDPOINT_LENGTH})."
        )
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("L'endpoint Web Push ne doit pas contenir d'espaces.")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("L'endpoint Web Push doit utiliser le protocole HTTPS.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("L'endpoint Web Push ne doit pas contenir d'identifiants.")
    hostname = parsed.hostname.strip().lower().rstrip(".")
    if (
        hostname in {"localhost", "localhost.localdomain"}
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
        or hostname.endswith(".localhost")
    ):
        raise ValueError("L'endpoint Web Push ne peut pas cibler un hôte local ou interne.")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None
    if ip is not None:
        if not ip.is_global:
            raise ValueError("L'endpoint Web Push ne peut pas cibler une adresse IP non publique.")
        raise ValueError("L'endpoint Web Push doit cibler un fournisseur Web Push autorisé.")
    if not _is_allowed_push_hostname(hostname):
        raise ValueError("L'endpoint Web Push doit cibler un fournisseur Web Push autorisé.")
    return cleaned


def resolve_web_push_config(
    *,
    env: Mapping[str, str] | None = None,
) -> WebPushConfig | None:
    """Résout la configuration VAPID depuis l'environnement ; retourne None si incomplète."""
    source = os.environ if env is None else env
    public_key = source.get(VAPID_PUBLIC_KEY_ENV_VAR, "").strip()
    private_key = source.get(VAPID_PRIVATE_KEY_ENV_VAR, "").strip()
    subject = source.get(VAPID_SUBJECT_ENV_VAR, "").strip()
    if not (public_key and private_key and subject):
        return None
    return WebPushConfig(
        public_key=public_key,
        private_key=private_key,
        subject=subject,
    )


class InMemoryPushSubscriptionStore(PushSubscriptionStore):
    """Stockage mémoire des abonnements Web Push (tests et exécution locale)."""

    def __init__(self, *, max_per_profile: int = MAX_PUSH_SUBSCRIPTIONS_PER_PROFILE) -> None:
        self._max_per_profile = max_per_profile
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, PushSubscriptionRecord]] = {}

    def list_for_profile(self, profile_id: str) -> list[PushSubscriptionRecord]:
        with self._lock:
            records = list(self._items.get(profile_id, {}).values())
        return sorted(records, key=lambda rec: rec.updated_at, reverse=True)

    def upsert(
        self,
        profile_id: str,
        record: PushSubscriptionRecord,
    ) -> PushSubscriptionRecord:
        with self._lock:
            bucket = self._items.setdefault(profile_id, {})
            existing = bucket.get(record.id)
            if existing is not None:
                merged = record.model_copy(update={"created_at": existing.created_at})
                bucket[record.id] = merged
                return merged
            bucket[record.id] = record
            if len(bucket) > self._max_per_profile:
                oldest = sorted(bucket.values(), key=lambda rec: rec.updated_at)[
                    : len(bucket) - self._max_per_profile
                ]
                for stale in oldest:
                    bucket.pop(stale.id, None)
            return record

    def delete(self, profile_id: str, subscription_id: str) -> bool:
        with self._lock:
            bucket = self._items.get(profile_id)
            if not bucket or subscription_id not in bucket:
                return False
            bucket.pop(subscription_id, None)
            return True

    def delete_by_endpoint(self, profile_id: str, endpoint: str) -> bool:
        return self.delete(profile_id, build_subscription_id(endpoint.strip()))


class FirestorePushSubscriptionStore(_BaseFirestoreStore, PushSubscriptionStore):
    """Stockage Firestore des abonnements Web Push (`profiles/{id}/push_subscriptions`)."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        profiles_collection: str = DEFAULT_PROFILES_COLLECTION,
        subcollection_name: str = DEFAULT_PUSH_SUBSCRIPTIONS_SUBCOLLECTION,
        max_per_profile: int = MAX_PUSH_SUBSCRIPTIONS_PER_PROFILE,
        client: Any | None = None,
    ) -> None:
        super().__init__(
            project_id=project_id,
            database=database,
            collection_name=profiles_collection,
            client=client,
        )
        self._subcollection_name = subcollection_name
        self._max_per_profile = max_per_profile

    def _subcollection(self, profile_id: str) -> Any:
        return (
            self._get_client()
            .collection(self._collection_name)
            .document(profile_id)
            .collection(self._subcollection_name)
        )

    def list_for_profile(self, profile_id: str) -> list[PushSubscriptionRecord]:
        try:
            docs = _call_with_timeout(self._subcollection(profile_id).stream)
            records: list[PushSubscriptionRecord] = []
            for doc in docs:
                raw = doc.to_dict()
                if not isinstance(raw, Mapping):
                    continue
                payload = dict(raw)
                payload.setdefault("id", doc.id)
                try:
                    records.append(PushSubscriptionRecord.model_validate(payload))
                except ValidationError:
                    continue
            return sorted(records, key=lambda rec: rec.updated_at, reverse=True)
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de lire les abonnements push pour '{profile_id}' : {exc}"
            ) from exc

    def upsert(
        self,
        profile_id: str,
        record: PushSubscriptionRecord,
    ) -> PushSubscriptionRecord:
        try:
            client = self._get_client()
            col = self._subcollection(profile_id)
            doc_ref = col.document(record.id)

            def _txn(transaction: Any) -> PushSubscriptionRecord:
                snapshot = _get_doc_in_transaction(doc_ref, transaction)
                created_at = _to_utc(record.created_at)
                if getattr(snapshot, "exists", False):
                    existing_data = snapshot.to_dict() or {}
                    raw_created = existing_data.get("created_at")
                    if isinstance(raw_created, datetime):
                        created_at = _to_utc(raw_created)
                updated_at = _to_utc(record.updated_at)
                stored = record.model_copy(
                    update={"created_at": created_at, "updated_at": updated_at}
                )

                # Lit la sous-collection dans la transaction avant toute écriture (exigence Firestore).
                existing_records: list[PushSubscriptionRecord] = []
                for doc in _stream_in_transaction(col, transaction):
                    if doc.id == stored.id:
                        continue
                    raw = doc.to_dict()
                    if not isinstance(raw, Mapping):
                        continue
                    payload = dict(raw)
                    payload.setdefault("id", doc.id)
                    try:
                        existing_records.append(PushSubscriptionRecord.model_validate(payload))
                    except ValidationError:
                        continue

                transaction.set(
                    doc_ref,
                    {
                        "id": stored.id,
                        "endpoint": stored.endpoint,
                        "keys": stored.keys.model_dump(mode="json"),
                        "created_at": stored.created_at,
                        "updated_at": stored.updated_at,
                    },
                )
                # Plafonne le nombre d'appareils conservés par profil de manière atomique.
                all_records = sorted(
                    [*existing_records, stored],
                    key=lambda rec: rec.updated_at,
                    reverse=True,
                )
                if len(all_records) > self._max_per_profile:
                    for stale in all_records[self._max_per_profile :]:
                        transaction.delete(col.document(stale.id))
                return stored

            return _run_transaction(client, _txn)  # type: ignore[no-any-return]
        except FirestoreStoreError:
            raise
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible d'enregistrer l'abonnement push pour '{profile_id}' : {exc}"
            ) from exc

    def delete(self, profile_id: str, subscription_id: str) -> bool:
        try:
            doc_ref = self._subcollection(profile_id).document(subscription_id)
            snapshot = _call_with_timeout(doc_ref.get)
            if not getattr(snapshot, "exists", False):
                return False
            _call_with_timeout(doc_ref.delete)
            return True
        except Exception as exc:
            raise FirestoreStoreError(
                f"Impossible de supprimer l'abonnement push pour '{profile_id}' : {exc}"
            ) from exc

    def delete_by_endpoint(self, profile_id: str, endpoint: str) -> bool:
        return self.delete(profile_id, build_subscription_id(endpoint.strip()))


def create_push_subscription_store() -> PushSubscriptionStore:
    """Instancie le store d'abonnements push Firestore si configuré, sinon mémoire."""
    project_id = (
        os.environ.get("PORTFOLIO_FIRESTORE_PROJECT", "").strip()
        or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    )
    if project_id or os.environ.get("K_SERVICE", "").strip():
        return FirestorePushSubscriptionStore()
    return InMemoryPushSubscriptionStore()


def _extract_webpush_status_code(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        return status_code
    return None


PushSenderFn = Callable[..., Any]


def send_push_to_profile(
    store: PushSubscriptionStore,
    profile_id: str,
    *,
    title: str,
    body: str,
    url: str = "/",
    tag: str | None = None,
    config: WebPushConfig | None = None,
    sender: PushSenderFn | None = None,
) -> tuple[int, int]:
    """Envoie une notification Web Push à tous les appareils d'un profil.

    Retourne ``(sent_count, removed_count)``. Les abonnements révoqués (`404`/`410`)
    sont automatiquement supprimés.
    """
    resolved_config = config if config is not None else resolve_web_push_config()
    if resolved_config is None:
        return 0, 0

    try:
        subscriptions = store.list_for_profile(profile_id)
    except Exception as exc:
        logger.warning(
            "Impossible de charger les abonnements push pour %s (%s) : %s",
            profile_id,
            type(exc).__name__,
            sanitize_error_message(str(exc), resolved_config.private_key),
        )
        return 0, 0

    if not subscriptions:
        return 0, 0

    if sender is None:
        try:
            from pywebpush import webpush

            sender = webpush
        except ImportError:
            logger.warning("Dépendance 'pywebpush' indisponible : envoi Web Push ignoré.")
            return 0, 0

    payload_dict: dict[str, Any] = {
        "title": title,
        "body": body,
        "url": url,
    }
    if tag:
        payload_dict["tag"] = tag
    payload_json = json.dumps(payload_dict, ensure_ascii=False)

    sent_count = 0
    removed_count = 0
    for sub in subscriptions:
        try:
            sender(
                subscription_info={
                    "endpoint": sub.endpoint,
                    "keys": {"p256dh": sub.keys.p256dh, "auth": sub.keys.auth},
                },
                data=payload_json,
                vapid_private_key=resolved_config.private_key,
                vapid_claims={"sub": resolved_config.subject},
                ttl=DEFAULT_PUSH_TTL_SECONDS,
                timeout=DEFAULT_PUSH_REQUEST_TIMEOUT_SECONDS,
            )
            sent_count += 1
        except Exception as exc:
            status_code = _extract_webpush_status_code(exc)
            if status_code in (404, 410):
                try:
                    if store.delete(profile_id, sub.id):
                        removed_count += 1
                except Exception as del_exc:
                    logger.warning(
                        "Impossible de supprimer l'abonnement push expiré %s (%s) : %s",
                        sub.id,
                        type(del_exc).__name__,
                        sanitize_error_message(str(del_exc), resolved_config.private_key),
                    )
                continue
            logger.warning(
                "Échec d'envoi Web Push pour %s/%s (HTTP %s, %s) : %s",
                profile_id,
                sub.id,
                status_code,
                type(exc).__name__,
                sanitize_error_message(str(exc), resolved_config.private_key),
            )

    return sent_count, removed_count
