"""LLM provider interface. Providers return the model's raw text; parsing and validation are
done by the generation service, identically for every provider."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from app.domain.context import TrainingContext


@dataclass(frozen=True)
class Message:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass(frozen=True)
class GenerationRequest:
    context: TrainingContext
    messages: list[Message]
    schema: dict[str, Any]
    schema_name: str = "training_plan"


@dataclass(frozen=True)
class ProviderResult:
    text: str
    provider: str
    model: str
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


class ProviderError(Exception):
    """A failed call. `transient` errors are retried with backoff; others fail the job.

    Messages are user-safe: they never contain credentials, prompts or the model's output.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        transient: bool,
        retry_after: float | None = None,
        invalid_output: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.transient = transient
        self.retry_after = retry_after
        # The provider rejected or cut off the output: handled like an invalid proposal
        # (bounded repair attempts), not like an outage.
        self.invalid_output = invalid_output


class LLMProvider(Protocol):
    name: str
    model: str

    def generate(self, request: GenerationRequest) -> ProviderResult: ...
