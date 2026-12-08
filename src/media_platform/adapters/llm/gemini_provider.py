"""Google Gemini REST API adapter obeying LLMProviderPort with header auth and strict timeouts."""

from __future__ import annotations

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

        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": request.system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": request.user_prompt}]}],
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
            msg = f"Gemini request timed out after {elapsed_ms}ms for model '{request.profile.model_name}'."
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
            msg = f"Gemini network error for model '{request.profile.model_name}': {type(exc).__name__}"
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
            msg = f"Gemini rate limit / quota exceeded (HTTP 429) for '{request.profile.model_name}'."
            raise QuotaExceededError(
                msg,
                context={"provider": self.provider_name, "status_code": 429, "latency_ms": elapsed_ms},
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

        data = resp.json()
        candidates = data.get("candidates", [])
        if not candidates:
            msg = "Gemini returned empty candidates list."
            raise ValidationGateError(msg, context={"provider": self.provider_name})

        parts = candidates[0].get("content", {}).get("parts", [])
        raw_text = "".join(str(part.get("text", "")) for part in parts)
        usage_meta = data.get("usageMetadata", {})
        usage = LLMUsage(
            input_tokens=int(usage_meta.get("promptTokenCount", 0)),
            output_tokens=int(usage_meta.get("candidatesTokenCount", 0)),
            latency_ms=elapsed_ms,
        )
        return LLMResponse(
            raw_text=raw_text,
            provider=self.provider_name,
            model_name=request.profile.model_name,
            usage=usage,
        )
