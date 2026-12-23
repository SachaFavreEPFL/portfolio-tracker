import http.client
import io
import json
import logging
import ssl
import traceback
import urllib.error
import urllib.request
from http.client import HTTPMessage
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import ValidationError

from portfolio_tracker.contracts import (
    MAX_COMMENT_LENGTH,
    EvaluationBreakdown,
    StockData,
    StockEvaluation,
    Verdict,
    expected_verdict_for_score,
    format_verdict,
)
from portfolio_tracker.evaluator import (
    _EVALUATION_RESPONSE_SCHEMA,
    DEFAULT_GEMINI_API_BASE_URL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_TEMPERATURE,
    ENV_PATH_ENV_VAR,
    GEMINI_MODEL_ENV_VAR,
    EvaluationError,
    GeminiStockEvaluator,
    _build_advise_prompt,
    _build_evaluation_prompt,
    _build_suggest_prompt,
    _compute_advise_signals,
    _estimate_etf_us_share,
    http_post_json,
    resolve_gemini_api_key,
    resolve_gemini_model,
)


def _sample_stock() -> StockData:
    return StockData(
        symbol="NVDA",
        name="NVIDIA Corporation",
        currency="USD",
        price=140.5,
        fifty_two_week_low=60.0,
        fifty_two_week_high=150.0,
        market_cap=3_400_000_000_000.0,
        trailing_pe=52.3,
        forward_pe=35.1,
        debt_to_equity=17.2,
        profit_margins=0.55,
        revenue_growth=0.94,
        recommendation_key="buy",
    )


def _breakdown_for_score(score: int) -> dict[str, int]:
    base, rem = divmod(score, 4)
    return {
        "fundamentals": base + (1 if rem > 0 else 0),
        "valuation": base + (1 if rem > 1 else 0),
        "catalysts_news": base + (1 if rem > 2 else 0),
        "risks_news": base,
    }


def _valid_evaluation_payload(**overrides: Any) -> dict[str, Any]:
    raw_score = overrides.get("score", 80)
    if isinstance(raw_score, int) and not isinstance(raw_score, bool) and 0 <= raw_score <= 100:
        default_breakdown = _breakdown_for_score(raw_score)
    else:
        default_breakdown = _breakdown_for_score(80)
    payload: dict[str, Any] = {
        "verdict": "ACHAT",
        "score": 80,
        "breakdown": default_breakdown,
        "comment": "Croissance IA très soutenue et marges élevées, valorisation exigeante.",
        "summary": "Croissance exceptionnelle et marges très élevées.",
        "strengths": ["Forte croissance du chiffre d'affaires", "Marges nettes élevées"],
        "risks": ["Valorisation exigeante", "Cycle semi-conducteurs"],
    }
    payload.update(overrides)
    return payload


def _gemini_response_from_parts(parts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": parts,
                }
            }
        ]
    }


def _gemini_response_from_text(text: str) -> dict[str, Any]:
    return _gemini_response_from_parts([{"text": text}])


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


# --- 1. Succès de l'évaluation ---


def test_evaluate_success_checks_request_and_returns_stock_evaluation() -> None:
    captured: dict[str, Any] = {}
    stock = _sample_stock()
    api_response = _gemini_response_from_text(json.dumps(_valid_evaluation_payload()))

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured["url"] = url
        captured["payload"] = payload
        captured["headers"] = headers
        captured["timeout"] = timeout
        return api_response

    evaluator = GeminiStockEvaluator(
        api_key="test-secret-key",
        model="gemini-4-neon",
        http_client=fake_http_client,
        api_base_url="https://api.example.test/v1beta/",
        timeout=30,
    )

    result = evaluator.evaluate(stock)

    assert (
        captured["url"]
        == "https://api.example.test/v1beta/models/gemini-4-neon:generateContent"
    )
    assert captured["headers"] == {"x-goog-api-key": "test-secret-key"}
    assert captured["timeout"] == 30

    sent_payload = captured["payload"]
    prompt_text = sent_payload["contents"][0]["parts"][0]["text"]
    assert "NVDA" in prompt_text
    assert "NVIDIA Corporation" in prompt_text
    assert "140.5" in prompt_text
    assert "35.1" in prompt_text

    gen_config = sent_payload["generationConfig"]
    assert gen_config["temperature"] == DEFAULT_TEMPERATURE == 0.2
    assert gen_config["responseMimeType"] == "application/json"
    schema = gen_config["responseSchema"]
    assert schema["type"] == "OBJECT"
    assert schema["properties"]["verdict"]["enum"] == ["ACHAT", "CONSERVER", "VENDRE"]
    assert schema["properties"]["score"]["minimum"] == 0
    assert schema["properties"]["score"]["maximum"] == 100
    assert schema["properties"]["comment"]["type"] == "STRING"
    breakdown_schema = schema["properties"]["breakdown"]
    assert breakdown_schema["type"] == "OBJECT"
    assert set(breakdown_schema["required"]) == {
        "fundamentals",
        "valuation",
        "catalysts_news",
        "risks_news",
    }
    for pillar in ("fundamentals", "valuation", "catalysts_news", "risks_news"):
        assert breakdown_schema["properties"][pillar] == {
            "type": "INTEGER",
            "minimum": 0,
            "maximum": 25,
        }
    assert set(schema["required"]) == {
        "verdict",
        "score",
        "breakdown",
        "comment",
        "summary",
        "strengths",
        "risks",
    }

    assert isinstance(result, StockEvaluation)
    assert result.symbol == "NVDA"
    assert result.verdict == "ACHAT"
    assert result.decision_label == "Achat"
    assert result.score == 80
    assert result.breakdown == EvaluationBreakdown(
        fundamentals=20,
        valuation=20,
        catalysts_news=20,
        risks_news=20,
    )
    assert (
        result.comment
        == "Croissance IA très soutenue et marges élevées, valorisation exigeante."
    )
    assert result.summary == "Croissance exceptionnelle et marges très élevées."
    assert result.strengths == ["Forte croissance du chiffre d'affaires", "Marges nettes élevées"]
    assert result.risks == ["Valorisation exigeante", "Cycle semi-conducteurs"]
    assert result.model == "gemini-4-neon"

    with pytest.raises(ValidationError):
        setattr(result, "score", 50)


def test_evaluate_ignores_thought_parts_and_uses_final_json() -> None:
    response = _gemini_response_from_parts(
        [
            {"thought": True, "text": "Réflexion interne qui n'est pas du JSON valide {["},
            {"text": json.dumps(_valid_evaluation_payload(verdict="CONSERVER", score=60))},
        ]
    )

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: response,
    )

    result = evaluator.evaluate(_sample_stock())

    assert result.verdict == "CONSERVER"
    assert result.score == 60
    assert result.model == DEFAULT_GEMINI_MODEL


def test_evaluate_uses_default_base_url_and_overrides_symbol_and_model() -> None:
    captured_url: list[str] = []
    # Même si Gemini renvoie symbol/model dans son JSON, l'évaluateur impose les siens.
    raw_payload = _valid_evaluation_payload(symbol="WRONG", model="wrong-model")
    response = _gemini_response_from_text(json.dumps(raw_payload))

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured_url.append(url)
        return response

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    result = evaluator.evaluate(_sample_stock())

    assert captured_url == [
        f"{DEFAULT_GEMINI_API_BASE_URL}/models/{DEFAULT_GEMINI_MODEL}:generateContent"
    ]
    assert result.symbol == "NVDA"
    assert result.model == DEFAULT_GEMINI_MODEL


# --- 2. Résolution de la clé API ---


def test_resolve_api_key_prefers_explicit_argument_over_env_and_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_API_KEY=from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("GEMINI_API_KEY", "from-env")

    resolved = resolve_gemini_api_key(api_key="  from-arg  ", env_path=env_file)

    assert resolved == "from-arg"


def test_resolve_api_key_from_environment_over_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_API_KEY=from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("GEMINI_API_KEY", "  from-env-key  ")

    resolved = resolve_gemini_api_key(env_path=env_file)

    assert resolved == "from-env-key"


@pytest.mark.parametrize(
    ("env_content", "expected"),
    [
        (
            "\n# Commentaire\nOTHER_KEY=foo\nGEMINI_API_KEY=plain-key\n",
            "plain-key",
        ),
        (
            "export GEMINI_API_KEY=\"double-quoted-key\"\n",
            "double-quoted-key",
        ),
        (
            "export\tGEMINI_API_KEY='single-quoted-key'\n",
            "single-quoted-key",
        ),
        (
            "# Ligne sans égal ignorée\nINVALID_LINE\nGEMINI_API_KEY=first\nGEMINI_API_KEY=last\n",
            "last",
        ),
        (
            'GEMINI_API_KEY="quoted-with-comment" # commentaire prod\n',
            "quoted-with-comment",
        ),
        (
            "GEMINI_API_KEY='single-with-comment'   # commentaire\n",
            "single-with-comment",
        ),
        (
            "GEMINI_API_KEY=plain-with-comment # commentaire\n",
            "plain-with-comment",
        ),
        (
            "GEMINI_API_KEY=key#non-comment\n",
            "key#non-comment",
        ),
    ],
)
def test_resolve_api_key_from_dotenv_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_content: str,
    expected: str,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(env_content, encoding="utf-8")

    resolved = resolve_gemini_api_key(env_path=env_file)

    assert resolved == expected


def test_resolve_api_key_falls_back_to_dotenv_when_env_var_is_blank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "   ")
    env_file = tmp_path / ".env"
    env_file.write_text('GEMINI_API_KEY="fallback-key"\n', encoding="utf-8")

    assert resolve_gemini_api_key(env_path=env_file) == "fallback-key"


@pytest.mark.parametrize(
    ("explicit_key", "env_var", "dotenv_content"),
    [
        (None, None, None),
        (None, "", None),
        (None, "   ", "# seulement un commentaire\nOTHER=123\n"),
        (None, None, 'GEMINI_API_KEY=""\n'),
        ("   ", "from-env-should-not-be-used", "GEMINI_API_KEY=from-dotenv\n"),
    ],
)
def test_resolve_api_key_missing_or_empty_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit_key: str | None,
    env_var: str | None,
    dotenv_content: str | None,
) -> None:
    if env_var is None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GEMINI_API_KEY", env_var)

    env_file = tmp_path / ".env"
    if dotenv_content is not None:
        env_file.write_text(dotenv_content, encoding="utf-8")

    with pytest.raises(EvaluationError):
        resolve_gemini_api_key(api_key=explicit_key, env_path=env_file)

    with pytest.raises(EvaluationError):
        GeminiStockEvaluator(api_key=explicit_key, env_path=env_file)


# --- 3. JSON invalide et structure de réponse invalide ---


@pytest.mark.parametrize(
    "raw_text",
    [
        "{invalid json",
        "not json at all",
        "[1, 2, 3]",
        "null",
        '"just a string"',
        "42",
    ],
)
def test_evaluate_raises_on_invalid_or_non_object_json(raw_text: str) -> None:
    response = _gemini_response_from_text(raw_text)
    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: response,
    )

    with pytest.raises(EvaluationError):
        evaluator.evaluate(_sample_stock())


@pytest.mark.parametrize(
    "api_response",
    [
        {},
        {"candidates": []},
        {"candidates": ["not-a-dict"]},
        {"candidates": [{}]},
        {"candidates": [{"content": {}}]},
        {"candidates": [{"content": {"parts": "not-a-list"}}]},
        {"candidates": [{"content": {"parts": []}}]},
        {"candidates": [{"content": {"parts": [{"text": "   "}]}}]},
        {"candidates": [{"content": {"parts": [{"thought": True, "text": "{}"}]}}]},
    ],
)
def test_evaluate_raises_on_invalid_response_structure(api_response: dict[str, Any]) -> None:
    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: api_response,
    )

    with pytest.raises(EvaluationError):
        evaluator.evaluate(_sample_stock())


def test_evaluate_raises_when_http_client_returns_non_dict() -> None:
    def bad_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> Any:
        return ["unexpected", "list"]

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=bad_client)

    with pytest.raises(EvaluationError):
        evaluator.evaluate(_sample_stock())


# --- 4. Erreur API / réseau / HTTP ---


def test_evaluate_wraps_http_client_exception_and_redacts_api_key() -> None:
    secret_key = "AIzaSySecretKey12345"

    def failing_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        raise RuntimeError(f"network down for key {secret_key}")

    evaluator = GeminiStockEvaluator(api_key=secret_key, http_client=failing_client)

    with pytest.raises(EvaluationError) as exc_info:
        evaluator.evaluate(_sample_stock())

    message = str(exc_info.value)
    formatted_tb = "".join(traceback.format_exception(exc_info.value))
    assert secret_key not in message
    assert secret_key not in formatted_tb
    assert "***" in message
    assert "network down" in message
    assert exc_info.value.__cause__ is None


