"""Groq free-tier adapter (OpenAI-compatible chat completions).

Like the Gemini adapter, the model id is resolved from ``/openai/v1/models`` at
runtime. Groq's catalogue changes frequently - ``mixtral-8x7b-32768``, which the
original skeleton hard-coded, has been retired - so guessing an id is a defect.

Two production lessons are encoded here:

* A ``400`` used to be swallowed as a generic ``unavailable``. Groq's
  ``json_validate_failed`` (and truncation at the output cap) is a *request*
  problem, reported with a short sanitized ``error.code`` so the operator can
  tell it apart from an outage. Response bodies and prompts are never logged:
  ``failed_generation`` can echo the prompt.
* JSON mode plus a small output cap truncates reasoning models mid-object. The
  default budget is raised for reasoning ids, ``finish_reason == "length"`` is
  detected explicitly, and one bounded recovery attempt drops ``response_format``
  with a larger budget. Auth and quota failures are never retried.
"""

from __future__ import annotations

import json
import re
import time

from ..models.core import Provider
from ..utils.logging import get_logger
from ..utils.net import FetchError, SafeHttpClient
from .base import ProviderCall, ProviderError
from .gemini import parse_payload
from .prompts import SYSTEM_PROMPT

logger = get_logger(__name__)

API_ROOT = "https://api.groq.com/openai/v1"

#: Preference order. First id present in the account wins.
PREFERRED_MODELS: tuple[str, ...] = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
)

MAX_OUTPUT_TOKENS = 800
#: Reasoning ids spend part of the completion budget "thinking". The structured
#: answer needs room on top of that or the JSON is cut off mid-object.
REASONING_OUTPUT_TOKENS = 2_048
REASONING_MODEL_TAGS = ("gpt-oss", "qwen3", "reasoning", "-r1", "deepseek")
MODEL_CACHE_SECONDS = 6 * 60 * 60

#: Only short identifier-shaped strings from ``error.code``/``error.type`` are
#: kept. ``error.message`` and ``failed_generation`` are never stored.
_SAFE_ERROR_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _error_code(data: object) -> str | None:
    """Sanitized Groq error code, if the body exposes a safe one."""
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if not isinstance(error, dict):
        return None
    for key in ("code", "type"):
        value = error.get(key)
        if isinstance(value, str):
            candidate = value.strip()
            if _SAFE_ERROR_CODE.match(candidate):
                return candidate
    return None


