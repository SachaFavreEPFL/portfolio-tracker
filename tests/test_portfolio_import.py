"""Tests unitaires isolés pour l'import de portefeuille par capture d'écran."""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from portfolio_tracker._web_security import (
    DEFAULT_IMPORT_RATE_LIMIT_MAX,
    DEFAULT_IMPORT_RATE_LIMIT_WINDOW_SECONDS,
    IMPORT_RATE_LIMIT_MAX_ENV_VAR,
    IMPORT_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR,
    resolve_import_rate_limit_max,
    resolve_import_rate_limit_window_seconds,
)
from portfolio_tracker.contracts import (
    MAX_PORTFOLIO_POSITIONS,
    ImportCommitItem,
    ImportCommitRequest,
    PortfolioPosition,
    PortfolioSnapshot,
    RawExtractedPosition,
)
from portfolio_tracker.portfolio_import import (
    MAX_EXTRACTED_ROWS,
    MAX_IMPORT_IMAGE_BYTES,
    GeminiScreenshotExtractor,
    PortfolioImportError,
    apply_import_commit,
    build_import_preview,
    candidate_resolution_key,
    resolve_ticker_deterministic,
    validate_and_decode_image,
)

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16
_WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBPVP8 "

_INDEX_ENTRIES: list[dict[str, str]] = [
    {"symbol": "MC.PA", "name": "LVMH Moët Hennessy Louis Vuitton SE"},
    {"symbol": "AAPL", "name": "Apple Inc."},
    {"symbol": "ASML.AS", "name": "ASML Holding N.V."},
    {"symbol": "CW8.PA", "name": "Amundi MSCI World UCITS ETF"},
    {"symbol": "TTE.PA", "name": "TotalEnergies SE"},
    {"symbol": "SAN.PA", "name": "Sanofi"},
    {"symbol": "SNY", "name": "Sanofi"},
]


def _make_snapshot(
    positions: Sequence[tuple[str, float, float | None]] | None = None,
    *,
    cash: float = 1250.5,
) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        cash=cash,
        positions=[
            PortfolioPosition(symbol=sym, shares=shares, avg_cost=avg_cost)
            for sym, shares, avg_cost in (positions or [])
        ],
    )


def _gemini_json_response(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": json.dumps(payload)}],
                }
            }
        ]
    }


class TestValidateAndDecodeImage:
    @pytest.mark.parametrize(
        ("raw_bytes", "mime_type"),
        [
            (_PNG_BYTES, "image/png"),
            (_JPEG_BYTES, "image/jpeg"),
            (_WEBP_BYTES, "image/webp"),
        ],
    )
    def test_accepts_valid_images(self, raw_bytes: bytes, mime_type: str) -> None:
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        assert validate_and_decode_image(encoded, mime_type) == raw_bytes

    @pytest.mark.parametrize("mime_type", ["application/pdf", "image/gif", "text/plain"])
    def test_rejects_disallowed_mime_type(self, mime_type: str) -> None:
        encoded = base64.b64encode(_PNG_BYTES).decode("ascii")
        with pytest.raises(ValueError, match="MIME"):
            validate_and_decode_image(encoded, mime_type)

    def test_rejects_mismatched_magic_bytes(self) -> None:
        encoded_png = base64.b64encode(_PNG_BYTES).decode("ascii")
        with pytest.raises(ValueError, match="JPEG"):
            validate_and_decode_image(encoded_png, "image/jpeg")

        encoded_bad_webp = base64.b64encode(b"RIFF\x10\x00\x00\x00AVI XXXX").decode("ascii")
        with pytest.raises(ValueError, match="WEBP"):
            validate_and_decode_image(encoded_bad_webp, "image/webp")

    def test_rejects_oversized_image(self) -> None:
        oversized = _PNG_BYTES + b"\x00" * MAX_IMPORT_IMAGE_BYTES
        encoded = base64.b64encode(oversized).decode("ascii")
        with pytest.raises(ValueError, match="volumineuse"):
            validate_and_decode_image(encoded, "image/png")

    def test_rejects_invalid_base64(self) -> None:
        with pytest.raises(ValueError, match="base64"):
            validate_and_decode_image("!!!not-base64!!!", "image/png")