def test_evaluate_preserves_cause_when_exception_has_no_secret() -> None:
    def failing_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        raise RuntimeError("plain network error")

    evaluator = GeminiStockEvaluator(api_key="test-secret-key", http_client=failing_client)

    with pytest.raises(EvaluationError) as exc_info:
        evaluator.evaluate(_sample_stock())

    assert isinstance(exc_info.value.__cause__, RuntimeError)


def test_evaluate_propagates_evaluation_error_from_http_client() -> None:
    original_error = EvaluationError("erreur déjà formatée")

    def failing_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        raise original_error

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=failing_client)

    with pytest.raises(EvaluationError) as exc_info:
        evaluator.evaluate(_sample_stock())

    assert exc_info.value is original_error


@pytest.mark.parametrize(
    ("error_response", "expected_fragment"),
    [
        ({"error": {"code": 429, "message": "Quota exceeded"}}, "Quota exceeded"),
        ({"error": "Service temporarily unavailable"}, "Service temporarily unavailable"),
    ],
)
def test_evaluate_raises_on_api_error_payload(
    error_response: dict[str, Any], expected_fragment: str
) -> None:
    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: error_response,
    )

    with pytest.raises(EvaluationError) as exc_info:
        evaluator.evaluate(_sample_stock())

    assert expected_fragment in str(exc_info.value)


def test_http_post_json_success(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> _FakeHTTPResponse:
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = dict(request.header_items())
        captured["data"] = request.data
        captured["timeout"] = timeout
        return _FakeHTTPResponse(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = http_post_json(
        url="https://api.example.test/generate",
        payload={"hello": "world"},
        headers={"x-goog-api-key": "secret-token"},
        timeout=15,
    )

    assert result == {"ok": True}
    assert captured["url"] == "https://api.example.test/generate"
    assert captured["method"] == "POST"
    assert captured["timeout"] == 15
    assert json.loads(captured["data"].decode("utf-8")) == {"hello": "world"}
    headers_lower = {k.lower(): v for k, v in captured["headers"].items()}
    assert headers_lower["content-type"] == "application/json"
    assert headers_lower["x-goog-api-key"] == "secret-token"


@pytest.mark.parametrize(
    "error_body_builder",
    [
        lambda secret: json.dumps({"error": {"message": f"Invalid API key {secret}"}}).encode(
            "utf-8"
        ),
        lambda secret: f"Forbidden for token {secret}".encode(),
    ],
)
def test_http_post_json_http_error_sanitizes_api_key(
    monkeypatch: pytest.MonkeyPatch,
    error_body_builder: Any,
) -> None:
    secret = "super-secret-gemini-key"
    error_body: bytes = error_body_builder(secret)

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        raise urllib.error.HTTPError(
            url=request.full_url,
            code=403,
            msg="Forbidden",
            hdrs=HTTPMessage(),
            fp=io.BytesIO(error_body),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(EvaluationError) as exc_info:
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={"x-goog-api-key": secret},
            timeout=10,
        )

    message = str(exc_info.value)
    assert "403" in message
    assert secret not in message
    assert "***" in message
    assert isinstance(exc_info.value.__cause__, urllib.error.HTTPError)


def test_http_post_json_url_error_sanitizes_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "secret-url-error-key"

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        raise urllib.error.URLError(f"DNS failure with {secret}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(EvaluationError) as exc_info:
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={"x-goog-api-key": secret},
            timeout=10,
            max_retries=0,
        )

    message = str(exc_info.value)
    formatted_tb = "".join(traceback.format_exception(exc_info.value))
    assert secret not in message
    assert secret not in formatted_tb
    assert "***" in message
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize("invalid_timeout", [0, -1, True, False])
def test_http_post_json_rejects_invalid_timeout(invalid_timeout: int) -> None:
    with pytest.raises(EvaluationError, match="timeout"):
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={},
            timeout=invalid_timeout,
        )


def test_http_post_json_redacts_bearer_authorization_and_hides_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "tok-secret-bearer-999"

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        raise urllib.error.URLError(f"proxy rejected token {token}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(EvaluationError) as exc_info:
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
            max_retries=0,
        )

    formatted_tb = "".join(traceback.format_exception(exc_info.value))
    assert token not in str(exc_info.value)
    assert token not in formatted_tb
    assert "***" in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_http_post_json_timeout_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(EvaluationError) as exc_info:
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={},
            timeout=12,
            max_retries=0,
        )

    assert "12s" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, TimeoutError)


@pytest.mark.parametrize("raw_body", [b"<html>Bad Gateway</html>", b"[1, 2, 3]"])
def test_http_post_json_invalid_or_non_object_http_response(
    monkeypatch: pytest.MonkeyPatch, raw_body: bytes
) -> None:
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda request, timeout: _FakeHTTPResponse(raw_body),
    )

    with pytest.raises(EvaluationError):
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={},
            timeout=10,
        )


# --- 5. Validation Pydantic ---


@pytest.mark.parametrize("score", range(0, 101))
def test_stock_evaluation_accepts_valid_verdicts_and_scores(score: int) -> None:
    verdict = expected_verdict_for_score(score)
    evaluation = StockEvaluation(
        symbol="AAPL",
        verdict=verdict,
        score=score,
        comment="Avis concis sur l'action.",
        summary="Synthèse factuelle.",
        strengths=["Point fort"],
        risks=["Risque"],
        model=DEFAULT_GEMINI_MODEL,
    )

    assert evaluation.verdict == verdict
    assert evaluation.score == score
    assert evaluation.comment == "Avis concis sur l'action."
    with pytest.raises(ValidationError):
        setattr(evaluation, "verdict", "VENDRE")


@pytest.mark.parametrize(
    ("score", "incoherent_verdict"),
    [
        (0, "CONSERVER"),
        (39, "ACHAT"),
        (40, "VENDRE"),
        (69, "ACHAT"),
        (70, "CONSERVER"),
        (100, "VENDRE"),
    ],
)
def test_stock_evaluation_rejects_incoherent_score_and_verdict(
    score: int, incoherent_verdict: Verdict
) -> None:
    data: dict[str, Any] = {
        **_valid_evaluation_payload(score=score, verdict=incoherent_verdict),
        "symbol": "AAPL",
        "model": DEFAULT_GEMINI_MODEL,
    }
    with pytest.raises(ValidationError, match="incohérent"):
        StockEvaluation.model_validate(data)

    response = _gemini_response_from_text(
        json.dumps(_valid_evaluation_payload(score=score, verdict=incoherent_verdict))
    )
    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: response,
    )
    with pytest.raises(EvaluationError, match="incohérent"):
        evaluator.evaluate(_sample_stock())


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"verdict": "HOLD"},
        {"score": -1},
        {"score": 101},
        {"score": True},
        {"score": False},
        {"score": 75.5},
        {"score": "haut"},
        {"comment": None},
        {"comment": ""},
        {"comment": "   \t\n  "},
        {"comment": 123},
        {"comment": ["liste"]},
        {"comment": True},
        {"summary": ""},
        {"summary": "   "},
        {"symbol": "  "},
        {"model": ""},
        {"strengths": "pas une liste"},
    ],
)
def test_stock_evaluation_direct_validation_rejects_invalid_values(
    invalid_fields: dict[str, Any],
) -> None:
    data: dict[str, Any] = {
        **_valid_evaluation_payload(),
        "symbol": "AAPL",
        "model": DEFAULT_GEMINI_MODEL,
        **invalid_fields,
    }

    with pytest.raises(ValidationError):
        StockEvaluation.model_validate(data)


@pytest.mark.parametrize(
    "missing_field",
    ["symbol", "verdict", "score", "comment", "summary", "strengths", "risks", "model"],
)
def test_stock_evaluation_direct_validation_rejects_missing_fields(missing_field: str) -> None:
    data: dict[str, Any] = {
        **_valid_evaluation_payload(),
        "symbol": "AAPL",
        "model": DEFAULT_GEMINI_MODEL,
    }
    del data[missing_field]

    with pytest.raises(ValidationError):
        StockEvaluation.model_validate(data)


@pytest.mark.parametrize(
    "bad_gemini_payload",
    [
        _valid_evaluation_payload(verdict="HOLD"),
        _valid_evaluation_payload(score=-1),
        _valid_evaluation_payload(score=101),
        _valid_evaluation_payload(score=True),
        _valid_evaluation_payload(score=False),
        _valid_evaluation_payload(comment=123),
        _valid_evaluation_payload(strengths="Croissance forte"),
        {
            "verdict": "ACHAT",
            "score": 80,
            "breakdown": _breakdown_for_score(80),
            "summary": "Synthèse sans commentaire.",
            "strengths": ["Point fort"],
            "risks": ["Risque"],
        },
        {
            "verdict": "ACHAT",
            "score": 80,
            "breakdown": _breakdown_for_score(80),
            "comment": "Commentaire sans synthèse.",
            "strengths": ["Point fort"],
            "risks": ["Risque"],
        },
    ],
)
def test_evaluate_wraps_pydantic_validation_error(bad_gemini_payload: dict[str, Any]) -> None:
    response = _gemini_response_from_text(json.dumps(bad_gemini_payload))
    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: response,
    )

    with pytest.raises(EvaluationError):
        evaluator.evaluate(_sample_stock())


def test_stock_evaluation_comment_normalizes_whitespace_and_keeps_exact_limit() -> None:
    exact_comment = "a" * MAX_COMMENT_LENGTH
    eval_exact = StockEvaluation(
        symbol="AAPL",
        verdict="CONSERVER",
        score=50,
        comment=exact_comment,
        summary="Synthèse.",
        strengths=["Solidité"],
        risks=["Concurrence"],
        model=DEFAULT_GEMINI_MODEL,
    )
    assert eval_exact.comment == exact_comment
    assert len(eval_exact.comment) == MAX_COMMENT_LENGTH

    eval_whitespace = StockEvaluation(
        symbol="AAPL",
        verdict="ACHAT",
        score=80,
        comment="  Croissance\tsoutenue \n  et   marges  solides.  ",
        summary="Synthèse.",
        strengths=["Solidité"],
        risks=["Concurrence"],
        model=DEFAULT_GEMINI_MODEL,
    )
    assert eval_whitespace.comment == "Croissance soutenue et marges solides."


@pytest.mark.parametrize(
    "long_comment",
    [
        " ".join(["croissance"] * 30),
        "x" * 260,
        "Marges solides, " * 20,
    ],
)
def test_stock_evaluation_comment_truncates_with_ellipsis_within_limit(long_comment: str) -> None:
    evaluation = StockEvaluation(
        symbol="NVDA",
        verdict="ACHAT",
        score=90,
        comment=long_comment,
        summary="Synthèse.",
        strengths=["Point fort"],
        risks=["Risque"],
        model=DEFAULT_GEMINI_MODEL,
    )

    assert len(evaluation.comment) <= MAX_COMMENT_LENGTH
    assert evaluation.comment.endswith("…")
    assert not evaluation.comment[:-1].endswith(" ")


def test_stock_evaluation_comment_truncation_avoids_splitting_word_when_possible() -> None:
    # Construit une phrase qui franchit la limite de 200 caractères au milieu du mot "valorisation".
    prefix = " ".join(["fondamentaux"] * 15)  # 194 caractères
    long_comment = f"{prefix} valorisation attractive"
    assert len(long_comment) > MAX_COMMENT_LENGTH

    evaluation = StockEvaluation(
        symbol="NVDA",
        verdict="ACHAT",
        score=80,
        comment=long_comment,
        summary="Synthèse.",
        strengths=["Point fort"],
        risks=["Risque"],
        model=DEFAULT_GEMINI_MODEL,
    )

    assert evaluation.comment == f"{prefix}…"
    assert len(evaluation.comment) <= MAX_COMMENT_LENGTH


@pytest.mark.parametrize(
    ("verdict", "score", "expected_label"),
    [
        ("ACHAT", 80, "Achat"),
        ("CONSERVER", 50, "Conserver"),
        ("VENDRE", 20, "Vendre"),
    ],
)
def test_format_verdict_and_decision_label(
    verdict: Verdict, score: int, expected_label: str
) -> None:
    assert format_verdict(verdict) == expected_label

    evaluation = StockEvaluation(
        symbol="NVDA",
        verdict=verdict,
        score=score,
        comment="Avis neutre.",
        summary="Synthèse.",
        strengths=["Point fort"],
        risks=["Risque"],
        model=DEFAULT_GEMINI_MODEL,
    )
    assert evaluation.decision_label == expected_label


