"""Tests unitaires isolés pour le stockage Firestore (profils, catalogue, alertes et fabriques)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, get_args

import pytest

from portfolio_tracker.alerts import (
    JsonAlertStateStore,
    create_alert_state_store,
)
from portfolio_tracker.catalog_store import JsonCatalogStore, create_catalog_store
from portfolio_tracker.contracts import (
    AlertKind,
    AlertSettings,
    ApiUsageLog,
    CatalogEntry,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
    StockAlert,
    StockData,
    StockEvaluation,
    expected_verdict_for_score,
)
from portfolio_tracker.firestore_store import (
    CLOUD_RUN_SERVICE_ENV_VAR,
    DEFAULT_ALERT_INBOX_COLLECTION,
    DEFAULT_ALERT_INBOX_LIMIT,
    DEFAULT_ALERT_STATES_COLLECTION,
    DEFAULT_API_USAGE_LOGS_COLLECTION,
    DEFAULT_CATALOG_COLLECTION,
    DEFAULT_PROFILES_COLLECTION,
    FIRESTORE_DATABASE_ENV_VAR,
    FIRESTORE_MAX_BATCH_OPERATIONS,
    FIRESTORE_PROJECT_ENV_VAR,
    GOOGLE_CLOUD_PROJECT_ENV_VAR,
    FirestoreAdvisoryStateStore,
    FirestoreAlertInboxStore,
    FirestoreAlertStateStore,
    FirestoreApiUsageStore,
    FirestoreCatalogStore,
    FirestoreConflictError,
    FirestoreLimitError,
    FirestoreNotFoundError,
    FirestorePortfolioStore,
    FirestoreStoreError,
    GoogleAPIError,
    InMemoryAdvisoryStateStore,
    InMemoryAlertInboxStore,
    InMemoryApiUsageStore,
    create_advisory_state_store,
    create_alert_inbox_store,
    create_api_usage_store,
    create_portfolio_store,
    is_advisory_lock_active,
    resolve_firestore_database,
    resolve_firestore_project_id,
    sanitize_usage_error_message,
)
from portfolio_tracker.json_store import JsonPortfolioStore


class _FakeSnapshot:
    """Doublure d'un DocumentSnapshot Firestore."""

    def __init__(self, doc_id: str, data: Any, *, exists: bool = True) -> None:
        self.id = doc_id
        self._data = copy.deepcopy(data)
        self.exists = exists

    def to_dict(self) -> Any:
        return copy.deepcopy(self._data)


class _FakeTransaction:
    """Doublure d'une transaction Firestore enregistrant les appels transactionnels."""

    def __init__(self, client: _FakeFirestoreClient) -> None:
        self._client = client
        self.set_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.get_calls: list[tuple[str, str]] = []
        self.stream_calls: list[str] = []

    def set(self, doc_ref: _FakeDocumentReference, data: dict[str, Any], *, merge: bool = False) -> None:
        self.set_calls.append((doc_ref.collection_name, doc_ref.id, copy.deepcopy(data)))
        doc_ref.set(data, merge=merge)

    def delete(self, doc_ref: _FakeDocumentReference) -> None:
        self.delete_calls.append((doc_ref.collection_name, doc_ref.id))
        doc_ref.delete()


class _FakeWriteBatch:
    """Doublure d'un WriteBatch Firestore enregistrant et commitant les écritures atomiquement."""

    def __init__(self, client: _FakeFirestoreClient) -> None:
        self._client = client
        self._ops: list[tuple[str, _FakeDocumentReference, dict[str, Any] | None]] = []
        self.set_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.commit_calls: int = 0

    def set(self, doc_ref: _FakeDocumentReference, data: dict[str, Any]) -> None:
        copied = copy.deepcopy(data)
        self.set_calls.append((doc_ref.collection_name, doc_ref.id, copied))
        self._ops.append(("set", doc_ref, copied))

    def delete(self, doc_ref: _FakeDocumentReference) -> None:
        self.delete_calls.append((doc_ref.collection_name, doc_ref.id))
        self._ops.append(("delete", doc_ref, None))

    def commit(self) -> list[Any]:
        self.commit_calls += 1
        if self._client.commit_error is not None:
            raise self._client.commit_error
        # Vérifie toutes les erreurs avant d'appliquer pour simuler l'atomicité du batch.
        for op, _, _ in self._ops:
            if op == "set" and self._client.set_error is not None:
                raise self._client.set_error
            if op == "delete" and self._client.delete_error is not None:
                raise self._client.delete_error
        for op, doc_ref, data in self._ops:
            if op == "set" and data is not None:
                doc_ref.set(data)
            elif op == "delete":
                doc_ref.delete()
        return []


class _FakeDocumentReference:
    """Doublure d'un DocumentReference Firestore."""

    def __init__(self, collection: _FakeCollectionReference, doc_id: str) -> None:
        self._collection = collection
        self.collection_name = collection.name
        self.id = doc_id

    def get(self, *, transaction: _FakeTransaction | None = None) -> _FakeSnapshot:
        if transaction is not None:
            transaction.get_calls.append((self.collection_name, self.id))
        if self._collection.client.get_error is not None:
            raise self._collection.client.get_error
        if self.id not in self._collection.docs:
            return _FakeSnapshot(self.id, None, exists=False)
        return _FakeSnapshot(self.id, self._collection.docs[self.id], exists=True)

    def set(self, data: dict[str, Any], *, merge: bool = False) -> None:
        if self._collection.client.set_error is not None:
            raise self._collection.client.set_error
        if merge and isinstance(self._collection.docs.get(self.id), dict):
            merged = copy.deepcopy(self._collection.docs[self.id])
            merged.update(copy.deepcopy(data))
            self._collection.docs[self.id] = merged
        else:
            self._collection.docs[self.id] = copy.deepcopy(data)

    def delete(self) -> None:
        if self._collection.client.delete_error is not None:
            raise self._collection.client.delete_error
        self._collection.docs.pop(self.id, None)


class _FakeCollectionReference:
    """Doublure d'une CollectionReference Firestore."""

    def __init__(self, client: _FakeFirestoreClient, name: str) -> None:
        self.client = client
        self.name = name
        self.docs: dict[str, Any] = client.collections.setdefault(name, {})

    def document(self, doc_id: str) -> _FakeDocumentReference:
        return _FakeDocumentReference(self, doc_id)

    def order_by(self, field_path: str, *, direction: str = "ASCENDING") -> _FakeCollectionQuery:
        return _FakeCollectionQuery(self, field_path=field_path, direction=direction)

    def limit(self, count: int) -> _FakeCollectionQuery:
        return _FakeCollectionQuery(self, limit_count=count)

    def stream(self, *, transaction: _FakeTransaction | None = None) -> list[_FakeSnapshot]:
        if transaction is not None:
            transaction.stream_calls.append(self.name)
        if self.client.stream_error is not None:
            raise self.client.stream_error
        return [_FakeSnapshot(doc_id, data, exists=True) for doc_id, data in self.docs.items()]


class _FakeCollectionQuery:
    """Doublure minimale d'une Query Firestore (order_by + limit)."""

    def __init__(
        self,
        collection: _FakeCollectionReference,
        *,
        field_path: str | None = None,
        direction: str = "ASCENDING",
        limit_count: int | None = None,
    ) -> None:
        self._collection = collection
        self._field_path = field_path
        self._direction = direction
        self._limit_count = limit_count

    def order_by(self, field_path: str, *, direction: str = "ASCENDING") -> _FakeCollectionQuery:
        return _FakeCollectionQuery(
            self._collection,
            field_path=field_path,
            direction=direction,
            limit_count=self._limit_count,
        )

    def limit(self, count: int) -> _FakeCollectionQuery:
        return _FakeCollectionQuery(
            self._collection,
            field_path=self._field_path,
            direction=self._direction,
            limit_count=count,
        )

    def stream(self) -> list[_FakeSnapshot]:
        if self._collection.client.stream_error is not None:
            raise self._collection.client.stream_error
        items = list(self._collection.docs.items())
        if self._field_path is not None:
            field = self._field_path
            reverse = self._direction == "DESCENDING"
            sortable = [
                (doc_id, data)
                for doc_id, data in items
                if isinstance(data, dict) and field in data
            ]
            sortable.sort(key=lambda pair: pair[1][field], reverse=reverse)
            items = sortable
        if self._limit_count is not None:
            items = items[: self._limit_count]
        return [_FakeSnapshot(doc_id, data, exists=True) for doc_id, data in items]


