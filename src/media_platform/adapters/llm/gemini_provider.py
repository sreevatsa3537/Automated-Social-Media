"""Google Gemini REST API adapter obeying LLMProviderPort with multimodal inlineData support."""

from __future__ import annotations

import base64
import time
from typing import Any

import httpx
from pydantic import SecretStr

from media_platform.core.errors import (
    QuotaExceededError,
    TransientProviderError,
    ValidationGateError,
)
from media_platform.ports.llm import LLMRequest, LLMResponse, LLMUsage

MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB response size guard


class GeminiLLMProvider:
    """Gemini `generateContent` HTTP adapter using x-goog-api-key header (never URL query params)."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        raw_key = api_key.get_secret_value().strip()
        if not raw_key:
            msg = "GEMINI_API_KEY must be non-empty to initialize GeminiLLMProvider."
            raise ValidationGateError(msg)
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    @property
    def provider_name(self) -> str:
        return "gemini"

    def generate(self, request: LLMRequest) -> LLMResponse:
        url = f"{self._base_url}/models/{request.profile.model_name}:generateContent"
        generation_config: dict[str, Any] = {
            "temperature": request.effective_temperature,
            "maxOutputTokens": request.effective_max_output_tokens,
        }
        if request.json_schema is not None:
            generation_config["responseMimeType"] = "application/json"

        user_parts: list[dict[str, Any]] = [{"text": request.user_prompt}]
        for media in request.media_inputs:
            user_parts.append(
                {
                    "inlineData": {
                        "mimeType": media.mime_type,
                        "data": base64.b64encode(media.data).decode("ascii"),
                    }
                }
            )

        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": request.system_prompt}]},
            "contents": [{"role": "user", "parts": user_parts}],
            "generationConfig": generation_config,
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key.get_secret_value(),
        }

        started = time.monotonic()
        try:
            with httpx.Client(
                timeout=request.profile.timeout_seconds,
                transport=self._transport,
            ) as client:
                resp = client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            msg = (
                f"Gemini request timed out after {elapsed_ms}ms "
                f"for model '{request.profile.model_name}'."
            )
            raise TransientProviderError(
                msg,
                context={
                    "provider": self.provider_name,
                    "model_name": request.profile.model_name,
                    "timeout": True,
                    "latency_ms": elapsed_ms,
                },
            ) from exc
        except httpx.RequestError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            msg = (
                f"Gemini network error for model '{request.profile.model_name}': "
                f"{type(exc).__name__}"
            )
            raise TransientProviderError(
                msg,
                context={
                    "provider": self.provider_name,
                    "timeout": False,
                    "latency_ms": elapsed_ms,
                },
            ) from exc

        elapsed_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code == 429:
            msg = (
                f"Gemini rate limit / quota exceeded (HTTP 429) for '{request.profile.model_name}'."
            )
            raise QuotaExceededError(
                msg,
                context={
                    "provider": self.provider_name,
                    "status_code": 429,
                    "latency_ms": elapsed_ms,
                },
            )
        if resp.status_code >= 500:
            msg = f"Gemini transient server error (HTTP {resp.status_code})."
            raise TransientProviderError(
                msg,
                context={
                    "provider": self.provider_name,
                    "status_code": resp.status_code,
                    "timeout": False,
                    "latency_ms": elapsed_ms,
                },
            )
        if resp.status_code >= 400:
            msg = f"Gemini rejected request (HTTP {resp.status_code})."
            raise ValidationGateError(
                msg,
                context={"provider": self.provider_name, "status_code": resp.status_code},
            )

        if len(resp.content) > MAX_RESPONSE_BYTES:
            msg = f"Gemini response exceeded {MAX_RESPONSE_BYTES} byte limit."
            raise ValidationGateError(
                msg,
                context={"provider": self.provider_name, "byte_size": len(resp.content)},
            )

        try:
            data = resp.json()
        except ValueError as exc:
            msg = "Gemini returned HTTP 200 with malformed non-JSON body."
            raise TransientProviderError(
                msg,
                context={
                    "provider": self.provider_name,
                    "timeout": False,
                    "latency_ms": elapsed_ms,
                },
            ) from exc

        if not isinstance(data, dict):
            msg = "Gemini returned non-object JSON payload."
            raise TransientProviderError(
                msg,
                context={
                    "provider": self.provider_name,
                    "timeout": False,
                    "latency_ms": elapsed_ms,
                },
            )

        candidates = data.get("candidates", [])
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            msg = "Gemini returned empty candidates list."
            raise ValidationGateError(msg, context={"provider": self.provider_name})

        content_obj = candidates[0].get("content")
        parts = content_obj.get("parts", []) if isinstance(content_obj, dict) else []
        raw_text = "".join(
            "" if part.get("text") is None else str(part.get("text"))
            for part in parts
            if isinstance(part, dict)
        )
        usage_meta = data.get("usageMetadata")
        if not isinstance(usage_meta, dict):
            usage_meta = {}
        usage = LLMUsage(
            input_tokens=max(0, int(usage_meta.get("promptTokenCount") or 0)),
            output_tokens=max(0, int(usage_meta.get("candidatesTokenCount") or 0)),
            latency_ms=elapsed_ms,
        )
        return LLMResponse(
            raw_text=raw_text,
            provider=self.provider_name,
            model_name=request.profile.model_name,
            usage=usage,
        )