def test_evaluation_response_schema_and_prompt_specifications() -> None:
    properties = _EVALUATION_RESPONSE_SCHEMA["properties"]
    assert properties["score"]["type"] == "INTEGER"
    assert properties["score"]["minimum"] == 0
    assert properties["score"]["maximum"] == 100
    assert properties["comment"]["type"] == "STRING"
    assert "comment" in _EVALUATION_RESPONSE_SCHEMA["required"]
    assert set(_EVALUATION_RESPONSE_SCHEMA["required"]) == {
        "verdict",
        "score",
        "breakdown",
        "comment",
        "summary",
        "strengths",
        "risks",
    }
    breakdown_props = properties["breakdown"]["properties"]
    for pillar in ("fundamentals", "valuation", "catalysts_news", "risks_news"):
        assert breakdown_props[pillar]["type"] == "INTEGER"
        assert breakdown_props[pillar]["minimum"] == 0
        assert breakdown_props[pillar]["maximum"] == 25

    prompt = _build_evaluation_prompt(_sample_stock(), analysis_date="2026-11-21")
    assert "0 (très défavorable) et 100 (très favorable)" in prompt
    assert "0-39 => VENDRE" in prompt
    assert "40-69 => CONSERVER" in prompt
    assert "70-100 => ACHAT" in prompt
    assert (
        f"comment : avis concis et purement analytique en français ({MAX_COMMENT_LENGTH} caractères maximum)"
        in prompt
    )
    assert "sans répéter la note ni la décision" in prompt


# --- 6. Validation des paramètres de configuration ---


@pytest.mark.parametrize("invalid_model", ["", "   "])
def test_evaluator_rejects_empty_model(invalid_model: str) -> None:
    with pytest.raises(EvaluationError):
        GeminiStockEvaluator(api_key="test-key", model=invalid_model)


@pytest.mark.parametrize("invalid_base_url", ["", "   ", "/"])
def test_evaluator_rejects_empty_api_base_url(invalid_base_url: str) -> None:
    with pytest.raises(EvaluationError):
        GeminiStockEvaluator(api_key="test-key", api_base_url=invalid_base_url)


@pytest.mark.parametrize("invalid_timeout", [0, -1, -30, True, False])
def test_evaluator_rejects_invalid_timeout(invalid_timeout: int) -> None:
    with pytest.raises(EvaluationError):
        GeminiStockEvaluator(api_key="test-key", timeout=invalid_timeout)


def test_resolve_api_key_uses_env_path_override_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    custom_env = tmp_path / "custom.env"
    custom_env.write_text("GEMINI_API_KEY=from-custom-env-path\n", encoding="utf-8")
    monkeypatch.setenv(ENV_PATH_ENV_VAR, str(custom_env))

    assert resolve_gemini_api_key() == "from-custom-env-path"


@pytest.mark.parametrize("status_code", [429, 503])
def test_http_post_json_retries_transient_http_errors_with_backoff(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    attempts = 0
    delays: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise urllib.error.HTTPError(
                url=request.full_url,
                code=status_code,
                msg="Transient",
                hdrs=HTTPMessage(),
                fp=io.BytesIO(b'{"error": {"message": "Try again"}}'),
            )
        return _FakeHTTPResponse(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = http_post_json(
        url="https://api.example.test/generate",
        payload={"a": 1},
        headers={},
        timeout=10,
        max_retries=2,
        backoff_seconds=0.5,
        sleep=delays.append,
    )

    assert result == {"ok": True}
    assert attempts == 3
    assert delays == [0.5, 1.0]


def test_http_post_json_retries_timeout_and_fails_when_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    delays: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        nonlocal attempts
        attempts += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(EvaluationError, match="10s"):
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={},
            timeout=10,
            max_retries=2,
            backoff_seconds=0.25,
            sleep=delays.append,
        )

    assert attempts == 3
    assert delays == [0.25, 0.5]


def test_http_post_json_does_not_retry_non_retryable_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    delays: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        nonlocal attempts
        attempts += 1
        raise urllib.error.HTTPError(
            url=request.full_url,
            code=400,
            msg="Bad Request",
            hdrs=HTTPMessage(),
            fp=io.BytesIO(b'{"error": {"message": "Invalid argument"}}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(EvaluationError, match="400"):
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={},
            timeout=10,
            max_retries=2,
            backoff_seconds=0.5,
            sleep=delays.append,
        )

    assert attempts == 1
    assert delays == []


def test_http_post_json_retries_http_protocol_exception_and_fails_when_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    delays: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        nonlocal attempts
        attempts += 1
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(EvaluationError, match="protocole HTTP"):
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={},
            timeout=10,
            max_retries=2,
            backoff_seconds=0.25,
            sleep=delays.append,
        )

    assert attempts == 3
    assert delays == [0.25, 0.5]


def test_http_post_json_respects_retry_after_and_closes_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    delays: list[float] = []
    streams: list[io.BytesIO] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            hdrs = HTTPMessage()
            hdrs["Retry-After"] = "7"
            stream = io.BytesIO(b'{"error": {"message": "Rate limited"}}')
            streams.append(stream)
            raise urllib.error.HTTPError(
                url=request.full_url,
                code=429,
                msg="Too Many Requests",
                hdrs=hdrs,
                fp=stream,
            )
        return _FakeHTTPResponse(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = http_post_json(
        url="https://api.example.test/generate",
        payload={"a": 1},
        headers={},
        timeout=10,
        max_retries=2,
        backoff_seconds=1.0,
        sleep=delays.append,
    )

    assert result == {"ok": True}
    assert attempts == 2
    assert delays == [7.0]
    assert streams[0].closed


@pytest.mark.parametrize(
    ("api_response", "expected_fragment"),
    [
        ({"promptFeedback": {"blockReason": "SAFETY"}}, "blockReason=SAFETY"),
        (
            {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": '{"verdict": "ACHAT"'}]},
                    }
                ]
            },
            "finishReason=MAX_TOKENS",
        ),
        (
            {"candidates": [{"finishReason": "SAFETY"}]},
            "finishReason=SAFETY",
        ),
    ],
)
def test_evaluate_reports_block_reason_and_non_stop_finish_reason(
    api_response: dict[str, Any], expected_fragment: str
) -> None:
    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: api_response,
    )

    with pytest.raises(EvaluationError, match=expected_fragment):
        evaluator.evaluate(_sample_stock())


# --- 7. Recherche Google (grounding) et extraction des sources ---


def test_evaluate_enables_google_search_by_default_and_extracts_sources() -> None:
    from datetime import UTC, datetime

    captured: dict[str, Any] = {}
    api_response: dict[str, Any] = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "text": json.dumps(
                                _valid_evaluation_payload(sources=["https://hallucinated.invalid"])
                            )
                        }
                    ],
                },
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"title": "Reuters", "uri": "https://reuters.com/nvda"}},
                        {"web": {"title": "Reuters", "uri": "https://reuters.com/nvda"}},
                        {"web": {"uri": "https://bloomberg.com/nvda"}},
                        {"web": {"title": "No URI"}},
                        "invalid-chunk",
                    ]
                },
            }
        ]
    }

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured["payload"] = payload
        return api_response

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        clock=lambda: datetime(2026, 11, 21, 12, 0, tzinfo=UTC),
    )

    result = evaluator.evaluate(_sample_stock())

    assert captured["payload"]["tools"] == [{"google_search": {}}]
    prompt_text = captured["payload"]["contents"][0]["parts"][0]["text"]
    assert "2026-11-21" in prompt_text
    assert "recherche Google" in prompt_text
    assert "actualité récente" in prompt_text
    assert result.sources == [
        "Reuters (https://reuters.com/nvda)",
        "https://bloomberg.com/nvda",
    ]


# --- 8. Résilience lecture HTTP (ConnectionError/SSL pendant read & taille max) ---


@pytest.mark.parametrize(
    "read_exc",
    [
        ConnectionResetError("connection reset by peer"),
        ssl.SSLEOFError("EOF occurred in violation of protocol"),
    ],
)
def test_http_post_json_retries_transient_connection_or_ssl_error_during_read(
    monkeypatch: pytest.MonkeyPatch, read_exc: Exception
) -> None:
    attempts = 0
    delays: list[float] = []

    class _FlakyBodyResponse:
        def __enter__(self) -> "_FlakyBodyResponse":
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def read(self, amt: int | None = None) -> bytes:
            raise read_exc

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return _FlakyBodyResponse()
        return _FakeHTTPResponse(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = http_post_json(
        url="https://api.example.test/generate",
        payload={"a": 1},
        headers={},
        timeout=10,
        max_retries=2,
        backoff_seconds=0.5,
        sleep=delays.append,
    )

    assert result == {"ok": True}
    assert attempts == 2
    assert delays == [0.5]


@pytest.mark.parametrize(
    "ssl_exc",
    [
        urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed")),
        ssl.SSLCertVerificationError("certificate verify failed"),
    ],
)
def test_http_post_json_does_not_retry_ssl_cert_verification_error(
    monkeypatch: pytest.MonkeyPatch,
    ssl_exc: Exception,
) -> None:
    attempts = 0
    delays: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> Any:
        nonlocal attempts
        attempts += 1
        raise ssl_exc

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(EvaluationError, match="Erreur réseau"):
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={},
            timeout=10,
            max_retries=2,
            backoff_seconds=0.5,
            sleep=delays.append,
        )

    assert attempts == 1
    assert delays == []


def test_evaluate_retries_once_on_incoherent_score_verdict_and_succeeds() -> None:
    captured_prompts: list[str] = []
    responses = [
        _gemini_response_from_text(json.dumps(_valid_evaluation_payload(score=60, verdict="ACHAT"))),
        _gemini_response_from_text(
            json.dumps(_valid_evaluation_payload(score=60, verdict="CONSERVER"))
        ),
    ]

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return responses.pop(0)

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        max_validation_retries=1,
    )

    result = evaluator.evaluate(_sample_stock())

    assert len(captured_prompts) == 2
    assert "échoué à la validation" not in captured_prompts[0]
    assert "échoué à la validation" in captured_prompts[1]
    assert result.score == 60
    assert result.verdict == "CONSERVER"


def test_evaluate_retries_on_invalid_json_and_validates_max_validation_retries() -> None:
    calls = 0

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _gemini_response_from_text("{not valid json")
        return _gemini_response_from_text(json.dumps(_valid_evaluation_payload()))

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        max_validation_retries=1,
    )
    result = evaluator.evaluate(_sample_stock())
    assert calls == 2
    assert result.verdict == "ACHAT"

    calls_no_retry = 0

    def failing_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        nonlocal calls_no_retry
        calls_no_retry += 1
        return _gemini_response_from_text("{not valid json")

    no_retry_evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=failing_client,
        max_validation_retries=0,
    )
    with pytest.raises(EvaluationError, match="JSON invalide"):
        no_retry_evaluator.evaluate(_sample_stock())
    assert calls_no_retry == 1

    for bad_retries in (-1, True, False):
        with pytest.raises(EvaluationError, match="max_validation_retries"):
            GeminiStockEvaluator(api_key="test-key", max_validation_retries=bad_retries)


def test_http_post_json_rejects_oversized_response_body(monkeypatch: pytest.MonkeyPatch) -> None:
    read_sizes: list[int | None] = []

    class _LargeResponse:
        def __enter__(self) -> "_LargeResponse":
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def read(self, amt: int | None = None) -> bytes:
            read_sizes.append(amt)
            return b"x" * (amt if amt is not None else 1024)

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: _LargeResponse())

    with pytest.raises(EvaluationError, match="trop volumineuse"):
        http_post_json(
            url="https://api.example.test/generate",
            payload={"a": 1},
            headers={},
            timeout=10,
            max_response_bytes=64,
        )

    assert read_sizes == [65]


def test_evaluate_injects_portfolio_context_into_prompt() -> None:
    captured_prompts: list[str] = []
    stock = _sample_stock()
    response = _gemini_response_from_text(json.dumps(_valid_evaluation_payload()))

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return response

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    context = "Profil Sacha : poids actuel NVDA = 28.5%, limite max = 25.0%, stratégie = Croissance tech."

    result = evaluator.evaluate(stock, portfolio_context=context)

    assert result.symbol == "NVDA"
    assert len(captured_prompts) == 1
    sent_prompt = captured_prompts[0]
    assert "Contexte portefeuille du profil" in sent_prompt
    assert context in sent_prompt


def test_evaluate_without_portfolio_context_preserves_historical_prompt() -> None:
    captured_prompts: list[str] = []
    stock = _sample_stock()
    response = _gemini_response_from_text(json.dumps(_valid_evaluation_payload()))

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return response

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)

    result_default = evaluator.evaluate(stock)
    result_blank = evaluator.evaluate(stock, portfolio_context="   \n\t  ")

    assert result_default.verdict == "ACHAT"
    assert result_blank.verdict == "ACHAT"
    assert len(captured_prompts) == 2
    assert "Contexte portefeuille du profil" not in captured_prompts[0]
    assert captured_prompts[0] == captured_prompts[1]
    assert captured_prompts[0] == _build_evaluation_prompt(
        stock, analysis_date=evaluator._clock().date().isoformat()
    )


