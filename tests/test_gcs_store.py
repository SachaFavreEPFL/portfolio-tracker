import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from portfolio_tracker.contracts import (
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
)
from portfolio_tracker.firestore_store import FirestorePortfolioStore
from portfolio_tracker.gcs_store import (
    CLOUD_RUN_SERVICE_ENV_VAR,
    DEFAULT_GCS_OBJECT_NAME,
    GCS_BUCKET_ENV_VAR,
    GCS_OBJECT_ENV_VAR,
    GcsPortfolioStore,
    GcsPreconditionError,
    GcsStoreError,
    GoogleAPIError,
    NotFound,
    PreconditionFailed,
    create_portfolio_store,
)
from portfolio_tracker.json_store import JsonPortfolioStore


class _FakeBlob:
    """Doublure déterministe d'un blob GCS sans appel réseau."""

    def __init__(
        self,
        *,
        text: str | None = None,
        generation: Any = None,
        reload_error: Exception | None = None,
        download_error: Exception | None = None,
        upload_error: Exception | None = None,
    ) -> None:
        self.text = text
        self.generation = generation
        self.reload_error = reload_error
        self.download_error = download_error
        self.upload_error = upload_error
        self.reload_calls = 0
        self.download_calls: list[dict[str, Any]] = []
        self.upload_calls: list[dict[str, Any]] = []

    def reload(self) -> None:
        self.reload_calls += 1
        if self.reload_error is not None:
            raise self.reload_error

    def download_as_text(
        self,
        *,
        encoding: str = "utf-8",
        if_generation_match: int | None = None,
    ) -> str:
        self.download_calls.append(
            {"encoding": encoding, "if_generation_match": if_generation_match}
        )
        if self.download_error is not None:
            raise self.download_error
        assert self.text is not None
        return self.text

    def upload_from_string(
        self,
        data: str,
        *,
        content_type: str | None = None,
        if_generation_match: int | None = None,
    ) -> None:
        self.upload_calls.append(
            {
                "data": data,
                "content_type": content_type,
                "if_generation_match": if_generation_match,
            }
        )
        if self.upload_error is not None:
            raise self.upload_error
        self.text = data


class _FakeBucket:
    def __init__(self, blob: _FakeBlob) -> None:
        self._blob = blob
        self.requested_objects: list[str] = []

    def blob(self, object_name: str) -> _FakeBlob:
        self.requested_objects.append(object_name)
        return self._blob


class _FakeClient:
    def __init__(self, blob: _FakeBlob) -> None:
        self._bucket = _FakeBucket(blob)
        self.requested_buckets: list[str] = []

    def bucket(self, bucket_name: str) -> _FakeBucket:
        self.requested_buckets.append(bucket_name)
        return self._bucket


def _sample_config() -> PreferencesConfig:
    return PreferencesConfig(
        profiles=[
            PortfolioProfile(
                id="sacha",
                name="Sacha",
                email="sacha@example.com",
                strategy="Croissance équilibrée long terme",
                max_position_pct=25.0,
                snapshot=PortfolioSnapshot(
                    updated_at=datetime(2026, 3, 15, 10, 30, tzinfo=UTC),
                    positions=[
                        PortfolioPosition(symbol="AAPL", shares=10.5, avg_cost=180.0),
                        PortfolioPosition(symbol="MSFT", shares=0.0),
                    ],
                    cash=2500.0,
                ),
            )
        ]
    )


def test_load_preferences_returns_empty_config_and_zero_when_not_found() -> None:
    blob = _FakeBlob(reload_error=NotFound("preferences.json absent"))
    client = _FakeClient(blob)
    store = GcsPortfolioStore("portfolio-bucket", client=client)

    config, generation = store.load_preferences()

    assert config == PreferencesConfig(profiles=[])
    assert generation == 0
    assert client.requested_buckets == ["portfolio-bucket"]
    assert client._bucket.requested_objects == [DEFAULT_GCS_OBJECT_NAME]
    assert blob.reload_calls == 1
    assert blob.download_calls == []


def test_load_preferences_returns_empty_if_deleted_between_reload_and_download() -> None:
    blob = _FakeBlob(generation=7, download_error=NotFound("supprimé entre-temps"))
    store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))

    config, generation = store.load_preferences()

    assert config == PreferencesConfig(profiles=[])
    assert generation == 0


def test_load_preferences_reads_valid_payload_and_generation() -> None:
    expected = _sample_config()
    payload = json.dumps(expected.model_dump(mode="json"), ensure_ascii=False)
    blob = _FakeBlob(text=payload, generation=1700000042)
    client = _FakeClient(blob)
    store = GcsPortfolioStore("portfolio-bucket", object_name="sacha.json", client=client)

    config, generation = store.load_preferences()

    assert config == expected
    assert generation == 1700000042
    assert isinstance(generation, int)
    assert client._bucket.requested_objects == ["sacha.json"]
    assert blob.download_calls == [{"encoding": "utf-8", "if_generation_match": 1700000042}]


