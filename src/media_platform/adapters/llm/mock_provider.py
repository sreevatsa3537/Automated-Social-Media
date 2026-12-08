"""Deterministic zero-network mock LLM adapter for unit tests and local benchmarking."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence

from media_platform.ports.llm import LLMRequest, LLMResponse, LLMUsage

MockResponder = Callable[[LLMRequest], str]


class DeterministicMockLLMProvider:
    """Zero-cost mock provider supporting scripted response queues or custom responders."""

    def __init__(
        self,
        *,
        responses: Sequence[str | BaseException] = (),
        responder: MockResponder | None = None,
        provider_name: str = "mock",
    ) -> None:
        self._provider_name = provider_name
        self._queue: deque[str | BaseException] = deque(responses)
        self._responder = responder
        self.recorded_requests: list[LLMRequest] = []

    @property
    def provider_name(self) -> str:
        return self._provider_name

    def generate(self, request: LLMRequest) -> LLMResponse:
        self.recorded_requests.append(request)

        if self._queue:
            nxt = self._queue.popleft()
            if isinstance(nxt, BaseException):
                raise nxt
            raw_text = nxt
        elif self._responder is not None:
            raw_text = self._responder(request)
        else:
            raw_text = "{}"

        in_tokens = max(1, (len(request.system_prompt) + len(request.user_prompt)) // 4)
        out_tokens = max(1, len(raw_text) // 4)
        return LLMResponse(
            raw_text=raw_text,
            provider=self._provider_name,
            model_name=request.profile.model_name,
            usage=LLMUsage(input_tokens=in_tokens, output_tokens=out_tokens, latency_ms=1),
        )