def test_evaluate_excludes_recommendation_key_from_prompt() -> None:
    captured_prompts: list[str] = []
    stock = _sample_stock().model_copy(update={"recommendation_key": "strong_buy"})
    response = _gemini_response_from_text(json.dumps(_valid_evaluation_payload()))

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return response

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    evaluator.evaluate(stock)

    assert len(captured_prompts) == 1
    sent_prompt = captured_prompts[0]
    assert "recommendation_key" not in sent_prompt
    assert "strong_buy" not in sent_prompt
    assert "NVDA" in sent_prompt
    assert "35.1" in sent_prompt


def test_evaluation_prompt_includes_calibrated_score_rubric_and_per_convention() -> None:
    prompt = _build_evaluation_prompt(_sample_stock(), analysis_date="2026-12-10")

    for tier in ("85-100", "75-84", "70-74", "55-69", "40-54", "0-39"):
        assert tier in prompt

    assert "67-68" in prompt
    assert "empiler" in prompt
    assert "PER fwd" in prompt
    assert "PER trailing" in prompt


def test_evaluation_prompt_includes_calibration_arbitration_rules() -> None:
    prompt = _build_evaluation_prompt(_sample_stock(), analysis_date="2026-12-10")

    # 1. CapEx d'infrastructure volontaires vs détérioration structurelle + barème homogène entre pairs.
    assert "CapEx d'infrastructure" in prompt
    assert "détérioration structurelle" in prompt
    assert "barème homogène entre pairs" in prompt
    assert "Réserve 40-54 aux risques critiques non maîtrisés" in prompt

    # 2. Encadrement et signalement des PER fwd atypiques dans risks.
    assert "PER fwd atypiques" in prompt
    assert "< 10x" in prompt
    assert "anomalie de consensus dans risks" in prompt

    # 3. Cohérence ACHAT opportuniste (70-74) et bascule vers CONSERVER (55-69).
    assert "ACHAT opportuniste (70-74)" in prompt
    assert "asymétrie rendement/risque positive" in prompt
    assert "CONSERVER (55-69)" in prompt


def test_gemini_model_resolution_from_env_default_and_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_urls: list[str] = []
    stock = _sample_stock()
    response = _gemini_response_from_text(json.dumps(_valid_evaluation_payload()))

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured_urls.append(url)
        return response

    # 1. Absente -> repli sur DEFAULT_GEMINI_MODEL.
    monkeypatch.delenv(GEMINI_MODEL_ENV_VAR, raising=False)
    assert resolve_gemini_model() == DEFAULT_GEMINI_MODEL
    eval_default = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    res_default = eval_default.evaluate(stock)
    assert res_default.model == DEFAULT_GEMINI_MODEL
    assert captured_urls[-1].endswith(f"/models/{DEFAULT_GEMINI_MODEL}:generateContent")

    # 2. Vide / espaces -> repli sur DEFAULT_GEMINI_MODEL.
    monkeypatch.setenv(GEMINI_MODEL_ENV_VAR, "   ")
    assert resolve_gemini_model() == DEFAULT_GEMINI_MODEL
    eval_blank = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    res_blank = eval_blank.evaluate(stock)
    assert res_blank.model == DEFAULT_GEMINI_MODEL
    assert captured_urls[-1].endswith(f"/models/{DEFAULT_GEMINI_MODEL}:generateContent")

    # 3. Définie dans GEMINI_MODEL -> utilisée (après strip).
    monkeypatch.setenv(GEMINI_MODEL_ENV_VAR, "  gemini-2.5-pro  ")
    assert resolve_gemini_model() == "gemini-2.5-pro"
    eval_env = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    res_env = eval_env.evaluate(stock)
    assert res_env.model == "gemini-2.5-pro"
    assert captured_urls[-1].endswith("/models/gemini-2.5-pro:generateContent")

    # 4. Argument explicite -> prioritaire sur GEMINI_MODEL.
    assert resolve_gemini_model("  gemini-2.5-flash ") == "gemini-2.5-flash"
    eval_explicit = GeminiStockEvaluator(
        api_key="test-key",
        model="gemini-2.5-flash",
        http_client=fake_http_client,
    )
    res_explicit = eval_explicit.evaluate(stock)
    assert res_explicit.model == "gemini-2.5-flash"
    assert captured_urls[-1].endswith("/models/gemini-2.5-flash:generateContent")

    # 5. Argument explicite vide -> erreur même si GEMINI_MODEL est défini.
    with pytest.raises(EvaluationError, match="modèle Gemini"):
        GeminiStockEvaluator(api_key="test-key", model="   ", http_client=fake_http_client)


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent",
        "file:///etc/passwd",
        "ftp://example.com/resource",
        "https:///missing-host",
    ],
)
def test_request_json_rejects_non_https_or_invalid_url(
    bad_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from portfolio_tracker._http import request_json

    called = False

    def fail_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("Aucun appel réseau ne doit être effectué pour une URL invalide.")

    monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)

    with pytest.raises(EvaluationError, match="(HTTPS requis|URL HTTP invalide)"):
        request_json(bad_url, payload={"hello": "world"}, error_cls=EvaluationError)

    assert called is False


def test_request_json_allows_http_only_when_explicitly_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from portfolio_tracker._http import request_json

    def fake_urlopen(request: urllib.request.Request, timeout: int) -> _FakeHTTPResponse:
        assert request.full_url == "http://127.0.0.1:8080/test"
        return _FakeHTTPResponse(b'{"ok": true}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = request_json(
        "http://127.0.0.1:8080/test",
        payload={"ping": 1},
        allow_http=True,
        error_cls=EvaluationError,
    )
    assert result == {"ok": True}

    with pytest.raises(EvaluationError, match="HTTPS requis"):
        request_json("file:///etc/passwd", allow_http=True, error_cls=EvaluationError)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            EvaluationError("Erreur HTTP 401: API key not valid"),
            "clé API Gemini invalide ou non autorisée (vérifie GEMINI_API_KEY)",
        ),
        (
            EvaluationError("Erreur HTTP 403 lors de l'appel à l'API Gemini"),
            "clé API Gemini invalide ou non autorisée (vérifie GEMINI_API_KEY)",
        ),
        (
            EvaluationError("Erreur HTTP 429: RESOURCE_EXHAUSTED quota exceeded"),
            "quota API Gemini dépassé, réessayez plus tard",
        ),
        (
            EvaluationError("Erreur HTTP 503: This model is currently experiencing high demand."),
            "modèle Gemini temporairement surchargé, réessayez dans quelques instants",
        ),
        (
            EvaluationError("HTTP 502 Bad Gateway"),
            "modèle Gemini temporairement surchargé, réessayez dans quelques instants",
        ),
        (
            EvaluationError("HTTP 504 Gateway Timeout — service unavailable"),
            "modèle Gemini temporairement surchargé, réessayez dans quelques instants",
        ),
        (
            EvaluationError("Model overloaded"),
            "modèle Gemini temporairement surchargé, réessayez dans quelques instants",
        ),
        (
            EvaluationError("Délai d'attente dépassé (60s)."),
            "délai d'attente Gemini dépassé, réessayez plus tard",
        ),
        (
            EvaluationError("Request timed out after 30s"),
            "délai d'attente Gemini dépassé, réessayez plus tard",
        ),
        (
            EvaluationError("Erreur HTTP 404: models/gemini-x is not found"),
            "modèle Gemini introuvable (vérifie GEMINI_MODEL)",
        ),
        (
            EvaluationError("Erreur réseau lors de la connexion"),
            "erreur réseau lors de l'appel Gemini, réessayez plus tard",
        ),
        (
            EvaluationError("Erreur protocole HTTP inattendue"),
            "erreur réseau lors de l'appel Gemini, réessayez plus tard",
        ),
        (
            EvaluationError("Erreur d'entrée/sortie socket"),
            "erreur réseau lors de l'appel Gemini, réessayez plus tard",
        ),
        (
            EvaluationError("Réponse bloquée (blockReason=SAFETY)"),
            "réponse Gemini invalide ou incomplète, réessayez",
        ),
        (
            EvaluationError("JSON invalide retourné par Gemini"),
            "réponse Gemini invalide ou incomplète, réessayez",
        ),
        (
            EvaluationError("Conseil portefeuille invalide"),
            "réponse Gemini invalide ou incomplète, réessayez",
        ),
        (
            EvaluationError("Incident inconnu côté fournisseur"),
            "évaluation Gemini indisponible",
        ),
        (
            RuntimeError("Boom interne"),
            "erreur interne lors de l'évaluation",
        ),
    ],
)
def test_format_safe_symbol_error_classification(exc: Exception, expected: str) -> None:
    from portfolio_tracker._evaluation import format_safe_symbol_error

    assert format_safe_symbol_error(exc) == expected


def test_format_safe_symbol_error_never_leaks_secrets_or_urls() -> None:
    from portfolio_tracker._evaluation import format_safe_symbol_error

    secret = "AIzaSySecretKey123456"
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent?key=" + secret
    for raw_msg in (
        f"HTTP 503 high demand on {url}",
        f"Délai d'attente dépassé sur {url}",
        f"Erreur inconnue avec {secret} et {url}",
    ):
        safe = format_safe_symbol_error(EvaluationError(raw_msg))
        assert secret not in safe
        assert "https://" not in safe
        assert "googleapis.com" not in safe


@pytest.mark.parametrize("redirect_code", [301, 302, 307, 308])
def test_request_json_blocks_http_redirects_without_leaking_headers(
    redirect_code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from email.message import Message

    from portfolio_tracker import _http

    calls: list[tuple[str, dict[str, str]]] = []
    secret_key = "SUPER-SECRET-GEMINI-KEY"

    class _FakeRedirectHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            calls.append((req.full_url, dict(req.header_items())))
            headers = Message()
            headers["Location"] = "https://attacker.example.com/steal"
            resp: Any = urllib.response.addinfourl(
                io.BytesIO(b"moved"),
                headers,
                req.full_url,
                code=redirect_code,
            )
            resp.msg = "Redirect"
            return resp

    test_opener = urllib.request.build_opener(
        _FakeRedirectHTTPSHandler(),
        _http._NoRedirectHandler(),
    )
    monkeypatch.setattr(_http, "_NO_REDIRECT_OPENER", test_opener)

    with pytest.raises(EvaluationError) as exc_info:
        _http.request_json(
            "https://generativelanguage.googleapis.com/v1beta/models/test:generateContent",
            payload={"contents": []},
            extra_headers={"x-goog-api-key": secret_key},
            error_cls=EvaluationError,
            max_retries=2,
        )

    # Aucune seconde requête vers attacker.example.com et aucun retry sur 3xx.
    assert len(calls) == 1
    assert calls[0][0].startswith("https://generativelanguage.googleapis.com/")
    assert f"Erreur HTTP {redirect_code}" in str(exc_info.value)
    assert secret_key not in str(exc_info.value)
    assert "attacker.example.com" not in str(exc_info.value)


# --- 9. Décomposition 4 piliers, température, grounding warning et prompt enrichi ---


def test_evaluator_temperature_default_custom_and_validation() -> None:
    captured_temperatures: list[float] = []
    response = _gemini_response_from_text(json.dumps(_valid_evaluation_payload()))

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured_temperatures.append(payload["generationConfig"]["temperature"])
        return response

    default_eval = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    default_eval.evaluate(_sample_stock())
    assert captured_temperatures[-1] == 0.2

    for valid_temp in (0.0, 0.5, 2.0):
        custom_eval = GeminiStockEvaluator(
            api_key="test-key",
            http_client=fake_http_client,
            temperature=valid_temp,
        )
        custom_eval.evaluate(_sample_stock())
        assert captured_temperatures[-1] == valid_temp

    for bad_temp in (-0.1, 2.01, float("nan"), float("inf"), float("-inf"), True, False, "0.2"):
        with pytest.raises(EvaluationError, match="temperature"):
            GeminiStockEvaluator(
                api_key="test-key",
                http_client=fake_http_client,
                temperature=bad_temp,  # type: ignore[arg-type]
            )


@pytest.mark.parametrize(
    "first_payload",
    [
        # Somme breakdown (76) != score (80)
        _valid_evaluation_payload(
            score=80,
            verdict="ACHAT",
            breakdown={
                "fundamentals": 20,
                "valuation": 18,
                "catalysts_news": 20,
                "risks_news": 18,
            },
        ),
        # Sous-score hors bornes (> 25)
        _valid_evaluation_payload(
            score=80,
            verdict="ACHAT",
            breakdown={
                "fundamentals": 26,
                "valuation": 18,
                "catalysts_news": 18,
                "risks_news": 18,
            },
        ),
        # Sous-score négatif
        _valid_evaluation_payload(
            score=50,
            verdict="CONSERVER",
            breakdown={
                "fundamentals": -1,
                "valuation": 17,
                "catalysts_news": 17,
                "risks_news": 17,
            },
        ),
        # Sous-score booléen
        _valid_evaluation_payload(
            score=46,
            verdict="CONSERVER",
            breakdown={
                "fundamentals": True,
                "valuation": 15,
                "catalysts_news": 15,
                "risks_news": 15,
            },
        ),
        # Champ breakdown absent
        {
            "verdict": "ACHAT",
            "score": 80,
            "comment": "Commentaire.",
            "summary": "Synthèse.",
            "strengths": ["Fort"],
            "risks": ["Risque"],
        },
    ],
)
def test_evaluate_retries_and_succeeds_on_invalid_or_incoherent_breakdown(
    first_payload: dict[str, Any],
) -> None:
    captured_prompts: list[str] = []
    valid_second = _valid_evaluation_payload(
        score=78,
        verdict="ACHAT",
        breakdown={
            "fundamentals": 21,
            "valuation": 18,
            "catalysts_news": 20,
            "risks_news": 19,
        },
    )
    responses = [
        _gemini_response_from_text(json.dumps(first_payload)),
        _gemini_response_from_text(json.dumps(valid_second)),
    ]

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return responses.pop(0)

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        max_validation_retries=1,
    )

    result = evaluator.evaluate(_sample_stock())

    assert len(captured_prompts) == 2
    assert "échoué à la validation" in captured_prompts[1]
    assert result.score == 78
    assert result.verdict == "ACHAT"
    assert result.breakdown == EvaluationBreakdown(
        fundamentals=21,
        valuation=18,
        catalysts_news=20,
        risks_news=19,
    )


