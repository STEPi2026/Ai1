"""Gemini API 기반 OCR provider (raw text 1단계).

기존 Google Vision provider와 `/ocr` 계약을 그대로 유지하면서, `AI1_OCR_PROVIDER=gemini`
일 때 선택되는 교체 가능한 provider다. 문제/풀이 분리·printed/handwritten·LaTeX는
추측하지 않고 `OcrRawTextResult`만 반환한다.

외부 SDK를 추가하지 않고 Gemini REST API를 `httpx`로 직접 호출한다. 실제 호출은
단위 테스트에서 fake transport로만 검증하며, 테스트는 네트워크를 사용하지 않는다.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import time
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx

from app.integration.gemini_budget import (
    BUDGET_LEDGER_PATH,
    LOCK_PATH,
    GeminiQuotaPolicy,
    record_outcome,
    reserve_call_slot,
)
from app.integration.google_vision_budget import (
    BudgetExceeded,
    BudgetLedgerCorrupt,
    BudgetUnverified,
)
from app.integration.host_policy import split_allowed_hosts
from app.integration.ocr import (
    OcrApiDisabledError,
    OcrAuthenticationError,
    OcrImageFetchError,
    OcrNotConfiguredError,
    OcrProvider,
    OcrProviderError,
    OcrProviderRequest,
    OcrRawTextResult,
    OcrUnsupportedImageError,
    OcrUsageLimitError,
)
from app.schemas import OcrRawTextLine

GEMINI_ENDPOINT = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
DEFAULT_MODEL = "gemini-flash-lite-latest"
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_TIMEOUT_SECONDS = 25.0
MAX_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_HOSTS_ENV = "AI1_OCR_ALLOWED_HOSTS"

ENV_API_KEY = "GEMINI_API_KEY"
ENV_MODEL = "AI1_GEMINI_OCR_MODEL"
ENV_TIMEOUT = "AI1_GEMINI_TIMEOUT_SECONDS"

TRANSCRIPTION_PROMPT = """You are a verbatim OCR transcription engine.
Transcribe all visible printed text and student handwriting line by line, exactly as shown.
Do NOT solve, correct, explain, or infer. If the student wrote something mathematically
wrong, keep it exactly as written.
Do not use LaTeX or Markdown. Do not use $, \\frac, \\sqrt, or code fences.
Use plain text math notation: x^2, √, ±, ≤, ≥, ×, (numerator)/(denominator).
Do not spell out mathematical symbols in English (for example, do not write
"Integral from ...", "pi", or "theta"); keep the visible symbols exactly:
∫, π, θ, ①~⑤, √, ≤, ≥, ±, ×.
For two-column pages, read the left column from top to bottom, then the right column
from top to bottom.
Exclude grading marks such as circles, checks, highlights, and underlines.
Output only the transcribed text."""

RAW_TEXT_WARNING = (
    "Raw OCR preview only: problem/solution segmentation, printed/handwritten labels, "
    "and LaTeX are not inferred."
)
EMPTY_TEXT_WARNING = "Gemini OCR returned no readable text."


def _safe_error(message: str, api_key: str, image_reference: str) -> str:
    """API 키·이미지 URL·서명 쿼리를 오류 메시지에서 제거한다."""
    out = str(message or "")
    if api_key:
        out = out.replace(api_key, "<redacted-api-key>")
    if image_reference:
        out = out.replace(image_reference, "<redacted-image-reference>")
        if "?" in image_reference:
            query = image_reference.split("?", 1)[1]
            if query:
                out = out.replace(query, "<redacted-image-reference>")
            for part in query.split("&"):
                if not part:
                    continue
                out = out.replace(part, "<redacted-image-reference>")
                _, _, value = part.partition("=")
                if len(value) >= 8:
                    out = out.replace(value, "<redacted-image-reference>")
    return out


def _fetch_https_image(
    uri: str,
    *,
    timeout: float,
    client: httpx.Client,
) -> tuple[bytes, str]:
    """HTTPS 이미지와 MIME 타입을 함께 반환한다.

    Google Vision 경계와 동일하게 리다이렉트 미추적, 200, image/*, 10MB 이하,
    0바이트 거부를 적용한다. 오류 메시지에 URI/서명 쿼리를 포함하지 않는다.
    """
    try:
        with client.stream("GET", uri, timeout=timeout) as response:
            if response.status_code != 200:
                raise OcrImageFetchError(
                    "The image reference could not be downloaded "
                    f"(HTTP {response.status_code})."
                )
            content_type = (response.headers.get("content-type") or "")
            mime_type = content_type.split(";")[0].strip().lower()
            if not mime_type.startswith("image/"):
                raise OcrUnsupportedImageError(
                    "The image reference is not an image content type."
                )
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise OcrUnsupportedImageError("The image is too large for OCR.")
                chunks.append(chunk)
        if total == 0:
            raise OcrUnsupportedImageError("The image reference is empty.")
        return b"".join(chunks), mime_type
    except (OcrImageFetchError, OcrUnsupportedImageError):
        raise
    except httpx.TimeoutException:
        raise OcrImageFetchError("The image reference download timed out.") from None
    except httpx.HTTPError:
        raise OcrImageFetchError("The image reference could not be downloaded.") from None


def _extract_transcription(payload: object) -> str:
    """Gemini 응답에서 thought 파트를 제외한 텍스트만 결합한다."""
    if not isinstance(payload, dict):
        raise OcrProviderError("Gemini OCR response was not a JSON object.")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise OcrProviderError("Gemini OCR returned no candidates.")
    first = candidates[0]
    if not isinstance(first, dict):
        raise OcrProviderError("Gemini OCR candidate was not an object.")
    content = first.get("content")
    if not isinstance(content, dict):
        raise OcrProviderError("Gemini OCR response had no content.")
    parts = content.get("parts")
    if not isinstance(parts, list):
        raise OcrProviderError("Gemini OCR response had no content parts.")

    texts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought"):
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            texts.append(text)
    return "\n".join(texts).strip()


def _generation_config(model: str) -> dict:
    """전사용 generationConfig.

    Flash-Lite 계열은 ``thinkingBudget: 0`` 을 HTTP 400(INVALID_ARGUMENT)으로
    거부하는 API 동작이 있어 thinkingConfig를 생략한다. Lite가 아닌 모델은
    기존 계약대로 0을 보낸다.
    """
    config: dict = {"temperature": 0.0}
    if "lite" not in model.lower():
        config["thinkingConfig"] = {"thinkingBudget": 0}
    return config


def _to_raw_result(text: str, request: OcrProviderRequest, model: str) -> OcrRawTextResult:
    page_index = request.page_index if request.page_index is not None else 0
    lines = [
        OcrRawTextLine(
            line_index=index,
            page_index=page_index,
            text=line.strip(),
            confidence=None,
            derived=True,
        )
        for index, line in enumerate(text.splitlines())
        if line.strip()
    ]
    warnings = [RAW_TEXT_WARNING]
    if not text.strip():
        warnings.append(EMPTY_TEXT_WARNING)
    return OcrRawTextResult(
        model_version=f"Google Gemini {model} (raw_text)",
        full_text=text,
        lines=lines,
        confidence=None,
        page_index=page_index,
        warnings=warnings,
    )


def _classify_http_error(
    response: httpx.Response, *, api_key: str, image_reference: str
) -> OcrProviderError:
    status = response.status_code
    detail = _safe_error(response.text[:500], api_key, image_reference)
    lowered = detail.lower()

    if status in (401, 403):
        if status == 403 and any(
            marker in lowered
            for marker in (
                "service_disabled",
                "has not been used in project",
                "api has not been used",
                "access not configured",
            )
        ):
            return OcrApiDisabledError(
                f"Gemini OCR API is disabled (HTTP {status}): {detail}"
            )
        return OcrAuthenticationError(
            f"Gemini OCR authentication failed (HTTP {status}): {detail}"
        )
    if status == 429 or "resource_exhausted" in lowered:
        return OcrUsageLimitError(
            f"Gemini OCR quota or rate limit reached (HTTP {status}): {detail}"
        )
    if status == 400:
        return OcrUnsupportedImageError(
            f"Gemini OCR rejected the image (HTTP {status}): {detail}"
        )
    return OcrProviderError(
        f"Gemini OCR provider error (HTTP {status}): {detail}"
    )


class GeminiOcrProvider(OcrProvider):
    """Gemini API를 사용하는 raw text OCR provider."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        allowed_hosts: tuple[str, ...] | None = None,
        budget_policy: GeminiQuotaPolicy | None = None,
        ledger_path: Path = BUDGET_LEDGER_PATH,
        lock_path: Path = LOCK_PATH,
        http_client: httpx.Client | None = None,
        reserve_slot: Callable[..., int] = reserve_call_slot,
        record_call: Callable[..., None] | None = record_outcome,
        fetch_image: Callable[[str, float], tuple[bytes, str]] | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.allowed_hosts = allowed_hosts
        self.budget_policy = budget_policy
        self.ledger_path = Path(ledger_path)
        self.lock_path = Path(lock_path)
        self.http_client = http_client
        self.reserve_slot = reserve_slot
        self.record_call = record_call
        #: 테스트 전용 주입점. None이면 운영 기본 HTTPS 다운로드를 사용한다.
        self.fetch_image = fetch_image

    @classmethod
    def from_environment(
        cls,
        *,
        env=None,
        http_client: httpx.Client | None = None,
        reserve_slot: Callable[..., int] = reserve_call_slot,
        record_call: Callable[..., None] | None = record_outcome,
        fetch_image: Callable[[str, float], tuple[bytes, str]] | None = None,
    ) -> "GeminiOcrProvider":
        env = os.environ if env is None else env
        api_key = (env.get(ENV_API_KEY) or "").strip()
        if not api_key:
            raise OcrNotConfiguredError(
                "GEMINI_API_KEY가 설정되지 않았습니다. Gemini OCR을 사용하려면 API 키를 "
                "환경변수로 주입하십시오 (값은 로그에 남기지 않습니다)."
            )

        raw_model = env.get(ENV_MODEL)
        if raw_model is None:
            model = DEFAULT_MODEL
        else:
            model = raw_model.strip()
            if not model:
                raise OcrNotConfiguredError(
                    "AI1_GEMINI_OCR_MODEL이 비어 있습니다. 모델 ID를 지정하거나 "
                    "환경변수를 제거해 기본 모델을 사용하십시오."
                )

        raw_timeout = env.get(ENV_TIMEOUT)
        if raw_timeout is None or not raw_timeout.strip():
            timeout = DEFAULT_TIMEOUT_SECONDS
        else:
            try:
                timeout = float(raw_timeout)
            except (TypeError, ValueError):
                raise OcrNotConfiguredError(
                    "AI1_GEMINI_TIMEOUT_SECONDS must be a positive number."
                ) from None
        if not math.isfinite(timeout) or timeout <= 0:
            raise OcrNotConfiguredError(
                "AI1_GEMINI_TIMEOUT_SECONDS must be a positive finite number."
            )
        if timeout > MAX_TIMEOUT_SECONDS:
            raise OcrNotConfiguredError(
                "AI1_GEMINI_TIMEOUT_SECONDS must not exceed 25 seconds; "
                "the Backend waits at most 30 s for the whole OCR request "
                "(협의서 §3.2 #7)."
            )

        hosts, invalid_count = split_allowed_hosts(env.get(ALLOWED_HOSTS_ENV, ""))
        if invalid_count:
            raise OcrNotConfiguredError(
                "AI1_OCR_ALLOWED_HOSTS must contain bare host names only "
                "(no scheme, path, or port); invalid entries are rejected."
            )

        try:
            policy = GeminiQuotaPolicy.from_environment(env)
        except BudgetUnverified as exc:
            raise OcrNotConfiguredError(str(exc)) from None

        return cls(
            api_key,
            model,
            timeout=timeout,
            allowed_hosts=hosts or None,
            budget_policy=policy,
            http_client=http_client,
            reserve_slot=reserve_slot,
            record_call=record_call,
            fetch_image=fetch_image,
        )

    def recognize(self, request: OcrProviderRequest) -> OcrRawTextResult:
        uri = request.image_reference.strip()
        parts = urlsplit(uri)
        # 검사는 budget 예약과 외부 호출보다 선행 — 거부가 사용량을 소진하지 않는다.
        if parts.scheme != "https" or not parts.netloc:
            raise OcrUnsupportedImageError(
                "image_reference must be an HTTPS signed URL; "
                "other schemes (including gs://) are not accepted."
            )
        host = (parts.hostname or "").lower()
        if self.allowed_hosts is not None and host not in self.allowed_hosts:
            raise OcrUnsupportedImageError(
                "image_reference host is not configured as an allowed OCR host; "
                f"check {ALLOWED_HOSTS_ENV}."
            )

        image_ref = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:16]
        run_id = "app-{}".format(uuid.uuid4().hex[:12])
        call_id = uuid.uuid4().hex
        try:
            self.reserve_slot(
                run_id,
                image_ref,
                policy=self.budget_policy,
                ledger_path=self.ledger_path,
                lock_path=self.lock_path,
                call_id=call_id,
            )
        except BudgetExceeded as exc:
            raise OcrUsageLimitError(str(exc)) from exc
        except (BudgetUnverified, BudgetLedgerCorrupt) as exc:
            raise OcrNotConfiguredError(str(exc)) from None
        except Exception as exc:
            raise OcrNotConfiguredError(
                "Gemini OCR usage guard is unavailable; request refused ({})."
                .format(type(exc).__name__)
            ) from None

        deadline = time.monotonic() + self.timeout
        owns_client = self.http_client is None
        client = self.http_client or httpx.Client(timeout=self.timeout, follow_redirects=False)
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OcrProviderError("Gemini OCR request timed out.")
            image_bytes, mime_type = (
                self.fetch_image(uri, remaining)
                if self.fetch_image is not None
                else _fetch_https_image(uri, timeout=remaining, client=client)
            )

            body = {
                "contents": [
                    {
                        "parts": [
                            {"text": TRANSCRIPTION_PROMPT},
                            {
                                "inline_data": {
                                    "mime_type": mime_type,
                                    "data": base64.b64encode(image_bytes).decode("ascii"),
                                }
                            },
                        ]
                    }
                ],
                "generationConfig": _generation_config(self.model),
            }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OcrProviderError("Gemini OCR request timed out.")
            response = client.post(
                GEMINI_ENDPOINT.format(model=self.model),
                headers={"x-goog-api-key": self.api_key},
                json=body,
                timeout=remaining,
            )
            if response.status_code != 200:
                raise _classify_http_error(
                    response, api_key=self.api_key, image_reference=uri
                )
            try:
                payload = response.json()
            except (ValueError, json.JSONDecodeError):
                raise OcrProviderError("Gemini OCR returned invalid JSON.") from None
            text = _extract_transcription(payload)
            result = _to_raw_result(text, request, self.model)
        except (
            OcrImageFetchError,
            OcrUnsupportedImageError,
            OcrAuthenticationError,
            OcrApiDisabledError,
            OcrUsageLimitError,
        ) as exc:
            self._record_outcome(call_id, "failed", exc)
            raise
        except OcrProviderError as exc:
            self._record_outcome(call_id, "failed", exc)
            raise
        except httpx.TimeoutException:
            error = OcrProviderError("Gemini OCR request timed out.")
            self._record_outcome(call_id, "failed", error)
            raise error from None
        except httpx.HTTPError as exc:
            error = OcrProviderError(
                "Gemini OCR network request failed ({}).".format(type(exc).__name__)
            )
            self._record_outcome(call_id, "failed", error)
            raise error from None
        except Exception as exc:  # noqa: BLE001 — vendor boundary
            error = OcrProviderError(
                "Gemini OCR request failed ({}).".format(type(exc).__name__)
            )
            self._record_outcome(call_id, "failed", error)
            raise error from None
        else:
            self._record_outcome(call_id, "succeeded")
            return result
        finally:
            if owns_client:
                client.close()

    def _record_outcome(
        self, call_id: str, outcome: str, error: BaseException | None = None
    ) -> None:
        if self.record_call is None:
            return
        try:
            self.record_call(
                call_id,
                outcome,
                reason=type(error).__name__ if error is not None else None,
                ledger_path=self.ledger_path,
                lock_path=self.lock_path,
            )
        except Exception:
            # 예약 기록이 안전을 담당한다 — 결과 기록 실패로 응답을 바꾸지 않는다.
            pass