class TestResolveTickerDeterministic:
    def test_exact_symbol_match(self) -> None:
        assert resolve_ticker_deterministic("mc.pa", "LVMH", _INDEX_ENTRIES) == (
            "MC.PA",
            "LVMH Moët Hennessy Louis Vuitton SE",
            "matched",
        )

    def test_normalized_name_match_ignores_accents_and_legal_suffix(self) -> None:
        sym, name, status = resolve_ticker_deterministic(
            None,
            "LVMH moet hennessy louis vuitton sa",
            _INDEX_ENTRIES,
        )
        assert (sym, status) == ("MC.PA", "matched")
        assert name == "LVMH Moët Hennessy Louis Vuitton SE"

        sym_etf, _, status_etf = resolve_ticker_deterministic(
            None,
            "Amundi MSCI World",
            _INDEX_ENTRIES,
        )
        assert (sym_etf, status_etf) == ("CW8.PA", "matched")

    def test_multi_candidate_name_is_ambiguous(self) -> None:
        sym, name, status = resolve_ticker_deterministic(None, "Sanofi SA", _INDEX_ENTRIES)
        assert (sym, name, status) == (None, None, "ambiguous")

    def test_isin_is_not_accepted_as_symbol(self) -> None:
        sym, name, status = resolve_ticker_deterministic(
            "FR0000121014",
            "Titre Inconnu XYZ",
            _INDEX_ENTRIES,
        )
        assert (sym, name, status) == (None, None, "not_found")

    def test_unknown_valid_ticker_format_is_ambiguous(self) -> None:
        sym, name, status = resolve_ticker_deterministic(
            "MSFT",
            "Microsoft Unknown",
            _INDEX_ENTRIES,
        )
        assert (sym, name, status) == ("MSFT", None, "ambiguous")

    def test_not_found(self) -> None:
        sym, name, status = resolve_ticker_deterministic(None, "Zzz Unknown Co", _INDEX_ENTRIES)
        assert (sym, name, status) == (None, None, "not_found")


