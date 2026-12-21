import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from portfolio_tracker.contracts import (
    CatalogEntry,
    StockCatalogStore,
    StockData,
    StockEvaluation,
    expected_verdict_for_score,
)
from portfolio_tracker.firestore_store import FirestoreCatalogStore
from portfolio_tracker.gcs_catalog import (
    CATALOG_DIR_ENV_VAR,
    CATALOG_MAX_AGE_HOURS_ENV_VAR,
    DEFAULT_CATALOG_MAX_AGE,
    DEFAULT_GCS_CATALOG_PREFIX,
    GCS_CATALOG_PREFIX_ENV_VAR,
    GcsCatalogStore,
    JsonCatalogStore,
    create_catalog_store,
    is_catalog_entry_fresh,
    resolve_catalog_max_age,
)
from portfolio_tracker.gcs_store import (
    CLOUD_RUN_SERVICE_ENV_VAR,
    GCS_BUCKET_ENV_VAR,
    GcsPreconditionError,
    GcsStoreError,
    GoogleAPIError,
    NotFound,
    PreconditionFailed,
)
from portfolio_tracker.json_store import JsonStoreError


def _sample_entry(
    symbol: str = "AAPL",
    *,
    price: float = 195.5,
    score: int = 82,
    updated_at: datetime | None = None,
) -> CatalogEntry:
    verdict = expected_verdict_for_score(score)
    return CatalogEntry(
        symbol=symbol,
        stock=StockData(
            symbol=symbol.strip().upper(),
            name=f"{symbol.strip().upper()} Corp.",
            currency="USD",
            price=price,
            trailing_pe=28.4,
            profit_margins=0.25,
        ),
        evaluation=StockEvaluation(
            symbol=symbol.strip().upper(),
            verdict=verdict,
            score=score,
            comment="Croissance régulière et bilans très solides.",
            summary="Leader technologique à forte génération de trésorerie.",
            strengths=["Écosystème fidèle", "Marges élevées"],
            risks=["Valorisation exigeante"],
            model="gemini-2.5-flash",
            sources=["https://example.com/report"],
        ),
        updated_at=updated_at or datetime(2026, 4, 10, 8, 0, tzinfo=UTC),
    )


class _FakeBlob:
    """Doublure en mémoire d'un blob GCS pour le catalogue."""

    def __init__(self, name: str, storage: dict[str, str], bucket: "_FakeBucket") -> None:
        self.name = name
        self._storage = storage
        self._bucket = bucket

    def download_as_text(self, *, encoding: str = "utf-8") -> str:
        self._bucket.download_calls.append({"name": self.name, "encoding": encoding})
        if self._bucket.download_error is not None:
            raise self._bucket.download_error
        if self.name not in self._storage:
            raise NotFound(f"{self.name} absent")
        return self._storage[self.name]

    def upload_from_string(self, data: str, *, content_type: str | None = None) -> None:
        self._bucket.upload_calls.append(
            {"name": self.name, "data": data, "content_type": content_type}
        )
        if self._bucket.upload_error is not None:
            raise self._bucket.upload_error
        self._storage[self.name] = data

    def delete(self) -> None:
        self._bucket.delete_calls.append(self.name)
        if self._bucket.delete_error is not None:
            raise self._bucket.delete_error
        if self.name not in self._storage:
            raise NotFound(f"{self.name} absent")
        del self._storage[self.name]


class _FakeBucket:
    """Doublure en mémoire d'un bucket GCS exposant bucket.list_blobs."""

    def __init__(
        self,
        initial_objects: dict[str, str] | None = None,
        *,
        download_error: Exception | None = None,
        upload_error: Exception | None = None,
        delete_error: Exception | None = None,
        list_error: Exception | None = None,
    ) -> None:
        self.objects: dict[str, str] = dict(initial_objects or {})
        self.download_error = download_error
        self.upload_error = upload_error
        self.delete_error = delete_error
        self.list_error = list_error
        self.requested_objects: list[str] = []
        self.download_calls: list[dict[str, Any]] = []
        self.upload_calls: list[dict[str, Any]] = []
        self.delete_calls: list[str] = []
        self.list_calls: list[str] = []

    def blob(self, object_name: str) -> _FakeBlob:
        self.requested_objects.append(object_name)
        return _FakeBlob(object_name, self.objects, self)

    def list_blobs(self, *, prefix: str = "") -> list[_FakeBlob]:
        self.list_calls.append(prefix)
        if self.list_error is not None:
            raise self.list_error
        return [
            _FakeBlob(name, self.objects, self)
            for name in sorted(self.objects)
            if name.startswith(prefix)
        ]


class _FakeClient:
    """Doublure en mémoire d'un client GCS."""

    def __init__(self, bucket: _FakeBucket | None = None) -> None:
        self.fake_bucket = bucket or _FakeBucket()
        self.requested_buckets: list[str] = []

    def bucket(self, bucket_name: str) -> _FakeBucket:
        self.requested_buckets.append(bucket_name)
        return self.fake_bucket


class _FakeBucketNoList:
    """Bucket minimal sans list_blobs pour vérifier le repli sur client.list_blobs."""

    def __init__(self, storage: dict[str, str]) -> None:
        self.objects = storage
        self.requested_objects: list[str] = []

    def blob(self, object_name: str) -> Any:
        self.requested_objects.append(object_name)
        return type("_SimpleBlob", (), {"name": object_name})()