def test_evaluate_raises_when_incoherent_breakdown_persists_after_retries() -> None:
    incoherent = _valid_evaluation_payload(
        score=85,
        verdict="ACHAT",
        breakdown={
            "fundamentals": 20,
            "valuation": 20,
            "catalysts_news": 20,
            "risks_news": 20,
        },
    )
    calls = 0

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _gemini_response_from_text(json.dumps(incoherent))

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        max_validation_retries=1,
    )

    with pytest.raises(EvaluationError, match="breakdown"):
        evaluator.evaluate(_sample_stock())
    assert calls == 2


def test_evaluate_logs_warning_only_when_grounding_returns_no_sources(
    caplog: pytest.LogCaptureFixture,
) -> None:
    response_without_sources = _gemini_response_from_text(json.dumps(_valid_evaluation_payload()))
    evaluator_no_src = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: response_without_sources,
    )

    with caplog.at_level(logging.WARNING, logger="portfolio_tracker.evaluator"):
        result_no_src = evaluator_no_src.evaluate(_sample_stock())

    assert result_no_src.sources == []
    assert any(
        "Aucune source Google Search retournée par Gemini pour NVDA." in rec.message
        for rec in caplog.records
    )

    caplog.clear()
    response_with_sources: dict[str, Any] = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": json.dumps(_valid_evaluation_payload())}],
                },
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"title": "Reuters", "uri": "https://reuters.com/nvda"}}
                    ]
                },
            }
        ]
    }
    evaluator_with_src = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda url, payload, headers, timeout: response_with_sources,
    )

    with caplog.at_level(logging.WARNING, logger="portfolio_tracker.evaluator"):
        result_with_src = evaluator_with_src.evaluate(_sample_stock())

    assert result_with_src.sources == ["Reuters (https://reuters.com/nvda)"]
    assert not any("Aucune source Google Search" in rec.message for rec in caplog.records)


def test_evaluation_prompt_includes_four_pillars_news_priority_and_enriched_stock_fields() -> None:
    enriched_stock = _sample_stock().model_copy(
        update={
            "sector": "Technology",
            "free_cash_flow": 60_850_000_000.0,
            "operating_cash_flow": 64_100_000_000.0,
            "return_on_equity": 1.19,
            "earnings_growth": 0.82,
        }
    )
    prompt = _build_evaluation_prompt(enriched_stock, analysis_date="2026-12-13")

    for expected_fragment in (
        "50 % fondamentaux/valorisation + 50 % actualité récente/risques",
        "fundamentals (0-25)",
        "valuation (0-25)",
        "catalysts_news (0-25)",
        "risks_news (0-25)",
        "Les chiffres yfinance fournis peuvent avoir du retard",
        "l'actualité récente issue de Google Search prime",
        "Repères sectoriels et cash-flow disponibles",
        "secteur=Technology",
        "ROE=119.0%",
        "croissance bénéfices=82.0%",
        '"sector": "Technology"',
        '"free_cash_flow": 60850000000.0',
        '"operating_cash_flow": 64100000000.0',
        '"return_on_equity": 1.19',
        '"earnings_growth": 0.82',
    ):
        assert expected_fragment in prompt

    minimal_prompt = _build_evaluation_prompt(_sample_stock(), analysis_date="2026-12-13")
    assert "Repères sectoriels et cash-flow disponibles" not in minimal_prompt


# --- Suggestions de diversification (suggest_diversification) ---


def _valid_suggest_payload(
    symbols: tuple[str, str, str] = ("JNJ", "ASML.AS", "SAP.DE"),
) -> dict[str, Any]:
    return {
        "ideas": [
            {
                "symbol": sym,
                "name": f"{sym} Group",
                "sector": "Diversifié",
                "rationale": f"Diversification pertinente apportée par {sym}.",
            }
            for sym in symbols
        ]
    }


def test_suggest_diversification_success_checks_schema_grounding_and_context() -> None:
    from portfolio_tracker.contracts import DiversificationSuggestions, SuggestPositionContext

    captured: dict[str, Any] = {}
    api_response: dict[str, Any] = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": json.dumps(_valid_suggest_payload())}],
                },
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"title": "Yahoo Finance", "uri": "https://finance.yahoo.com"}}
                    ]
                },
            }
        ]
    }

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        captured["url"] = url
        captured["payload"] = payload
        captured["headers"] = headers
        captured["timeout"] = timeout
        return api_response

    evaluator = GeminiStockEvaluator(
        api_key="test-secret-key",
        model="gemini-2.5-flash",
        http_client=fake_http_client,
    )

    result = evaluator.suggest_diversification(
        held_positions=[
            SuggestPositionContext(
                symbol="NVDA",
                weight_pct=42.5,
                sector="Technology",
                country="United States",
                currency="USD",
                score=84,
            )
        ],
        watchlist_positions=[
            SuggestPositionContext(
                symbol="AAPL",
                sector="Technology",
                country="United States",
                currency="USD",
                score=78,
            )
        ],
        strategy="Croissance durable internationale",
        max_position_pct=25.0,
    )

    assert isinstance(result, DiversificationSuggestions)
    assert [idea.symbol for idea in result.ideas] == ["JNJ", "ASML.AS", "SAP.DE"]
    assert result.model == "gemini-2.5-flash"
    assert result.sources == ["Yahoo Finance (https://finance.yahoo.com)"]

    sent_payload = captured["payload"]
    assert sent_payload["tools"] == [{"google_search": {}}]
    gen_config = sent_payload["generationConfig"]
    assert gen_config["responseMimeType"] == "application/json"
    schema = gen_config["responseSchema"]
    assert schema["properties"]["ideas"]["minItems"] == 3
    assert schema["properties"]["ideas"]["maxItems"] == 3

    prompt_text = sent_payload["contents"][0]["parts"][0]["text"]
    assert "NVDA" in prompt_text
    assert "42.5%" in prompt_text
    assert "AAPL" in prompt_text
    assert "Croissance durable internationale" in prompt_text
    assert "25.0%" in prompt_text


@pytest.mark.parametrize("excluded_sym", ["NVDA", "AAPL"])
def test_suggest_diversification_rejects_excluded_symbol_and_retries(excluded_sym: str) -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    prompts: list[str] = []
    responses = [
        _gemini_response_from_text(json.dumps(_valid_suggest_payload((excluded_sym, "JNJ", "SAP.DE")))),
        _gemini_response_from_text(json.dumps(_valid_suggest_payload(("JNJ", "ASML.AS", "SAP.DE")))),
    ]

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        prompts.append(payload["contents"][0]["parts"][0]["text"])
        return responses[len(prompts) - 1]

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        max_validation_retries=1,
    )

    result = evaluator.suggest_diversification(
        held_positions=[SuggestPositionContext(symbol="NVDA", weight_pct=60.0)],
        watchlist_positions=[SuggestPositionContext(symbol="AAPL")],
        strategy="Croissance diversifiée",
        max_position_pct=25.0,
    )

    assert len(prompts) == 2
    assert "ATTENTION : ta réponse précédente a échoué à la validation" in prompts[1]
    assert excluded_sym in prompts[1]
    assert [idea.symbol for idea in result.ideas] == ["JNJ", "ASML.AS", "SAP.DE"]


def test_suggest_diversification_raises_after_exhausting_validation_retries() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    calls = 0

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        nonlocal calls
        _ = (url, payload, headers, timeout)
        calls += 1
        return _gemini_response_from_text(
            json.dumps(_valid_suggest_payload(("NVDA", "JNJ", "SAP.DE")))
        )

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        max_validation_retries=1,
    )

    with pytest.raises(EvaluationError, match="déjà présent"):
        evaluator.suggest_diversification(
            held_positions=[SuggestPositionContext(symbol="NVDA", weight_pct=100.0)],
            watchlist_positions=[],
            strategy="Tech",
            max_position_pct=25.0,
        )
    assert calls == 2


def test_suggest_diversification_handles_empty_portfolio_and_market_data_checks() -> None:
    from portfolio_tracker.market_data import MarketDataError, StockNotFoundError

    class _FakeMarketData:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            _ = force_refresh
            self.calls.append(symbol)
            if symbol == "FAKE1":
                raise StockNotFoundError("Ticker inconnu")
            if symbol == "SAP.DE":
                raise MarketDataError("Timeout temporaire yfinance")
            return StockData(symbol=symbol, name=f"{symbol} Corp", price=100.0)

    market_data = _FakeMarketData()
    responses = [
        _gemini_response_from_text(json.dumps(_valid_suggest_payload(("FAKE1", "JNJ", "SAP.DE")))),
        _gemini_response_from_text(json.dumps(_valid_suggest_payload(("MC.PA", "JNJ", "SAP.DE")))),
    ]
    call_idx = 0

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        nonlocal call_idx
        _ = (url, payload, headers, timeout)
        resp = responses[call_idx]
        call_idx += 1
        return resp

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        market_data=market_data,
        max_validation_retries=1,
    )

    result = evaluator.suggest_diversification(
        held_positions=[],
        watchlist_positions=[],
        strategy="Dividendes européens défensifs",
        max_position_pct=20.0,
    )

    assert call_idx == 2
    assert [idea.symbol for idea in result.ideas] == ["MC.PA", "JNJ", "SAP.DE"]
    assert "FAKE1" in market_data.calls
    assert "SAP.DE" in market_data.calls


@pytest.mark.parametrize(
    "error_message",
    [
        "HTTP 401 Unauthorized ?key=AIza_TOP_SECRET",
        "HTTP 403 Forbidden key=AIza_TOP_SECRET",
        "HTTP 429 Too Many Requests AIza_TOP_SECRET",
        "Timeout lors de la requête vers Gemini AIza_TOP_SECRET",
    ],
)
def test_suggest_diversification_sanitizes_gemini_errors(error_message: str) -> None:
    def failing_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, payload, headers, timeout)
        raise RuntimeError(error_message)

    evaluator = GeminiStockEvaluator(
        api_key="AIza_TOP_SECRET",
        http_client=failing_http_client,
    )

    with pytest.raises(EvaluationError) as exc_info:
        evaluator.suggest_diversification(
            held_positions=[],
            watchlist_positions=[],
            strategy="Croissance",
            max_position_pct=25.0,
        )

    assert "AIza_TOP_SECRET" not in str(exc_info.value)
    assert "***" in str(exc_info.value)


# --- Conseil global du portefeuille (advise_portfolio) ---


def _valid_advise_payload(
    recommendations: list[dict[str, Any]] | None = None,
    *,
    diagnosis: str = "Trop exposé à la Tech US, il faut rééquilibrer vers la Santé.",
) -> dict[str, Any]:
    if recommendations is None:
        recommendations = [
            {
                "action": "ALLEGER",
                "symbol": "NVDA",
                "name": "NVIDIA",
                "sector": "Technology",
                "allocation_pct": None,
                "target_weight_pct": 20.0,
                "rationale": "Poids supérieur au seuil maximal cible.",
            },
            {
                "action": "INITIER",
                "symbol": "AAPL",
                "name": "Apple",
                "sector": "Technology",
                "allocation_pct": None,
                "target_weight_pct": 10.0,
                "rationale": "Titre suivi en watchlist avec un meilleur profil défensif.",
            },
            {
                "action": "DIVERSIFIER",
                "symbol": "JNJ",
                "name": "Johnson & Johnson",
                "sector": "Healthcare",
                "allocation_pct": None,
                "target_weight_pct": 8.0,
                "rationale": "Apporte une exposition défensive hors Tech.",
            },
        ]
    return {
        "diagnosis": diagnosis,
        "recommendations": recommendations,
    }


