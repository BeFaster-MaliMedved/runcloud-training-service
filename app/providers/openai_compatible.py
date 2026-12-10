"""Real LLM adapter: an OpenAI-compatible chat completions API with schema-constrained output.

Default target: Groq (https://api.groq.com/openai/v1), documented at
https://console.groq.com/docs/structured-outputs and /docs/api-reference#chat-create:

- POST {base}/chat/completions, header `Authorization: Bearer <key>`.
- `response_format: {"type": "json_schema", "json_schema": {"name", "strict", "schema"}}`.
  Strict mode (constrained decoding) is documented for openai/gpt-oss-20b, openai/gpt-oss-120b
  and a few others; it needs every property required and additionalProperties false, which the
  proposal schema satisfies. Streaming is not supported with structured outputs (not used).
- `max_completion_tokens` (max_tokens is deprecated), `temperature`, and `reasoning_effort`
  (low/medium/high) for the gpt-oss models.
- The JSON text is in choices[0].message.content.
- Errors: 400 bad request (also returned when best-effort output fails the schema), 401, 403,
  404, 413, 422 (semantic errors, retry suggested), 429 with `retry-after`, 498 (flex capacity),
  500/502/503.

Nothing is vendor-specific beyond the base URL and model name, so another provider with the
same documented API can be configured. Retries are not done here: transient errors go back to
the job, which retries with backoff.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from app.providers.base import GenerationRequest, ProviderError, ProviderResult


class OpenAICompatibleProvider:
    name = "openai_compatible"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        http: httpx.Client,
        timeout_seconds: float,
        max_output_tokens: int,
        temperature: float,
        reasoning_effort: str = "",
        strict: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.model = model
        self.http = http
        self.timeout = timeout_seconds
        self.max_output_tokens = max_output_tokens
        self.temperature = temperature
        self.reasoning_effort = reasoning_effort
        self.strict = strict

    def __repr__(self) -> str:  # never show the key
        return f"OpenAICompatibleProvider(base_url={self.base_url!r}, model={self.model!r})"

    def build_body(self, request: GenerationRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": request.schema_name,
                    "strict": self.strict,
                    "schema": request.schema,
                },
            },
            "temperature": self.temperature,
            "max_completion_tokens": self.max_output_tokens,
            "stream": False,
        }
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        return body

    def generate(self, request: GenerationRequest) -> ProviderResult:
        try:
            response = self.http.post(
                f"{self.base_url}/chat/completions",
                json=self.build_body(request),
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=self.timeout,
            )
        except httpx.TimeoutException:
            raise ProviderError(
                "provider_timeout",
                f"The LLM provider did not answer within {self.timeout:g} s.",
                transient=True,
            ) from None
        except httpx.HTTPError as exc:
            raise ProviderError(
                "provider_unreachable",
                f"The LLM provider could not be reached ({type(exc).__name__}).",
                transient=True,
            ) from None

        if response.status_code != 200:
            raise self._error(response)
        try:
            data = response.json()
            choice = data["choices"][0]
            text = choice["message"]["content"]
            finish_reason = choice.get("finish_reason")
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError(
                "provider_response_error",
                "The LLM provider returned an unexpected response format.",
                transient=True,
            ) from None
        if finish_reason == "length":
            # Not repairable: asking again with the same limit is cut off again.
            raise ProviderError(
                "output_truncated",
                "The model's answer was cut off at the output limit: raise LLM_MAX_OUTPUT_TOKENS "
                "(the provider account's tokens-per-minute limit may also need raising) or "
                "choose a shorter plan.",
                transient=False,
            )
        if not isinstance(text, str) or not text.strip():
            raise ProviderError(
                "empty_output",
                "The model returned no content.",
                transient=False,
                invalid_output=True,
            )
        usage = data.get("usage") or {}
        return ProviderResult(
            text=text,
            provider=self.name,
            model=str(data.get("model") or self.model),
            finish_reason=finish_reason,
            usage={
                key: usage[key]
                for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                if isinstance(usage.get(key), int)
            },
        )

    def _error(self, response: httpx.Response) -> ProviderError:
        status = response.status_code
        try:
            detail = str(response.json().get("error", {}).get("message", ""))
        except (ValueError, AttributeError):
            detail = ""
        # Keep the provider's explanation (it is what makes 413/429 diagnosable), minus account
        # identifiers; it never contains our key. Bounded length.
        detail = re.sub(r"org_[A-Za-z0-9]+", "org_…", detail)[:300]
        suffix = f" Provider says: {detail}" if detail else ""
        if status in (401, 403):
            return ProviderError(
                "provider_auth",
                "The LLM provider rejected the API key (check LLM_API_KEY).",
                transient=False,
            )
        if status == 404:
            return ProviderError(
                "provider_model",
                f"The LLM provider does not know model '{self.model}' (check LLM_MODEL).",
                transient=False,
            )
        if status == 413:
            # Groq also uses 413 when one request is estimated to need more tokens than the
            # account's tokens-per-minute limit allows; waiting does not help then.
            return ProviderError(
                "request_too_large",
                "The request is too large for the model or for the provider account's "
                f"tokens-per-minute limit.{suffix}",
                transient=False,
            )
        if status == 429 or status == 498:
            retry_after = None
            try:
                retry_after = float(response.headers.get("retry-after", ""))
            except ValueError:
                retry_after = None
            return ProviderError(
                "rate_limited",
                f"The LLM provider's rate limit was reached.{suffix}",
                transient=True,
                retry_after=retry_after,
            )
        if status == 400 and ("schema" in detail.lower() or "json" in detail.lower()):
            return ProviderError(
                "schema_rejected",
                f"The provider rejected the model output against the schema: {detail}",
                transient=False,
                invalid_output=True,
            )
        if status == 422:
            return ProviderError(
                "provider_unprocessable",
                "The provider could not produce a valid answer.",
                transient=False,
                invalid_output=True,
            )
        if status >= 500:
            return ProviderError(
                "provider_unavailable",
                f"The LLM provider had an error (HTTP {status}).",
                transient=True,
            )
        return ProviderError(
            "provider_request_error",
            f"The LLM provider refused the request (HTTP {status}): {detail}",
            transient=False,
        )