class GroqProvider:
    """Implements :class:`IntelligenceProvider` against Groq's OpenAI-compatible API."""

    name = Provider.GROQ

    def __init__(
        self,
        client: SafeHttpClient,
        api_key: str,
        *,
        pinned_model: str = "",
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._pinned = pinned_model.strip()
        self._max_output_tokens = max_output_tokens
        self._resolved: str | None = None
        self._resolved_at: float = 0.0

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    async def resolve_model(self) -> str:
        if self._pinned:
            return self._pinned
        if self._resolved and (time.monotonic() - self._resolved_at) < MODEL_CACHE_SECONDS:
            return self._resolved
        if not self.configured:
            raise ProviderError("GROQ_API_KEY is not set", kind="not_configured")

        try:
            response = await self._client.get(f"{API_ROOT}/models", headers=self._headers)
        except FetchError as exc:
            if exc.status == 429:
                raise ProviderError(
                    "Groq rate limited during model discovery (429)",
                    kind="rate_limit",
                    retry_after=exc.retry_after,
                    status=429,
                ) from exc
            raise ProviderError(f"model discovery failed: {exc}", kind="unavailable") from exc

        if response.status in (401, 403):
            raise ProviderError(f"Groq rejected the API key ({response.status})", kind="auth")
        if response.status == 429:
            raise ProviderError(
                "Groq rate limited during model discovery (429)",
                kind="rate_limit",
                retry_after=response.retry_after,
                status=429,
            )
        if response.status != 200:
            raise ProviderError(
                f"Groq returned HTTP {response.status} for /models", kind="unavailable"
            )
        try:
            data = json.loads(response.text)
        except json.JSONDecodeError as exc:
            raise ProviderError("model discovery returned invalid JSON", kind="invalid_response") from exc

        available = [
            str(model.get("id"))
            for model in data.get("data", [])
            if isinstance(model, dict) and model.get("id")
        ]
        for candidate in PREFERRED_MODELS:
            if candidate in available:
                self._resolved = candidate
                self._resolved_at = time.monotonic()
                logger.info("groq_model_resolved", model=candidate, available=len(available))
                return candidate

        # Exclude speech/guard models from the blind fallback.
        chat_like = [
            model
            for model in available
            if not any(token in model for token in ("whisper", "guard", "tts", "orpheus"))
        ]
        if chat_like:
            fallback = sorted(chat_like)[0]
            self._resolved = fallback
            self._resolved_at = time.monotonic()
            logger.warning(
                "groq_model_fell_back_to_first_available",
                model=fallback,
                preferred=list(PREFERRED_MODELS),
            )
            return fallback

        raise ProviderError("no chat model is available to this key", kind="auth")

    async def analyze(self, prompt: str) -> ProviderCall:
        model = await self.resolve_model()
        try:
            return await self._complete(model, prompt, json_mode=True)
        except ProviderError as exc:
            if not self._recoverable(exc):
                raise
            # One bounded recovery: JSON mode is the usual cause of a 400 or a
            # truncated object, so drop it and give the answer more room. Only
            # request-shaped failures qualify; auth/quota/rate-limit never do.
            logger.warning(
                "groq_retrying_without_json_mode",
                kind=exc.kind,
                code=exc.code,
                model=model,
            )
            return await self._complete(
                model,
                prompt,
                json_mode=False,
                max_output_tokens=max(self._output_budget(model), REASONING_OUTPUT_TOKENS),
            )

    @staticmethod
    def _recoverable(error: ProviderError) -> bool:
        if error.kind == "truncated":
            return True
        return error.kind == "bad_request" and error.code == "json_validate_failed"

    def _output_budget(self, model: str) -> int:
        lowered = model.lower()
        if any(tag in lowered for tag in REASONING_MODEL_TAGS):
            return max(self._max_output_tokens, REASONING_OUTPUT_TOKENS)
        return self._max_output_tokens

    async def _complete(
        self,
        model: str,
        prompt: str,
        *,
        json_mode: bool,
        max_output_tokens: int | None = None,
    ) -> ProviderCall:
        tokens = max_output_tokens or self._output_budget(model)
        body: dict[str, object] = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            # ``max_tokens`` is deprecated on this endpoint; the replacement is
            # the same field name Groq's own OpenAI compatibility uses.
            "max_completion_tokens": tokens,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}

        started = time.monotonic()
        try:
            response = await self._client.post_json(
                f"{API_ROOT}/chat/completions", payload=body, headers=self._headers
            )
        except FetchError as exc:
            raise ProviderError(str(exc), kind="unavailable") from exc

        if response.status == 429:
            retry_after = response.retry_after
            data = response.data if isinstance(response.data, dict) else {}
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            if isinstance(err, dict) and isinstance(err.get("retry_after"), (int, float)):
                retry_after = float(err["retry_after"])
            raise ProviderError(
                "Groq rate limited (429)",
                kind="rate_limit",
                retry_after=retry_after,
                status=429,
            )
        if response.status in (401, 403):
            raise ProviderError(f"Groq rejected the API key ({response.status})", kind="auth")
        if response.status == 400:
            # Sanitized detail only: the code identifies the cause, the body can
            # contain the failed generation (and therefore prompt content).
            code = _error_code(response.data)
            detail = "HTTP 400" + (f", code={code}" if code else "")
            # Safe by construction: a status and a short code, never the body.
            logger.warning("groq_request_rejected", http_status=400, code=code)
            raise ProviderError(
                f"Groq rejected the request ({detail})",
                kind="bad_request",
                code=code,
                status=400,
            )
        if response.status >= 500:
            raise ProviderError(
                f"Groq upstream error {response.status}", kind="unavailable", status=response.status
            )
        if response.status != 200 or not isinstance(response.data, dict):
            raise ProviderError(
                f"Groq returned HTTP {response.status}", kind="unavailable", status=response.status
            )

        choices = response.data.get("choices") or []
        if not choices:
            raise ProviderError("Groq returned no choices", kind="invalid_response")
        choice = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = str(choice.get("finish_reason") or "")
        content = ((choice.get("message") or {}).get("content")) or ""

        if finish_reason == "length":
            raise ProviderError(
                "Groq response truncated at the output cap "
                f"(finish_reason=length, max_completion_tokens={tokens})",
                kind="truncated",
                status=response.status,
            )
        if not str(content).strip():
            raise ProviderError(
                f"Groq returned an empty completion (finish_reason={finish_reason or 'unknown'})",
                kind="invalid_response",
            )

        latency_ms = int((time.monotonic() - started) * 1000)
        payload = parse_payload(str(content), provider="groq")
        usage = response.data.get("usage") or {}
        return ProviderCall(
            payload=payload,
            provider=Provider.GROQ,
            model_id=model,
            latency_ms=latency_ms,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            http_status=response.status,
        )