class _FakeFirestoreClient:
    """Client Firestore entièrement en mémoire pour tests unitaires isolés."""

    def __init__(
        self,
        collections: dict[str, dict[str, Any]] | None = None,
        *,
        stream_error: Exception | None = None,
        get_error: Exception | None = None,
        set_error: Exception | None = None,
        delete_error: Exception | None = None,
        collection_error: Exception | None = None,
        transaction_error: Exception | None = None,
        batch_error: Exception | None = None,
        commit_error: Exception | None = None,
    ) -> None:
        self.collections: dict[str, dict[str, Any]] = {
            name: copy.deepcopy(docs) for name, docs in (collections or {}).items()
        }
        self.stream_error = stream_error
        self.get_error = get_error
        self.set_error = set_error
        self.delete_error = delete_error
        self.collection_error = collection_error
        self.transaction_error = transaction_error
        self.batch_error = batch_error
        self.commit_error = commit_error
        self.transactions: list[_FakeTransaction] = []
        self.batches: list[_FakeWriteBatch] = []

    def collection(self, name: str) -> _FakeCollectionReference:
        if self.collection_error is not None:
            raise self.collection_error
        return _FakeCollectionReference(self, name)

    def transaction(self) -> _FakeTransaction:
        if self.transaction_error is not None:
            raise self.transaction_error
        tx = _FakeTransaction(self)
        self.transactions.append(tx)
        return tx

    def batch(self) -> _FakeWriteBatch:
        if self.batch_error is not None:
            raise self.batch_error
        wb = _FakeWriteBatch(self)
        self.batches.append(wb)
        return wb


def _sample_profile(
    profile_id: str = "sacha",
    *,
    name: str = "Sacha",
    email: str = "sacha@example.com",
    positions: list[PortfolioPosition] | None = None,
    cash: float = 1500.0,
) -> PortfolioProfile:
    return PortfolioProfile(
        id=profile_id,
        name=name,
        email=email,
        strategy="Croissance long terme",
        max_position_pct=25.0,
        alerts=AlertSettings(),
        snapshot=PortfolioSnapshot(
            updated_at=datetime(2026, 12, 18, 9, 0, tzinfo=UTC),
            positions=positions or [PortfolioPosition(symbol="AAPL", shares=10.0, avg_cost=180.0)],
            cash=cash,
        ),
    )


def _sample_catalog_entry(
    symbol: str = "AAPL",
    *,
    price: float = 210.0,
    score: int = 84,
    updated_at: datetime | None = None,
) -> CatalogEntry:
    normalized = symbol.strip().upper()
    ts = updated_at or datetime(2026, 12, 18, 8, 30, tzinfo=UTC)
    return CatalogEntry(
        symbol=normalized,
        stock=StockData(
            symbol=normalized,
            name=f"{normalized} Corp.",
            currency="USD",
            price=price,
            trailing_pe=29.5,
            profit_margins=0.26,
        ),
        evaluation=StockEvaluation(
            symbol=normalized,
            verdict=expected_verdict_for_score(score),
            score=score,
            comment="Fondamentaux solides.",
            summary="Croissance rentable durable.",
            strengths=["Trésorerie nette positive"],
            risks=["Valorisation exigeante"],
            model="gemini-2.5-flash",
            sources=["https://example.com/report"],
        ),
        updated_at=ts,
        market_updated_at=ts,
        evaluation_updated_at=ts,
    )


# ---------------------------------------------------------------------------
# Helpers de configuration Firestore
# ---------------------------------------------------------------------------


def test_resolve_firestore_project_id_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FIRESTORE_PROJECT_ENV_VAR, "env-firestore-proj")
    monkeypatch.setenv(GOOGLE_CLOUD_PROJECT_ENV_VAR, "env-gcloud-proj")

    assert resolve_firestore_project_id("  explicit-proj  ") == "explicit-proj"
    assert resolve_firestore_project_id("   ") == "env-firestore-proj"
    assert resolve_firestore_project_id() == "env-firestore-proj"

    monkeypatch.delenv(FIRESTORE_PROJECT_ENV_VAR)
    assert resolve_firestore_project_id() == "env-gcloud-proj"

    monkeypatch.delenv(GOOGLE_CLOUD_PROJECT_ENV_VAR)
    assert resolve_firestore_project_id() is None


def test_resolve_firestore_database_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FIRESTORE_DATABASE_ENV_VAR, "custom-db")

    assert resolve_firestore_database("  arg-db  ") == "arg-db"
    assert resolve_firestore_database("   ") == "custom-db"
    assert resolve_firestore_database() == "custom-db"

    monkeypatch.delenv(FIRESTORE_DATABASE_ENV_VAR)
    assert resolve_firestore_database() is None


# ---------------------------------------------------------------------------
# FirestorePortfolioStore : CRUD et validation
# ---------------------------------------------------------------------------


def test_portfolio_store_load_preferences_empty_and_sorted() -> None:
    client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=client)

    empty_config, token = store.load_preferences()
    assert empty_config == PreferencesConfig(profiles=[])
    assert token is None

    p_b = _sample_profile("bob", name="Bob", email="bob@example.com")
    p_a = _sample_profile("alice", name="Alice", email="alice@example.com")
    store.save_profile(p_b)
    store.save_profile(p_a)

    loaded, _ = store.load_preferences()
    assert [p.id for p in loaded.profiles] == ["alice", "bob"]


def test_portfolio_store_save_preferences_replaces_and_deletes_stale_docs() -> None:
    client = _FakeFirestoreClient(
        {
            DEFAULT_PROFILES_COLLECTION: {
                "old-user": _sample_profile("old-user", email="old@example.com").model_dump(
                    mode="json"
                ),
            }
        }
    )
    store = FirestorePortfolioStore(client=client)

    new_profile = _sample_profile("sacha", email="  SACHA@Example.COM ")
    store.save_preferences(PreferencesConfig(profiles=[new_profile]))

    docs = client.collections[DEFAULT_PROFILES_COLLECTION]
    assert set(docs.keys()) == {"sacha"}
    assert docs["sacha"]["email"] == "sacha@example.com"


def test_portfolio_store_save_preferences_uses_single_atomic_batch() -> None:
    existing_keep = _sample_profile("keep-user", name="Keep Old", email="keep@example.com")
    existing_stale = _sample_profile("stale-user", name="Stale", email="stale@example.com")
    client = _FakeFirestoreClient(
        {
            DEFAULT_PROFILES_COLLECTION: {
                "keep-user": existing_keep.model_dump(mode="json"),
                "stale-user": existing_stale.model_dump(mode="json"),
            }
        }
    )
    store = FirestorePortfolioStore(client=client)

    updated_keep = _sample_profile("keep-user", name="Keep Updated", email="keep@example.com")
    created_new = _sample_profile("new-user", name="New User", email="new@example.com")
    store.save_preferences(PreferencesConfig(profiles=[updated_keep, created_new]))

    assert len(client.batches) == 1
    batch = client.batches[0]
    assert batch.commit_calls == 1
    assert [(col, doc_id) for col, doc_id, _ in batch.set_calls] == [
        (DEFAULT_PROFILES_COLLECTION, "keep-user"),
        (DEFAULT_PROFILES_COLLECTION, "new-user"),
    ]
    assert batch.delete_calls == [(DEFAULT_PROFILES_COLLECTION, "stale-user")]

    docs = client.collections[DEFAULT_PROFILES_COLLECTION]
    assert set(docs.keys()) == {"keep-user", "new-user"}
    assert docs["keep-user"]["name"] == "Keep Updated"
    assert docs["new-user"]["name"] == "New User"


def test_portfolio_store_save_preferences_splits_batches_over_500_operations() -> None:
    total_profiles = FIRESTORE_MAX_BATCH_OPERATIONS + 5
    profiles = [
        _sample_profile(f"user-{i:04d}", name=f"User {i}", email=f"user-{i}@example.com")
        for i in range(total_profiles)
    ]
    client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=client)

    store.save_preferences(PreferencesConfig(profiles=profiles))

    assert len(client.batches) == 2
    assert len(client.batches[0].set_calls) == FIRESTORE_MAX_BATCH_OPERATIONS
    assert len(client.batches[1].set_calls) == 5
    assert client.batches[0].commit_calls == 1
    assert client.batches[1].commit_calls == 1
    assert len(client.collections[DEFAULT_PROFILES_COLLECTION]) == total_profiles