class _FakeClientWithListBlobs:
    """Client GCS qui expose list_blobs(bucket_name, prefix=...) lorsque bucket ne l'a pas."""

    def __init__(self, initial_objects: dict[str, str]) -> None:
        self.objects = dict(initial_objects)
        self._bucket = _FakeBucketNoList(self.objects)
        self.list_calls: list[tuple[str, str]] = []

    def bucket(self, bucket_name: str) -> _FakeBucketNoList:
        return self._bucket

    def list_blobs(self, bucket_name: str, *, prefix: str = "") -> list[Any]:
        self.list_calls.append((bucket_name, prefix))
        return [
            type("_NamedBlob", (), {"name": name})()
            for name in sorted(self.objects)
            if name.startswith(prefix)
        ]


# ---------------------------------------------------------------------------
# 1. CatalogEntry (contracts.py)
# ---------------------------------------------------------------------------


def test_catalog_entry_valid_creation_and_symbol_normalization() -> None:
    entry = _sample_entry("  brk.b  ")

    assert entry.symbol == "BRK.B"
    assert entry.stock.symbol == "BRK.B"
    assert entry.evaluation is not None
    assert entry.evaluation.score == 82
    assert entry.updated_at == datetime(2026, 4, 10, 8, 0, tzinfo=UTC)


def test_catalog_entry_is_immutable() -> None:
    entry = _sample_entry("AAPL")

    with pytest.raises(ValidationError):
        entry.symbol = "MSFT"  # type: ignore[misc]


@pytest.mark.parametrize(
    "bad_symbol",
    [
        "",
        "   ",
        "AAPL/MSFT",
        "AAPL MSFT",
        "A" * 17,
        "AAPL$",
        ".",
        "..",
        ".FOO",
        "A..B",
        None,
        123,
    ],
)
def test_catalog_entry_rejects_invalid_symbol(bad_symbol: Any) -> None:
    valid = _sample_entry("AAPL")

    with pytest.raises(ValidationError):
        CatalogEntry(
            symbol=bad_symbol,
            stock=valid.stock,
            evaluation=valid.evaluation,
            updated_at=valid.updated_at,
        )


@pytest.mark.parametrize("bad_price", [math.nan, math.inf, -math.inf])
def test_catalog_entry_rejects_non_finite_stock_values(bad_price: float) -> None:
    with pytest.raises(ValidationError):
        _sample_entry("AAPL", price=bad_price)


def test_catalog_entry_json_round_trip() -> None:
    entry = _sample_entry("MC.PA")

    raw_json = entry.model_dump_json()
    restored = CatalogEntry.model_validate_json(raw_json)

    assert restored == entry


# ---------------------------------------------------------------------------
# 2. JsonCatalogStore (gcs_catalog.py)
# ---------------------------------------------------------------------------


def test_json_catalog_store_conforms_to_protocol(tmp_path: Path) -> None:
    store: StockCatalogStore = JsonCatalogStore(directory=tmp_path / "catalog")

    assert store.list_symbols() == set()
    assert store.get_entry("AAPL") is None


def test_json_catalog_store_round_trip(tmp_path: Path) -> None:
    store = JsonCatalogStore(directory=tmp_path / "catalog")
    aapl = _sample_entry("AAPL")
    msft = _sample_entry("MSFT", price=420.0, score=75)

    store.save_entry(aapl)
    store.save_entry(msft)

    assert store.get_entry("aapl") == aapl
    assert store.get_entry(" msft ") == msft
    assert store.list_symbols() == {"AAPL", "MSFT"}

    store.delete_entry(" aapl ")
    assert store.get_entry("AAPL") is None
    assert store.list_symbols() == {"MSFT"}


def test_json_catalog_store_get_and_delete_missing_symbol(tmp_path: Path) -> None:
    store = JsonCatalogStore(directory=tmp_path / "missing-dir")

    assert store.get_entry("NVDA") is None
    assert store.list_symbols() == set()
    # Idempotent : aucune exception sur suppression d'un symbole absent.
    store.delete_entry("NVDA")


def test_json_catalog_store_atomic_write_leaves_no_temp_files_and_overwrites(
    tmp_path: Path,
) -> None:
    catalog_dir = tmp_path / "catalog"
    store = JsonCatalogStore(directory=catalog_dir)

    first = _sample_entry("AAPL", price=190.0, score=72)
    second = _sample_entry(
        "AAPL",
        price=210.0,
        score=85,
        updated_at=datetime(2026, 4, 11, 9, 30, tzinfo=UTC),
    )

    store.save_entry(first)
    store.save_entry(second)

    files = list(catalog_dir.iterdir())
    assert [f.name for f in files] == ["AAPL.json"]
    assert store.get_entry("AAPL") == second


