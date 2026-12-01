"""Gemini OCR provider tests. All network I/O is faked."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.integration import gemini_budget
from app.integration.gemini_ocr import (
    GeminiOcrProvider,
    TRANSCRIPTION_PROMPT,
)
from app.integration.ocr import (
    OcrApiDisabledError,
    OcrAuthenticationError,
    OcrNotConfiguredError,
    OcrProviderError,
    OcrProviderRequest,
    OcrUnsupportedImageError,
    OcrUsageLimitError,
    derive_ocr_status,
    register_ocr_provider,
    require_ocr_provider,
    reset_ocr_provider,
)
from app.main import app

IMAGE_URI = "https://backend.example/files/page.png?X-Signature=SECRET-SIGNATURE-1234"
API_KEY = "test-gemini-api-key"
MODEL = "gemini-test-model"


def _response_ok(text: str = "2x+3=7\nx=2") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "internal thought"},
                            {"text": text},
                        ]
                    }
                }
            ]
        },
    )


def _handler(*, text: str = "2x+3=7\nx=2", error: httpx.Response | None = None):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(
                200, headers={"content-type": "image/png"}, content=b"PNGDATA"
            )
        if error is not None:
            return error
        return _response_ok(text)

    return handler, calls


def _client(handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False
    )


def _provider(tmp_path: Path, handler, *, policy=None, allowed_hosts=None):
    client = _client(handler)
    provider = GeminiOcrProvider(
        API_KEY,
        MODEL,
        timeout=5.0,
        allowed_hosts=allowed_hosts,
        budget_policy=policy
        or gemini_budget.GeminiQuotaPolicy(
            monthly_call_cap=10, cumulative_call_cap=20
        ),
        ledger_path=tmp_path / "gemini.jsonl",
        lock_path=tmp_path / "gemini.lock",
        http_client=client,
    )
    return provider, client


def _request() -> OcrProviderRequest:
    return OcrProviderRequest(attempt_id="A1", image_reference=IMAGE_URI, page_index=0)


def test_prompt_requires_visible_symbols():
    assert "Do not spell out" in TRANSCRIPTION_PROMPT
    for symbol in ("∫", "π", "θ", "①", "√", "≤", "≥", "±", "×"):
        assert symbol in TRANSCRIPTION_PROMPT


def test_transcribes_text_excludes_thought_and_reserves_budget(tmp_path):
    handler, calls = _handler()
    provider, client = _provider(tmp_path, handler)
    try:
        result = provider.recognize(_request())
    finally:
        client.close()

    assert result.full_text == "2x+3=7\nx=2"
    assert [line.text for line in result.lines] == ["2x+3=7", "x=2"]
    assert all(line.line_index == index for index, line in enumerate(result.lines))
    assert all(line.page_index == 0 for line in result.lines)
    assert all(line.confidence is None for line in result.lines)
    assert all(line.derived is True for line in result.lines)
    assert result.model_version == f"Google Gemini {MODEL} (raw_text)"
    assert result.confidence is None
    assert derive_ocr_status(result) == "PARTIAL"
    assert any("Raw OCR preview only" in warning for warning in result.warnings)

    post = [request for request in calls if request.method == "POST"][0]
    assert post.url.path.endswith(f"/models/{MODEL}:generateContent")
    assert "key=" not in str(post.url)
    assert post.headers.get("x-goog-api-key") == API_KEY
    body = json.loads(post.content)
    assert body["generationConfig"] == {
        "temperature": 0.0,
        "thinkingConfig": {"thinkingBudget": 0},
    }
    parts = body["contents"][0]["parts"]
    assert parts[0]["text"] == TRANSCRIPTION_PROMPT
    assert parts[1]["inline_data"]["mime_type"] == "image/png"
    assert parts[1]["inline_data"]["data"]

    assert API_KEY not in result.model_dump_json()
    status = gemini_budget.status(
        tmp_path / "gemini.jsonl",
        policy=gemini_budget.GeminiQuotaPolicy(
            monthly_call_cap=10, cumulative_call_cap=20
        ),
    )
    assert status["monthly_reserved"] == 1
    assert status["monthly_succeeded"] == 1


def test_lite_model_omits_thinking_budget(tmp_path):
    handler, calls = _handler()
    client = _client(handler)
    provider = GeminiOcrProvider(
        API_KEY,
        "gemini-flash-lite-latest",
        timeout=5.0,
        budget_policy=gemini_budget.GeminiQuotaPolicy(
            monthly_call_cap=10, cumulative_call_cap=20
        ),
        ledger_path=tmp_path / "gemini.jsonl",
        lock_path=tmp_path / "gemini.lock",
        http_client=client,
    )
    try:
        result = provider.recognize(_request())
    finally:
        client.close()
    assert result.full_text == "2x+3=7\nx=2"
    post = [request for request in calls if request.method == "POST"][0]
    body = json.loads(post.content)
    assert body["generationConfig"] == {"temperature": 0.0}
    assert "thinkingConfig" not in body["generationConfig"]


def test_injected_fetch_image_bypasses_https_download(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            raise AssertionError("GET must not be used when fetch_image is injected")
        return _response_ok("INJECTED LOCAL TEXT")

    client = _client(handler)
    seen: list[tuple[str, float]] = []

    def fetch_image(uri: str, timeout: float):
        seen.append((uri, timeout))
        return b"LOCAL-BYTE", "image/png"

    provider = GeminiOcrProvider(
        API_KEY,
        MODEL,
        timeout=5.0,
        budget_policy=gemini_budget.GeminiQuotaPolicy(
            monthly_call_cap=10, cumulative_call_cap=20
        ),
        ledger_path=tmp_path / "gemini.jsonl",
        lock_path=tmp_path / "gemini.lock",
        http_client=client,
        fetch_image=fetch_image,
    )
    try:
        result = provider.recognize(_request())
    finally:
        client.close()
    assert result.full_text == "INJECTED LOCAL TEXT"
    assert seen and seen[0][0] == IMAGE_URI


def test_empty_text_becomes_unreadable(tmp_path):
    handler, _ = _handler(text="")
    provider, client = _provider(tmp_path, handler)
    try:
        result = provider.recognize(_request())
    finally:
        client.close()
    assert result.full_text == ""
    assert result.lines == []
    assert derive_ocr_status(result) == "UNREADABLE"
    assert any("returned no readable text" in warning for warning in result.warnings)


@pytest.mark.parametrize("uri", ["http://backend.example/a.png", "gs://bucket/a.png"])
def test_invalid_scheme_is_rejected_before_budget(tmp_path, uri):
    handler, calls = _handler()
    provider, client = _provider(tmp_path, handler)
    try:
        with pytest.raises(OcrUnsupportedImageError):
            provider.recognize(
                OcrProviderRequest(attempt_id="A1", image_reference=uri)
            )
    finally:
        client.close()
    assert calls == []
    assert not (tmp_path / "gemini.jsonl").exists()


def test_host_violation_is_rejected_before_budget(tmp_path):
    handler, calls = _handler()
    provider, client = _provider(
        tmp_path, handler, allowed_hosts=("allowed.example",)
    )
    try:
        with pytest.raises(OcrUnsupportedImageError):
            provider.recognize(_request())
    finally:
        client.close()
    assert calls == []
    assert not (tmp_path / "gemini.jsonl").exists()


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, {"error": {"message": "invalid image"}}, OcrUnsupportedImageError),
        (401, {"error": {"message": "invalid key"}}, OcrAuthenticationError),
        (
            403,
            {"error": {"message": "SERVICE_DISABLED: API has not been used in project"}},
            OcrApiDisabledError,
        ),
        (403, {"error": {"message": "permission denied"}}, OcrAuthenticationError),
        (429, {"error": {"status": "RESOURCE_EXHAUSTED"}}, OcrUsageLimitError),
        (500, {"error": {"message": "internal"}}, OcrProviderError),
        (503, {"error": {"message": "unavailable"}}, OcrProviderError),
    ],
)
def test_http_errors_map_and_redact(tmp_path, status, body, expected):
    handler, _ = _handler(
        error=httpx.Response(
            status,
            json=body,
            headers={"content-type": "application/json"},
        )
    )
    provider, client = _provider(tmp_path, handler)
    try:
        with pytest.raises(expected) as excinfo:
            provider.recognize(_request())
    finally:
        client.close()
    message = str(excinfo.value)
    assert API_KEY not in message
    assert "SECRET-SIGNATURE-1234" not in message
    assert IMAGE_URI not in message
    lines = [
        json.loads(line)
        for line in (tmp_path / "gemini.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert lines[0]["kind"] == "reservation"
    assert lines[1]["kind"] == "outcome"
    assert lines[1]["status"] == "failed"


def test_timeout_maps_to_provider_error(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, headers={"content-type": "image/png"}, content=b"PNGDATA"
            )
        raise httpx.ReadTimeout("timed out")

    provider, client = _provider(tmp_path, handler)
    try:
        with pytest.raises(OcrProviderError):
            provider.recognize(_request())
    finally:
        client.close()
    outcomes = [
        json.loads(line)
        for line in (tmp_path / "gemini.jsonl").read_text(encoding="utf-8").splitlines()
        if '"kind": "outcome"' in line
    ]
    assert outcomes[0]["status"] == "failed"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not-json"),
        httpx.Response(200, json={"candidates": []}),
        httpx.Response(200, json={"candidates": [{"content": {}}]}),
    ],
)
def test_invalid_response_maps_to_provider_error(tmp_path, response):
    handler, _ = _handler(error=response)
    provider, client = _provider(tmp_path, handler)
    try:
        with pytest.raises(OcrProviderError):
            provider.recognize(_request())
    finally:
        client.close()


def test_budget_limit_maps_to_usage_limit(tmp_path):
    handler, calls = _handler()
    provider, client = _provider(
        tmp_path,
        handler,
        policy=gemini_budget.GeminiQuotaPolicy(
            monthly_call_cap=1, cumulative_call_cap=2
        ),
    )
    try:
        provider.recognize(_request())
        with pytest.raises(OcrUsageLimitError):
            provider.recognize(_request())
    finally:
        client.close()
    assert len([request for request in calls if request.method == "POST"]) == 1
    lines = [
        json.loads(line)
        for line in (tmp_path / "gemini.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len([line for line in lines if line["kind"] == "reservation"]) == 1


def test_from_environment_builds_provider():
    env = {
        "GEMINI_API_KEY": API_KEY,
        "AI1_GEMINI_OCR_MODEL": MODEL,
        "AI1_GEMINI_TIMEOUT_SECONDS": "12",
        "AI1_OCR_ALLOWED_HOSTS": "backend.example",
        "AI1_GEMINI_QUOTA_CONFIRMED": "1",
        "AI1_GEMINI_MONTHLY_CALL_CAP": "7",
        "AI1_GEMINI_CUMULATIVE_CALL_CAP": "9",
    }
    provider = GeminiOcrProvider.from_environment(env=env)
    assert provider.api_key == API_KEY
    assert provider.model == MODEL
    assert provider.timeout == 12.0
    assert provider.allowed_hosts == ("backend.example",)
    assert provider.budget_policy.monthly_call_cap == 7
    assert provider.budget_policy.cumulative_call_cap == 9


def test_from_environment_blank_timeout_uses_default():
    env = {
        "GEMINI_API_KEY": API_KEY,
        "AI1_GEMINI_TIMEOUT_SECONDS": "   ",
        "AI1_GEMINI_QUOTA_CONFIRMED": "1",
        "AI1_GEMINI_MONTHLY_CALL_CAP": "7",
    }
    provider = GeminiOcrProvider.from_environment(env=env)
    assert provider.timeout == 15.0


@pytest.mark.parametrize(
    "overrides",
    [
        {"GEMINI_API_KEY": ""},
        {"AI1_GEMINI_OCR_MODEL": ""},
        {"AI1_GEMINI_TIMEOUT_SECONDS": "0"},
        {"AI1_GEMINI_TIMEOUT_SECONDS": "25.1"},
        {"AI1_GEMINI_TIMEOUT_SECONDS": "abc"},
        {"AI1_OCR_ALLOWED_HOSTS": "https://backend.example"},
        {"AI1_GEMINI_QUOTA_CONFIRMED": "0"},
        {"AI1_GEMINI_MONTHLY_CALL_CAP": "0"},
    ],
)
def test_from_environment_fails_closed(overrides):
    env = {
        "GEMINI_API_KEY": API_KEY,
        "AI1_GEMINI_OCR_MODEL": MODEL,
        "AI1_GEMINI_TIMEOUT_SECONDS": "12",
        "AI1_GEMINI_QUOTA_CONFIRMED": "1",
        "AI1_GEMINI_MONTHLY_CALL_CAP": "7",
    }
    env.update(overrides)
    with pytest.raises(OcrNotConfiguredError):
        GeminiOcrProvider.from_environment(env=env)


def test_require_ocr_provider_selects_gemini(monkeypatch):
    for key, value in {
        "AI1_OCR_PROVIDER": "gemini",
        "GEMINI_API_KEY": API_KEY,
        "AI1_GEMINI_QUOTA_CONFIRMED": "1",
        "AI1_GEMINI_MONTHLY_CALL_CAP": "7",
    }.items():
        monkeypatch.setenv(key, value)
    reset_ocr_provider()
    try:
        provider = require_ocr_provider()
        assert isinstance(provider, GeminiOcrProvider)
    finally:
        reset_ocr_provider()


def test_ocr_endpoint_returns_raw_text_without_secrets(tmp_path):
    handler, _ = _handler()
    provider, client = _provider(tmp_path, handler)
    register_ocr_provider(provider)
    try:
        response = TestClient(app).post(
            "/api/v1/attempts/A1/ocr",
            json={"image_reference": IMAGE_URI, "page_index": 0},
        )
    finally:
        client.close()
        reset_ocr_provider()

    assert response.status_code == 200
    body = response.json()
    assert body["representation"] == "raw_text"
    assert body["status"] == "PARTIAL"
    assert body["raw_text"] == "2x+3=7\nx=2"
    assert body["problem"] is None
    assert body["solution_steps"] == []
    blob = json.dumps(body, ensure_ascii=False)
    assert API_KEY not in blob
    assert "SECRET-SIGNATURE-1234" not in blob
    assert IMAGE_URI not in blob