def test_portfolio_store_save_preferences_no_partial_writes_on_batch_or_commit_error() -> None:
    initial_keep = _sample_profile("keep-user", name="Original", email="keep@example.com").model_dump(
        mode="json"
    )
    initial_stale = _sample_profile("stale-user", name="Stale", email="stale@example.com").model_dump(
        mode="json"
    )

    client_commit_fail = _FakeFirestoreClient(
        {
            DEFAULT_PROFILES_COLLECTION: {
                "keep-user": initial_keep,
                "stale-user": initial_stale,
            }
        },
        commit_error=GoogleAPIError("503 Commit failed"),
    )
    store_commit_fail = FirestorePortfolioStore(client=client_commit_fail)

    updated_keep = _sample_profile("keep-user", name="Modified", email="keep@example.com")
    created_new = _sample_profile("new-user", name="New", email="new@example.com")

    with pytest.raises(FirestoreStoreError, match="Erreur Firestore"):
        store_commit_fail.save_preferences(PreferencesConfig(profiles=[updated_keep, created_new]))

    assert len(client_commit_fail.batches) == 1
    assert client_commit_fail.batches[0].commit_calls == 1
    docs_after_commit_fail = client_commit_fail.collections[DEFAULT_PROFILES_COLLECTION]
    assert set(docs_after_commit_fail.keys()) == {"keep-user", "stale-user"}
    assert docs_after_commit_fail["keep-user"]["name"] == "Original"

    client_batch_fail = _FakeFirestoreClient(
        {
            DEFAULT_PROFILES_COLLECTION: {
                "keep-user": initial_keep,
                "stale-user": initial_stale,
            }
        },
        batch_error=RuntimeError("batch init failed"),
    )
    store_batch_fail = FirestorePortfolioStore(client=client_batch_fail)

    with pytest.raises(FirestoreStoreError, match="Impossible d'enregistrer"):
        store_batch_fail.save_preferences(PreferencesConfig(profiles=[updated_keep, created_new]))

    docs_after_batch_fail = client_batch_fail.collections[DEFAULT_PROFILES_COLLECTION]
    assert set(docs_after_batch_fail.keys()) == {"keep-user", "stale-user"}
    assert docs_after_batch_fail["keep-user"]["name"] == "Original"


def test_portfolio_store_save_preferences_fallback_without_batch_method() -> None:
    backing = _FakeFirestoreClient(
        {
            DEFAULT_PROFILES_COLLECTION: {
                "old-user": _sample_profile("old-user", email="old@example.com").model_dump(
                    mode="json"
                ),
            }
        }
    )

    class _MinimalClientWithoutBatch:
        def collection(self, name: str) -> _FakeCollectionReference:
            return backing.collection(name)

    store = FirestorePortfolioStore(client=_MinimalClientWithoutBatch())
    new_profile = _sample_profile("sacha", email="sacha@example.com")
    store.save_preferences(PreferencesConfig(profiles=[new_profile]))

    docs = backing.collections[DEFAULT_PROFILES_COLLECTION]
    assert set(docs.keys()) == {"sacha"}
    assert docs["sacha"]["email"] == "sacha@example.com"


def test_portfolio_store_crud_profile_and_email_lookup() -> None:
    client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=client)

    assert store.get_profile("sacha") is None
    assert store.get_profile_by_email("sacha@example.com") is None

    profile = _sample_profile("sacha", email="Sacha@Example.COM")
    store.save_profile(profile)

    fetched = store.get_profile("sacha")
    assert fetched is not None
    assert fetched.id == "sacha"
    assert fetched.email == "sacha@example.com"

    by_email = store.get_profile_by_email("  SACHA@example.com ")
    assert by_email is not None
    assert by_email.id == "sacha"

    store.delete_profile("sacha")
    assert store.get_profile("sacha") is None


def test_portfolio_store_rejects_invalid_ids_and_corrupted_docs() -> None:
    client = _FakeFirestoreClient(
        {
            DEFAULT_PROFILES_COLLECTION: {
                "bad-type": "not-a-dict",
                "bad-schema": {"id": "bad-schema", "name": ""},
            }
        }
    )
    store = FirestorePortfolioStore(client=client)

    with pytest.raises(ValueError, match="profile_id"):
        store.get_profile("../escape")
    with pytest.raises(ValueError, match="email"):
        store.get_profile_by_email("   ")
    with pytest.raises(FirestoreStoreError, match="dictionnaire attendu"):
        store.get_profile("bad-type")
    with pytest.raises(FirestoreStoreError, match="Profil invalide"):
        store.get_profile("bad-schema")


def test_portfolio_store_wraps_google_api_errors() -> None:
    err = GoogleAPIError("503 Unavailable")
    assert_msg = "Erreur Firestore"

    store_stream = FirestorePortfolioStore(client=_FakeFirestoreClient(stream_error=err))
    with pytest.raises(FirestoreStoreError, match=assert_msg):
        store_stream.load_preferences()

    store_get = FirestorePortfolioStore(client=_FakeFirestoreClient(get_error=err))
    with pytest.raises(FirestoreStoreError, match=assert_msg):
        store_get.get_profile("sacha")

    store_set = FirestorePortfolioStore(client=_FakeFirestoreClient(set_error=err))
    with pytest.raises(FirestoreStoreError, match=assert_msg):
        store_set.save_profile(_sample_profile("sacha"))

    store_delete = FirestorePortfolioStore(client=_FakeFirestoreClient(delete_error=err))
    with pytest.raises(FirestoreStoreError, match=assert_msg):
        store_delete.delete_profile("sacha")


# ---------------------------------------------------------------------------
# FirestorePortfolioStore : register_profile (transaction, unicité, plafond)
# ---------------------------------------------------------------------------


def test_register_profile_normalizes_email_and_uses_transaction() -> None:
    client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=client)

    created = store.register_profile(
        name="Sacha Dev",
        email="  SACHA.Dev@Example.COM ",
        strategy="Qualité long terme",
        max_position_pct=20.0,
        base_currency="EUR",
        max_profiles=5,
    )

    assert created.id == "sacha-dev"
    assert created.email == "sacha.dev@example.com"
    assert created.base_currency == "EUR"
    assert len(client.transactions) == 1
    tx = client.transactions[0]
    assert tx.stream_calls == [DEFAULT_PROFILES_COLLECTION]
    assert len(tx.set_calls) == 1
    assert tx.set_calls[0][0] == DEFAULT_PROFILES_COLLECTION
    assert tx.set_calls[0][1] == "sacha-dev"
    assert tx.set_calls[0][2]["email"] == "sacha.dev@example.com"


def test_register_profile_enforces_case_insensitive_email_uniqueness() -> None:
    client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=client)

    store.register_profile(
        name="Sacha",
        email="Sacha@Example.com",
        strategy="Croissance",
    )

    with pytest.raises(FirestoreConflictError, match="adresse e-mail"):
        store.register_profile(
            name="Autre Nom",
            email="  sacha@example.com ",
            strategy="Dividende",
        )


def test_register_profile_enforces_max_profiles_limit() -> None:
    client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=client)

    store.register_profile(name="U1", email="u1@example.com", strategy="S1", max_profiles=2)
    store.register_profile(name="U2", email="u2@example.com", strategy="S2", max_profiles=2)

    with pytest.raises(FirestoreLimitError, match="Nombre maximal"):
        store.register_profile(name="U3", email="u3@example.com", strategy="S3", max_profiles=2)

    with pytest.raises(ValueError, match="max_profiles"):
        store.register_profile(name="U4", email="u4@example.com", strategy="S4", max_profiles=0)


def test_register_profile_handles_id_collision_and_transaction_errors() -> None:
    client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=client)

    p1 = store.register_profile(name="Sacha", email="s1@example.com", strategy="S1")
    p2 = store.register_profile(name="Sacha", email="s2@example.com", strategy="S2")
    assert p1.id == "sacha"
    assert p2.id == "sacha-2"

    err_client = _FakeFirestoreClient(stream_error=GoogleAPIError("aborted"))
    err_store = FirestorePortfolioStore(client=err_client)
    with pytest.raises(FirestoreStoreError, match="Erreur transactionnelle"):
        err_store.register_profile(name="Sacha", email="s3@example.com", strategy="S3")


def test_register_profile_validates_id_from_id_generator() -> None:
    client = _FakeFirestoreClient()
    store = FirestorePortfolioStore(client=client)

    for invalid_id in ("../evil", "alice/bob", "..", "   "):
        def _bad_generator(_existing_ids: set[str], value: str = invalid_id) -> str:
            return value

        with pytest.raises(ValueError):
            store.register_profile(
                name="Alice",
                email="alice@example.com",
                strategy="Croissance",
                id_generator=_bad_generator,
            )

    assert client.collections.get(DEFAULT_PROFILES_COLLECTION, {}) == {}


# ---------------------------------------------------------------------------
# FirestorePortfolioStore : transactions sur mutations (buy, sell, watch, remove)
# ---------------------------------------------------------------------------