def test_json_catalog_store_cleans_temp_file_on_replace_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_dir = tmp_path / "catalog"
    store = JsonCatalogStore(directory=catalog_dir)
    initial = _sample_entry("AAPL", price=190.0)
    store.save_entry(initial)

    def _fail_replace(src: Any, dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("portfolio_tracker.gcs_catalog.os.replace", _fail_replace)

    with pytest.raises(JsonStoreError, match="Impossible d'enregistrer"):
        store.save_entry(_sample_entry("AAPL", price=250.0))

    assert [f.name for f in catalog_dir.iterdir()] == ["AAPL.json"]
    assert store.get_entry("AAPL") == initial


@pytest.mark.parametrize(
    "bad_symbol",
    ["../x", "..", ".", ".hidden", "A..B", "dir/AAPL", "", "   ", 123],
)
def test_json_catalog_store_rejects_path_traversal_and_invalid_symbols(
    tmp_path: Path,
    bad_symbol: Any,
) -> None:
    store = JsonCatalogStore(directory=tmp_path / "catalog")

    with pytest.raises(ValueError):
        store.get_entry(bad_symbol)
    with pytest.raises(ValueError):
        store.delete_entry(bad_symbol)


@pytest.mark.parametrize("bad_catalog_symbol", [".", "..", ".HIDDEN", "A..B"])
def test_json_catalog_store_save_rejects_hidden_or_dotdot_symbol(
    tmp_path: Path,
    bad_catalog_symbol: str,
) -> None:
    store = JsonCatalogStore(directory=tmp_path / "catalog")
    valid = _sample_entry("AAPL")
    # model_construct contourne la validation CatalogEntry pour vérifier la garde du store.
    entry = CatalogEntry.model_construct(
        symbol=bad_catalog_symbol,
        stock=valid.stock,
        evaluation=valid.evaluation,
        updated_at=valid.updated_at,
    )

    with pytest.raises(ValueError, match="invalide"):
        store.save_entry(entry)


def test_json_catalog_store_list_symbols_ignores_hidden_and_invalid_files(
    tmp_path: Path,
) -> None:
    catalog_dir = tmp_path / "catalog"
    store = JsonCatalogStore(directory=catalog_dir)
    store.save_entry(_sample_entry("AAPL"))

    (catalog_dir / ".AAPL.json.tmp").write_text("{}", encoding="utf-8")
    (catalog_dir / ".hidden.json").write_text("{}", encoding="utf-8")
    (catalog_dir / "notes.txt").write_text("hello", encoding="utf-8")
    (catalog_dir / "A..B.json").write_text("{}", encoding="utf-8")
    (catalog_dir / "bad name.json").write_text("{}", encoding="utf-8")
    (catalog_dir / "SUB.json").mkdir()

    assert store.list_symbols() == {"AAPL"}


def test_json_catalog_store_raises_on_corrupted_json_or_invalid_schema(
    tmp_path: Path,
) -> None:
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir(parents=True)
    store = JsonCatalogStore(directory=catalog_dir)

    (catalog_dir / "AAPL.json").write_text("{json invalide", encoding="utf-8")
    with pytest.raises(JsonStoreError, match="Contenu JSON invalide"):
        store.get_entry("AAPL")

    (catalog_dir / "MSFT.json").write_text('{"symbol": "MSFT"}', encoding="utf-8")
    with pytest.raises(JsonStoreError, match="Entrée de catalogue invalide"):
        store.get_entry("MSFT")


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_json_catalog_store_rejects_non_finite_json_constants(
    tmp_path: Path,
    constant: str,
) -> None:
    catalog_dir = tmp_path / "catalog"
    store = JsonCatalogStore(directory=catalog_dir)
    store.save_entry(_sample_entry("AAPL", price=195.5))

    path = catalog_dir / "AAPL.json"
    corrupted = path.read_text(encoding="utf-8").replace("195.5", constant)
    path.write_text(corrupted, encoding="utf-8")

    with pytest.raises(JsonStoreError, match="Constante JSON non finie"):
        store.get_entry("AAPL")


# ---------------------------------------------------------------------------
# 3. GcsCatalogStore (gcs_catalog.py)
# ---------------------------------------------------------------------------


def test_gcs_catalog_store_conforms_to_protocol() -> None:
    store: StockCatalogStore = GcsCatalogStore("my-bucket", client=_FakeClient())

    assert store.list_symbols() == set()
    assert store.get_entry("AAPL") is None


def test_gcs_catalog_store_blob_naming_and_isolation_from_preferences() -> None:
    bucket = _FakeBucket(initial_objects={"preferences.json": '{"profiles": []}'})
    client = _FakeClient(bucket)
    store = GcsCatalogStore("portfolio-bucket", client=client)
    entry = _sample_entry("AAPL")

    store.save_entry(entry)

    assert store.prefix == DEFAULT_GCS_CATALOG_PREFIX
    assert "catalog/AAPL.json" in bucket.objects
    assert bucket.objects["preferences.json"] == '{"profiles": []}'
    assert store.list_symbols() == {"AAPL"}
    assert store.get_entry("aapl") == entry

    store.delete_entry("AAPL")
    assert "catalog/AAPL.json" not in bucket.objects
    assert bucket.objects["preferences.json"] == '{"profiles": []}'
    assert store.list_symbols() == set()


def test_gcs_catalog_store_custom_prefix_strips_extra_slashes() -> None:
    bucket = _FakeBucket()
    client = _FakeClient(bucket)
    store = GcsCatalogStore("portfolio-bucket", prefix="/prod/v2/catalog/", client=client)

    store.save_entry(_sample_entry("MC.PA"))

    assert store.prefix == "prod/v2/catalog"
    assert "prod/v2/catalog/MC.PA.json" in bucket.objects
    assert store.list_symbols() == {"MC.PA"}


def test_gcs_catalog_store_get_entry_returns_none_on_not_found() -> None:
    client = _FakeClient()
    store = GcsCatalogStore("portfolio-bucket", client=client)

    assert store.get_entry("NVDA") is None
    assert client.requested_buckets == ["portfolio-bucket"]
    assert client.fake_bucket.requested_objects == ["catalog/NVDA.json"]


def test_gcs_catalog_store_get_entry_raises_on_corrupted_json_or_schema() -> None:
    bucket = _FakeBucket(
        initial_objects={
            "catalog/AAPL.json": "{not valid json",
            "catalog/MSFT.json": '{"symbol": "MSFT"}',
        }
    )
    store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))

    with pytest.raises(GcsStoreError, match="Contenu JSON invalide"):
        store.get_entry("AAPL")

    with pytest.raises(GcsStoreError, match="Entrée de catalogue invalide"):
        store.get_entry("MSFT")


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_gcs_catalog_store_get_entry_rejects_non_finite_json_constants(
    constant: str,
) -> None:
    valid_json = json.dumps(_sample_entry("AAPL", price=195.5).model_dump(mode="json"))
    bucket = _FakeBucket(
        initial_objects={"catalog/AAPL.json": valid_json.replace("195.5", constant)}
    )
    store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))

    with pytest.raises(GcsStoreError, match="Constante JSON non finie"):
        store.get_entry("AAPL")


