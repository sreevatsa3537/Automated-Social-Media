"""OpenAI-compatible REST adapter (local Ollama, vLLM, LM Studio, or OpenAI endpoints)."""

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


class OpenAICompatLLMProvider:
    """OpenAI `/chat/completions` adapter obeying LLMProviderPort with strict timeouts."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: SecretStr | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned:
            msg = "OPENAI_COMPAT_BASE_URL must be non-empty."
            raise ValidationGateError(msg)
        self._base_url = cleaned
        self._api_key = api_key
        self._transport = transport

    @property
    def provider_name(self) -> str:
        return "openai_compat"

    def generate(self, request: LLMRequest) -> LLMResponse:
        url = f"{self._base_url}/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key is not None and self._api_key.get_secret_value().strip():
            headers["Authorization"] = f"Bearer {self._api_key.get_secret_value().strip()}"

        body: dict[str, Any] = {
            "model": request.profile.model_name,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": request.user_prompt},
            ],
            "temperature": request.effective_temperature,
            "max_tokens": request.effective_max_output_tokens,
        }
        if request.json_schema is not None:
            body["response_format"] = {"type": "json_object"}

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
                f"OpenAI-compatible request timed out after {elapsed_ms}ms "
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
                f"OpenAI-compatible network error for '{request.profile.model_name}': "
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
            msg = f"OpenAI-compatible rate limit (HTTP 429) for '{request.profile.model_name}'."
            raise QuotaExceededError(
                msg,
                context={"provider": self.provider_name, "status_code": 429, "latency_ms": elapsed_ms},
            )
        if resp.status_code >= 500:
            msg = f"OpenAI-compatible transient server error (HTTP {resp.status_code})."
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
            msg = f"OpenAI-compatible endpoint rejected request (HTTP {resp.status_code})."
            raise ValidationGateError(
                msg,
                context={"provider": self.provider_name, "status_code": resp.status_code},
            )

        data = resp.json()
        choices = data.get("choices", [])
        if not choices:
            msg = "OpenAI-compatible endpoint returned empty choices list."
            raise ValidationGateError(msg, context={"provider": self.provider_name})

        raw_text = str(choices[0].get("message", {}).get("content", ""))
        usage_raw = data.get("usage", {})
        usage = LLMUsage(
            input_tokens=int(usage_raw.get("prompt_tokens", 0)),
            output_tokens=int(usage_raw.get("completion_tokens", 0)),
            latency_ms=elapsed_ms,
        )
        return LLMResponse(
            raw_text=raw_text,
            provider=self.provider_name,
            model_name=request.profile.model_name,
            usage=usage,
        )