def test_mutate_profile_runs_in_transaction_and_validates_target() -> None:
    profile = _sample_profile("sacha")
    client = _FakeFirestoreClient(
        {DEFAULT_PROFILES_COLLECTION: {"sacha": profile.model_dump(mode="json")}}
    )
    store = FirestorePortfolioStore(client=client)

    updated = store.mutate_profile(
        "sacha",
        lambda current: current.model_copy(update={"strategy": "Nouvelle stratégie"}),
    )
    assert updated.strategy == "Nouvelle stratégie"
    assert len(client.transactions) == 1
    assert client.transactions[0].get_calls == [(DEFAULT_PROFILES_COLLECTION, "sacha")]
    assert len(client.transactions[0].set_calls) == 1

    with pytest.raises(FirestoreNotFoundError):
        store.mutate_profile("inconnu", lambda current: current)

    with pytest.raises(FirestoreStoreError, match="modifier l'identifiant"):
        store.mutate_profile("sacha", lambda current: current.model_copy(update={"id": "other"}))


def test_buy_sell_watch_remove_transactions() -> None:
    profile = _sample_profile(
        "sacha",
        positions=[PortfolioPosition(symbol="AAPL", shares=10.0, avg_cost=150.0)],
    )
    client = _FakeFirestoreClient(
        {DEFAULT_PROFILES_COLLECTION: {"sacha": profile.model_dump(mode="json")}}
    )
    store = FirestorePortfolioStore(client=client)

    # Buy existing position -> increments shares, preserves avg_cost
    after_buy_existing = store.buy("sacha", " aapl ", 5.0)
    aapl = next(p for p in after_buy_existing.snapshot.positions if p.symbol == "AAPL")
    assert aapl.shares == pytest.approx(15.0)
    assert aapl.avg_cost == pytest.approx(150.0)

    # Buy new position
    after_buy_new = store.buy("sacha", "msft", 3.0)
    msft = next(p for p in after_buy_new.snapshot.positions if p.symbol == "MSFT")
    assert msft.shares == pytest.approx(3.0)

    # Partial sell -> preserves avg_cost
    after_partial_sell = store.sell("sacha", "AAPL", 5.0)
    aapl_after = next(p for p in after_partial_sell.snapshot.positions if p.symbol == "AAPL")
    assert aapl_after.shares == pytest.approx(10.0)
    assert aapl_after.avg_cost == pytest.approx(150.0)

    # Full sell -> drops to 0.0 (watchlist) and clears avg_cost
    after_full_sell = store.sell("sacha", "AAPL", 10.0)
    aapl_zero = next(p for p in after_full_sell.snapshot.positions if p.symbol == "AAPL")
    assert aapl_zero.shares == 0.0
    assert aapl_zero.avg_cost is None

    # Watch new symbol
    after_watch = store.watch("sacha", "nvda")
    nvda = next(p for p in after_watch.snapshot.positions if p.symbol == "NVDA")
    assert nvda.shares == 0.0

    # Watch duplicate raises FirestoreConflictError
    with pytest.raises(FirestoreConflictError):
        store.watch("sacha", "NVDA")

    # Remove watchlist symbol succeeds
    after_remove = store.remove("sacha", "NVDA")
    assert all(p.symbol != "NVDA" for p in after_remove.snapshot.positions)

    # Remove held symbol fails
    with pytest.raises(ValueError, match="détenez encore"):
        store.remove("sacha", "MSFT")

    # Remove absent symbol raises FirestoreNotFoundError
    with pytest.raises(FirestoreNotFoundError):
        store.remove("sacha", "TSLA")

    # Chaque appel à mutate_profile ouvre une transaction ; 6 mutations réussies ont écrit.
    assert len(client.transactions) == 9
    assert sum(len(tx.set_calls) for tx in client.transactions) == 6


def test_buy_and_sell_validation_errors() -> None:
    profile = _sample_profile(
        "sacha",
        positions=[
            PortfolioPosition(symbol="AAPL", shares=2.0),
            PortfolioPosition(symbol="WATCH", shares=0.0),
        ],
    )
    client = _FakeFirestoreClient(
        {DEFAULT_PROFILES_COLLECTION: {"sacha": profile.model_dump(mode="json")}}
    )
    store = FirestorePortfolioStore(client=client)

    with pytest.raises(ValueError, match="strictement positif"):
        store.buy("sacha", "AAPL", 0)
    with pytest.raises(ValueError, match="strictement positif"):
        store.buy("sacha", "AAPL", True)
    with pytest.raises(ValueError, match="absente"):
        store.sell("sacha", "UNKNOWN", 1.0)
    with pytest.raises(ValueError, match="watchlist"):
        store.sell("sacha", "WATCH", 1.0)
    with pytest.raises(ValueError, match="Quantité insuffisante"):
        store.sell("sacha", "AAPL", 5.0)


# ---------------------------------------------------------------------------
# FirestoreCatalogStore
# ---------------------------------------------------------------------------


def test_catalog_store_crud_and_list() -> None:
    client = _FakeFirestoreClient()
    store = FirestoreCatalogStore(client=client)

    assert store.get_entry("AAPL") is None
    assert store.list_symbols() == set()
    assert store.list_entries() == []

    e_msft = _sample_catalog_entry("MSFT", price=420.0, score=78)
    e_aapl = _sample_catalog_entry("AAPL", price=210.0, score=84)
    store.save_entry(e_msft)
    store.save_entry(e_aapl)

    saved_doc = client.collections[DEFAULT_CATALOG_COLLECTION]["AAPL"]
    assert saved_doc["symbol"] == "AAPL"
    assert isinstance(saved_doc["updated_at"], datetime)
    assert isinstance(saved_doc["market_updated_at"], datetime)

    fetched = store.get_entry(" aapl ")
    assert fetched == e_aapl

    assert store.list_symbols() == {"AAPL", "MSFT"}
    assert [entry.symbol for entry in store.list_entries()] == ["AAPL", "MSFT"]

    store.delete_entry("msft")
    assert store.get_entry("MSFT") is None
    assert store.list_symbols() == {"AAPL"}


def test_catalog_store_handles_invalid_docs_and_google_errors() -> None:
    client = _FakeFirestoreClient(
        {
            DEFAULT_CATALOG_COLLECTION: {
                "BAD": "not-a-dict",
                "INVALID-DOC-ID!": {},
            }
        }
    )
    store = FirestoreCatalogStore(client=client)

    with pytest.raises(FirestoreStoreError, match="dictionnaire attendu"):
        store.get_entry("BAD")
    with pytest.raises(FirestoreStoreError, match="dictionnaire attendu"):
        store.list_entries()

    # list_symbols ignore les IDs non conformes
    assert store.list_symbols() == {"BAD"}

    err = GoogleAPIError("timeout")
    assert isinstance(
        FirestoreCatalogStore(client=_FakeFirestoreClient(get_error=err)),
        FirestoreCatalogStore,
    )
    with pytest.raises(FirestoreStoreError):
        FirestoreCatalogStore(client=_FakeFirestoreClient(get_error=err)).get_entry("AAPL")
    with pytest.raises(FirestoreStoreError):
        FirestoreCatalogStore(client=_FakeFirestoreClient(set_error=err)).save_entry(
            _sample_catalog_entry()
        )
    with pytest.raises(FirestoreStoreError):
        FirestoreCatalogStore(client=_FakeFirestoreClient(delete_error=err)).delete_entry("AAPL")
    with pytest.raises(FirestoreStoreError):
        FirestoreCatalogStore(client=_FakeFirestoreClient(stream_error=err)).list_entries()


def test_catalog_store_update_market_data_creates_entry_when_missing() -> None:
    """Vérifie la création transactionnelle d'une entrée catalogue absente."""
    client = _FakeFirestoreClient()
    store = FirestoreCatalogStore(client=client)
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)

    entry = store.update_market_data(
        StockData(symbol=" aapl ", name="Apple Inc.", price=215.0, currency="USD"),
        updated_at=now,
    )

    assert len(client.transactions) == 1
    assert client.transactions[0].get_calls == [(DEFAULT_CATALOG_COLLECTION, "AAPL")]
    assert len(client.transactions[0].set_calls) == 1

    assert entry.symbol == "AAPL"
    assert entry.stock.price == 215.0
    assert entry.evaluation is None
    assert entry.evaluation_updated_at is None
    assert entry.market_updated_at == now
    assert entry.updated_at == now
    assert store.get_entry("AAPL") == entry