def test_gcs_catalog_store_get_entry_wraps_gcs_errors() -> None:
    for error in (GoogleAPIError("503 unavailable"), RuntimeError("timeout")):
        bucket = _FakeBucket(download_error=error)
        store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))
        with pytest.raises(GcsStoreError):
            store.get_entry("AAPL")


def test_gcs_catalog_store_save_entry_uploads_json_with_content_type() -> None:
    bucket = _FakeBucket()
    store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))
    entry = _sample_entry("AAPL")

    store.save_entry(entry)

    assert len(bucket.upload_calls) == 1
    call = bucket.upload_calls[0]
    assert call["name"] == "catalog/AAPL.json"
    assert call["content_type"] == "application/json"
    assert call["data"].endswith("\n")
    assert "régulière" in call["data"]
    assert CatalogEntry.model_validate_json(call["data"]) == entry


def test_gcs_catalog_store_save_entry_wraps_gcs_errors() -> None:
    for error in (GoogleAPIError("403 forbidden"), OSError("network unreachable")):
        bucket = _FakeBucket(upload_error=error)
        store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))
        with pytest.raises(GcsStoreError):
            store.save_entry(_sample_entry("AAPL"))


def test_gcs_catalog_store_delete_entry_is_idempotent_on_not_found() -> None:
    bucket = _FakeBucket()
    store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))

    store.delete_entry("NVDA")
    assert bucket.delete_calls == ["catalog/NVDA.json"]


def test_gcs_catalog_store_delete_entry_wraps_gcs_errors() -> None:
    for error in (GoogleAPIError("500 internal error"), RuntimeError("connection reset")):
        bucket = _FakeBucket(delete_error=error)
        store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))
        with pytest.raises(GcsStoreError):
            store.delete_entry("AAPL")


def test_gcs_catalog_store_list_symbols_filters_valid_entries_with_bucket_list_blobs() -> None:
    bucket = _FakeBucket(
        initial_objects={
            "preferences.json": "{}",
            "catalog/AAPL.json": "{}",
            "catalog/brk.b.json": "{}",
            "catalog/sub/NVDA.json": "{}",
            "catalog/.hidden.json": "{}",
            "catalog/A..B.json": "{}",
            "catalog/bad sym.json": "{}",
            "catalog/README.txt": "info",
            "other/MSFT.json": "{}",
        }
    )
    store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))

    assert store.list_symbols() == {"AAPL", "BRK.B"}
    assert bucket.list_calls == ["catalog/"]


def test_gcs_catalog_store_list_symbols_falls_back_to_client_list_blobs() -> None:
    client = _FakeClientWithListBlobs(
        initial_objects={
            "preferences.json": "{}",
            "catalog/AAPL.json": "{}",
            "catalog/MSFT.json": "{}",
            "catalog/nested/TSLA.json": "{}",
            "catalog/.tmp.json": "{}",
        }
    )
    store = GcsCatalogStore("portfolio-bucket", client=client)

    assert store.list_symbols() == {"AAPL", "MSFT"}
    assert client.list_calls == [("portfolio-bucket", "catalog/")]


def test_gcs_catalog_store_list_symbols_wraps_gcs_errors() -> None:
    for error in (GoogleAPIError("503 list failed"), RuntimeError("boom")):
        bucket = _FakeBucket(list_error=error)
        store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(bucket))
        with pytest.raises(GcsStoreError):
            store.list_symbols()


@pytest.mark.parametrize("bad_bucket", ["", "   ", None, 123])
def test_gcs_catalog_store_rejects_invalid_bucket_name(bad_bucket: Any) -> None:
    with pytest.raises(ValueError, match="bucket_name"):
        GcsCatalogStore(bad_bucket, client=_FakeClient())