def test_advise_portfolio_without_budget_and_prompt_privacy() -> None:
    from portfolio_tracker.contracts import PortfolioAdvice, SuggestPositionContext

    captured: dict[str, Any] = {}
    api_response: dict[str, Any] = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": json.dumps(_valid_advise_payload())}],
                },
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"title": "Yahoo Finance", "uri": "https://finance.yahoo.com"}}
                    ]
                },
            }
        ]
    }

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        captured["payload"] = payload
        return api_response

    evaluator = GeminiStockEvaluator(
        api_key="test-secret-key",
        model="gemini-2.5-flash",
        http_client=fake_http_client,
    )

    result = evaluator.advise_portfolio(
        held_positions=[
            SuggestPositionContext(
                symbol="NVDA",
                weight_pct=42.5,
                sector="Technology",
                country="United States",
                currency="USD",
                score=84,
            )
        ],
        watchlist_positions=[
            SuggestPositionContext(
                symbol="AAPL",
                sector="Technology",
                country="United States",
                currency="USD",
                score=78,
            )
        ],
        strategy="Croissance équilibrée",
        max_position_pct=25.0,
    )

    assert isinstance(result, PortfolioAdvice)
    assert result.budget_amount is None
    assert [item.symbol for item in result.recommendations] == ["NVDA", "AAPL", "JNJ"]
    assert [item.target_weight_pct for item in result.recommendations] == [20.0, 10.0, 8.0]
    assert result.sources == ["Yahoo Finance (https://finance.yahoo.com)"]

    sent_payload = captured["payload"]
    assert sent_payload["tools"] == [{"google_search": {}}]
    gen_config = sent_payload["generationConfig"]
    assert gen_config["responseMimeType"] == "application/json"
    schema = gen_config["responseSchema"]
    assert schema["properties"]["recommendations"]["minItems"] == 3
    assert schema["properties"]["recommendations"]["maxItems"] == 5
    rec_props = schema["properties"]["recommendations"]["items"]["properties"]
    assert rec_props["target_weight_pct"]["type"] == "NUMBER"
    assert rec_props["target_weight_pct"]["nullable"] is True

    prompt_text = sent_payload["contents"][0]["parts"][0]["text"]
    assert "NVDA" in prompt_text
    assert "42.5%" in prompt_text
    assert "exceeds_max_weight" in prompt_text
    assert "AAPL" in prompt_text
    assert "target_weight_pct" in prompt_text
    # Confidentialité stricte : aucune donnée absolue ni nombre d'actions dans le prompt
    for forbidden in (
        "shares",
        "avg_cost",
        "cash",
        "EUR",
        "Principal",
        "12345",
        "estimated_amount_delta",
        "nombre d'actions",
    ):
        assert forbidden not in prompt_text


def test_advise_portfolio_with_budget_normalizes_allocations_and_hides_budget_from_prompt() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    captured: dict[str, Any] = {}
    payload = _valid_advise_payload(
        [
            {
                "action": "ALLEGER",
                "symbol": "NVDA",
                "name": "NVIDIA",
                "sector": "Technology",
                "allocation_pct": 0.0,
                "rationale": "Réduire l'exposition Tech US.",
            },
            {
                "action": "RENFORCER",
                "symbol": "ASML.AS",
                "name": "ASML",
                "sector": "Technology",
                "allocation_pct": 40.0,
                "rationale": "Sous-pondérée par rapport au potentiel.",
            },
            {
                "action": "INITIER",
                "symbol": "AAPL",
                "name": "Apple",
                "sector": "Technology",
                "allocation_pct": 35.0,
                "rationale": "Entrée progressive depuis la watchlist.",
            },
            {
                "action": "DIVERSIFIER",
                "symbol": "JNJ",
                "name": "Johnson & Johnson",
                "sector": "Healthcare",
                "allocation_pct": 25.0,
                "rationale": "Ajouter de la Santé défensive.",
            },
        ]
    )

    def fake_http_client(
        url: str,
        req_payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        captured["payload"] = req_payload
        return _gemini_response_from_text(json.dumps(payload))

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
    )

    result = evaluator.advise_portfolio(
        held_positions=[
            SuggestPositionContext(symbol="NVDA", weight_pct=45.0),
            SuggestPositionContext(symbol="ASML.AS", weight_pct=10.0),
        ],
        watchlist_positions=[SuggestPositionContext(symbol="AAPL")],
        strategy="Croissance internationale",
        max_position_pct=25.0,
        budget_amount=2345.67,
    )

    assert result.budget_amount == 2345.67
    assert all(r.target_weight_pct is None for r in result.recommendations)
    assert sum(r.allocation_pct or 0.0 for r in result.recommendations if r.action != "ALLEGER") == 100.0
    prompt_text = captured["payload"]["contents"][0]["parts"][0]["text"]
    assert "2345.67" not in prompt_text
    assert "2345" not in prompt_text
    assert "EUR" not in prompt_text