def test_catalog_store_update_market_data_preserves_concurrent_evaluation() -> None:
    """Vérifie qu'une évaluation écrite juste avant la lecture transactionnelle est préservée."""
    initial_dt = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    concurrent_eval_dt = datetime(2026, 12, 18, 11, 59, tzinfo=UTC)
    market_dt = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)

    concurrent_entry = _sample_catalog_entry("AAPL", price=200.0, score=88, updated_at=concurrent_eval_dt)
    initial_doc = {
        "symbol": "AAPL",
        "stock": StockData(symbol="AAPL", name="AAPL Corp.", price=195.0, currency="USD").model_dump(
            mode="json"
        ),
        "evaluation": None,
        "updated_at": initial_dt,
        "market_updated_at": initial_dt,
        "evaluation_updated_at": None,
    }

    class _ConcurrentEvalFirestoreClient(_FakeFirestoreClient):
        def __init__(self, collections: dict[str, dict[str, Any]]) -> None:
            super().__init__(collections)
            self.injected = False

        def transaction(self) -> _FakeTransaction:
            if not self.injected:
                self.injected = True
                # Simule une écriture concurrente d'évaluation entre la requête initiale et la transaction.
                FirestoreCatalogStore(client=self).save_entry(concurrent_entry)
            return super().transaction()

    client = _ConcurrentEvalFirestoreClient({DEFAULT_CATALOG_COLLECTION: {"AAPL": initial_doc}})
    store = FirestoreCatalogStore(client=client)

    updated = store.update_market_data(
        StockData(symbol="AAPL", name="AAPL Corp.", price=215.0, currency="USD"),
        updated_at=market_dt,
    )

    assert len(client.transactions) == 1
    assert updated.stock.price == 215.0
    assert updated.market_updated_at == market_dt
    assert updated.updated_at == market_dt
    assert updated.evaluation == concurrent_entry.evaluation
    assert updated.evaluation_updated_at == concurrent_eval_dt

    persisted = store.get_entry("AAPL")
    assert persisted == updated


def test_catalog_store_update_market_data_handles_google_errors() -> None:
    """Vérifie la remontée d'une FirestoreStoreError en cas d'échec transactionnel."""
    err = GoogleAPIError("aborted")
    store = FirestoreCatalogStore(client=_FakeFirestoreClient(transaction_error=err))

    with pytest.raises(FirestoreStoreError, match="Erreur transactionnelle"):
        store.update_market_data(
            StockData(symbol="AAPL", name="Apple Inc.", price=215.0, currency="USD")
        )


# ---------------------------------------------------------------------------
# FirestoreAlertStateStore
# ---------------------------------------------------------------------------


def test_alert_state_store_records_global_history() -> None:
    client = _FakeFirestoreClient()
    store = FirestoreAlertStateStore(client=client)

    assert store.list_history() == []

    ts_utc = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    ts_offset = datetime(2026, 12, 18, 11, 0, tzinfo=timezone(timedelta(hours=2)))
    from portfolio_tracker.contracts import StockAlert

    a1 = StockAlert(
        symbol="AAPL",
        kind="REBALANCE",
        title="Passage à VENDRE",
        detail="Verdict passé à VENDRE.",
    )
    a2 = StockAlert(
        symbol="NVDA",
        kind="WATCH",
        title="Passage à ACHAT",
        detail="Verdict passé à ACHAT.",
    )
    recorded1 = store.record_alerts([a1], now=ts_utc)
    recorded2 = store.record_alerts([a2], now=ts_offset)

    raw_col = client.collections[DEFAULT_ALERT_STATES_COLLECTION]
    assert len(raw_col) == 2
    assert "profile_id" not in raw_col[recorded1[0].id]
    assert "profile_id" not in raw_col[recorded2[0].id]
    assert raw_col[recorded1[0].id]["triggered_at"] == ts_utc
    assert raw_col[recorded2[0].id]["triggered_at"] == ts_offset.astimezone(UTC)
    assert raw_col[recorded1[0].id]["expire_at"] > ts_utc
    assert raw_col[recorded2[0].id]["expire_at"] > ts_offset.astimezone(UTC)

    history = store.list_history()
    assert [entry.symbol for entry in history] == ["AAPL", "NVDA"]
    assert [entry.symbol for entry in store.list_history(limit=1)] == ["AAPL"]


def test_alert_state_store_ignores_legacy_docs_and_wraps_google_errors() -> None:
    client = _FakeFirestoreClient(
        {
            DEFAULT_ALERT_STATES_COLLECTION: {
                "legacy-profile": {"AAPL:LOW": "2026-12-18T10:00:00+00:00"},
                "bad-type": "not-a-dict",
            }
        }
    )
    store = FirestoreAlertStateStore(client=client)
    assert store.list_history() == []

    from portfolio_tracker.contracts import StockAlert

    sample = StockAlert(
        symbol="AAPL",
        kind="WATCH",
        title="Passage à ACHAT",
        detail="Verdict passé à ACHAT.",
    )
    err = GoogleAPIError("permission denied")
    with pytest.raises(FirestoreStoreError):
        FirestoreAlertStateStore(client=_FakeFirestoreClient(set_error=err)).record_alerts(
            [sample]
        )


# ---------------------------------------------------------------------------
# Fabriques : create_portfolio_store, create_catalog_store, create_alert_state_store
# ---------------------------------------------------------------------------


def _clear_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        CLOUD_RUN_SERVICE_ENV_VAR,
        FIRESTORE_PROJECT_ENV_VAR,
        GOOGLE_CLOUD_PROJECT_ENV_VAR,
        FIRESTORE_DATABASE_ENV_VAR,
    ):
        monkeypatch.delenv(var, raising=False)


def test_factories_select_firestore_with_project_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_store_env(monkeypatch)
    fake_client = _FakeFirestoreClient()

    monkeypatch.setenv(FIRESTORE_PROJECT_ENV_VAR, "my-firestore-proj")
    p_store = create_portfolio_store(client=fake_client)
    c_store = create_catalog_store(client=fake_client)
    a_store = create_alert_state_store(client=fake_client)

    assert isinstance(p_store, FirestorePortfolioStore)
    assert p_store.project_id == "my-firestore-proj"
    assert isinstance(c_store, FirestoreCatalogStore)
    assert c_store.project_id == "my-firestore-proj"
    assert isinstance(a_store, FirestoreAlertStateStore)
    assert a_store.project_id == "my-firestore-proj"

    monkeypatch.delenv(FIRESTORE_PROJECT_ENV_VAR)
    monkeypatch.setenv(GOOGLE_CLOUD_PROJECT_ENV_VAR, "my-gcloud-proj")
    p_store_2 = create_portfolio_store(client=fake_client)
    assert isinstance(p_store_2, FirestorePortfolioStore)
    assert p_store_2.project_id == "my-gcloud-proj"


def test_factories_select_firestore_on_cloud_run_without_json_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_store_env(monkeypatch)
    monkeypatch.setenv(CLOUD_RUN_SERVICE_ENV_VAR, "portfolio-tracker")

    p_store = create_portfolio_store()
    c_store = create_catalog_store()
    a_store = create_alert_state_store()

    assert isinstance(p_store, FirestorePortfolioStore)
    assert not isinstance(p_store, JsonPortfolioStore)
    assert isinstance(c_store, FirestoreCatalogStore)
    assert not isinstance(c_store, JsonCatalogStore)
    assert isinstance(a_store, FirestoreAlertStateStore)
    assert not isinstance(a_store, JsonAlertStateStore)

    # Un chemin local explicite reste utilisable pour les tests/CLI
    assert isinstance(
        create_portfolio_store(json_path=tmp_path / "prefs.json"), JsonPortfolioStore
    )
    assert isinstance(create_catalog_store(directory=tmp_path / "cat"), JsonCatalogStore)
    assert isinstance(create_alert_state_store(directory=tmp_path / "alerts"), JsonAlertStateStore)


def test_factories_default_to_json_locally_and_firestore_with_require_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_store_env(monkeypatch)
    assert isinstance(create_portfolio_store(json_path=tmp_path / "p.json"), JsonPortfolioStore)
    assert isinstance(create_catalog_store(directory=tmp_path / "c"), JsonCatalogStore)
    assert isinstance(create_alert_state_store(directory=tmp_path / "a"), JsonAlertStateStore)

    assert isinstance(create_portfolio_store(require_firestore=True), FirestorePortfolioStore)
    assert isinstance(create_catalog_store(require_firestore=True), FirestoreCatalogStore)
    assert isinstance(create_alert_state_store(require_firestore=True), FirestoreAlertStateStore)