@pytest.mark.parametrize(
    "bad_prefix",
    ["", "   ", "/", "///", ".", "..", "a/../b", "a/./b", "a//b", None, 123],
)
def test_gcs_catalog_store_rejects_invalid_prefix(bad_prefix: Any) -> None:
    with pytest.raises(ValueError, match="prefix"):
        GcsCatalogStore("portfolio-bucket", prefix=bad_prefix, client=_FakeClient())


@pytest.mark.parametrize(
    "bad_symbol",
    ["../x", "..", ".", ".hidden", "A..B", "dir/AAPL", "", "   ", 123],
)
def test_gcs_catalog_store_rejects_invalid_symbol(bad_symbol: Any) -> None:
    store = GcsCatalogStore("portfolio-bucket", client=_FakeClient())

    with pytest.raises(ValueError):
        store.get_entry(bad_symbol)
    with pytest.raises(ValueError):
        store.delete_entry(bad_symbol)


def test_gcs_catalog_store_does_not_instantiate_default_client_in_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def _fail_if_called() -> Any:
        nonlocal called
        called = True
        raise AssertionError("Le client par défaut ne doit pas être instancié dans __init__.")

    monkeypatch.setattr(
        "portfolio_tracker.gcs_catalog._build_default_storage_client",
        _fail_if_called,
    )

    store = GcsCatalogStore("portfolio-bucket")
    assert store.bucket_name == "portfolio-bucket"
    assert store.prefix == DEFAULT_GCS_CATALOG_PREFIX
    assert called is False


def test_gcs_catalog_store_lazy_client_init_is_thread_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_count = 8
    barrier = threading.Barrier(worker_count)
    created_clients: list[_FakeClient] = []
    count_lock = threading.Lock()

    def _slow_build_client() -> _FakeClient:
        # Pause volontaire pour exposer toute race condition si le verrou manquait.
        time.sleep(0.02)
        client = _FakeClient()
        with count_lock:
            created_clients.append(client)
        return client

    monkeypatch.setattr(
        "portfolio_tracker.gcs_catalog._build_default_storage_client",
        _slow_build_client,
    )
    store = GcsCatalogStore("portfolio-bucket")

    def _call_get_client() -> Any:
        barrier.wait()
        return store._get_client()

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        results = list(executor.map(lambda _: _call_get_client(), range(worker_count)))

    assert len(created_clients) == 1
    assert all(result is created_clients[0] for result in results)


# ---------------------------------------------------------------------------
# 4. create_catalog_store() (gcs_catalog.py)
# ---------------------------------------------------------------------------


def test_create_catalog_store_selects_gcs_from_env_with_default_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "prod-bucket")
    monkeypatch.delenv(GCS_CATALOG_PREFIX_ENV_VAR, raising=False)
    client = _FakeClient()

    store = create_catalog_store(client=client)

    assert isinstance(store, GcsCatalogStore)
    assert store.bucket_name == "prod-bucket"
    assert store.prefix == DEFAULT_GCS_CATALOG_PREFIX


def test_create_catalog_store_respects_gcs_prefix_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "prod-bucket")
    monkeypatch.setenv(GCS_CATALOG_PREFIX_ENV_VAR, "/stocks/v1/")
    client = _FakeClient()

    store = create_catalog_store(client=client)

    assert isinstance(store, GcsCatalogStore)
    assert store.bucket_name == "prod-bucket"
    assert store.prefix == "stocks/v1"


def test_create_catalog_store_explicit_args_override_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "env-bucket")
    monkeypatch.setenv(GCS_CATALOG_PREFIX_ENV_VAR, "env-prefix")
    client = _FakeClient()

    store = create_catalog_store(
        bucket_name="arg-bucket",
        prefix="arg-prefix",
        client=client,
    )

    assert isinstance(store, GcsCatalogStore)
    assert store.bucket_name == "arg-bucket"
    assert store.prefix == "arg-prefix"


def test_create_catalog_store_selects_json_locally_with_explicit_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(GCS_BUCKET_ENV_VAR, raising=False)
    monkeypatch.delenv(CLOUD_RUN_SERVICE_ENV_VAR, raising=False)
    target = tmp_path / "local-catalog"

    store = create_catalog_store(directory=target)

    assert isinstance(store, JsonCatalogStore)
    assert store.directory == target


def test_create_catalog_store_selects_json_when_bucket_env_is_blank_and_respects_dir_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "   ")
    monkeypatch.delenv(CLOUD_RUN_SERVICE_ENV_VAR, raising=False)
    env_dir = tmp_path / "env-catalog"
    monkeypatch.setenv(CATALOG_DIR_ENV_VAR, str(env_dir))

    store = create_catalog_store()

    assert isinstance(store, JsonCatalogStore)
    assert store.directory == env_dir


