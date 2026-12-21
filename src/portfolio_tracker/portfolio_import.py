"""Logique métier d'import de portefeuille par capture d'écran (validation, résolution, diff et commit)."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from portfolio_tracker._http import request_json, sanitize_error_message
from portfolio_tracker.contracts import (
    MAX_PORTFOLIO_POSITIONS,
    MAX_POSITION_SHARES,
    SYMBOL_PATTERN,
    ImportCommitItem,
    ImportDiffAction,
    ImportMode,
    ImportPreviewResponse,
    ImportPreviewRow,
    ImportResolutionSource,
    ImportRowStatus,
    PortfolioPosition,
    PortfolioSnapshot,
    RawExtractedPosition,
    normalize_symbol,
)
from portfolio_tracker.evaluator import (
    DEFAULT_GEMINI_API_BASE_URL,
    DEFAULT_TIMEOUT_SECONDS,
    resolve_gemini_api_key,
    resolve_gemini_model,
)

logger = logging.getLogger(__name__)

MAX_IMPORT_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMPORT_BASE64_LENGTH = ((MAX_IMPORT_IMAGE_BYTES + 2) // 3) * 4 + 16
ALLOWED_IMPORT_MIME_TYPES: frozenset[str] = frozenset({"image/png", "image/jpeg", "image/webp"})
MAX_EXTRACTED_ROWS = 200

_ISIN_PATTERN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_WEBP_RIFF = b"RIFF"
_WEBP_MARKER = b"WEBP"

_LEGAL_SUFFIX_TOKENS: frozenset[str] = frozenset(
    {
        "sa",
        "inc",
        "se",
        "ag",
        "nv",
        "etf",
        "ucits",
        "plc",
        "corp",
        "corporation",
        "ltd",
        "limited",
        "spa",
        "bv",
        "srl",
        "ab",
        "asa",
        "oyj",
        "co",
        "company",
    }
)

HttpJsonClient = Callable[[str, dict[str, Any], dict[str, str], int], dict[str, Any]]

_EXTRACTION_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "positions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "raw_name": {"type": "STRING"},
                    "raw_symbol": {"type": "STRING", "nullable": True},
                    "raw_isin": {"type": "STRING", "nullable": True},
                    "shares": {"type": "NUMBER"},
                },
                "required": ["raw_name", "shares"],
            },
        },
    },
    "required": ["positions"],
}

_FALLBACK_RESOLUTION_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "resolutions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "key": {"type": "STRING"},
                    "symbol": {"type": "STRING", "nullable": True},
                },
                "required": ["key", "symbol"],
            },
        },
    },
    "required": ["resolutions"],
}


class PortfolioImportError(Exception):
    """Erreur d'extraction ou de résolution lors de l'import par capture d'écran."""