def test_load_preferences_raises_on_missing_or_invalid_generation() -> None:
    for bad_generation in (None, True, False, -1, "abc"):
        blob = _FakeBlob(text='{"profiles": []}', generation=bad_generation)
        store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))
        with pytest.raises(GcsStoreError, match="generation"):
            store.load_preferences()


def test_load_preferences_raises_on_invalid_json() -> None:
    blob = _FakeBlob(text="{json invalide", generation=12)
    store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))

    with pytest.raises(GcsStoreError, match="JSON invalide"):
        store.load_preferences()


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_load_preferences_rejects_non_finite_json_constants(constant: str) -> None:
    raw = (
        '{"profiles": [{"id": "sacha", "name": "Sacha", "email": "sacha@example.com", '
        '"strategy": "Long terme", "max_position_pct": '
        f"{constant}"
        "}]}"
    )
    blob = _FakeBlob(text=raw, generation=5)
    store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))

    with pytest.raises(GcsStoreError, match="Constante JSON non finie"):
        store.load_preferences()


def test_load_preferences_raises_on_invalid_schema() -> None:
    blob = _FakeBlob(text='{"profiles": [{"id": "sacha"}]}', generation=5)
    store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))

    with pytest.raises(GcsStoreError, match="Configuration invalide"):
        store.load_preferences()


def test_load_preferences_raises_precondition_error_on_concurrent_change() -> None:
    blob = _FakeBlob(
        text='{"profiles": []}',
        generation=10,
        download_error=PreconditionFailed("412 mismatch"),
    )
    store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))

    with pytest.raises(GcsPreconditionError, match="412"):
        store.load_preferences()


def test_load_preferences_wraps_generic_gcs_and_network_errors() -> None:
    for error in (GoogleAPIError("503 service unavailable"), RuntimeError("timeout réseau")):
        blob = _FakeBlob(reload_error=error)
        store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))
        with pytest.raises(GcsStoreError):
            store.load_preferences()


def test_save_preferences_creates_object_with_generation_zero() -> None:
    blob = _FakeBlob()
    client = _FakeClient(blob)
    store = GcsPortfolioStore("portfolio-bucket", client=client)
    config = _sample_config()

    store.save_preferences(config, version_token=0)

    assert len(blob.upload_calls) == 1
    call = blob.upload_calls[0]
    assert call["content_type"] == "application/json"
    assert call["if_generation_match"] == 0
    assert call["data"].endswith("\n")
    assert "équilibrée" in call["data"]
    assert PreferencesConfig.model_validate_json(call["data"]) == config


@pytest.mark.parametrize("token", [42, "42", " 42 "])
def test_save_preferences_updates_object_with_generation_token(token: int | str) -> None:
    blob = _FakeBlob()
    store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))

    store.save_preferences(_sample_config(), version_token=token)

    assert len(blob.upload_calls) == 1
    assert blob.upload_calls[0]["if_generation_match"] == 42


def test_save_preferences_raises_precondition_error_on_412_conflict() -> None:
    blob = _FakeBlob(upload_error=PreconditionFailed("412 generation mismatch"))
    store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))

    with pytest.raises(GcsPreconditionError, match="412"):
        store.save_preferences(_sample_config(), version_token=99)


def test_save_preferences_wraps_generic_gcs_and_auth_errors() -> None:
    for error in (GoogleAPIError("403 forbidden"), OSError("network unreachable")):
        blob = _FakeBlob(upload_error=error)
        store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))
        with pytest.raises(GcsStoreError):
            store.save_preferences(_sample_config(), version_token=1)


@pytest.mark.parametrize(
    "bad_token",
    [None, True, False, -1, "-1", "", "   ", "abc", "12.5", "²"],
)
def test_save_preferences_rejects_invalid_version_token(bad_token: Any) -> None:
    blob = _FakeBlob()
    store = GcsPortfolioStore("portfolio-bucket", client=_FakeClient(blob))

    with pytest.raises(ValueError, match="version_token"):
        store.save_preferences(_sample_config(), version_token=bad_token)
    assert blob.upload_calls == []


@pytest.mark.parametrize("bad_bucket", ["", "   ", None, 123])
def test_constructor_rejects_invalid_bucket_name(bad_bucket: Any) -> None:
    with pytest.raises(ValueError, match="bucket_name"):
        GcsPortfolioStore(bad_bucket, client=_FakeClient(_FakeBlob()))


@pytest.mark.parametrize("bad_object", ["", "   ", None, 123])
def test_constructor_rejects_invalid_object_name(bad_object: Any) -> None:
    with pytest.raises(ValueError, match="object_name"):
        GcsPortfolioStore("portfolio-bucket", object_name=bad_object, client=_FakeClient(_FakeBlob()))