class TestBuildImportPreview:
    def test_dedup_and_merge_diff(self) -> None:
        snapshot = _make_snapshot([("AAPL", 3.0, 150.0), ("TTE.PA", 10.0, 60.0)])
        extracted = [
            RawExtractedPosition(raw_name="Apple Inc.", raw_symbol="AAPL", shares=2.0),
            RawExtractedPosition(raw_name="Apple", raw_symbol="AAPL", shares=5.0),
            RawExtractedPosition(raw_name="LVMH SA", raw_symbol=None, shares=1.0),
            RawExtractedPosition(raw_name="Sanofi", raw_symbol=None, shares=4.0),
            RawExtractedPosition(raw_name="Société Mystère", raw_symbol=None, shares=2.0),
        ]
        preview = build_import_preview(extracted, snapshot, _INDEX_ENTRIES, "merge")

        assert preview.mode == "merge"
        assert preview.existing_count == 2
        assert preview.projected_count == 3
        assert preview.exceeds_max_positions is False
        assert preview.removed_symbols == []

        by_sym = {row.matched_symbol: row for row in preview.rows if row.matched_symbol}
        aapl = by_sym["AAPL"]
        assert aapl.shares == 7.0
        assert aapl.existing_shares == 3.0
        assert aapl.resulting_shares == 10.0
        assert aapl.duplicate_count == 2
        assert aapl.diff_action == "sum_duplicate"
        assert aapl.included is True
        assert aapl.note is not None

        mc = by_sym["MC.PA"]
        assert mc.existing_shares is None
        assert mc.resulting_shares == 1.0
        assert mc.diff_action == "add"
        assert mc.included is True

        unresolved = [row for row in preview.rows if row.status != "matched"]
        assert len(unresolved) == 2
        assert all(not row.included and row.diff_action == "skip" for row in unresolved)

    def test_replace_mode_reports_removed_symbols(self) -> None:
        snapshot = _make_snapshot([("AAPL", 3.0, 150.0), ("TTE.PA", 10.0, 60.0)])
        extracted = [
            RawExtractedPosition(raw_name="Apple Inc.", raw_symbol="AAPL", shares=3.0),
            RawExtractedPosition(raw_name="ASML Holding", raw_symbol="ASML.AS", shares=2.0),
        ]
        preview = build_import_preview(extracted, snapshot, _INDEX_ENTRIES, "replace")

        assert preview.mode == "replace"
        assert preview.removed_symbols == ["TTE.PA"]
        assert preview.projected_count == 2

        by_sym = {row.matched_symbol: row for row in preview.rows}
        assert by_sym["AAPL"].diff_action == "unchanged"
        assert by_sym["ASML.AS"].diff_action == "add"

    def test_fallback_resolution_in_and_out_of_index(self) -> None:
        snapshot = _make_snapshot([])
        row_in_index = RawExtractedPosition(
            raw_name="Inconnu Un",
            raw_isin="FR0000121014",
            shares=1.0,
        )
        row_outside_index = RawExtractedPosition(
            raw_name="Inconnu Deux",
            raw_isin="US0000000001",
            shares=2.0,
        )
        fallback = {
            candidate_resolution_key(row_in_index): "MC.PA",
            candidate_resolution_key(row_outside_index): "NVDA",
        }
        preview = build_import_preview(
            [row_in_index, row_outside_index],
            snapshot,
            _INDEX_ENTRIES,
            "merge",
            fallback_resolutions=fallback,
        )

        by_name = {row.raw_name: row for row in preview.rows}
        assert by_name["Inconnu Un"].status == "matched"
        assert by_name["Inconnu Un"].matched_symbol == "MC.PA"
        assert by_name["Inconnu Un"].resolution_source == "gemini_fallback"
        assert by_name["Inconnu Un"].included is True

        assert by_name["Inconnu Deux"].status == "ambiguous"
        assert by_name["Inconnu Deux"].matched_symbol == "NVDA"
        assert by_name["Inconnu Deux"].resolution_source == "gemini_fallback"
        assert by_name["Inconnu Deux"].included is False

    def test_merge_overflow_beyond_max_position_shares_excludes_row_with_warning(self) -> None:
        snapshot = _make_snapshot([("AAPL", 900_000_000.0, 150.0)])
        extracted = [RawExtractedPosition(raw_name="Apple Inc.", raw_symbol="AAPL", shares=200_000_000.0)]
        preview = build_import_preview(extracted, snapshot, _INDEX_ENTRIES, "merge")

        assert len(preview.rows) == 1
        row = preview.rows[0]
        assert row.included is False
        assert row.diff_action == "skip"
        assert row.note is not None
        assert "maximale" in row.note.lower()


class TestApplyImportCommit:
    def test_merge_preserves_cash_and_avg_cost(self) -> None:
        snapshot = _make_snapshot([("AAPL", 3.0, 150.0)], cash=500.0)
        now = datetime(2026, 2, 1, tzinfo=UTC)
        new_snapshot, new_symbols = apply_import_commit(
            snapshot,
            [
                ImportCommitItem(symbol="AAPL", shares=2.0),
                ImportCommitItem(symbol="MC.PA", shares=1.0),
            ],
            "merge",
            now=now,
        )

        assert new_snapshot.cash == 500.0
        assert new_snapshot.updated_at == now
        assert new_symbols == ["MC.PA"]
        pos_map = {p.symbol: p for p in new_snapshot.positions}
        assert pos_map["AAPL"].shares == 5.0
        assert pos_map["AAPL"].avg_cost == 150.0
        assert pos_map["MC.PA"].shares == 1.0
        assert pos_map["MC.PA"].avg_cost is None

    def test_replace_replaces_positions_and_preserves_cash(self) -> None:
        snapshot = _make_snapshot([("AAPL", 3.0, 150.0), ("TTE.PA", 4.0, 60.0)], cash=900.0)
        now = datetime(2026, 2, 1, tzinfo=UTC)
        new_snapshot, new_symbols = apply_import_commit(
            snapshot,
            [ImportCommitItem(symbol="ASML.AS", shares=2.0)],
            "replace",
            now=now,
        )

        assert new_snapshot.cash == 900.0
        assert [p.symbol for p in new_snapshot.positions] == ["ASML.AS"]
        assert new_symbols == ["ASML.AS"]

    def test_rejects_exceeding_max_positions(self) -> None:
        existing = [(f"T{i}", 1.0, None) for i in range(MAX_PORTFOLIO_POSITIONS)]
        snapshot = _make_snapshot(existing)
        with pytest.raises(ValueError, match="200"):
            apply_import_commit(
                snapshot,
                [ImportCommitItem(symbol="EXTRA", shares=1.0)],
                "merge",
                now=datetime(2026, 2, 1, tzinfo=UTC),
            )

    def test_commit_request_rejects_duplicates_and_bool_shares(self) -> None:
        with pytest.raises(ValidationError):
            ImportCommitRequest(
                mode="merge",
                positions=[
                    ImportCommitItem(symbol="AAPL", shares=1.0),
                    ImportCommitItem(symbol="aapl", shares=2.0),
                ],
            )
        with pytest.raises(ValidationError):
            ImportCommitItem(symbol="AAPL", shares=True)  # type: ignore[arg-type]