def validate_and_decode_image(image_base64: str, mime_type: str) -> bytes:
    """Valide le MIME, la taille base64, le décodage strict, la taille réelle et les magic bytes."""
    normalized_mime = mime_type.strip().lower()
    if normalized_mime not in ALLOWED_IMPORT_MIME_TYPES:
        raise ValueError(
            f"Type MIME non autorisé : '{mime_type}' "
            f"(autorisés : {', '.join(sorted(ALLOWED_IMPORT_MIME_TYPES))})."
        )

    cleaned_b64 = "".join(image_base64.split())
    if not cleaned_b64:
        raise ValueError("Les données image base64 sont vides.")
    if len(cleaned_b64) > MAX_IMPORT_BASE64_LENGTH:
        raise ValueError(
            f"Image trop volumineuse (base64 > {MAX_IMPORT_BASE64_LENGTH} caractères, limite 5 Mo)."
        )

    try:
        decoded = base64.b64decode(cleaned_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Encodage base64 invalide.") from exc

    if not decoded:
        raise ValueError("L'image décodée est vide.")
    if len(decoded) > MAX_IMPORT_IMAGE_BYTES:
        raise ValueError(
            f"Image trop volumineuse ({len(decoded)} octets, limite {MAX_IMPORT_IMAGE_BYTES} octets)."
        )

    if normalized_mime == "image/png" and not decoded.startswith(_PNG_MAGIC):
        raise ValueError("Signature binaire invalide pour une image PNG.")
    if normalized_mime == "image/jpeg" and not decoded.startswith(_JPEG_MAGIC):
        raise ValueError("Signature binaire invalide pour une image JPEG.")
    if normalized_mime == "image/webp" and not (
        len(decoded) >= 12 and decoded[:4] == _WEBP_RIFF and decoded[8:12] == _WEBP_MARKER
    ):
        raise ValueError("Signature binaire invalide pour une image WEBP.")

    return decoded


def _normalize_company_name(value: str) -> str:
    """Normalise un libellé boursier (accents, casse, ponctuation et suffixes juridiques)."""
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", ascii_only.lower()).strip()
    if not cleaned:
        return ""
    tokens = [tok for tok in cleaned.split() if tok not in _LEGAL_SUFFIX_TOKENS]
    return " ".join(tokens) if tokens else cleaned


def _index_entry_symbol_and_name(entry: Mapping[str, str]) -> tuple[str | None, str]:
    raw_symbol = entry.get("symbol", "")
    raw_name = entry.get("name", "")
    if not isinstance(raw_symbol, str) or not raw_symbol.strip():
        return None, ""
    symbol = raw_symbol.strip().upper()
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    return symbol, name


def _build_ticker_lookup(
    index_entries: Sequence[Mapping[str, str]],
) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    """Construit une fois les tables de recherche (symbole et nom normalisé)."""
    by_symbol: dict[str, str] = {}
    normalized_index: list[tuple[str, str, str]] = []
    for entry in index_entries:
        symbol, name = _index_entry_symbol_and_name(entry)
        if symbol is None:
            continue
        by_symbol.setdefault(symbol, name)
        norm_name = _normalize_company_name(name) if name else ""
        if norm_name:
            normalized_index.append((symbol, name, norm_name))
    return by_symbol, normalized_index


def _resolve_ticker_with_lookup(
    raw_symbol: str | None,
    raw_name: str,
    by_symbol: Mapping[str, str],
    normalized_index: Sequence[tuple[str, str, str]],
) -> tuple[str | None, str | None, ImportRowStatus]:
    cleaned_symbol = raw_symbol.strip().upper() if isinstance(raw_symbol, str) else ""
    if cleaned_symbol and cleaned_symbol in by_symbol:
        return cleaned_symbol, by_symbol[cleaned_symbol] or None, "matched"

    norm_query = _normalize_company_name(raw_name)

    if (
        cleaned_symbol
        and SYMBOL_PATTERN.fullmatch(cleaned_symbol) is not None
        and not cleaned_symbol.startswith(".")
        and ".." not in cleaned_symbol
        and _ISIN_PATTERN.fullmatch(cleaned_symbol) is None
    ):
        has_name_conflict = False
        if norm_query:
            exact_name_symbols = {
                sym for sym, _, norm_name in normalized_index if norm_name == norm_query
            }
            if exact_name_symbols and cleaned_symbol not in exact_name_symbols:
                has_name_conflict = True
        if not has_name_conflict:
            return cleaned_symbol, None, "ambiguous"

    if not norm_query:
        return None, None, "not_found"

    exact_matches: dict[str, str] = {}
    for sym, name, norm_name in normalized_index:
        if norm_name == norm_query:
            exact_matches.setdefault(sym, name)

    if len(exact_matches) == 1:
        sym, name = next(iter(exact_matches.items()))
        return sym, name or None, "matched"
    if len(exact_matches) > 1:
        return None, None, "ambiguous"

    if len(norm_query) >= 3:
        query_tokens = norm_query.split()
        query_token_set = set(query_tokens)
        partial_matches: dict[str, str] = {}
        for sym, name, norm_name in normalized_index:
            name_tokens = norm_name.split()
            name_token_set = set(name_tokens)
            if not name_tokens:
                continue
            # Comparaison sur mots entiers pour éviter que des tickers/noms courts
            # (ex. "eni", "dow", "aes", "bp") ne matchent au milieu d'un autre mot.
            if query_token_set.issubset(name_token_set) or (
                len(norm_name) >= 3 and name_token_set.issubset(query_token_set)
            ):
                partial_matches.setdefault(sym, name)
        if len(partial_matches) == 1:
            sym, name = next(iter(partial_matches.items()))
            return sym, name or None, "matched"
        if len(partial_matches) > 1:
            return None, None, "ambiguous"

    return None, None, "not_found"


def resolve_ticker_deterministic(
    raw_symbol: str | None,
    raw_name: str,
    index_entries: Sequence[Mapping[str, str]],
) -> tuple[str | None, str | None, ImportRowStatus]:
    """Résout un couple (symbole brut, nom brut) contre l'index fusionné de tickers."""
    by_symbol, normalized_index = _build_ticker_lookup(index_entries)
    return _resolve_ticker_with_lookup(raw_symbol, raw_name, by_symbol, normalized_index)


def candidate_resolution_key(row: RawExtractedPosition) -> str:
    """Construit une clé stable identifiant une ligne candidate pour le repli Gemini."""
    if row.raw_isin:
        return row.raw_isin
    if row.raw_symbol:
        return row.raw_symbol
    return row.raw_name


class PortfolioScreenshotExtractor(Protocol):
    """Contrat d'interface pour l'extraction de positions depuis une capture d'écran."""

    def extract_positions(
        self,
        image_bytes: bytes,
        mime_type: str,
    ) -> list[RawExtractedPosition]: ...

    def resolve_ambiguous_symbols(
        self,
        candidates: Sequence[RawExtractedPosition],
    ) -> dict[str, str | None]: ...


def _extract_gemini_text(
    response: dict[str, Any],
    *,
    label: str,
    secret: str,
) -> str:
    if "error" in response and response["error"] is not None:
        error_payload = response["error"]
        message = (
            str(error_payload.get("message"))
            if isinstance(error_payload, dict) and error_payload.get("message")
            else str(error_payload)
        )
        sanitized = sanitize_error_message(message, secret)
        raise PortfolioImportError(f"Erreur renvoyée par l'API Gemini pour {label} : {sanitized}")

    candidates = response.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        prompt_feedback = response.get("promptFeedback")
        block_reason = (
            prompt_feedback.get("blockReason")
            if isinstance(prompt_feedback, dict)
            else None
        )
        if isinstance(block_reason, str) and block_reason:
            raise PortfolioImportError(
                f"Requête bloquée par l'API Gemini pour {label} (blockReason={block_reason})."
            )
        raise PortfolioImportError(f"Réponse Gemini vide ou invalide pour {label}.")

    candidate = candidates[0]
    finish_reason = candidate.get("finishReason")
    if isinstance(finish_reason, str) and finish_reason and finish_reason != "STOP":
        raise PortfolioImportError(
            f"Réponse Gemini incomplète ou bloquée pour {label} (finishReason={finish_reason})."
        )

    content = candidate.get("content")
    if not isinstance(content, dict):
        raise PortfolioImportError(f"Contenu Gemini manquant pour {label}.")
    parts = content.get("parts")
    if not isinstance(parts, list) or not parts:
        raise PortfolioImportError(f"Segments de réponse Gemini manquants pour {label}.")
    text_chunks = [
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("thought") is not True
        and isinstance(part.get("text"), str)
    ]
    raw_text = "".join(text_chunks).strip()
    if not raw_text:
        raise PortfolioImportError(f"Texte JSON Gemini vide pour {label}.")
    return raw_text


class GeminiScreenshotExtractor:
    """Implémentation Gemini Vision pour extraire et résoudre les lignes d'une capture."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        api_base_url: str = DEFAULT_GEMINI_API_BASE_URL,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        http_client: HttpJsonClient | None = None,
        env_path: Path | None = None,
    ) -> None:
        self._api_key = resolve_gemini_api_key(api_key=api_key, env_path=env_path)
        self._model = resolve_gemini_model(model)
        cleaned_base_url = api_base_url.strip().rstrip("/")
        if not cleaned_base_url:
            raise PortfolioImportError("L'URL de base de l'API Gemini ne peut pas être vide.")
        if isinstance(timeout, bool) or timeout <= 0:
            raise PortfolioImportError("Le timeout doit être un entier strictement positif.")
        self._api_base_url = cleaned_base_url
        self._timeout = timeout
        self._http_client = http_client or self._default_http_post

    def _default_http_post(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        return request_json(
            url,
            payload=payload,
            extra_headers=headers,
            timeout=timeout,
            error_cls=PortfolioImportError,
            logger_instance=logger,
        )

    def _call_gemini(
        self,
        *,
        parts: list[dict[str, Any]],
        response_schema: dict[str, Any],
        label: str,
    ) -> dict[str, Any]:
        url = f"{self._api_base_url}/models/{self._model}:generateContent"
        headers = {"x-goog-api-key": self._api_key}
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "responseSchema": response_schema,
            },
        }
        try:
            response = self._http_client(url, payload, headers, self._timeout)
        except PortfolioImportError:
            raise
        except Exception as exc:
            raw_detail = str(exc)
            detail = sanitize_error_message(raw_detail, self._api_key)
            cause = None if self._api_key in raw_detail else exc
            raise PortfolioImportError(
                f"Erreur lors de l'appel à l'API Gemini pour {label} : {detail}"
            ) from cause

        if not isinstance(response, dict):
            raise PortfolioImportError(
                f"Format de réponse inattendu pour {label} : {type(response).__name__}."
            )

        raw_text = _extract_gemini_text(response, label=label, secret=self._api_key)
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise PortfolioImportError(
                f"Réponse JSON invalide reçue de Gemini pour {label} : {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise PortfolioImportError(f"Objet JSON attendu de Gemini pour {label}.")
        return parsed

    def extract_positions(
        self,
        image_bytes: bytes,
        mime_type: str,
    ) -> list[RawExtractedPosition]:
        """Extrait jusqu'à MAX_EXTRACTED_ROWS positions candidates depuis les octets image."""
        normalized_mime = mime_type.strip().lower()
        if normalized_mime not in ALLOWED_IMPORT_MIME_TYPES:
            raise ValueError(f"Type MIME non autorisé : '{mime_type}'.")

        image_b64 = base64.b64encode(image_bytes).decode("ascii")
        prompt = (
            "Analyse cette capture d'écran de portefeuille boursier. "
            "Extrais uniquement les positions d'actions ou ETF visibles sous forme JSON conforme au schéma. "
            "Pour chaque ligne :\n"
            "- raw_name : nom affiché du titre ou de l'ETF (obligatoire, non vide)\n"
            "- raw_symbol : ticker visible s'il est affiché (sinon null)\n"
            "- raw_isin : code ISIN à 12 caractères s'il est affiché (sinon null)\n"
            "- shares : quantité de titres détenus (nombre >= 0)\n"
            "Ignore les lignes de liquidités/espèces, les totaux, les en-têtes et les performances globales."
        )
        parsed = self._call_gemini(
            parts=[
                {"text": prompt},
                {"inlineData": {"mimeType": normalized_mime, "data": image_b64}},
            ],
            response_schema=_EXTRACTION_RESPONSE_SCHEMA,
            label="l'extraction de capture",
        )
        raw_positions = parsed.get("positions")
        if not isinstance(raw_positions, list):
            raise PortfolioImportError("Champ 'positions' absent ou invalide dans la réponse Gemini.")

        extracted: list[RawExtractedPosition] = []
        for item in raw_positions[:MAX_EXTRACTED_ROWS]:
            if not isinstance(item, Mapping):
                continue
            try:
                extracted.append(RawExtractedPosition.model_validate(item))
            except ValidationError:
                logger.warning("Ligne extraite ignorée car invalide selon le contrat.")
                continue
        return extracted

    def resolve_ambiguous_symbols(
        self,
        candidates: Sequence[RawExtractedPosition],
    ) -> dict[str, str | None]:
        """Tente de résoudre les lignes ambiguës ou ISIN en tickers Yahoo Finance."""
        if not candidates:
            return {}

        lines = [
            {
                "key": candidate_resolution_key(candidate),
                "raw_name": candidate.raw_name,
                "raw_symbol": candidate.raw_symbol,
                "raw_isin": candidate.raw_isin,
            }
            for candidate in candidates
        ]
        prompt = (
            "Pour chaque titre financier ci-dessous, indique le symbole ticker Yahoo Finance exact "
            "(ex: MC.PA, AAPL, CW8.PA, ASML.AS) ou null si incertain. "
            "Respecte strictement le schéma JSON et conserve exactement la valeur de 'key'.\n"
            f"{json.dumps(lines, ensure_ascii=False)}"
        )
        parsed = self._call_gemini(
            parts=[{"text": prompt}],
            response_schema=_FALLBACK_RESOLUTION_SCHEMA,
            label="la résolution de tickers",
        )
        raw_resolutions = parsed.get("resolutions")
        if not isinstance(raw_resolutions, list):
            raise PortfolioImportError(
                "Champ 'resolutions' absent ou invalide dans la réponse Gemini."
            )

        resolved: dict[str, str | None] = {}
        for entry in raw_resolutions:
            if not isinstance(entry, Mapping):
                continue
            key = entry.get("key")
            raw_sym = entry.get("symbol")
            if not isinstance(key, str) or not key.strip():
                continue
            cleaned_key = key.strip()
            if raw_sym is None or (isinstance(raw_sym, str) and not raw_sym.strip()):
                resolved[cleaned_key] = None
                continue
            try:
                resolved[cleaned_key] = normalize_symbol(raw_sym, field_name="symbol")
            except ValueError:
                resolved[cleaned_key] = None
        return resolved


def build_import_preview(
    extracted_rows: Sequence[RawExtractedPosition],
    current_snapshot: PortfolioSnapshot,
    index_entries: Sequence[Mapping[str, str]],
    mode: ImportMode,
    *,
    fallback_resolutions: Mapping[str, str | None] | None = None,
) -> ImportPreviewResponse:
    """Construit l'aperçu d'import avec déduplication intra-capture et diff contre le snapshot."""
    index_names: dict[str, str] = {}
    for entry in index_entries:
        symbol, name = _index_entry_symbol_and_name(entry)
        if symbol is not None:
            index_names.setdefault(symbol, name)

    index_names, normalized_index = _build_ticker_lookup(index_entries)

    existing_by_symbol: dict[str, float] = {
        pos.symbol: pos.shares for pos in current_snapshot.positions
    }
    fallback_map = fallback_resolutions or {}

    grouped_matched: dict[str, dict[str, Any]] = {}
    unresolved_rows: list[ImportPreviewRow] = []
    row_counter = 0

    for raw in extracted_rows:
        matched_symbol, matched_name, status = _resolve_ticker_with_lookup(
            raw.raw_symbol,
            raw.raw_name,
            index_names,
            normalized_index,
        )
        source: ImportResolutionSource = "deterministic" if status == "matched" else "none"

        if status != "matched":
            fallback_key = candidate_resolution_key(raw)
            fallback_raw = fallback_map.get(fallback_key)
            if fallback_raw is not None:
                try:
                    fb_symbol = normalize_symbol(fallback_raw, field_name="symbol")
                except ValueError:
                    fb_symbol = None
                if fb_symbol is not None:
                    matched_symbol = fb_symbol
                    source = "gemini_fallback"
                    if fb_symbol in index_names:
                        matched_name = index_names[fb_symbol] or None
                        status = "matched"
                    else:
                        matched_name = None
                        status = "ambiguous"

        if status == "matched" and matched_symbol is not None:
            bucket = grouped_matched.get(matched_symbol)
            if bucket is None:
                row_counter += 1
                grouped_matched[matched_symbol] = {
                    "row_id": f"row-{row_counter}",
                    "raw_name": raw.raw_name,
                    "raw_symbol": raw.raw_symbol,
                    "raw_isin": raw.raw_isin,
                    "matched_symbol": matched_symbol,
                    "matched_name": matched_name,
                    "resolution_source": source,
                    "shares": raw.shares,
                    "shares_overflow": False,
                    "duplicate_count": 1,
                }
            else:
                summed_shares = bucket["shares"] + raw.shares
                if summed_shares > MAX_POSITION_SHARES:
                    bucket["shares"] = MAX_POSITION_SHARES
                    bucket["shares_overflow"] = True
                else:
                    bucket["shares"] = summed_shares
                bucket["duplicate_count"] += 1
                if bucket["matched_name"] is None and matched_name is not None:
                    bucket["matched_name"] = matched_name
        else:
            row_counter += 1
            unresolved_rows.append(
                ImportPreviewRow(
                    row_id=f"row-{row_counter}",
                    raw_name=raw.raw_name,
                    raw_symbol=raw.raw_symbol,
                    raw_isin=raw.raw_isin,
                    status=status,
                    matched_symbol=matched_symbol,
                    matched_name=matched_name,
                    resolution_source=source,
                    shares=raw.shares,
                    existing_shares=existing_by_symbol.get(matched_symbol)
                    if matched_symbol is not None
                    else None,
                    resulting_shares=None,
                    duplicate_count=1,
                    included=False,
                    diff_action="skip",
                    note="Ligne à vérifier ou compléter manuellement.",
                )
            )

    matched_rows: list[ImportPreviewRow] = []
    included_symbols: set[str] = set()
    for sym, bucket in grouped_matched.items():
        included_symbols.add(sym)
        total_shares = float(bucket["shares"])
        duplicate_count = int(bucket["duplicate_count"])
        existing_shares = existing_by_symbol.get(sym)

        shares_overflow = bool(bucket["shares_overflow"])
        if mode == "merge":
            raw_resulting = (
                existing_shares + total_shares
                if existing_shares is not None
                else total_shares
            )
            if raw_resulting > MAX_POSITION_SHARES:
                shares_overflow = True
                resulting_shares = MAX_POSITION_SHARES
            else:
                resulting_shares = raw_resulting
            if duplicate_count > 1:
                diff_action: ImportDiffAction = "sum_duplicate"
            elif existing_shares is None:
                diff_action = "add"
            elif total_shares == 0.0:
                diff_action = "unchanged"
            else:
                diff_action = "update"
        else:
            resulting_shares = total_shares
            if duplicate_count > 1:
                diff_action = "sum_duplicate"
            elif existing_shares is None:
                diff_action = "add"
            elif abs(resulting_shares - existing_shares) < 1e-12:
                diff_action = "unchanged"
            else:
                diff_action = "update"

        row_included = not shares_overflow
        if shares_overflow:
            included_symbols.discard(sym)
        note_parts: list[str] = []
        if duplicate_count > 1:
            note_parts.append(
                f"Doublon détecté : {duplicate_count} lignes sommées ({total_shares:g})."
            )
        if shares_overflow:
            note_parts.append(
                f"Quantité maximale dépassée (plafond {MAX_POSITION_SHARES:g}) : "
                "ligne exclue par sécurité."
            )
        note: str | None = " ".join(note_parts) if note_parts else None

        matched_rows.append(
            ImportPreviewRow(
                row_id=bucket["row_id"],
                raw_name=bucket["raw_name"],
                raw_symbol=bucket["raw_symbol"],
                raw_isin=bucket["raw_isin"],
                status="matched",
                matched_symbol=sym,
                matched_name=bucket["matched_name"],
                resolution_source=bucket["resolution_source"],
                shares=total_shares,
                existing_shares=existing_shares,
                resulting_shares=resulting_shares,
                duplicate_count=duplicate_count,
                included=row_included,
                diff_action="skip" if shares_overflow else diff_action,
                note=note,
            )
        )

    rows = matched_rows + unresolved_rows
    existing_symbols = set(existing_by_symbol.keys())
    if mode == "replace":
        removed_symbols = sorted(existing_symbols - included_symbols)
        projected_count = len(included_symbols)
    else:
        removed_symbols = []
        projected_count = len(existing_symbols | included_symbols)

    return ImportPreviewResponse(
        mode=mode,
        rows=rows,
        existing_count=len(existing_symbols),
        projected_count=projected_count,
        exceeds_max_positions=projected_count > MAX_PORTFOLIO_POSITIONS,
        max_positions=MAX_PORTFOLIO_POSITIONS,
        removed_symbols=removed_symbols,
    )


def apply_import_commit(
    current_snapshot: PortfolioSnapshot,
    items: Sequence[ImportCommitItem],
    mode: ImportMode,
    *,
    now: datetime,
) -> tuple[PortfolioSnapshot, list[str]]:
    """Applique atomiquement un import validé et retourne (nouveau_snapshot, nouveaux_symboles)."""
    seen: set[str] = set()
    for item in items:
        if item.symbol in seen:
            raise ValueError(f"Symbole en doublon dans l'import : '{item.symbol}'.")
        seen.add(item.symbol)

    existing_by_symbol = {pos.symbol: pos for pos in current_snapshot.positions}
    new_symbols = [item.symbol for item in items if item.symbol not in existing_by_symbol]

    if mode == "merge":
        merged: dict[str, PortfolioPosition] = dict(existing_by_symbol)
        for item in items:
            existing = merged.get(item.symbol)
            if existing is not None:
                combined_shares = existing.shares + item.shares
                if combined_shares > MAX_POSITION_SHARES:
                    raise ValueError(
                        f"Quantité maximale dépassée pour '{item.symbol}' "
                        f"({combined_shares:g} > {MAX_POSITION_SHARES:g})."
                    )
                merged[item.symbol] = PortfolioPosition(
                    symbol=item.symbol,
                    shares=combined_shares,
                    avg_cost=existing.avg_cost,
                )
            else:
                merged[item.symbol] = PortfolioPosition(
                    symbol=item.symbol,
                    shares=item.shares,
                    avg_cost=None,
                )
        final_positions = list(merged.values())
    else:
        final_positions = [
            PortfolioPosition(symbol=item.symbol, shares=item.shares, avg_cost=None)
            for item in items
        ]

    if len(final_positions) > MAX_PORTFOLIO_POSITIONS:
        raise ValueError(
            f"Le portefeuille ne peut pas dépasser {MAX_PORTFOLIO_POSITIONS} positions "
            f"(résultat : {len(final_positions)})."
        )

    new_snapshot = PortfolioSnapshot(
        updated_at=now,
        positions=final_positions,
        cash=current_snapshot.cash,
    )
    return new_snapshot, new_symbols