@pytest.mark.parametrize(
    "bad_recommendations",
    [
        # RENFORCER sur un titre non détenu
        [
            {"action": "RENFORCER", "symbol": "MSFT", "name": "Microsoft", "sector": "Tech", "allocation_pct": None, "rationale": "R1."},
            {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "rationale": "R2."},
            {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "rationale": "R3."},
        ],
        # ALLEGER sur un titre non détenu
        [
            {"action": "ALLEGER", "symbol": "MSFT", "name": "Microsoft", "sector": "Tech", "allocation_pct": None, "rationale": "R1."},
            {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "rationale": "R2."},
            {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "rationale": "R3."},
        ],
        # INITIER sur un titre déjà détenu
        [
            {"action": "INITIER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "rationale": "R1."},
            {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "rationale": "R2."},
            {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "rationale": "R3."},
        ],
        # DIVERSIFIER sur un titre déjà détenu
        [
            {"action": "DIVERSIFIER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "rationale": "R1."},
            {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "rationale": "R2."},
            {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "rationale": "R3."},
        ],
        # DIVERSIFIER sur un titre en watchlist
        [
            {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "rationale": "R1."},
            {"action": "DIVERSIFIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "rationale": "R2."},
            {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "rationale": "R3."},
        ],
        # Doublon de symbole
        [
            {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "rationale": "R1."},
            {"action": "RENFORCER", "symbol": "nvda", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "rationale": "R2."},
            {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "rationale": "R3."},
        ],
    ],
)
def test_advise_portfolio_rejects_inconsistent_actions_and_retries(
    bad_recommendations: list[dict[str, Any]],
) -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    prompts: list[str] = []
    responses = [
        _gemini_response_from_text(json.dumps(_valid_advise_payload(bad_recommendations))),
        _gemini_response_from_text(json.dumps(_valid_advise_payload())),
    ]

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        prompts.append(payload["contents"][0]["parts"][0]["text"])
        return responses.pop(0)

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=fake_http_client,
        max_validation_retries=1,
    )

    result = evaluator.advise_portfolio(
        held_positions=[SuggestPositionContext(symbol="NVDA", weight_pct=45.0)],
        watchlist_positions=[SuggestPositionContext(symbol="AAPL")],
        strategy="Croissance",
        max_position_pct=25.0,
    )

    assert len(prompts) == 2
    assert "ATTENTION" in prompts[1]
    assert [item.symbol for item in result.recommendations] == ["NVDA", "AAPL", "JNJ"]


def test_advise_portfolio_retries_on_bad_budget_sum_and_raises_when_exhausted() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    bad_budget_recs = [
        {"action": "RENFORCER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": 50.0, "rationale": "R1."},
        {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": 20.0, "rationale": "R2."},
        {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": 10.0, "rationale": "R3."},
    ]
    good_budget_recs = [
        {"action": "RENFORCER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": 40.0, "rationale": "R1."},
        {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": 35.0, "rationale": "R2."},
        {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": 25.0, "rationale": "R3."},
    ]

    responses = [
        _gemini_response_from_text(json.dumps(_valid_advise_payload(bad_budget_recs))),
        _gemini_response_from_text(json.dumps(_valid_advise_payload(good_budget_recs))),
    ]

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda *_args, **_kwargs: responses.pop(0),
        max_validation_retries=1,
    )
    result = evaluator.advise_portfolio(
        held_positions=[SuggestPositionContext(symbol="NVDA", weight_pct=20.0)],
        watchlist_positions=[SuggestPositionContext(symbol="AAPL")],
        strategy="Croissance",
        max_position_pct=25.0,
        budget_amount=1000.0,
    )
    assert result.budget_amount == 1000.0
    assert [r.allocation_pct for r in result.recommendations] == [40.0, 35.0, 25.0]

    # Échec définitif si la seconde tentative échoue aussi
    always_bad = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda *_args, **_kwargs: _gemini_response_from_text(
            json.dumps(_valid_advise_payload(bad_budget_recs))
        ),
        max_validation_retries=1,
    )
    with pytest.raises(EvaluationError):
        always_bad.advise_portfolio(
            held_positions=[SuggestPositionContext(symbol="NVDA", weight_pct=20.0)],
            watchlist_positions=[SuggestPositionContext(symbol="AAPL")],
            strategy="Croissance",
            max_position_pct=25.0,
            budget_amount=1000.0,
        )


def test_advise_portfolio_market_data_validation_and_graceful_degradation() -> None:
    from portfolio_tracker.contracts import StockData, SuggestPositionContext
    from portfolio_tracker.market_data import MarketDataError, StockNotFoundError

    class _FakeMarketData:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get(self, symbol: str, *, force_refresh: bool = False) -> StockData:
            _ = force_refresh
            self.calls.append(symbol)
            if symbol == "FAKE99":
                raise StockNotFoundError("Ticker inconnu")
            if symbol == "ERRMKT":
                raise MarketDataError("Yahoo Finance indisponible")
            return StockData(symbol=symbol, name=f"{symbol} Corp")

    bad_ticker_payload = _valid_advise_payload(
        [
            {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 20.0, "rationale": "R1."},
            {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R2."},
            {"action": "DIVERSIFIER", "symbol": "FAKE99", "name": "Fake", "sector": "Health", "allocation_pct": None, "target_weight_pct": 8.0, "rationale": "R3."},
        ]
    )
    degraded_payload = _valid_advise_payload(
        [
            {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 20.0, "rationale": "R1."},
            {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R2."},
            {"action": "DIVERSIFIER", "symbol": "ERRMKT", "name": "Err Corp", "sector": "Health", "allocation_pct": None, "target_weight_pct": 8.0, "rationale": "R3."},
        ]
    )

    responses = [
        _gemini_response_from_text(json.dumps(bad_ticker_payload)),
        _gemini_response_from_text(json.dumps(degraded_payload)),
    ]
    market_data = _FakeMarketData()
    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda *_args, **_kwargs: responses.pop(0),
        market_data=market_data,
        max_validation_retries=1,
    )

    result = evaluator.advise_portfolio(
        held_positions=[SuggestPositionContext(symbol="NVDA", weight_pct=40.0)],
        watchlist_positions=[SuggestPositionContext(symbol="AAPL")],
        strategy="Croissance",
        max_position_pct=25.0,
    )

    assert market_data.calls == ["FAKE99", "ERRMKT"]
    assert [item.symbol for item in result.recommendations] == ["NVDA", "AAPL", "ERRMKT"]


def test_advise_portfolio_rejects_invalid_budget_amount() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    called = False

    def fail_if_called(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fail_if_called)

    for bad_budget in (True, 0, -100.0, float("nan")):
        with pytest.raises(EvaluationError):
            evaluator.advise_portfolio(
                held_positions=[SuggestPositionContext(symbol="NVDA", weight_pct=50.0)],
                watchlist_positions=[],
                strategy="Croissance",
                max_position_pct=25.0,
                budget_amount=bad_budget,  # type: ignore[arg-type]
            )
    assert not called


# --- Support ETF (evaluate, suggest_diversification, advise_portfolio) ---


def test_evaluate_prompt_adapts_for_etf_vs_equity() -> None:
    etf = StockData(
        symbol="IWDA.AS",
        name="iShares Core MSCI World UCITS ETF",
        currency="EUR",
        price=98.4,
        fifty_two_week_low=82.0,
        fifty_two_week_high=103.5,
        quote_type="ETF",
    )
    equity = _sample_stock().model_copy(update={"quote_type": "EQUITY"})

    etf_prompt = _build_evaluation_prompt(etf, analysis_date="2026-04-15")
    equity_prompt = _build_evaluation_prompt(equity, analysis_date="2026-04-15")

    assert "spécialisé dans les ETF" in etf_prompt
    assert "indice suivi" in etf_prompt
    assert "TER" in etf_prompt
    assert "encours" in etf_prompt
    assert "diversification géographique et sectorielle" in etf_prompt
    assert "ne pénalise jamais leur absence" in etf_prompt
    assert "IWDA.AS" in etf_prompt
    assert "PER fwd" not in etf_prompt

    assert "PER fwd" in equity_prompt
    assert "spécialisé dans les ETF" not in equity_prompt

    captured_prompts: list[str] = []

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return _gemini_response_from_text(
            json.dumps(
                _valid_evaluation_payload(
                    verdict="ACHAT",
                    score=84,
                    comment="ETF MSCI World cœur de portefeuille, TER bas et forte liquidité.",
                    summary="Exposition mondiale diversifiée à frais réduits.",
                )
            )
        )

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    result = evaluator.evaluate(etf)

    assert len(captured_prompts) == 1
    assert "spécialisé dans les ETF" in captured_prompts[0]
    assert result.symbol == "IWDA.AS"
    assert result.verdict == "ACHAT"
    assert result.score == 84
    assert result.breakdown is not None


def test_suggest_diversification_prompt_respects_include_etfs_and_quote_type() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    captured_prompts: list[str] = []

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return _gemini_response_from_text(
            json.dumps(
                {
                    "ideas": [
                        {
                            "symbol": "VWCE.DE",
                            "name": "Vanguard FTSE All-World UCITS ETF",
                            "sector": "ETF Monde",
                            "rationale": "Diversification mondiale à faibles frais.",
                        },
                        {
                            "symbol": "JNJ",
                            "name": "Johnson & Johnson",
                            "sector": "Santé",
                            "rationale": "Exposition défensive.",
                        },
                        {
                            "symbol": "MC.PA",
                            "name": "LVMH",
                            "sector": "Luxe",
                            "rationale": "Diversification européenne.",
                        },
                    ]
                }
            )
        )

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    held = [
        SuggestPositionContext(
            symbol="IWDA.AS",
            weight_pct=50.0,
            currency="EUR",
            score=84,
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="NVDA",
            weight_pct=50.0,
            sector="Technology",
            country="United States",
            currency="USD",
            score=80,
            quote_type="EQUITY",
        ),
    ]
    watchlist = [
        SuggestPositionContext(symbol="CW8.PA", currency="EUR", quote_type="ETF"),
    ]

    evaluator.suggest_diversification(
        held_positions=held,
        watchlist_positions=watchlist,
        strategy="Core-Satellite long terme",
        max_position_pct=25.0,
        include_etfs=True,
    )
    evaluator.suggest_diversification(
        held_positions=held,
        watchlist_positions=watchlist,
        strategy="Core-Satellite long terme",
        max_position_pct=25.0,
        include_etfs=False,
    )

    assert len(captured_prompts) == 2
    prompt_with_etf, prompt_without_etf = captured_prompts

    for prompt in (prompt_with_etf, prompt_without_etf):
        assert "IWDA.AS (type=ETF" in prompt
        assert "NVDA (type=EQUITY" in prompt
        assert "CW8.PA (type=ETF" in prompt

    assert "include_etfs=True" in prompt_with_etf
    assert "au moins 1 ETF pertinent" in prompt_with_etf
    assert "Inclure des ETF : Oui" in prompt_with_etf

    assert "include_etfs=False" in prompt_without_etf
    assert "EXCLUSIVEMENT des actions individuelles (`EQUITY`)" in prompt_without_etf
    assert "AUCUN ETF" in prompt_without_etf
    assert "Inclure des ETF : Non" in prompt_without_etf


def test_advise_portfolio_prompt_respects_include_etfs_and_quote_type() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    captured_prompts: list[str] = []

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return _gemini_response_from_text(
            json.dumps(
                _valid_advise_payload(
                    [
                        {
                            "action": "RENFORCER",
                            "symbol": "IWDA.AS",
                            "name": "iShares Core MSCI World",
                            "sector": "ETF Monde",
                            "allocation_pct": None,
                            "target_weight_pct": 55.0,
                            "rationale": "Renforcer le cœur ETF diversifié.",
                        },
                        {
                            "action": "ALLEGER",
                            "symbol": "NVDA",
                            "name": "NVIDIA",
                            "sector": "Technology",
                            "allocation_pct": None,
                            "target_weight_pct": 25.0,
                            "rationale": "Ramener sous le plafond cible.",
                        },
                        {
                            "action": "DIVERSIFIER",
                            "symbol": "JNJ",
                            "name": "Johnson & Johnson",
                            "sector": "Healthcare",
                            "allocation_pct": None,
                            "target_weight_pct": 10.0,
                            "rationale": "Ajouter un satellite défensif.",
                        },
                    ]
                )
            )
        )

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    held = [
        SuggestPositionContext(
            symbol="IWDA.AS",
            weight_pct=40.0,
            currency="EUR",
            score=84,
            verdict="ACHAT",
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="NVDA",
            weight_pct=60.0,
            sector="Technology",
            country="United States",
            currency="USD",
            score=78,
            verdict="ACHAT",
            quote_type="EQUITY",
        ),
    ]
    watchlist = [
        SuggestPositionContext(symbol="EIMI.L", currency="USD", quote_type="ETF"),
    ]

    evaluator.advise_portfolio(
        held_positions=held,
        watchlist_positions=watchlist,
        strategy="Core-Satellite équilibré",
        max_position_pct=25.0,
        include_etfs=True,
    )
    evaluator.advise_portfolio(
        held_positions=held,
        watchlist_positions=watchlist,
        strategy="Core-Satellite équilibré",
        max_position_pct=25.0,
        include_etfs=False,
    )

    assert len(captured_prompts) == 2
    prompt_with_etf, prompt_without_etf = captured_prompts

    for prompt in (prompt_with_etf, prompt_without_etf):
        assert "Répartition par type d'actif : EQUITY: 60.0% (1 ligne), ETF: 40.0% (1 ligne)" in prompt
        assert "IWDA.AS (type=ETF" in prompt
        assert "NVDA (type=EQUITY" in prompt
        assert "EIMI.L (type=ETF" in prompt

    assert "include_etfs=True" in prompt_with_etf
    assert "Core-Satellite" in prompt_with_etf
    assert "Inclure des ETF dans les recommandations : Oui" in prompt_with_etf

    assert "include_etfs=False" in prompt_without_etf
    assert "EXCLUSIVEMENT des actions individuelles (`EQUITY`)" in prompt_without_etf
    assert "ne recommande pas d'ETF" in prompt_without_etf
    assert "Inclure des ETF dans les recommandations : Non" in prompt_without_etf


def test_advise_portfolio_prompt_signals_account_type_and_vendre_action() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    captured_prompts: list[str] = []

    def fake_http_client(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        _ = (url, headers, timeout)
        captured_prompts.append(payload["contents"][0]["parts"][0]["text"])
        return _gemini_response_from_text(
            json.dumps(
                {
                    "diagnosis": "Concentration excessive sur 3 titres et micro-ligne résiduelle.",
                    "recommendations": [
                        {
                            "action": "ALLEGER",
                            "symbol": "OR.PA",
                            "name": "L'Oréal",
                            "sector": "Consumer Defensive",
                            "allocation_pct": None,
                            "target_weight_pct": 12.0,
                            "rationale": "Ramener vers 12% pour diluer le Top 3.",
                        },
                        {
                            "action": "VENDRE",
                            "symbol": "MSTR",
                            "name": "Strategy Inc.",
                            "sector": "Technology",
                            "allocation_pct": None,
                            "target_weight_pct": 0.0,
                            "rationale": "Liquider cette micro-ligne incompatible qualité.",
                        },
                        {
                            "action": "RENFORCER",
                            "symbol": "WPEA.PA",
                            "name": "iShares MSCI World PEA",
                            "sector": "ETF Diversifié",
                            "allocation_pct": None,
                            "target_weight_pct": 15.0,
                            "rationale": "Muscler le cœur ETF.",
                        },
                    ],
                }
            )
        )

    evaluator = GeminiStockEvaluator(api_key="test-key", http_client=fake_http_client)
    held = [
        SuggestPositionContext(
            symbol="OR.PA",
            weight_pct=23.6,
            sector="Consumer Defensive",
            country="France",
            currency="EUR",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="AAPL",
            weight_pct=23.5,
            sector="Technology",
            country="United States",
            currency="USD",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="MSFT",
            weight_pct=21.9,
            sector="Technology",
            country="United States",
            currency="USD",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="WPEA.PA",
            weight_pct=5.3,
            currency="EUR",
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="MSTR",
            weight_pct=0.4,
            sector="Technology",
            country="United States",
            currency="USD",
            quote_type="EQUITY",
        ),
    ]

    advice_pea = evaluator.advise_portfolio(
        held_positions=held,
        watchlist_positions=[],
        strategy="Qualité long terme",
        max_position_pct=25.0,
        account_type="PEA",
    )
    assert [item.action for item in advice_pea.recommendations] == [
        "ALLEGER",
        "VENDRE",
        "RENFORCER",
    ]

    evaluator.advise_portfolio(
        held_positions=held,
        watchlist_positions=[],
        strategy="Qualité long terme",
        max_position_pct=25.0,
        account_type="CTO",
    )

    assert len(captured_prompts) == 2
    prompt_pea, prompt_cto = captured_prompts

    assert "Concentration Top 3 : 69.0% (alerte concentration >= 50%)" in prompt_pea
    assert "OR.PA (23.6% >= 20.0%)" in prompt_pea
    assert "AAPL (23.5% >= 20.0%)" in prompt_pea
    assert "MSFT (21.9% >= 20.0%)" in prompt_pea
    assert "Micro-lignes résiduelles (< 2%) : MSTR (0.4%)" in prompt_pea
    assert "Règle anti-concentration" in prompt_pea
    assert "Note chevauchement ETF" in prompt_pea
    assert "Enveloppe fiscale : PEA uniquement" in prompt_pea
    assert "Enveloppe fiscale : CTO (Compte-Titres Ordinaire) uniquement" in prompt_cto


@pytest.mark.parametrize(
    ("bad_recommendations", "expected_fragment"),
    [
        # target_weight_pct manquant en mode sans budget
        (
            [
                {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "target_weight_pct": None, "rationale": "R1."},
                {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R2."},
                {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "target_weight_pct": 8.0, "rationale": "R3."},
            ],
            "target_weight_pct",
        ),
        # ALLEGER >= poids actuel (40.0%)
        (
            [
                {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 45.0, "rationale": "R1."},
                {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R2."},
                {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "target_weight_pct": 8.0, "rationale": "R3."},
            ],
            "inférieur au poids actuel",
        ),
        # ALLEGER <= 0%
        (
            [
                {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 0.0, "rationale": "R1."},
                {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R2."},
                {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "target_weight_pct": 8.0, "rationale": "R3."},
            ],
            "ALLEGER",
        ),
        # VENDRE != 0%
        (
            [
                {"action": "VENDRE", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 5.0, "rationale": "R1."},
                {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R2."},
                {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "target_weight_pct": 8.0, "rationale": "R3."},
            ],
            "0.0",
        ),
        # RENFORCER <= poids actuel (10.0%)
        (
            [
                {"action": "RENFORCER", "symbol": "ASML.AS", "name": "ASML", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R1."},
                {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R2."},
                {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "target_weight_pct": 8.0, "rationale": "R3."},
            ],
            "supérieur au poids actuel",
        ),
        # INITIER == 0%
        (
            [
                {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 20.0, "rationale": "R1."},
                {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 0.0, "rationale": "R2."},
                {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "target_weight_pct": 8.0, "rationale": "R3."},
            ],
            "strictement positif",
        ),
        # DIVERSIFIER == 0%
        (
            [
                {"action": "ALLEGER", "symbol": "NVDA", "name": "NVIDIA", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 20.0, "rationale": "R1."},
                {"action": "INITIER", "symbol": "AAPL", "name": "Apple", "sector": "Tech", "allocation_pct": None, "target_weight_pct": 10.0, "rationale": "R2."},
                {"action": "DIVERSIFIER", "symbol": "JNJ", "name": "JNJ", "sector": "Health", "allocation_pct": None, "target_weight_pct": 0.0, "rationale": "R3."},
            ],
            "strictement positif",
        ),
    ],
)
def test_advise_portfolio_validates_target_weight_pct_coherence(
    bad_recommendations: list[dict[str, Any]],
    expected_fragment: str,
) -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    evaluator = GeminiStockEvaluator(
        api_key="test-key",
        http_client=lambda *_args, **_kwargs: _gemini_response_from_text(
            json.dumps(_valid_advise_payload(bad_recommendations))
        ),
        max_validation_retries=0,
    )

    with pytest.raises(EvaluationError) as exc_info:
        evaluator.advise_portfolio(
            held_positions=[
                SuggestPositionContext(symbol="NVDA", weight_pct=40.0),
                SuggestPositionContext(symbol="ASML.AS", weight_pct=10.0),
            ],
            watchlist_positions=[SuggestPositionContext(symbol="AAPL")],
            strategy="Croissance",
            max_position_pct=25.0,
        )

    assert expected_fragment in str(exc_info.value)


# --- Transparence ETF, scores faibles et règles de cohérence/fiscalité (advise) ---


@pytest.mark.parametrize(
    ("symbol", "quote_type", "summary", "country", "expected"),
    [
        ("AAPL", "EQUITY", "S&P 500 component", "United States", 0.0),
        ("SPY", "ETF", None, None, 1.0),
        ("ESE.PA", "ETF", None, "France", 1.0),
        ("CW8.PA", "ETF", None, "France", 0.70),
        ("WPEA.PA", "ETF", None, None, 0.70),
        ("VWCE.DE", "ETF", None, None, 0.65),
        ("CUSTOM.PA", "ETF", "Réplique l'indice S&P 500 couvert.", None, 1.0),
        ("CUSTOM.PA", "ETF", "ETF MSCI World capitalisant.", None, 0.70),
        ("CUSTOM.PA", "ETF", "Indice FTSE Global all-world.", None, 0.65),
        ("CUSTOM.PA", "ETF", "Exposition Euro Stoxx 50.", "United States", 0.0),
        ("CUSTOM.PA", "ETF", "Marchés émergents Asie.", "United States", 0.0),
        ("CUSTOM.PA", "ETF", "ETF thématique diversifié.", "United States", 1.0),
        ("CUSTOM.PA", "ETF", "ETF obligataire global.", "France", 0.0),
    ],
)
def test_estimate_etf_us_share_heuristics_and_edge_cases(
    symbol: str,
    quote_type: Literal["EQUITY", "ETF"],
    summary: str | None,
    country: str | None,
    expected: float,
) -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    pos = SuggestPositionContext(
        symbol=symbol,
        quote_type=quote_type,
        summary=summary,
        country=country,
    )
    assert _estimate_etf_us_share(pos) == pytest.approx(expected)


def test_compute_advise_signals_etf_look_through_triggers_us_overweight() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    # 45% actions US directes + 18% ETF MSCI World (~12.6% US) => ~57.6% >= 50%
    held_with_world_etf = [
        SuggestPositionContext(
            symbol="MSFT",
            weight_pct=45.0,
            country="United States",
            sector="Technology",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="WPEA.PA",
            weight_pct=18.0,
            country="France",
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="MC.PA",
            weight_pct=37.0,
            country="France",
            sector="Consumer Cyclical",
            quote_type="EQUITY",
        ),
    ]
    signals = _compute_advise_signals(held_with_world_etf, max_position_pct=25.0)
    (
        _exceeds,
        _near_limit,
        _micro,
        low_scores_summary,
        _top3,
        overweight_countries,
        overweight_sectors,
        has_etf,
    ) = signals
    assert "United States" in overweight_countries
    assert "Technology" in overweight_sectors
    assert has_etf is True
    assert low_scores_summary == "aucune"

    # Un ETF non-US de même poids ne doit pas gonfler artificiellement l'exposition US
    held_with_eu_etf = [
        SuggestPositionContext(
            symbol="MSFT",
            weight_pct=45.0,
            country="United States",
            sector="Technology",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="MEUD.PA",
            weight_pct=18.0,
            country="France",
            summary="Réplique l'indice Stoxx Europe 600.",
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="MC.PA",
            weight_pct=37.0,
            country="France",
            sector="Consumer Cyclical",
            quote_type="EQUITY",
        ),
    ]
    eu_signals = _compute_advise_signals(held_with_eu_etf, max_position_pct=25.0)
    assert "United States" not in eu_signals[5]
    assert eu_signals[7] is True


def test_compute_advise_signals_etf_only_us_exposure_uses_united_states_key() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    held_etf_only = [
        SuggestPositionContext(
            symbol="ESE.PA",
            weight_pct=55.0,
            country="France",
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="MC.PA",
            weight_pct=45.0,
            country="France",
            sector="Consumer Cyclical",
            quote_type="EQUITY",
        ),
    ]
    signals = _compute_advise_signals(held_etf_only, max_position_pct=60.0)
    assert "United States" in signals[5]


def test_compute_advise_signals_low_scores_sorted_and_filtered() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    held = [
        SuggestPositionContext(symbol="OK65", weight_pct=20.0, score=65, verdict="CONSERVER"),
        SuggestPositionContext(symbol="HIGH", weight_pct=25.0, score=82, verdict="ACHAT"),
        SuggestPositionContext(symbol="NONE", weight_pct=15.0, score=None),
        SuggestPositionContext(symbol="MID", weight_pct=10.0, score=58, verdict="CONSERVER"),
        SuggestPositionContext(symbol="LOWB", weight_pct=5.0, score=35, verdict="VENDRE"),
        SuggestPositionContext(symbol="LOWA", weight_pct=None, score=35),
    ]
    signals = _compute_advise_signals(held, max_position_pct=30.0)
    low_scores_summary = signals[3]

    assert low_scores_summary == (
        "LOWA (note=35/100), "
        "LOWB (note=35/100, VENDRE, poids=5.0%), "
        "MID (note=58/100, CONSERVER, poids=10.0%)"
    )
    assert "OK65" not in low_scores_summary
    assert "HIGH" not in low_scores_summary
    assert "NONE" not in low_scores_summary


def test_build_advise_prompt_injects_low_scores_coherence_score_recall_and_cto_tax_rules() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    held = [
        SuggestPositionContext(
            symbol="AAPL",
            weight_pct=45.0,
            country="United States",
            sector="Technology",
            score=80,
            verdict="ACHAT",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="WPEA.PA",
            weight_pct=15.0,
            country="France",
            score=84,
            verdict="ACHAT",
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="INTC",
            weight_pct=10.0,
            country="United States",
            sector="Technology",
            score=42,
            verdict="CONSERVER",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="MSTR",
            weight_pct=1.0,
            country="United States",
            sector="Technology",
            score=28,
            verdict="VENDRE",
            quote_type="EQUITY",
        ),
    ]

    prompt = _build_advise_prompt(
        held_positions=held,
        watchlist_positions=[],
        strategy="Qualité long terme",
        max_position_pct=25.0,
        has_budget=False,
        include_etfs=True,
        account_type="CTO_PEA",
        analysis_date="2026-04-15",
    )

    # 1. Bloc scores faibles triés par score croissant
    assert (
        "Positions détenues les moins bien notées (< 65/100, par score croissant) : "
        "MSTR (note=28/100, VENDRE, poids=1.0%), INTC (note=42/100, CONSERVER, poids=10.0%)"
        in prompt
    )
    # 2. Règle anti-concentration déclenchée via transparence ETF (45% + 15%*0.7 = 55.5% US)
    assert "pays surpondérés (United States)" in prompt
    # 3. Cohérence diagnosis <-> recommendations
    assert "Cohérence stricte `diagnosis` <-> `recommendations`" in prompt
    assert "doit être traité par une recommandation correspondante ou brièvement justifié" in prompt
    # 4. Rappel du score en cas d'ALLEGER sur un titre ACHAT
    assert "Si un titre recommandé en `ALLEGER` pour plafonnement a le verdict `ACHAT`" in prompt
    assert "rappelle explicitement son score dans `rationale`" in prompt
    assert "lignes moins bien notées du même pays ou secteur" in prompt
    # 5. Distinction transfert d'enveloppe / fiscalité CTO (PFU 30%) et interdiction de « sans frottement »
    assert "Fiscalité et frottements d'arbitrage" in prompt
    assert "PFU 30%" in prompt
    assert "N'écris JAMAIS « sans frottement »" in prompt


def test_build_advise_prompt_highlights_dust_positions_and_budget_tranche() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    held = [
        SuggestPositionContext(
            symbol="EXUS.DE",
            weight_pct=15.1,
            country="Germany",
            sector="ETF Multi-secteurs",
            currency="EUR",
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="UNM",
            weight_pct=0.3,
            country="United States",
            sector="Financial Services",
            currency="USD",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="VSNT",
            weight_pct=0.026,
            country="United States",
            sector="Communication Services",
            currency="USD",
            quote_type="EQUITY",
        ),
    ]

    prompt = _build_advise_prompt(
        held_positions=held,
        watchlist_positions=[],
        strategy="Dividendes et diversification",
        max_position_pct=20.0,
        has_budget=True,
        include_etfs=True,
        account_type="CTO",
        analysis_date="2026-12-23",
    )

    assert "Poussières / lignes résiduelles (< 0,5%) : UNM (0.3%), VSNT (0.03%)" in prompt
    assert "poussière < 0,5% issue d'un spin-off" in prompt
    assert "Distinction palier vs cible en mode budget" in prompt
    assert "premier palier progressif" in prompt


def test_build_suggest_prompt_injects_aggregates_anti_concentration_and_accuracy_rules() -> None:
    from portfolio_tracker.contracts import SuggestPositionContext

    held = [
        SuggestPositionContext(
            symbol="EXUS.DE",
            weight_pct=20.0,
            country="Germany",
            sector="ETF Multi-secteurs",
            currency="EUR",
            quote_type="ETF",
        ),
        SuggestPositionContext(
            symbol="ES",
            weight_pct=40.0,
            country="United States",
            sector="Utilities",
            currency="USD",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="JNJ",
            weight_pct=38.6,
            country="United States",
            sector="Healthcare",
            currency="USD",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="MMM",
            weight_pct=1.4,
            country="United States",
            sector="Industrials",
            currency="USD",
            quote_type="EQUITY",
        ),
    ]

    prompt = _build_suggest_prompt(
        held_positions=held,
        watchlist_positions=[],
        strategy="Diversification internationale",
        max_position_pct=20.0,
        excluded_symbols={"EXUS.DE", "ES", "JNJ", "MMM"},
        include_etfs=True,
        analysis_date="2026-12-23",
    )

    assert "Agrégats calculés sur les positions détenues :" in prompt
    assert "Répartition géographique :" in prompt
    assert "Répartition sectorielle :" in prompt
    assert "Répartition par devise :" in prompt
    assert "Règle anti-concentration :" in prompt
    assert "ni aucun ETF mono-pays/mono-secteur renforçant" in prompt
    assert "pays surpondérés (United States)" in prompt
    assert "secteurs surpondérés (Healthcare, Utilities)" in prompt
    assert "Note chevauchement ETF :" in prompt
    assert "Exactitude chiffrée :" in prompt


def test_etf_details_look_through_in_sector_aggregates_and_prompts() -> None:
    from portfolio_tracker.contracts import EtfDetails, EtfHolding, SuggestPositionContext
    from portfolio_tracker.evaluator import _aggregate_sector_exposure, _build_etf_evaluation_prompt

    held = [
        SuggestPositionContext(
            symbol="MSFT",
            weight_pct=20.0,
            country="United States",
            sector="Technology",
            currency="USD",
            quote_type="EQUITY",
        ),
        SuggestPositionContext(
            symbol="FUSD.L",
            weight_pct=50.0,
            country="Ireland",
            sector="ETF Multi-secteurs",
            currency="USD",
            quote_type="ETF",
            etf_details=EtfDetails(
                sector_weights={"Technology": 34.0, "Healthcare": 20.0},
                top_holdings=[EtfHolding(symbol="AAPL", name="Apple Inc.", weight_pct=7.2)],
                expense_ratio_pct=0.25,
                total_assets=1_290_000_000.0,
            ),
        ),
        SuggestPositionContext(
            symbol="EXUS.DE",
            weight_pct=30.0,
            country="Germany",
            sector="ETF Multi-secteurs",
            currency="EUR",
            quote_type="ETF",
        ),
    ]

    # Technology = 20% (MSFT) + 50%*34% (FUSD.L) = 37% >= 35% -> alerte surpondération sectorielle.
    sector_agg = dict((name, round(w, 2)) for name, w, _ in _aggregate_sector_exposure(held))
    assert sector_agg["Technology"] == 37.0
    assert sector_agg["Healthcare"] == 10.0
    # 30% EXUS.DE (sans funds_data) + 50%*46% résiduel FUSD.L = 53%
    assert sector_agg["ETF Multi-secteurs"] == 53.0

    suggest_prompt = _build_suggest_prompt(
        held_positions=held,
        watchlist_positions=[],
        strategy="Diversification",
        max_position_pct=25.0,
        excluded_symbols={"MSFT", "FUSD.L", "EXUS.DE"},
        include_etfs=True,
        analysis_date="2026-12-23",
    )
    assert "secteurs surpondérés (Technology)" in suggest_prompt
    assert "TER=0.25%" in suggest_prompt
    assert "encours=1.29Md" in suggest_prompt
    assert "top_lignes=[AAPL:7.2%]" in suggest_prompt

    etf_prompt = _build_etf_evaluation_prompt(
        _sample_stock(),
        stock_json='{"etf_details": {"expense_ratio_pct": 0.25}}',
        date_line="Date d'analyse : 2026-12-23\n",
        context_block="",
    )
    assert "Si le champ `etf_details` est présent" in etf_prompt