def test_create_catalog_store_refuses_local_fallback_on_cloud_run_without_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(GCS_BUCKET_ENV_VAR, raising=False)
    monkeypatch.delenv("PORTFOLIO_FIRESTORE_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.setenv(CLOUD_RUN_SERVICE_ENV_VAR, "portfolio-tracker")

    store = create_catalog_store()

    assert isinstance(store, FirestoreCatalogStore)
    assert not isinstance(store, JsonCatalogStore)

    with pytest.raises(GcsStoreError, match=GCS_BUCKET_ENV_VAR):
        create_catalog_store(require_gcs=True)


def test_create_catalog_store_allows_cloud_run_when_bucket_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(GCS_BUCKET_ENV_VAR, "prod-bucket")
    monkeypatch.setenv(CLOUD_RUN_SERVICE_ENV_VAR, "portfolio-tracker")

    store = create_catalog_store(client=_FakeClient())

    assert isinstance(store, GcsCatalogStore)
    assert store.bucket_name == "prod-bucket"


def test_create_catalog_store_allows_explicit_directory_even_with_cloud_run_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(GCS_BUCKET_ENV_VAR, raising=False)
    monkeypatch.setenv(CLOUD_RUN_SERVICE_ENV_VAR, "portfolio-tracker")
    target = tmp_path / "explicit-dir"

    store = create_catalog_store(directory=target)

    assert isinstance(store, JsonCatalogStore)
    assert store.directory == target


def test_create_catalog_store_respects_explicit_require_gcs_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(GCS_BUCKET_ENV_VAR, raising=False)
    monkeypatch.delenv(CLOUD_RUN_SERVICE_ENV_VAR, raising=False)

    with pytest.raises(GcsStoreError, match=GCS_BUCKET_ENV_VAR):
        create_catalog_store(require_gcs=True)


def test_create_catalog_store_allows_require_gcs_false_on_cloud_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(GCS_BUCKET_ENV_VAR, raising=False)
    monkeypatch.setenv(CLOUD_RUN_SERVICE_ENV_VAR, "portfolio-tracker")
    monkeypatch.setenv(CATALOG_DIR_ENV_VAR, str(tmp_path / "fallback"))

    store = create_catalog_store(require_gcs=False)

    assert isinstance(store, JsonCatalogStore)
    assert store.directory == tmp_path / "fallback"


# ---------------------------------------------------------------------------
# 5. Fraîcheur et TTL du catalogue (resolve_catalog_max_age / is_catalog_entry_fresh)
# ---------------------------------------------------------------------------


def test_resolve_catalog_max_age_defaults_to_7_days_when_unset_or_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(CATALOG_MAX_AGE_HOURS_ENV_VAR, raising=False)
    assert resolve_catalog_max_age() == DEFAULT_CATALOG_MAX_AGE
    assert DEFAULT_CATALOG_MAX_AGE == timedelta(days=7)

    monkeypatch.setenv(CATALOG_MAX_AGE_HOURS_ENV_VAR, "   ")
    assert resolve_catalog_max_age() == DEFAULT_CATALOG_MAX_AGE


def test_resolve_catalog_max_age_reads_valid_env_and_prefers_explicit_arg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CATALOG_MAX_AGE_HOURS_ENV_VAR, " 24.5 ")
    assert resolve_catalog_max_age() == timedelta(hours=24.5)

    # L'argument explicite prime sur la variable d'environnement (même invalide).
    monkeypatch.setenv(CATALOG_MAX_AGE_HOURS_ENV_VAR, "invalid")
    assert resolve_catalog_max_age(timedelta(hours=6)) == timedelta(hours=6)


@pytest.mark.parametrize(
    "bad_env",
    ["abc", "0", "-12", "nan", "inf", "-inf", "1e309", "1e15"],
)
def test_resolve_catalog_max_age_rejects_invalid_env_values(
    monkeypatch: pytest.MonkeyPatch,
    bad_env: str,
) -> None:
    monkeypatch.setenv(CATALOG_MAX_AGE_HOURS_ENV_VAR, bad_env)

    with pytest.raises(ValueError, match=CATALOG_MAX_AGE_HOURS_ENV_VAR):
        resolve_catalog_max_age()


@pytest.mark.parametrize("bad_max_age", [timedelta(0), timedelta(seconds=-1)])
def test_resolve_catalog_max_age_rejects_non_positive_explicit_arg(
    bad_max_age: timedelta,
) -> None:
    with pytest.raises(ValueError, match="max_age"):
        resolve_catalog_max_age(bad_max_age)


def test_is_catalog_entry_fresh_boundaries_and_future_dates() -> None:
    now = datetime(2026, 4, 17, 8, 0, tzinfo=UTC)
    max_age = timedelta(days=7)

    # Exactement à l'instant courant (âge == 0) : frais.
    just_updated = _sample_entry("AAPL", updated_at=now)
    assert is_catalog_entry_fresh(just_updated, now=now, max_age=max_age) is True

    # Strictement inférieur à max_age : frais.
    almost_expired = _sample_entry("AAPL", updated_at=now - max_age + timedelta(seconds=1))
    assert is_catalog_entry_fresh(almost_expired, now=now, max_age=max_age) is True

    # Borne exacte (age == max_age) : expiré.
    at_boundary = _sample_entry("AAPL", updated_at=now - max_age)
    assert is_catalog_entry_fresh(at_boundary, now=now, max_age=max_age) is False

    # Au-delà de max_age : expiré.
    expired = _sample_entry("AAPL", updated_at=now - max_age - timedelta(hours=1))
    assert is_catalog_entry_fresh(expired, now=now, max_age=max_age) is False

    # Date future (age < 0) : rejetée comme non fraîche.
    future = _sample_entry("AAPL", updated_at=now + timedelta(seconds=1))
    assert is_catalog_entry_fresh(future, now=now, max_age=max_age) is False