def test_get_profile_by_email_uses_targeted_query_without_full_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Vérifie que get_profile_by_email exécute where(...).limit(1).stream() sans full scan."""

    class _Query:
        def __init__(
            self,
            docs: dict[str, dict[str, Any]],
            where_calls: list[tuple[str, str, Any]],
            limit_calls: list[int],
            *,
            error: Exception | None = None,
        ) -> None:
            self._docs = docs
            self._where_calls = where_calls
            self._limit_calls = limit_calls
            self._error = error
            self._field: str | None = None
            self._value: Any = None
            self._limit: int | None = None

        def where(self, field: str, op: str, value: Any) -> _Query:
            self._where_calls.append((field, op, value))
            self._field = field
            self._value = value
            return self

        def limit(self, count: int) -> _Query:
            self._limit_calls.append(count)
            self._limit = count
            return self

        def stream(self) -> list[_FakeSnapshot]:
            if self._error is not None:
                raise self._error
            matches = [
                _FakeSnapshot(doc_id, data, exists=True)
                for doc_id, data in self._docs.items()
                if self._field is not None and data.get(self._field) == self._value
            ]
            if self._limit is not None:
                return matches[: self._limit]
            return matches

    class _TargetedCollection:
        def __init__(self, docs: dict[str, dict[str, Any]]) -> None:
            self._docs = docs
            self.where_calls: list[tuple[str, str, Any]] = []
            self.limit_calls: list[int] = []
            self.query_error: Exception | None = None

        def where(self, field: str, op: str, value: Any) -> _Query:
            return _Query(
                self._docs,
                self.where_calls,
                self.limit_calls,
                error=self.query_error,
            ).where(field, op, value)

        def stream(self) -> list[_FakeSnapshot]:
            raise AssertionError("collection.stream() ne doit pas être appelé (full scan interdit)")

    class _TargetedClient:
        def __init__(self, col: _TargetedCollection) -> None:
            self._col = col

        def collection(self, _name: str) -> _TargetedCollection:
            return self._col

    sacha_doc = _sample_profile("sacha", email="sacha@example.com").model_dump(mode="json")
    alice_doc = _sample_profile("alice", email="alice@example.com").model_dump(mode="json")
    collection = _TargetedCollection({"sacha": sacha_doc, "alice": alice_doc})
    store = FirestorePortfolioStore(client=_TargetedClient(collection))

    def _forbid_load() -> tuple[PreferencesConfig, int]:
        raise AssertionError("load_preferences() ne doit pas être appelé")

    monkeypatch.setattr(store, "load_preferences", _forbid_load)

    found = store.get_profile_by_email("  SACHA@Example.COM ")
    assert found is not None
    assert found.id == "sacha"
    assert found.email == "sacha@example.com"
    assert collection.where_calls == [("email", "==", "sacha@example.com")]
    assert collection.limit_calls == [1]

    missing = store.get_profile_by_email("unknown@example.com")
    assert missing is None
    assert collection.where_calls[-1] == ("email", "==", "unknown@example.com")
    assert collection.limit_calls[-1] == 1

    collection.query_error = GoogleAPIError("timeout")
    with pytest.raises(FirestoreStoreError, match="Erreur Firestore"):
        store.get_profile_by_email("sacha@example.com")


def test_sanitize_usage_error_message_redacts_secrets_and_truncates() -> None:
    assert sanitize_usage_error_message(None) is None
    assert sanitize_usage_error_message("   ") is None

    raw = (
        "GET https://generativelanguage.googleapis.com/v1beta/models?key=AIzaSyDummySecretKey1234567890 "
        "Authorization: Bearer ya29.secret-token-value "
        "api_key=my_secret_123 x-goog-api-key: secret_header_val"
    )
    cleaned = sanitize_usage_error_message(raw)
    assert cleaned is not None
    assert "AIzaSyDummySecretKey1234567890" not in cleaned
    assert "ya29.secret-token-value" not in cleaned
    assert "my_secret_123" not in cleaned
    assert "secret_header_val" not in cleaned
    assert "[REDACTED" in cleaned

    long_msg = "x" * 600
    truncated = sanitize_usage_error_message(long_msg, max_length=100)
    assert truncated is not None
    assert len(truncated) == 100
    assert truncated.endswith("...")


def test_firestore_api_usage_store_writes_sanitized_log_and_is_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_docs: list[dict[str, Any]] = []

    class _FakeUsageDocRef:
        def __init__(self, *, should_fail: bool = False) -> None:
            self._should_fail = should_fail

        def set(self, payload: dict[str, Any]) -> None:
            if self._should_fail:
                raise GoogleAPIError("firestore unavailable")
            saved_docs.append(payload)

    class _FakeUsageCollection:
        def __init__(self, *, should_fail: bool = False) -> None:
            self._should_fail = should_fail

        def document(self) -> _FakeUsageDocRef:
            return _FakeUsageDocRef(should_fail=self._should_fail)

    class _FakeUsageClient:
        def __init__(self, *, should_fail: bool = False) -> None:
            self._col = _FakeUsageCollection(should_fail=should_fail)
            self.requested_collections: list[str] = []

        def collection(self, name: str) -> _FakeUsageCollection:
            self.requested_collections.append(name)
            return self._col

    now = datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    log = ApiUsageLog(
        timestamp=now,
        provider="gemini",
        operation="evaluate",
        actor_type="user",
        actor_id="alice",
        symbols=["AAPL"],
        status="error",
        error_type="EvaluationError",
        error_message="HTTP 403 ?key=AIzaSySecretKey123456789012345",
        duration_ms=125,
        expire_at=now + timedelta(days=90),
    )

    ok_client = _FakeUsageClient()
    store = FirestoreApiUsageStore(client=ok_client)
    assert store.collection_name == DEFAULT_API_USAGE_LOGS_COLLECTION
    store.record_call(log)

    assert ok_client.requested_collections == [DEFAULT_API_USAGE_LOGS_COLLECTION]
    assert len(saved_docs) == 1
    doc = saved_docs[0]
    assert doc["provider"] == "gemini"
    assert doc["operation"] == "evaluate"
    assert doc["actor_type"] == "user"
    assert doc["actor_id"] == "alice"
    assert doc["symbols"] == ["AAPL"]
    assert doc["status"] == "error"
    assert doc["error_type"] == "EvaluationError"
    assert doc["duration_ms"] == 125
    assert doc["expire_at"] == now + timedelta(days=90)
    assert "AIzaSySecretKey123456789012345" not in str(doc["error_message"])

    # Best-effort : une panne Firestore ne doit jamais lever d'exception.
    failing_store = FirestoreApiUsageStore(client=_FakeUsageClient(should_fail=True))
    failing_store.record_call(log)

    # Fabrique : mémoire par défaut en local, Firestore si projet GCP configuré.
    monkeypatch.delenv(FIRESTORE_PROJECT_ENV_VAR, raising=False)
    monkeypatch.delenv(GOOGLE_CLOUD_PROJECT_ENV_VAR, raising=False)
    monkeypatch.delenv(CLOUD_RUN_SERVICE_ENV_VAR, raising=False)
    mem_store = create_api_usage_store()
    assert isinstance(mem_store, InMemoryApiUsageStore)
    mem_store.record_call(log)
    assert len(mem_store.logs) == 1
    assert "AIzaSySecretKey123456789012345" not in str(mem_store.logs[0].error_message)

    fs_store = create_api_usage_store(project_id="my-gcp-project")
    assert isinstance(fs_store, FirestoreApiUsageStore)
    assert fs_store.project_id == "my-gcp-project"


# ---------------------------------------------------------------------------
# FirestoreAlertInboxStore & InMemoryAlertInboxStore
# ---------------------------------------------------------------------------


def test_firestore_alert_inbox_store_append_limit_and_ack() -> None:
    client = _FakeFirestoreClient()
    store = FirestoreAlertInboxStore(client=client)
    assert store.collection_name == DEFAULT_ALERT_INBOX_COLLECTION
    assert store.max_alerts == DEFAULT_ALERT_INBOX_LIMIT
    assert store.list_unread("sacha") == []
    assert store.ack_alerts("sacha") == (0, 0)

    sample_kind: AlertKind = get_args(AlertKind)[0]
    t0 = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)

    # Ajoute 25 alertes pour vérifier le plafond à 20 entrées les plus récentes.
    for idx in range(25):
        store.append_alerts(
            "sacha",
            [
                StockAlert(
                    symbol="AAPL",
                    kind=sample_kind,
                    title=f"Alerte {idx}",
                    detail=f"Détail {idx}",
                )
            ],
            now=t0 + timedelta(minutes=idx),
        )

    unread = store.list_unread("sacha")
    assert len(unread) == DEFAULT_ALERT_INBOX_LIMIT
    assert unread[0].title == "Alerte 24"
    assert unread[-1].title == "Alerte 5"

    # Acquittement partiel par IDs.
    target_ids = [unread[0].id, unread[2].id]
    acked, remaining = store.ack_alerts("sacha", target_ids)
    assert acked == 2
    assert remaining == 18
    after_partial = store.list_unread("sacha")
    assert len(after_partial) == 18
    assert all(item.id not in target_ids for item in after_partial)

    # Acquittement global (alert_ids=None).
    acked_all, remaining_all = store.ack_alerts("sacha")
    assert acked_all == 18
    assert remaining_all == 0
    assert store.list_unread("sacha") == []


def test_firestore_alert_inbox_store_rejects_corrupted_data_and_google_errors() -> None:
    client = _FakeFirestoreClient(
        {
            DEFAULT_ALERT_INBOX_COLLECTION: {
                "bad-type": "not-a-dict",
                "bad-list": {"alerts": "not-a-list"},
                "bad-item": {"alerts": [{"symbol": "AAPL"}]},
            }
        }
    )
    store = FirestoreAlertInboxStore(client=client)

    with pytest.raises(FirestoreStoreError, match="dictionnaire attendu"):
        store.list_unread("bad-type")
    with pytest.raises(FirestoreStoreError, match="liste attendue"):
        store.list_unread("bad-list")
    with pytest.raises(FirestoreStoreError, match="Alerte invalide"):
        store.list_unread("bad-item")
    with pytest.raises(ValueError, match="profile_id"):
        store.list_unread("../bad")

    err = GoogleAPIError("permission denied")
    with pytest.raises(FirestoreStoreError):
        FirestoreAlertInboxStore(client=_FakeFirestoreClient(get_error=err)).list_unread("sacha")
    sample_kind: AlertKind = get_args(AlertKind)[0]
    with pytest.raises(FirestoreStoreError):
        FirestoreAlertInboxStore(client=_FakeFirestoreClient(set_error=err)).append_alerts(
            "sacha",
            [StockAlert(symbol="AAPL", kind=sample_kind, title="T", detail="D")],
        )


def test_in_memory_alert_inbox_and_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_store_env(monkeypatch)
    mem_store = create_alert_inbox_store()
    assert isinstance(mem_store, InMemoryAlertInboxStore)

    sample_kind: AlertKind = get_args(AlertKind)[0]
    t0 = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    created = mem_store.append_alerts(
        "alice",
        [
            StockAlert(symbol="MSFT", kind=sample_kind, title="T1", detail="D1"),
            StockAlert(symbol="NVDA", kind=sample_kind, title="T2", detail="D2"),
        ],
        now=t0,
    )
    assert len(created) == 2
    assert len(mem_store.list_unread("alice")) == 2
    assert mem_store.ack_alerts("alice", [created[0].id]) == (1, 1)
    assert mem_store.ack_alerts("alice") == (1, 0)

    monkeypatch.setenv(FIRESTORE_PROJECT_ENV_VAR, "my-firestore-proj")
    fs_store = create_alert_inbox_store(client=_FakeFirestoreClient())
    assert isinstance(fs_store, FirestoreAlertInboxStore)
    assert fs_store.project_id == "my-firestore-proj"


def test_firestore_profile_persists_include_etfs_and_handles_legacy_docs() -> None:
    legacy_doc: dict[str, Any] = {
        "id": "legacy",
        "name": "Legacy User",
        "email": "legacy@example.com",
        "strategy": "Croissance long terme",
        "max_position_pct": 25.0,
        "snapshot": {
            "updated_at": datetime(2026, 12, 18, 10, 0, tzinfo=UTC).isoformat(),
            "positions": [],
            "cash": 0.0,
        },
    }
    client = _FakeFirestoreClient({DEFAULT_PROFILES_COLLECTION: {"legacy": legacy_doc}})
    store = FirestorePortfolioStore(client=client)

    # Un profil existant sans include_etfs est lu avec include_etfs=True.
    loaded_legacy = store.get_profile("legacy")
    assert loaded_legacy is not None
    assert loaded_legacy.include_etfs is True

    # register_profile persiste include_etfs=False explicitement et True par défaut.
    created_no_etf = store.register_profile(
        name="Alice",
        email="alice@example.com",
        strategy="Actions individuelles",
        include_etfs=False,
    )
    assert created_no_etf.include_etfs is False
    assert client.collections[DEFAULT_PROFILES_COLLECTION][created_no_etf.id]["include_etfs"] is False

    created_default = store.register_profile(
        name="Bob",
        email="bob@example.com",
        strategy="Core-Satellite",
    )
    assert created_default.include_etfs is True
    assert client.collections[DEFAULT_PROFILES_COLLECTION][created_default.id]["include_etfs"] is True

    # Relecture après persistance et mutation atomique de include_etfs.
    reloaded = store.get_profile(created_no_etf.id)
    assert reloaded is not None
    assert reloaded.include_etfs is False

    toggled = store.mutate_profile(
        created_no_etf.id,
        lambda current: current.model_copy(update={"include_etfs": True}),
    )
    assert toggled.include_etfs is True
    assert store.get_profile(created_no_etf.id) == toggled

    config, _ = store.load_preferences()
    by_id = {profile.id: profile for profile in config.profiles}
    assert by_id["legacy"].include_etfs is True
    assert by_id[created_no_etf.id].include_etfs is True
    assert by_id[created_default.id].include_etfs is True


def test_catalog_store_update_evaluation_preserves_newer_concurrent_market_data() -> None:
    """Vérifie qu'un stock/market_updated_at plus récent écrit concurremment est préservé."""
    old_market_dt = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    newer_market_dt = datetime(2026, 12, 18, 10, 5, tzinfo=UTC)
    eval_dt = datetime(2026, 12, 18, 10, 6, tzinfo=UTC)

    newer_stock = StockData(symbol="AAPL", name="Apple Inc.", price=225.0, currency="USD")
    stale_stock = StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD")
    existing_doc = {
        "symbol": "AAPL",
        "stock": newer_stock.model_dump(mode="json"),
        "evaluation": None,
        "updated_at": newer_market_dt,
        "market_updated_at": newer_market_dt,
        "evaluation_updated_at": None,
    }
    client = _FakeFirestoreClient({DEFAULT_CATALOG_COLLECTION: {"AAPL": existing_doc}})
    store = FirestoreCatalogStore(client=client)
    evaluation = _sample_catalog_entry("AAPL", price=200.0, score=82, updated_at=eval_dt).evaluation
    assert evaluation is not None

    saved = store.update_evaluation(
        stale_stock,
        evaluation,
        market_updated_at=old_market_dt,
        updated_at=eval_dt,
    )

    assert len(client.transactions) == 1
    assert saved.stock == newer_stock
    assert saved.market_updated_at == newer_market_dt
    assert saved.evaluation == evaluation
    assert saved.evaluation_baseline is not None
    assert saved.evaluation_baseline.price == stale_stock.price
    assert saved.evaluation_updated_at == eval_dt
    assert saved.updated_at == eval_dt
    assert store.get_entry("AAPL") == saved

    # Si candidate_market_ts est plus récent, le stock est remplacé.
    fresher_market_dt = datetime(2026, 12, 18, 10, 10, tzinfo=UTC)
    fresher_eval_dt = datetime(2026, 12, 18, 10, 11, tzinfo=UTC)
    fresher_stock = StockData(symbol="AAPL", name="Apple Inc.", price=230.0, currency="USD")
    saved_fresher = store.update_evaluation(
        fresher_stock,
        evaluation,
        market_updated_at=fresher_market_dt,
        updated_at=fresher_eval_dt,
    )
    assert saved_fresher.stock == fresher_stock
    assert saved_fresher.market_updated_at == fresher_market_dt
    assert saved_fresher.evaluation_updated_at == fresher_eval_dt


