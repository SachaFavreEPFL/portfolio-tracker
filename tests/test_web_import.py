"""Tests d'intégration FastAPI pour les endpoints d'import de portefeuille par capture."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from portfolio_tracker.catalog_store import CATALOG_DIR_ENV_VAR, JsonCatalogStore
from portfolio_tracker.contracts import (
    MAX_PORTFOLIO_POSITIONS,
    CatalogEntry,
    PortfolioPosition,
    PortfolioProfile,
    PortfolioSnapshot,
    PreferencesConfig,
    RawExtractedPosition,
    StockData,
    StockEvaluation,
)
from portfolio_tracker.firestore_store import InMemoryApiUsageStore
from portfolio_tracker.portfolio_import import MAX_IMPORT_IMAGE_BYTES, PortfolioImportError
from portfolio_tracker.web import (
    MAX_SYNC_EVAL_PER_IMPORT,
    PWA_SESSION_COOKIE_NAME,
    _sign_session_token,
    create_app,
)

_SESSION_SECRET = "test-session-secret-0123456789abcdef-very-strong"
_VALID_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_VALID_PNG_B64 = base64.b64encode(_VALID_PNG_BYTES).decode("ascii")


@pytest.fixture(autouse=True)
def _isolate_catalog_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(CATALOG_DIR_ENV_VAR, str(tmp_path / "catalog"))


class _FakePortfolioStore:
    def __init__(self, config: PreferencesConfig, version: int = 1) -> None:
        self.config = config
        self.version = version
        self.save_calls: list[tuple[PreferencesConfig, str | int | None]] = []

    def load_preferences(self) -> tuple[PreferencesConfig, int]:
        return self.config, self.version

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None:
        self.save_calls.append((config, version_token))
        self.config = config
        self.version += 1


class _FakeScreenshotExtractor:
    def __init__(
        self,
        rows: list[RawExtractedPosition] | None = None,
        *,
        fallback_map: dict[str, str | None] | None = None,
        extract_error: Exception | None = None,
    ) -> None:
        self.rows = rows or []
        self.fallback_map = fallback_map or {}
        self.extract_error = extract_error
        self.extract_calls: int = 0
        self.fallback_calls: list[list[RawExtractedPosition]] = []

    def extract_positions(
        self,
        image_bytes: bytes,
        mime_type: str,
    ) -> list[RawExtractedPosition]:
        self.extract_calls += 1
        assert image_bytes
        assert mime_type in {"image/png", "image/jpeg", "image/webp"}
        if self.extract_error is not None:
            raise self.extract_error
        return list(self.rows)

    def resolve_ambiguous_symbols(
        self,
        candidates: Sequence[RawExtractedPosition],
    ) -> dict[str, str | None]:
        self.fallback_calls.append(list(candidates))
        return dict(self.fallback_map)


class _FakeMarketData:
    def __init__(self, failing: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self.failing = failing or set()

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
        sym = symbol.strip().upper()
        self.calls.append(sym)
        if sym in self.failing:
            raise RuntimeError(f"yfinance failed for {sym} key=AIzaFakeSecret1234567890")
        return StockData(
            symbol=sym,
            name=f"{sym} Corp.",
            price=100.0,
            currency="USD",
            country="United States",
            sector="Technology",
        )


class _FakeEvaluator:
    def __init__(self, failing: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self.failing = failing or set()

    def evaluate(self, stock: StockData) -> StockEvaluation:
        self.calls.append(stock.symbol)
        if stock.symbol in self.failing:
            raise RuntimeError(f"Gemini error AIzaFakeSecret1234567890 on {stock.symbol}")
        return StockEvaluation(
            symbol=stock.symbol,
            score=75,
            verdict="ACHAT",
            comment="Bon dossier.",
            summary="Fondamentaux solides.",
            strengths=["Croissance"],
            risks=["Concurrence"],
            model="gemini-test",
        )


def _make_profile(
    profile_id: str = "alice",
    positions: list[PortfolioPosition] | None = None,
    cash: float = 500.0,
) -> PortfolioProfile:
    return PortfolioProfile(
        id=profile_id,
        name="Alice",
        email="alice@example.com",
        strategy="Croissance",
        base_currency="EUR",
        snapshot=PortfolioSnapshot(
            positions=positions or [],
            cash=cash,
            updated_at=datetime.now(UTC),
        ),
    )


def _auth_client(
    tmp_path: Path,
    *,
    profile: PortfolioProfile | None = None,
    extractor: _FakeScreenshotExtractor | None = None,
    market_data: _FakeMarketData | None = None,
    evaluator: _FakeEvaluator | None = None,
    catalog_store: JsonCatalogStore | None = None,
    usage_store: InMemoryApiUsageStore | None = None,
    authenticated: bool = True,
) -> tuple[TestClient, _FakePortfolioStore, JsonCatalogStore, InMemoryApiUsageStore]:
    prof = profile or _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[prof]))
    cat = catalog_store or JsonCatalogStore(directory=tmp_path / "catalog")
    usage = usage_store or InMemoryApiUsageStore()
    app = create_app(
        store=store,
        catalog_store=cat,
        api_usage_store=usage,
        market_data=market_data or _FakeMarketData(),
        evaluator=evaluator or _FakeEvaluator(),
        screenshot_extractor=extractor or _FakeScreenshotExtractor(),
        pwa_session_secret=_SESSION_SECRET,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    if authenticated:
        client.cookies.set(PWA_SESSION_COOKIE_NAME, _sign_session_token(prof.id, _SESSION_SECRET))
    return client, store, cat, usage


def test_preview_requires_authentication(tmp_path: Path) -> None:
    client, _store, _cat, _usage = _auth_client(tmp_path, authenticated=False)
    resp = client.post(
        "/api/portfolio/import/preview",
        json={"image_base64": _VALID_PNG_B64, "mime_type": "image/png", "mode": "merge"},
    )
    assert resp.status_code == 401


def test_preview_rejects_invalid_and_oversized_images(tmp_path: Path) -> None:
    client, store, _cat, _usage = _auth_client(tmp_path)

    bad_magic = base64.b64encode(b"NOT_A_PNG_AT_ALL").decode("ascii")
    resp_magic = client.post(
        "/api/portfolio/import/preview",
        json={"image_base64": bad_magic, "mime_type": "image/png", "mode": "merge"},
    )
    assert resp_magic.status_code == 400

    oversized_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"a" * MAX_IMPORT_IMAGE_BYTES).decode(
        "ascii"
    )
    resp_big = client.post(
        "/api/portfolio/import/preview",
        json={"image_base64": oversized_b64, "mime_type": "image/png", "mode": "merge"},
    )
    assert resp_big.status_code == 400
    assert store.save_calls == []


def test_preview_rate_limits_after_5_calls(tmp_path: Path) -> None:
    extractor = _FakeScreenshotExtractor(
        rows=[RawExtractedPosition(raw_name="Apple Inc.", raw_symbol="AAPL", shares=2.0)]
    )
    client, store, _cat, _usage = _auth_client(tmp_path, extractor=extractor)

    for _ in range(5):
        ok = client.post(
            "/api/portfolio/import/preview",
            json={"image_base64": _VALID_PNG_B64, "mime_type": "image/png", "mode": "merge"},
        )
        assert ok.status_code == 200

    limited = client.post(
        "/api/portfolio/import/preview",
        json={"image_base64": _VALID_PNG_B64, "mime_type": "image/png", "mode": "merge"},
    )
    assert limited.status_code == 429
    assert limited.headers.get("Retry-After")
    assert store.save_calls == []


def test_preview_skips_gemini_fallback_when_all_rows_match_and_does_not_mutate_db(
    tmp_path: Path,
) -> None:
    extractor = _FakeScreenshotExtractor(
        rows=[
            RawExtractedPosition(raw_name="Apple Inc.", raw_symbol="AAPL", shares=3.0),
        ]
    )
    client, store, _cat, usage = _auth_client(tmp_path, extractor=extractor)

    resp = client.post(
        "/api/portfolio/import/preview",
        json={"image_base64": _VALID_PNG_B64, "mime_type": "image/png", "mode": "merge"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "merge"
    assert len(data["rows"]) == 1
    assert data["rows"][0]["matched_symbol"] == "AAPL"
    assert data["rows"][0]["resolution_source"] == "deterministic"
    assert extractor.fallback_calls == []
    assert store.save_calls == []
    assert any(
        log.provider == "gemini" and log.operation == "portfolio_import_extract"
        for log in usage.logs
    )


def test_preview_calls_gemini_fallback_only_for_unresolved_rows(tmp_path: Path) -> None:
    unknown = RawExtractedPosition(raw_name="Mystere Corp XYZ", raw_symbol=None, shares=5.0)
    extractor = _FakeScreenshotExtractor(
        rows=[
            RawExtractedPosition(raw_name="Apple Inc.", raw_symbol="AAPL", shares=1.0),
            unknown,
        ],
        fallback_map={},
    )
    client, _store, _cat, usage = _auth_client(tmp_path, extractor=extractor)

    resp = client.post(
        "/api/portfolio/import/preview",
        json={"image_base64": _VALID_PNG_B64, "mime_type": "image/png", "mode": "merge"},
    )
    assert resp.status_code == 200
    assert len(extractor.fallback_calls) == 1
    assert len(extractor.fallback_calls[0]) == 1
    assert extractor.fallback_calls[0][0].raw_name == "Mystere Corp XYZ"
    assert any(
        log.provider == "gemini" and log.operation == "portfolio_import_resolve"
        for log in usage.logs
    )


def test_preview_maps_import_error_to_503_with_sanitized_message(tmp_path: Path) -> None:
    fake_secret = "AIzaFakeSecretValue1234567890"
    extractor = _FakeScreenshotExtractor(
        extract_error=PortfolioImportError(
            f"Clé API Gemini absente pour l'extraction ({fake_secret})."
        )
    )
    client, _store, _cat, _usage = _auth_client(tmp_path, extractor=extractor)

    resp = client.post(
        "/api/portfolio/import/preview",
        json={"image_base64": _VALID_PNG_B64, "mime_type": "image/png", "mode": "merge"},
    )
    assert resp.status_code == 503
    assert fake_secret not in resp.json()["detail"]


def test_commit_merge_and_replace_and_already_evaluated(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    catalog_store = JsonCatalogStore(directory=tmp_path / "catalog")
    catalog_store.save_entry(
        CatalogEntry(
            symbol="MSFT",
            stock=StockData(symbol="MSFT", name="Microsoft", price=400.0, currency="USD"),
            evaluation=StockEvaluation(
                symbol="MSFT",
                score=82,
                verdict="ACHAT",
                comment="Solide.",
                summary="Leader cloud.",
                strengths=["Cloud"],
                risks=["Valorisation"],
                model="gemini-test",
            ),
            updated_at=now,
            market_updated_at=now,
            evaluation_updated_at=now,
        )
    )
    profile = _make_profile(
        positions=[PortfolioPosition(symbol="AAPL", shares=2.0, avg_cost=150.0)],
        cash=750.0,
    )
    market_data = _FakeMarketData()
    evaluator = _FakeEvaluator()
    client, store, _cat, usage = _auth_client(
        tmp_path,
        profile=profile,
        market_data=market_data,
        evaluator=evaluator,
        catalog_store=catalog_store,
    )

    merge_resp = client.post(
        "/api/portfolio/import/commit",
        json={
            "mode": "merge",
            "positions": [
                {"symbol": "AAPL", "shares": 3.0},
                {"symbol": "MSFT", "shares": 1.0},
                {"symbol": "NVDA", "shares": 4.0},
            ],
        },
    )
    assert merge_resp.status_code == 200
    body = merge_resp.json()
    assert body["mode"] == "merge"
    assert body["applied_count"] == 3
    assert body["total_positions"] == 3

    statuses = {item["symbol"]: item["status"] for item in body["results"]}
    assert statuses == {"MSFT": "already_evaluated", "NVDA": "evaluated"}
    assert "MSFT" not in market_data.calls
    assert "NVDA" in market_data.calls
    assert "NVDA" in evaluator.calls

    saved_snapshot = store.config.profiles[0].snapshot
    assert saved_snapshot.cash == 750.0
    pos_map = {pos.symbol: pos for pos in saved_snapshot.positions}
    assert pos_map["AAPL"].shares == 5.0
    assert pos_map["AAPL"].avg_cost == 150.0
    assert pos_map["NVDA"].shares == 4.0

    logs = usage.logs
    assert any(log.provider == "yfinance" and log.symbols == ["NVDA"] for log in logs)
    assert any(log.provider == "gemini" and log.symbols == ["NVDA"] for log in logs)

    replace_resp = client.post(
        "/api/portfolio/import/commit",
        json={"mode": "replace", "positions": [{"symbol": "GOOGL", "shares": 2.0}]},
    )
    assert replace_resp.status_code == 200
    replaced_snapshot = store.config.profiles[0].snapshot
    assert [p.symbol for p in replaced_snapshot.positions] == ["GOOGL"]
    assert replaced_snapshot.cash == 750.0


def test_commit_rejects_more_than_max_positions(tmp_path: Path) -> None:
    client, store, _cat, _usage = _auth_client(tmp_path)
    too_many = [{"symbol": f"T{i:03d}", "shares": 1.0} for i in range(MAX_PORTFOLIO_POSITIONS + 1)]
    resp = client.post(
        "/api/portfolio/import/commit",
        json={"mode": "merge", "positions": too_many},
    )
    assert resp.status_code == 422
    assert store.save_calls == []


def test_commit_persists_snapshot_even_when_evaluation_fails(tmp_path: Path) -> None:
    market_data = _FakeMarketData(failing={"BAD"})
    evaluator = _FakeEvaluator()
    client, store, _cat, _usage = _auth_client(
        tmp_path,
        market_data=market_data,
        evaluator=evaluator,
    )
    resp = client.post(
        "/api/portfolio/import/commit",
        json={
            "mode": "merge",
            "positions": [
                {"symbol": "BAD", "shares": 2.0},
                {"symbol": "GOOD", "shares": 1.0},
            ],
        },
    )
    assert resp.status_code == 200
    assert len(store.save_calls) == 1
    assert {p.symbol for p in store.config.profiles[0].snapshot.positions} == {"BAD", "GOOD"}

    results = {item["symbol"]: item for item in resp.json()["results"]}
    assert results["BAD"]["status"] == "failed"
    assert results["BAD"]["error"]
    assert "AIzaFakeSecret1234567890" not in results["BAD"]["error"]
    assert results["GOOD"]["status"] == "evaluated"


def test_commit_marks_symbols_beyond_sync_limit_as_pending(tmp_path: Path) -> None:
    total_new = MAX_SYNC_EVAL_PER_IMPORT + 3
    positions = [{"symbol": f"S{i:02d}", "shares": 1.0} for i in range(total_new)]
    market_data = _FakeMarketData()
    evaluator = _FakeEvaluator()
    client, _store, _cat, _usage = _auth_client(
        tmp_path,
        market_data=market_data,
        evaluator=evaluator,
    )

    resp = client.post(
        "/api/portfolio/import/commit",
        json={"mode": "merge", "positions": positions},
    )
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert len(results) == total_new
    evaluated_items = [item for item in results if item["status"] == "evaluated"]
    pending_items = [item for item in results if item["status"] == "pending"]
    assert len(evaluated_items) == MAX_SYNC_EVAL_PER_IMPORT
    assert len(pending_items) == 3


def test_commit_enforces_rate_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PORTFOLIO_IMPORT_RATE_LIMIT_MAX", "2")
    monkeypatch.setenv("PORTFOLIO_IMPORT_RATE_LIMIT_WINDOW_SECONDS", "3600")
    client, _store, _cat, _usage = _auth_client(
        tmp_path,
        market_data=_FakeMarketData(),
        evaluator=_FakeEvaluator(),
    )
    for idx in range(2):
        resp = client.post(
            "/api/portfolio/import/commit",
            json={"mode": "replace", "positions": [{"symbol": f"RL{idx}", "shares": 1.0}]},
        )
        assert resp.status_code == 200

    blocked = client.post(
        "/api/portfolio/import/commit",
        json={"mode": "replace", "positions": [{"symbol": "RL2", "shares": 1.0}]},
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_commit_caps_background_evals_and_catalog_entries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("PORTFOLIO_MAX_CATALOG_ENTRIES", "15")
    total_new = 25
    positions = [{"symbol": f"B{i:02d}", "shares": 1.0} for i in range(total_new)]
    market_data = _FakeMarketData()
    evaluator = _FakeEvaluator()
    client, _store, catalog_store, _usage = _auth_client(
        tmp_path,
        market_data=market_data,
        evaluator=evaluator,
    )

    resp = client.post(
        "/api/portfolio/import/commit",
        json={"mode": "merge", "positions": positions},
    )
    assert resp.status_code == 200
    assert len(evaluator.calls) <= 15
    assert len(catalog_store.list_symbols()) <= 15
    results = resp.json()["results"]
    assert len(results) == total_new
    # Au-delà de MAX_SYNC_EVAL_PER_IMPORT (10) + MAX_BACKGROUND_EVAL_PER_IMPORT (10), les entrées restent pending.
    assert sum(1 for item in results if item["status"] == "evaluated") == MAX_SYNC_EVAL_PER_IMPORT
    assert sum(1 for item in results if item["status"] == "pending") == total_new - MAX_SYNC_EVAL_PER_IMPORT


def test_commit_shares_position_eval_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("PORTFOLIO_POSITION_EVAL_RATE_LIMIT_MAX", "2")
    monkeypatch.setenv("PORTFOLIO_POSITION_EVAL_RATE_LIMIT_WINDOW_SECONDS", "3600")
    evaluator = _FakeEvaluator()
    client, _store, _cat, _usage = _auth_client(
        tmp_path,
        market_data=_FakeMarketData(),
        evaluator=evaluator,
    )

    resp = client.post(
        "/api/portfolio/import/commit",
        json={
            "mode": "replace",
            "positions": [
                {"symbol": "Q01", "shares": 1.0},
                {"symbol": "Q02", "shares": 1.0},
                {"symbol": "Q03", "shares": 1.0},
            ],
        },
    )
    assert resp.status_code == 200
    by_sym = {item["symbol"]: item["status"] for item in resp.json()["results"]}
    assert by_sym == {"Q01": "evaluated", "Q02": "evaluated", "Q03": "pending"}
    assert len(evaluator.calls) == 2

    # Un ajout manuel suivant doit partager le même quota épuisé.
    watch = client.post("/api/positions/watch", json={"symbol": "Q04"})
    assert watch.status_code == 200
    assert watch.json()["evaluation_queued"] is False
    assert len(evaluator.calls) == 2


def test_preview_request_enforces_pydantic_base64_max_length() -> None:
    from pydantic import ValidationError

    from portfolio_tracker.contracts import (
        MAX_IMPORT_BASE64_REQUEST_LENGTH,
        ImportPreviewRequest,
    )

    with pytest.raises(ValidationError):
        ImportPreviewRequest(
            image_base64="a" * (MAX_IMPORT_BASE64_REQUEST_LENGTH + 1),
            mime_type="image/png",
        )


def test_preview_returns_503_when_extractor_init_fails_and_hides_raw_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        "portfolio_tracker.web.GeminiScreenshotExtractor",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("clé absente")),
    )
    prof = _make_profile()
    store = _FakePortfolioStore(PreferencesConfig(profiles=[prof]))
    app = create_app(
        store=store,
        catalog_store=JsonCatalogStore(directory=tmp_path / "catalog"),
        api_usage_store=InMemoryApiUsageStore(),
        market_data=_FakeMarketData(),
        evaluator=_FakeEvaluator(),
        screenshot_extractor=None,
        pwa_session_secret=_SESSION_SECRET,
    )
    client = TestClient(app, headers={"Origin": "http://testserver"})
    client.cookies.set(PWA_SESSION_COOKIE_NAME, _sign_session_token(prof.id, _SESSION_SECRET))
    resp = client.post(
        "/api/portfolio/import/preview",
        json={"image_base64": _VALID_PNG_B64, "mime_type": "image/png"},
    )
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Service d'extraction indisponible."

    # Une exception interne inattendue ne doit jamais fuiter au client.
    raw_secret_extractor = _FakeScreenshotExtractor(
        extract_error=RuntimeError("internal stack /etc/secret boom")
    )
    client2, _store2, _cat2, _usage2 = _auth_client(tmp_path, extractor=raw_secret_extractor)
    resp2 = client2.post(
        "/api/portfolio/import/preview",
        json={"image_base64": _VALID_PNG_B64, "mime_type": "image/png"},
    )
    assert resp2.status_code == 502
    assert "/etc/secret" not in resp2.json()["detail"]
    assert resp2.json()["detail"] == "Impossible d'analyser la capture d'écran."
