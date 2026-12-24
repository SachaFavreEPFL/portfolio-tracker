from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from portfolio_tracker.contracts import PushSubscriptionKeys, PushSubscriptionRecord
from portfolio_tracker.web_push import (
    DEFAULT_PUSH_REQUEST_TIMEOUT_SECONDS,
    VAPID_PRIVATE_KEY_ENV_VAR,
    VAPID_PUBLIC_KEY_ENV_VAR,
    VAPID_SUBJECT_ENV_VAR,
    FirestorePushSubscriptionStore,
    InMemoryPushSubscriptionStore,
    WebPushConfig,
    build_subscription_id,
    resolve_web_push_config,
    send_push_to_profile,
    validate_push_endpoint,
)


def _sample_record(endpoint: str, *, updated_at: datetime | None = None) -> PushSubscriptionRecord:
    ts = updated_at or datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    return PushSubscriptionRecord(
        id=build_subscription_id(endpoint),
        endpoint=endpoint,
        keys=PushSubscriptionKeys(p256dh="p256dh-key", auth="auth-key"),
        created_at=ts,
        updated_at=ts,
    )


def test_validate_push_endpoint_accepts_https_and_rejects_unsafe_urls() -> None:
    for valid in (
        "https://fcm.googleapis.com/fcm/send/abc123",
        "https://updates.push.services.mozilla.com/wpush/v2/abc123",
        "https://web.push.apple.com/abc123",
        "https://wns2-bl2p.notify.windows.com/w/?token=abc",
    ):
        assert validate_push_endpoint(f"  {valid}  ") == valid

    for bad in (
        "",
        "http://fcm.googleapis.com/fcm/send/abc",
        "https://localhost/push",
        "https://127.0.0.1/push",
        "https://10.0.0.1/push",
        "https://0.0.0.0/push",
        "https://8.8.8.8/push",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://service.internal/push",
        "https://evil.example.com/push",
        "https://user:pass@fcm.googleapis.com/fcm/send/abc",
        "https://example.com/with space",
        "https://fcm.googleapis.com/" + ("a" * 2100),
    ):
        with pytest.raises(ValueError):
            validate_push_endpoint(bad)


def test_resolve_web_push_config_requires_all_three_env_vars() -> None:
    assert resolve_web_push_config(env={}) is None
    assert (
        resolve_web_push_config(
            env={
                VAPID_PUBLIC_KEY_ENV_VAR: "pub",
                VAPID_PRIVATE_KEY_ENV_VAR: "priv",
            }
        )
        is None
    )
    cfg = resolve_web_push_config(
        env={
            VAPID_PUBLIC_KEY_ENV_VAR: " pub ",
            VAPID_PRIVATE_KEY_ENV_VAR: " priv ",
            VAPID_SUBJECT_ENV_VAR: " mailto:test@example.com ",
        }
    )
    assert cfg == WebPushConfig(
        public_key="pub",
        private_key="priv",
        subject="mailto:test@example.com",
    )


def test_in_memory_push_store_upsert_cap_and_delete() -> None:
    store = InMemoryPushSubscriptionStore(max_per_profile=2)
    base_ts = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)

    r1 = _sample_record("https://fcm.googleapis.com/1", updated_at=base_ts)
    r2 = _sample_record("https://fcm.googleapis.com/2", updated_at=base_ts + timedelta(minutes=1))
    r3 = _sample_record("https://fcm.googleapis.com/3", updated_at=base_ts + timedelta(minutes=2))
    store.upsert("p1", r1)
    store.upsert("p1", r2)
    store.upsert("p1", r3)

    listed = store.list_for_profile("p1")
    assert [r.id for r in listed] == [r3.id, r2.id]
    assert store.delete_by_endpoint("p1", r2.endpoint) is True
    assert store.delete_by_endpoint("p1", r2.endpoint) is False


def test_send_push_to_profile_sends_and_cleans_up_expired_subscriptions() -> None:
    store = InMemoryPushSubscriptionStore()
    ok_rec = _sample_record("https://fcm.googleapis.com/ok")
    gone_rec = _sample_record("https://fcm.googleapis.com/gone")
    err_rec = _sample_record("https://fcm.googleapis.com/err")
    store.upsert("p1", ok_rec)
    store.upsert("p1", gone_rec)
    store.upsert("p1", err_rec)

    sent_endpoints: list[str] = []
    seen_timeouts: list[Any] = []

    def fake_sender(**kwargs: Any) -> None:
        seen_timeouts.append(kwargs.get("timeout"))
        endpoint = kwargs["subscription_info"]["endpoint"]
        if endpoint == ok_rec.endpoint:
            sent_endpoints.append(endpoint)
            return
        if endpoint == gone_rec.endpoint:
            exc = RuntimeError("gone")
            exc.response = SimpleNamespace(status_code=410)  # type: ignore[attr-defined]
            raise exc
        exc = RuntimeError("server error")
        exc.response = SimpleNamespace(status_code=500)  # type: ignore[attr-defined]
        raise exc

    config = WebPushConfig(
        public_key="pub",
        private_key="priv",
        subject="mailto:test@example.com",
    )
    sent, removed = send_push_to_profile(
        store,
        "p1",
        title="Alerte",
        body="Test push",
        config=config,
        sender=fake_sender,
    )

    assert sent == 1
    assert removed == 1
    assert sent_endpoints == [ok_rec.endpoint]
    assert seen_timeouts == [DEFAULT_PUSH_REQUEST_TIMEOUT_SECONDS] * 3
    remaining_ids = {rec.id for rec in store.list_for_profile("p1")}
    assert gone_rec.id not in remaining_ids
    assert ok_rec.id in remaining_ids
    assert err_rec.id in remaining_ids