def test_in_memory_advisory_state_store_lock_save_overwrite_and_release() -> None:
    store = InMemoryAdvisoryStateStore()
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)

    initial = store.get_state("p1")
    assert initial.suggestions is None
    assert initial.advice is None
    assert initial.suggest_in_progress_since is None

    assert store.try_acquire_lock("p1", "suggest", now=t0, ttl_seconds=180) is True
    assert store.try_acquire_lock("p1", "suggest", now=t0 + timedelta(seconds=30), ttl_seconds=180) is False
    # Un verrou suggest n'empêche pas advise.
    assert store.try_acquire_lock("p1", "advise", now=t0, ttl_seconds=180) is True
    # Après expiration du TTL, le verrou peut être repris.
    assert store.try_acquire_lock("p1", "suggest", now=t0 + timedelta(seconds=181), ttl_seconds=180) is True

    saved = store.save_result("p1", "suggest", {"ideas": [{"symbol": "ASML.AS"}]}, now=t0 + timedelta(seconds=200))
    assert saved.suggestions == {"ideas": [{"symbol": "ASML.AS"}]}
    assert saved.suggest_in_progress_since is None
    assert saved.advise_in_progress_since == t0

    # Écrasement sans versionning.
    overwritten = store.save_result("p1", "suggest", {"ideas": [{"symbol": "MC.PA"}]}, now=t0 + timedelta(seconds=250))
    assert overwritten.suggestions == {"ideas": [{"symbol": "MC.PA"}]}

    # Release manuel libère le verrou advise.
    store.release_lock("p1", "advise")
    assert store.get_state("p1").advise_in_progress_since is None
    assert store.try_acquire_lock("p1", "advise", now=t0 + timedelta(seconds=260), ttl_seconds=180) is True