def test_constructor_does_not_instantiate_default_client_lazily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def _fail_if_called() -> Any:
        nonlocal called
        called = True
        raise AssertionError("Le client par défaut ne doit pas être instancié dans __init__.")

    monkeypatch.setattr("portfolio_tracker.gcs_store._build_default_storage_client", _fail_if_called)

    store = GcsPortfolioStore("portfolio-bucket")
    assert store.bucket_name == "portfolio-bucket"
    assert store.object_name == DEFAULT_GCS_OBJECT_NAME
    assert called is False


def test_gcs_portfolio_store_lazy_client_init_is_thread_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_count = 8
    barrier = threading.Barrier(worker_count)
    created_clients: list[_FakeClient] = []
    count_lock = threading.Lock()

    def _slow_build_client() -> _FakeClient:
        # Pause volontaire pour exposer toute race condition si le verrou manquait.
        time.sleep(0.02)
        client = _FakeClient(_FakeBlob(reload_error=NotFound("absent")))
        with count_lock:
            created_clients.append(client)
        return client

    monkeypatch.setattr(
        "portfolio_tracker.gcs_store._build_default_storage_client",
        _slow_build_client,
    )
    store = GcsPortfolioStore("portfolio-bucket")

    def _call_get_client() -> Any:
        barrier.wait()
        return store._get_client()

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        results = list(executor.map(lambda _: _call_get_client(), range(worker_count)))

    assert len(created_clients) == 1
    assert all(result is created_clients[0] for result in results)


def test_create_portfolio_store_selects_json_when_bucket_unset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(GCS_BUCKET_ENV_VAR, raising=False)
    monkeypatch.delenv(GCS_OBJECT_ENV_VAR, raising=False)
    target = tmp_path / "prefs.json"

    store = create_portfolio_store(json_path=target)

    assert isinstance(store, JsonPortfolioStore)
    assert store.path == target


def test_create_portfolio_store_selects_json_when_bucket_env_is_blank(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "   ")
    target = tmp_path / "prefs.json"

    store = create_portfolio_store(json_path=target)

    assert isinstance(store, JsonPortfolioStore)
    assert store.path == target


def test_create_portfolio_store_selects_gcs_from_env_with_default_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "my-prod-bucket")
    monkeypatch.delenv(GCS_OBJECT_ENV_VAR, raising=False)
    client = _FakeClient(_FakeBlob())

    store = create_portfolio_store(client=client)

    assert isinstance(store, GcsPortfolioStore)
    assert store.bucket_name == "my-prod-bucket"
    assert store.object_name == DEFAULT_GCS_OBJECT_NAME


def test_create_portfolio_store_respects_gcs_object_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "my-prod-bucket")
    monkeypatch.setenv(GCS_OBJECT_ENV_VAR, "sacha.json")
    client = _FakeClient(_FakeBlob())

    store = create_portfolio_store(client=client)

    assert isinstance(store, GcsPortfolioStore)
    assert store.bucket_name == "my-prod-bucket"
    assert store.object_name == "sacha.json"


def test_create_portfolio_store_explicit_args_override_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "env-bucket")
    monkeypatch.setenv(GCS_OBJECT_ENV_VAR, "env.json")
    client = _FakeClient(_FakeBlob())

    store = create_portfolio_store(
        bucket_name="arg-bucket",
        object_name="arg.json",
        client=client,
    )

    assert isinstance(store, GcsPortfolioStore)
    assert store.bucket_name == "arg-bucket"
    assert store.object_name == "arg.json"


def test_create_portfolio_store_refuses_local_fallback_on_cloud_run_without_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(GCS_BUCKET_ENV_VAR, raising=False)
    monkeypatch.delenv("PORTFOLIO_FIRESTORE_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.setenv(CLOUD_RUN_SERVICE_ENV_VAR, "portfolio-tracker")

    store = create_portfolio_store()

    assert isinstance(store, FirestorePortfolioStore)
    assert not isinstance(store, JsonPortfolioStore)

    with pytest.raises(GcsStoreError, match=GCS_BUCKET_ENV_VAR):
        create_portfolio_store(require_gcs=True)


def test_create_portfolio_store_allows_cloud_run_when_bucket_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "prod-bucket")
    monkeypatch.setenv(CLOUD_RUN_SERVICE_ENV_VAR, "portfolio-tracker")
    client = _FakeClient(_FakeBlob())

    store = create_portfolio_store(client=client)

    assert isinstance(store, GcsPortfolioStore)
    assert store.bucket_name == "prod-bucket"


def test_create_portfolio_store_respects_explicit_require_gcs_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(GCS_BUCKET_ENV_VAR, raising=False)
    monkeypatch.delenv(CLOUD_RUN_SERVICE_ENV_VAR, raising=False)

    with pytest.raises(GcsStoreError, match=GCS_BUCKET_ENV_VAR):
        create_portfolio_store(require_gcs=True)