def test_firestore_push_store_upsert_uses_transaction_and_timeouts() -> None:
    docs_by_path: dict[str, dict[str, Any]] = {}
    recorded_timeouts: list[tuple[str, float | None]] = []
    txn_ops: list[tuple[str, str]] = []

    class _FakeSnapshot:
        def __init__(self, doc_id: str, data: dict[str, Any] | None) -> None:
            self.id = doc_id
            self._data = data
            self.exists = data is not None

        def to_dict(self) -> dict[str, Any] | None:
            return dict(self._data) if self._data is not None else None

    class _FakeDocRef:
        def __init__(self, path: str, doc_id: str) -> None:
            self.path = path
            self.id = doc_id

        def get(self, *, transaction: Any = None, timeout: float | None = None) -> _FakeSnapshot:
            recorded_timeouts.append(("get", timeout))
            return _FakeSnapshot(self.id, docs_by_path.get(self.path))

        def delete(self, *, timeout: float | None = None) -> None:
            recorded_timeouts.append(("delete", timeout))
            docs_by_path.pop(self.path, None)

    class _FakeCollection:
        def __init__(self, prefix: str) -> None:
            self._prefix = prefix

        def document(self, doc_id: str) -> Any:
            if self._prefix == "profiles":
                return _FakeProfileDoc(f"{self._prefix}/{doc_id}")
            return _FakeDocRef(f"{self._prefix}/{doc_id}", doc_id)

        def stream(
            self, *, transaction: Any = None, timeout: float | None = None
        ) -> list[_FakeSnapshot]:
            recorded_timeouts.append(("stream", timeout))
            prefix = f"{self._prefix}/"
            return [
                _FakeSnapshot(path.split("/")[-1], data)
                for path, data in docs_by_path.items()
                if path.startswith(prefix)
            ]

    class _FakeProfileDoc:
        def __init__(self, prefix: str) -> None:
            self._prefix = prefix

        def collection(self, name: str) -> _FakeCollection:
            return _FakeCollection(f"{self._prefix}/{name}")

    class _FakeTransaction:
        def set(self, doc_ref: _FakeDocRef, data: dict[str, Any]) -> None:
            txn_ops.append(("set", doc_ref.id))
            docs_by_path[doc_ref.path] = dict(data)

        def delete(self, doc_ref: _FakeDocRef) -> None:
            txn_ops.append(("delete", doc_ref.id))
            docs_by_path.pop(doc_ref.path, None)

    class _FakeClient:
        def collection(self, name: str) -> _FakeCollection:
            return _FakeCollection(name)

        def transaction(self) -> _FakeTransaction:
            return _FakeTransaction()

    store = FirestorePushSubscriptionStore(client=_FakeClient(), max_per_profile=2)
    base_ts = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    r1 = _sample_record("https://fcm.googleapis.com/1", updated_at=base_ts)
    r2 = _sample_record("https://fcm.googleapis.com/2", updated_at=base_ts + timedelta(minutes=1))
    r3 = _sample_record("https://fcm.googleapis.com/3", updated_at=base_ts + timedelta(minutes=2))

    store.upsert("p1", r1)
    store.upsert("p1", r2)
    # Met à jour r1 avec un updated_at plus récent : created_at d'origine doit être préservé.
    r1_updated = r1.model_copy(
        update={
            "created_at": base_ts + timedelta(minutes=5),
            "updated_at": base_ts + timedelta(minutes=5),
        }
    )
    stored = store.upsert("p1", r1_updated)
    assert stored.created_at == base_ts

    # L'ajout de r3 doit évincer r2 dans la même transaction.
    store.upsert("p1", r3)
    assert ("set", r3.id) in txn_ops
    assert ("delete", r2.id) in txn_ops
    listed = store.list_for_profile("p1")
    assert [rec.id for rec in listed] == [r1.id, r3.id]
    assert store.delete("p1", r3.id) is True
    assert store.delete("p1", r3.id) is False
    assert recorded_timeouts
    assert all(timeout is not None for _, timeout in recorded_timeouts)