def test_is_catalog_entry_fresh_normalizes_naive_and_offset_datetimes_to_utc() -> None:
    max_age = timedelta(hours=24)
    now_utc = datetime(2026, 4, 17, 12, 0, tzinfo=UTC)
    now_naive = datetime(2026, 4, 17, 12, 0)

    # updated_at naïf interprété comme UTC face à now UTC.
    naive_fresh = _sample_entry("AAPL", updated_at=datetime(2026, 4, 16, 13, 0))
    naive_expired = _sample_entry("AAPL", updated_at=datetime(2026, 4, 16, 11, 59))
    assert is_catalog_entry_fresh(naive_fresh, now=now_utc, max_age=max_age) is True
    assert is_catalog_entry_fresh(naive_expired, now=now_utc, max_age=max_age) is False

    # updated_at UTC face à now naïf.
    utc_fresh = _sample_entry("AAPL", updated_at=datetime(2026, 4, 17, 10, 0, tzinfo=UTC))
    assert is_catalog_entry_fresh(utc_fresh, now=now_naive, max_age=max_age) is True

    # updated_at avec fuseau UTC+2 : 13:00+02:00 == 11:00 UTC (âge = 1h -> frais).
    tz_plus_2 = timezone(timedelta(hours=2))
    offset_fresh = _sample_entry("AAPL", updated_at=datetime(2026, 4, 17, 13, 0, tzinfo=tz_plus_2))
    assert is_catalog_entry_fresh(offset_fresh, now=now_utc, max_age=max_age) is True

    # 15:00+02:00 == 13:00 UTC > 12:00 UTC (date future -> rejetée).
    offset_future = _sample_entry("AAPL", updated_at=datetime(2026, 4, 17, 15, 0, tzinfo=tz_plus_2))
    assert is_catalog_entry_fresh(offset_future, now=now_utc, max_age=max_age) is False


@pytest.mark.parametrize("bad_max_age", [timedelta(0), timedelta(hours=-1)])
def test_is_catalog_entry_fresh_rejects_non_positive_max_age(bad_max_age: timedelta) -> None:
    now = datetime(2026, 4, 17, 12, 0, tzinfo=UTC)
    entry = _sample_entry("AAPL", updated_at=now)

    with pytest.raises(ValueError, match="max_age"):
        is_catalog_entry_fresh(entry, now=now, max_age=bad_max_age)


def test_is_catalog_entry_fresh_supports_etf_max_age_and_preserves_baseline() -> None:
    from portfolio_tracker.contracts import EvaluationBaseline, merge_catalog_market_data

    now = datetime(2026, 4, 17, 12, 0, tzinfo=UTC)
    etf_stock = StockData(symbol="CW8.PA", name="MSCI World", price=500.0, quote_type="ETF")
    etf_entry = _sample_entry("CW8.PA", updated_at=now - timedelta(days=40)).model_copy(
        update={
            "stock": etf_stock,
            "evaluation_baseline": EvaluationBaseline.from_stock(etf_stock),
        }
    )

    assert (
        is_catalog_entry_fresh(
            etf_entry,
            now=now,
            max_age=timedelta(days=15),
            etf_max_age=timedelta(days=60),
        )
        is True
    )
    assert (
        is_catalog_entry_fresh(
            etf_entry,
            now=now,
            max_age=timedelta(days=15),
            etf_max_age=timedelta(days=30),
        )
        is False
    )
    with pytest.raises(ValueError, match="etf_max_age"):
        is_catalog_entry_fresh(
            etf_entry,
            now=now,
            max_age=timedelta(days=15),
            etf_max_age=timedelta(0),
        )

    # merge_catalog_market_data doit préserver evaluation_baseline existant.
    newer_stock = etf_stock.model_copy(update={"price": 512.0})
    merged = merge_catalog_market_data(etf_entry, newer_stock, updated_at=now)
    assert merged.stock.price == 512.0
    assert merged.evaluation_baseline == etf_entry.evaluation_baseline
    assert merged.evaluation_baseline is not None and merged.evaluation_baseline.price == 500.0


def test_gcs_catalog_store_save_entry_cas_conflict_retries_and_raises_precondition_error() -> None:
    class _CasBlob:
        def __init__(self, generations: list[int], fail_count: int) -> None:
            self._generations = generations
            self._fail_count = fail_count
            self.generation: int | None = None
            self.upload_generations: list[int | None] = []
            self.reload_calls = 0

        def reload(self) -> None:
            idx = min(self.reload_calls, len(self._generations) - 1)
            self.generation = self._generations[idx]
            self.reload_calls += 1

        def upload_from_string(
            self,
            data: str,
            *,
            content_type: str | None = None,
            if_generation_match: int | None = None,
        ) -> None:
            del data, content_type
            self.upload_generations.append(if_generation_match)
            if len(self.upload_generations) <= self._fail_count:
                raise PreconditionFailed("412 generation mismatch")

    class _CasBucket:
        def __init__(self, blob: _CasBlob) -> None:
            self._blob = blob

        def blob(self, object_name: str) -> _CasBlob:
            assert object_name == "catalog/AAPL.json"
            return self._blob

    # 1er essai en conflit (412) puis succès au 2e essai avec la nouvelle génération
    retry_blob = _CasBlob(generations=[10, 11], fail_count=1)
    retry_store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(_CasBucket(retry_blob)))  # type: ignore[arg-type]
    retry_store.save_entry(_sample_entry("AAPL"))
    assert retry_blob.upload_generations == [10, 11]
    assert retry_blob.reload_calls == 2

    # 5 conflits consécutifs -> lève GcsPreconditionError
    exhausted_blob = _CasBlob(generations=[20, 21, 22, 23, 24], fail_count=5)
    exhausted_store = GcsCatalogStore(
        "portfolio-bucket", client=_FakeClient(_CasBucket(exhausted_blob))  # type: ignore[arg-type]
    )
    with pytest.raises(GcsPreconditionError, match="Conflit de version"):
        exhausted_store.save_entry(_sample_entry("AAPL"))
    assert exhausted_blob.upload_generations == [20, 21, 22, 23, 24]