def test_firestore_advisory_state_store_merge_and_lock_ttl() -> None:
    client = _FakeFirestoreClient()
    store = FirestoreAdvisoryStateStore(client=client)
    t0 = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    assert store.get_state("user-1").suggestions is None
    assert store.try_acquire_lock("user-1", "advise", now=t0, ttl_seconds=180) is True
    assert store.try_acquire_lock("user-1", "advise", now=t0 + timedelta(seconds=60), ttl_seconds=180) is False
    assert is_advisory_lock_active(store.get_state("user-1").advise_in_progress_since, now=t0 + timedelta(seconds=60)) is True
    assert is_advisory_lock_active(store.get_state("user-1").advise_in_progress_since, now=t0 + timedelta(seconds=181)) is False

    store.save_result("user-1", "suggest", {"ideas": []}, now=t0 + timedelta(seconds=10))
    state = store.save_result("user-1", "advise", {"diagnosis": "OK"}, now=t0 + timedelta(seconds=20))
    # merge=True préserve les deux champs dans le même document unique.
    assert state.suggestions == {"ideas": []}
    assert state.advice == {"diagnosis": "OK"}
    assert state.advise_in_progress_since is None

    store.release_lock("user-1", "suggest")
    assert store.get_state("user-1").suggest_in_progress_since is None


def test_advisory_lock_fencing_token_prevents_stale_overwrite_and_release() -> None:
    t0 = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    for store in (
        InMemoryAdvisoryStateStore(),
        FirestoreAdvisoryStateStore(client=_FakeFirestoreClient()),
    ):
        assert store.try_acquire_lock("p1", "advise", now=t0, ttl_seconds=180, lock_token="tok-1") is True
        # Le verrou expire et une seconde exécution le reprend.
        assert (
            store.try_acquire_lock(
                "p1",
                "advise",
                now=t0 + timedelta(seconds=181),
                ttl_seconds=180,
                lock_token="tok-2",
            )
            is True
        )
        # La première exécution (tok-1 obsolète) ne peut ni écraser le résultat ni libérer le verrou actif.
        store.save_result("p1", "advise", {"diagnosis": "STALE"}, now=t0 + timedelta(seconds=190), lock_token="tok-1")
        state_after_stale_save = store.get_state("p1")
        assert state_after_stale_save.advice is None
        assert state_after_stale_save.advise_lock_token == "tok-2"
        assert state_after_stale_save.advise_in_progress_since == t0 + timedelta(seconds=181)

        store.release_lock("p1", "advise", lock_token="tok-1")
        state_after_stale_release = store.get_state("p1")
        assert state_after_stale_release.advise_lock_token == "tok-2"
        assert state_after_stale_release.advise_in_progress_since == t0 + timedelta(seconds=181)

        # Le détenteur légitime (tok-2) sauvegarde et libère le verrou normalement.
        saved = store.save_result(
            "p1",
            "advise",
            {"diagnosis": "FRESH"},
            now=t0 + timedelta(seconds=200),
            lock_token="tok-2",
        )
        assert saved.advice == {"diagnosis": "FRESH"}
        assert saved.advise_in_progress_since is None
        assert saved.advise_lock_token is None


def test_try_claim_symbol_with_status_is_atomic_and_reports_ownership() -> None:
    from portfolio_tracker.firestore_store import (
        FirestoreMonthlyQuotaStore,
        InMemoryMonthlyQuotaStore,
    )

    class _SubcolDocRef(_FakeDocumentReference):
        def __init__(self, collection: _FakeCollectionReference, doc_id: str) -> None:
            super().__init__(collection, doc_id)
            self._subcollections: dict[str, _FakeCollectionReference] = {}

        def collection(self, name: str) -> _FakeCollectionReference:
            key = f"{self.collection_name}/{self.id}/{name}"
            return self._subcollections.setdefault(
                name,
                _FakeCollectionReference(self._collection.client, key),
            )

    class _SubcolCollection(_FakeCollectionReference):
        def __init__(self, client: _FakeFirestoreClient, name: str) -> None:
            super().__init__(client, name)
            self._refs: dict[str, _SubcolDocRef] = {}

        def document(self, document_id: str) -> _SubcolDocRef:
            return self._refs.setdefault(document_id, _SubcolDocRef(self, document_id))

    class _SubcolClient(_FakeFirestoreClient):
        def __init__(self) -> None:
            super().__init__()
            self._subcol_map: dict[str, _SubcolCollection] = {}

        def collection(self, name: str) -> _SubcolCollection:  # type: ignore[override]
            return self._subcol_map.setdefault(name, _SubcolCollection(self, name))

    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    for store in (
        InMemoryMonthlyQuotaStore(),
        FirestoreMonthlyQuotaStore(client=_SubcolClient()),
    ):
        usage1, newly_claimed1 = store.try_claim_symbol_with_status(
            "p1", "2026-12", "AAPL", limit=1, now=now
        )
        assert newly_claimed1 is True
        assert usage1.symbols == ["AAPL"]

        # Un second appel concurrent sur le même symbole retourne newly_claimed=False.
        usage2, newly_claimed2 = store.try_claim_symbol_with_status(
            "p1", "2026-12", "AAPL", limit=1, now=now
        )
        assert newly_claimed2 is False
        assert usage2.symbols == ["AAPL"]

        # Quota atteint : nouveau symbole refusé avec newly_claimed=False.
        usage3, newly_claimed3 = store.try_claim_symbol_with_status(
            "p1", "2026-12", "MSFT", limit=1, now=now
        )
        assert newly_claimed3 is False
        assert usage3.symbols == ["AAPL"]


def test_create_advisory_state_store_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FIRESTORE_PROJECT_ENV_VAR, raising=False)
    monkeypatch.delenv(GOOGLE_CLOUD_PROJECT_ENV_VAR, raising=False)
    monkeypatch.delenv(CLOUD_RUN_SERVICE_ENV_VAR, raising=False)
    assert isinstance(create_advisory_state_store(), InMemoryAdvisoryStateStore)
    assert isinstance(
        create_advisory_state_store(client=_FakeFirestoreClient(), require_firestore=True),
        FirestoreAdvisoryStateStore,
    )


def test_firestore_catalog_get_entries_uses_targeted_get_all() -> None:
    class _GetAllClient(_FakeFirestoreClient):
        def __init__(self) -> None:
            super().__init__()
            self.get_all_calls: list[list[str]] = []

        def get_all(self, refs: list[Any], timeout: float | None = None) -> list[_FakeSnapshot]:
            _ = timeout
            self.get_all_calls.append([ref.id for ref in refs])
            return [ref.get() for ref in refs]

    client = _GetAllClient()
    store = FirestoreCatalogStore(client=client)
    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    for sym, price in (("AAPL", 200.0), ("MSFT", 400.0), ("NVDA", 130.0)):
        store.save_entry(
            CatalogEntry(
                symbol=sym,
                stock=StockData(symbol=sym, name=f"{sym} Corp", price=price, currency="USD"),
                updated_at=now,
            )
        )

    assert store.get_entries([]) == {}
    assert client.get_all_calls == []

    entries = store.get_entries(["aapl", "AAPL", "MISSING"])
    assert set(entries.keys()) == {"AAPL"}
    assert entries["AAPL"].stock.price == 200.0
    assert client.get_all_calls == [["AAPL", "MISSING"]]


def test_in_memory_and_firestore_advisory_stats_store() -> None:
    from portfolio_tracker.firestore_store import (
        DEFAULT_ADVISORY_STATS_COLLECTION,
        FirestoreAdvisoryStatsStore,
        InMemoryAdvisoryStatsStore,
    )

    t1 = datetime(2026, 12, 23, 20, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 23, 20, 5, tzinfo=UTC)

    mem = InMemoryAdvisoryStatsStore()
    mem.increment("suggest", now=t1)
    mem.increment("suggest", now=t2)
    mem.increment("advise", now=t2)
    assert mem.get_stats() == {
        "suggest": {"kind": "suggest", "count": 2, "last_triggered_at": t2},
        "advise": {"kind": "advise", "count": 1, "last_triggered_at": t2},
    }

    client = _FakeFirestoreClient()
    fs_store = FirestoreAdvisoryStatsStore(client=client)
    fs_store.increment("suggest", now=t1)
    fs_store.increment("advise", now=t2)
    docs = client.collections[DEFAULT_ADVISORY_STATS_COLLECTION]
    assert set(docs.keys()) == {"suggest", "advise"}
    assert "profile_id" not in docs["suggest"]
    assert docs["suggest"]["kind"] == "suggest"
    assert docs["suggest"]["last_triggered_at"] == t1
    assert docs["advise"]["kind"] == "advise"
    assert docs["advise"]["last_triggered_at"] == t2