class TestGeminiScreenshotExtractor:
    def test_extract_positions_sends_inline_data_and_schema(self) -> None:
        captured: dict[str, Any] = {}

        def fake_http(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> dict[str, Any]:
            captured["url"] = url
            captured["payload"] = payload
            captured["headers"] = headers
            return _gemini_json_response(
                {
                    "positions": [
                        {"raw_name": "Apple", "raw_symbol": "AAPL", "raw_isin": None, "shares": 4},
                        {"raw_name": "", "raw_symbol": None, "shares": 1},
                    ]
                }
            )

        extractor = GeminiScreenshotExtractor(
            api_key="test-secret-key",
            model="gemini-test",
            http_client=fake_http,
        )
        rows = extractor.extract_positions(_PNG_BYTES, "image/png")

        assert len(rows) == 1
        assert rows[0].raw_symbol == "AAPL"
        assert rows[0].shares == 4.0
        assert "gemini-test:generateContent" in captured["url"]
        assert captured["headers"] == {"x-goog-api-key": "test-secret-key"}
        parts = captured["payload"]["contents"][0]["parts"]
        assert parts[1]["inlineData"] == {
            "mimeType": "image/png",
            "data": base64.b64encode(_PNG_BYTES).decode("ascii"),
        }
        assert "responseSchema" in captured["payload"]["generationConfig"]

    def test_extract_positions_caps_at_max_extracted_rows(self) -> None:
        def fake_http(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> dict[str, Any]:
            return _gemini_json_response(
                {
                    "positions": [
                        {"raw_name": f"Stock {i}", "shares": 1.0}
                        for i in range(MAX_EXTRACTED_ROWS + 25)
                    ]
                }
            )

        extractor = GeminiScreenshotExtractor(api_key="k", http_client=fake_http)
        assert len(extractor.extract_positions(_PNG_BYTES, "image/png")) == MAX_EXTRACTED_ROWS

    def test_resolve_ambiguous_symbols_skips_when_empty(self) -> None:
        called = False

        def fake_http(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> dict[str, Any]:
            nonlocal called
            called = True
            return {}

        extractor = GeminiScreenshotExtractor(api_key="k", http_client=fake_http)
        assert extractor.resolve_ambiguous_symbols([]) == {}
        assert called is False

    def test_resolve_ambiguous_symbols_validates_and_normalizes(self) -> None:
        def fake_http(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> dict[str, Any]:
            return _gemini_json_response(
                {
                    "resolutions": [
                        {"key": "FR0000121014", "symbol": "mc.pa"},
                        {"key": "BAD", "symbol": "invalid symbol!"},
                    ]
                }
            )

        extractor = GeminiScreenshotExtractor(api_key="k", http_client=fake_http)
        result = extractor.resolve_ambiguous_symbols(
            [RawExtractedPosition(raw_name="LVMH", raw_isin="FR0000121014", shares=1.0)]
        )
        assert result == {"FR0000121014": "MC.PA", "BAD": None}

    def test_sanitizes_api_key_in_errors(self) -> None:
        secret = "SUPER_SECRET_KEY_123"

        def failing_http(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> dict[str, Any]:
            raise RuntimeError(f"boom with {secret}")

        extractor = GeminiScreenshotExtractor(api_key=secret, http_client=failing_http)
        with pytest.raises(PortfolioImportError) as exc_info:
            extractor.extract_positions(_PNG_BYTES, "image/png")
        assert secret not in str(exc_info.value)
        assert "***" in str(exc_info.value)

    def test_ignores_thought_parts_in_gemini_response(self) -> None:
        def fake_http(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> dict[str, Any]:
            return {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"text": "internal reasoning", "thought": True},
                                {
                                    "text": json.dumps(
                                        {
                                            "positions": [
                                                {"raw_name": "Apple", "raw_symbol": "AAPL", "shares": 2}
                                            ]
                                        }
                                    )
                                },
                            ]
                        },
                    }
                ]
            }

        extractor = GeminiScreenshotExtractor(api_key="k", http_client=fake_http)
        rows = extractor.extract_positions(_PNG_BYTES, "image/png")
        assert len(rows) == 1
        assert rows[0].raw_symbol == "AAPL"
        assert rows[0].shares == 2.0

    def test_reports_prompt_block_reason(self) -> None:
        def fake_http(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> dict[str, Any]:
            return {"promptFeedback": {"blockReason": "SAFETY"}}

        extractor = GeminiScreenshotExtractor(api_key="k", http_client=fake_http)
        with pytest.raises(PortfolioImportError, match="blockReason=SAFETY"):
            extractor.extract_positions(_PNG_BYTES, "image/png")

    def test_reports_non_stop_finish_reason(self) -> None:
        def fake_http(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> dict[str, Any]:
            return {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": '{"positions": ['}]},
                    }
                ]
            }

        extractor = GeminiScreenshotExtractor(api_key="k", http_client=fake_http)
        with pytest.raises(PortfolioImportError, match="finishReason=MAX_TOKENS"):
            extractor.extract_positions(_PNG_BYTES, "image/png")


class TestImportRateLimitConfig:
    def test_defaults_and_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(IMPORT_RATE_LIMIT_MAX_ENV_VAR, raising=False)
        monkeypatch.delenv(IMPORT_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR, raising=False)
        assert resolve_import_rate_limit_max() == DEFAULT_IMPORT_RATE_LIMIT_MAX == 5
        assert (
            resolve_import_rate_limit_window_seconds()
            == DEFAULT_IMPORT_RATE_LIMIT_WINDOW_SECONDS
            == 3600.0
        )

        monkeypatch.setenv(IMPORT_RATE_LIMIT_MAX_ENV_VAR, "12")
        monkeypatch.setenv(IMPORT_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR, "1800")
        assert resolve_import_rate_limit_max() == 12
        assert resolve_import_rate_limit_window_seconds() == 1800.0


def test_resolve_ticker_deterministic_avoids_substring_false_positives() -> None:
    index = [
        {"symbol": "ENI.MI", "name": "Eni SpA"},
        {"symbol": "DOW", "name": "Dow Inc."},
        {"symbol": "AES", "name": "AES Corporation"},
        {"symbol": "BP.L", "name": "BP plc"},
        {"symbol": "GOOGL", "name": "Alphabet Class A"},
    ]

    assert resolve_ticker_deterministic(None, "Enigmatic Corp", index) == (
        None,
        None,
        "not_found",
    )
    assert resolve_ticker_deterministic(None, "Shadow Tech", index) == (
        None,
        None,
        "not_found",
    )
    assert resolve_ticker_deterministic(None, "Caesars Palace", index) == (
        None,
        None,
        "not_found",
    )
    assert resolve_ticker_deterministic(None, "Bpz Energy", index) == (
        None,
        None,
        "not_found",
    )
    assert resolve_ticker_deterministic(None, "Alphabet", index) == (
        "GOOGL",
        "Alphabet Class A",
        "matched",
    )