def test_gcs_catalog_store_update_evaluation_preserves_newer_market_data_and_retries_cas() -> None:
    old_market_dt = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    newer_market_dt = datetime(2026, 12, 18, 10, 5, tzinfo=UTC)
    eval_dt = datetime(2026, 12, 18, 10, 6, tzinfo=UTC)

    stale_stock = StockData(symbol="AAPL", name="Apple Inc.", price=200.0, currency="USD")
    newer_stock = StockData(symbol="AAPL", name="Apple Inc.", price=225.0, currency="USD")
    initial_entry = CatalogEntry(
        symbol="AAPL",
        stock=stale_stock,
        evaluation=None,
        updated_at=old_market_dt,
        market_updated_at=old_market_dt,
        evaluation_updated_at=None,
    )
    concurrent_entry = CatalogEntry(
        symbol="AAPL",
        stock=newer_stock,
        evaluation=None,
        updated_at=newer_market_dt,
        market_updated_at=newer_market_dt,
        evaluation_updated_at=None,
    )
    new_eval = _sample_entry("AAPL").evaluation
    assert new_eval is not None

    class _EvalCasBlob:
        def __init__(self) -> None:
            self.generation = 10
            self.payloads = [
                initial_entry.model_dump_json(),
                concurrent_entry.model_dump_json(),
            ]
            self.reload_calls = 0
            self.upload_generations: list[int | None] = []
            self.uploaded_payload: str | None = None

        def reload(self) -> None:
            self.generation = 10 + self.reload_calls
            self.reload_calls += 1

        def download_as_text(
            self,
            *,
            encoding: str = "utf-8",
            if_generation_match: int | None = None,
        ) -> str:
            _ = (encoding, if_generation_match)
            idx = min(self.reload_calls - 1, len(self.payloads) - 1)
            return self.payloads[idx]

        def upload_from_string(
            self,
            data: str,
            *,
            content_type: str | None = None,
            if_generation_match: int | None = None,
        ) -> None:
            _ = content_type
            self.upload_generations.append(if_generation_match)
            if len(self.upload_generations) == 1:
                raise PreconditionFailed("412 generation mismatch")
            self.uploaded_payload = data

    class _EvalCasBucket:
        def __init__(self, blob: _EvalCasBlob) -> None:
            self._blob = blob

        def blob(self, object_name: str) -> _EvalCasBlob:
            assert object_name == "catalog/AAPL.json"
            return self._blob

    blob = _EvalCasBlob()
    store = GcsCatalogStore("portfolio-bucket", client=_FakeClient(_EvalCasBucket(blob)))  # type: ignore[arg-type]

    saved = store.update_evaluation(
        stale_stock,
        new_eval,
        market_updated_at=old_market_dt,
        updated_at=eval_dt,
    )

    assert blob.reload_calls == 2
    assert blob.upload_generations == [10, 11]
    assert saved.stock == newer_stock
    assert saved.market_updated_at == newer_market_dt
    assert saved.evaluation == new_eval
    assert saved.evaluation_updated_at == eval_dt
    assert saved.updated_at == eval_dt
    assert blob.uploaded_payload is not None
    persisted = CatalogEntry.model_validate_json(blob.uploaded_payload)
    assert persisted == saved


def test_gcs_catalog_parses_string_generation_and_rejects_missing_generation() -> None:
    entry = _sample_entry("MSFT")

    class _StringGenBlob:
        def __init__(self, generation: Any) -> None:
            self.generation = generation
            self.upload_generations: list[int | None] = []

        def reload(self) -> None:
            return None

        def upload_from_string(
            self,
            data: str,
            *,
            content_type: str | None = None,
            if_generation_match: int | None = None,
        ) -> None:
            _ = (data, content_type)
            self.upload_generations.append(if_generation_match)

    class _SingleBlobBucket:
        def __init__(self, blob: _StringGenBlob) -> None:
            self._blob = blob

        def blob(self, _object_name: str) -> _StringGenBlob:
            return self._blob

    ok_blob = _StringGenBlob("42")
    store_ok = GcsCatalogStore("portfolio-bucket", client=_FakeClient(_SingleBlobBucket(ok_blob)))  # type: ignore[arg-type]
    store_ok.save_entry(entry)
    assert ok_blob.upload_generations == [42]

    bad_blob = _StringGenBlob(None)
    store_bad = GcsCatalogStore("portfolio-bucket", client=_FakeClient(_SingleBlobBucket(bad_blob)))  # type: ignore[arg-type]
    with pytest.raises(GcsStoreError, match="generation"):
        store_bad.save_entry(entry)
