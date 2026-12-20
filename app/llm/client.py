"""One OpenAI-wire client for every provider.

OpenRouter, Groq, Ollama and LM Studio all speak `/v1/chat/completions`, so they
need one implementation with a different `base_url`, not one SDK each.

Three non-negotiables:

* **Explicit timeouts.** Inheriting an SDK's 10-minute × 2-retry default means a
  stalled provider hangs a run for half an hour.
* **Bounded concurrency.** A module-level semaphore, so a fan-out over search
  results cannot open fifty simultaneous completions.
* **Errors that reach the user.** Every failure raises an `LLMError` whose
  message is safe and specific enough to render in the UI.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app import net
from app.config import settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

OPENROUTER = "openrouter"
OLLAMA = "ollama"
LMSTUDIO = "lmstudio"
GROQ = "groq"

# Shared across every run in the process. Deep research fans out over
# sub-questions, and without this one query can saturate the provider.
_gate = asyncio.Semaphore(settings.llm_concurrency)

_RETRY_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504})

# Which models honour `response_format: json_schema`, learned by trying.
#
# The free models this app is meant to serve mostly do not, and every structured
# call on one of them costs two round-trips: the schema attempt, the failure,
# then the prompt-mode retry. Remembering the answer makes that a once-per-model
# cost instead of a once-per-call one, which on a classifier plus a widget is the
# difference between four provider calls and two.
#
# Process-local and deliberately not persisted. A restart re-learns it in one
# call, and a model that gains the capability at the provider is picked up by
# the same restart, which is the right trade for a single-replica app.
_JSON_SCHEMA_MODE: dict[tuple[str, str], bool] = {}

# Models that cannot be stopped from thinking, learned by trying, like the
# schema mode above. Some OpenRouter endpoints answer `reasoning: {enabled:
# false}` with HTTP 400 "Reasoning is mandatory for this endpoint and cannot be
# disabled"; a local model may ignore the switch and spend the whole ceiling
# thinking. Either way a call that asked for no reasoning is sent again with
# room for it, and later calls to the same model start there.
_MUST_REASON: set[tuple[str, str]] = set()

# The room such a model gets when the deployment-wide allowance is off. 512 is
# the smallest thinking budget some Gemini endpoints accept.
_FORCED_REASONING = 512

# `reasoning_tokens=UNCAPPED`: think as long as it likes. No `reasoning` cap is
# sent, only headroom on the ceiling. Some headroom has to be there: a call with
# no `max_tokens` has OpenRouter reserve the model's whole output window against
# the balance, and a low balance turns that into a refused request.
UNCAPPED = -1
_UNCAPPED_ROOM = 32_768

# What a provider says when it refuses the switch. Matched on the provider's
# message only, so a model named "…-reasoner" does not count as a refusal.
_REASONING_REFUSAL = re.compile(r"reasoning|thinking", re.IGNORECASE)


class LLMError(RuntimeError):
    """Base for anything the user should be told about in plain language."""


class LLMConfigError(LLMError):
    pass


class LLMAuthError(LLMError):
    pass


class LLMRateLimitError(LLMError):
    pass


class LLMTimeoutError(LLMError):
    pass


@dataclass(slots=True)
class Delta:
    """One streamed fragment. `reasoning` is OpenRouter's separate channel for
    thinking models, kept apart from the answer so the UI can show it as a
    trace rather than splicing it into the prose."""

    content: str = ""
    reasoning: str = ""


@dataclass(slots=True)
class StreamTrace:
    """What a finished stream actually did.

    A stream that ends without a single content token is the one failure the
    wire format has no way of reporting: HTTP 200, well-formed chunks, no
    prose. Whether that was a thinking model burning its whole ceiling on
    reasoning or a provider that hung up after the first chunk is invisible
    from the outside, and it is exactly the difference between "raise
    max_tokens" and "retry". This records enough to tell them apart.
    """

    reasoning_chars: int = 0
    finish_reason: str = ""
    # What the provider actually ran. Under `openrouter/auto` this is a
    # different model from one request to the next, which is the whole reason a
    # failure can look like it belongs to the deployment rather than the model:
    # the same install answers all morning and then routes one question to a
    # model that thinks instead.
    model: str = ""


@dataclass
class Usage:
    """What the provider says a run cost, accumulated across its calls.

    Reported, never computed. A token count derived from a local tokenizer and
    a price table would be a guess dressed as an invoice, and it would go
    quietly wrong on exactly the models where it matters, the ones that bill
    reasoning tokens the response never shows. `priced` says whether anyone
    quoted a price at all: a local runtime charges nothing and knows nothing,
    which is not the same as costing zero.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0
    priced: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def add(self, raw: dict[str, Any] | None) -> None:
        if not isinstance(raw, dict):
            return
        self.prompt_tokens += int(raw.get("prompt_tokens") or 0)
        self.completion_tokens += int(raw.get("completion_tokens") or 0)
        details = raw.get("completion_tokens_details")
        if isinstance(details, dict):
            self.reasoning_tokens += int(details.get("reasoning_tokens") or 0)
        cost = raw.get("cost")
        if isinstance(cost, (int, float)):
            self.cost_usd += float(cost)
            self.priced = True

    def merge(self, other: Usage) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.cost_usd += other.cost_usd
        self.priced = self.priced or other.priced

    def as_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            # Absent rather than zero when nobody quoted a price: a footer
            # reading "$0.00" for a local model would be a claim, not a number.
            "cost_usd": round(self.cost_usd, 6) if self.priced else None,
        }


def is_local(provider: str) -> bool:
    return provider in (OLLAMA, LMSTUDIO)


def provider_base_url(provider: str) -> str:
    """Where this provider's OpenAI-compatible API lives."""
    if provider == OLLAMA:
        return f"{settings.ollama_base_url.rstrip('/')}/v1"
    if provider == LMSTUDIO:
        return f"{settings.lmstudio_base_url.rstrip('/')}/v1"
    if provider == GROQ:
        # Groq's base URL already includes /v1; only the local runtimes need it
        # appended to a bare host:port.
        return settings.groq_base_url.rstrip("/")
    return settings.openrouter_base_url.rstrip("/")


def provider_headers(provider: str) -> dict[str, str]:
    """Auth for this provider. Local runtimes take none; remote providers must
    have a key, and saying so early beats a 401 halfway through a run."""
    if is_local(provider):
        return {"Content-Type": "application/json"}
    if provider == GROQ:
        if not settings.groq_api_key:
            raise LLMConfigError("No Groq API key is configured. Set GROQ_API_KEY and restart.")
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.groq_api_key}",
        }
    if not settings.openrouter_api_key:
        raise LLMConfigError(
            "No OpenRouter API key is configured. Set OPENROUTER_API_KEY and restart."
        )
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {settings.openrouter_api_key}",
        # Optional attribution; OpenRouter uses these for its dashboard.
        "HTTP-Referer": settings.app_url,
        "X-Title": settings.app_title,
    }


class LLM:
    """A chat model at a provider. Cheap to construct; state lives in `net`."""

    def __init__(self, model: str, provider: str = OPENROUTER) -> None:
        self.model = model
        self.provider = provider
        # How the last stream ended. The caller cannot see it otherwise (an
        # async generator has no return value), and "the model stopped because
        # it ran out of room" is the difference between an answer and an answer
        # that ends mid-word.
        self.last_finish_reason = ""
        # One client per run, so this is the run's bill.
        self.usage = Usage()
        # What a call that names no `reasoning_tokens` gets. None is the
        # deployment-wide allowance; a run sets 0 to keep a remote model from
        # thinking where it does not need to (`orchestrator._apply`).
        self.thinking: int | None = None
        # Local addition: how long Ollama keeps this model after a call. None
        # leaves it to OLLAMA_KEEP_ALIVE (here: forever). Set on the judge so the
        # writer model leaves the small GPU again once the check is done.
        self.keep_alive: str | int | None = None

    # ------------------------------------------------------------- transport

    @property
    def base_url(self) -> str:
        return provider_base_url(self.provider)

    @property
    def is_local(self) -> bool:
        return is_local(self.provider)

    def _headers(self) -> dict[str, str]:
        return provider_headers(self.provider)

    def _payload(
        self,
        messages: list[dict[str, Any]],
        *,
        stream: bool,
        temperature: float,
        max_tokens: int | None,
        response_format: dict[str, Any] | None = None,
        reasoning_tokens: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": stream,
        }
        if max_tokens:
            # `max_tokens` at the provider is the ceiling on *everything the
            # model emits*, reasoning included, while every call site here means
            # it as the length of the answer. On a thinking model the two
            # readings collide and reasoning wins: it is generated first, and a
            # 400-token findings call or a 2000-token report can hit the ceiling
            # having written nothing at all. Observed exactly that, against
            # `openrouter/auto`, which picks a different model per request, so
            # the same install answers normally all morning and then does not.
            #
            # So the thinking gets its own room on top, and is capped there.
            if reasoning_tokens == UNCAPPED:
                payload["max_tokens"] = max_tokens + _UNCAPPED_ROOM
                budget = 0
            else:
                budget = (
                    _reasoning_budget() if reasoning_tokens is None else max(reasoning_tokens, 0)
                )
                payload["max_tokens"] = max_tokens + budget
            if budget and self.provider == OPENROUTER:
                # Ignored by models that do not reason, converted to an effort
                # level by those that only understand one. Only OpenRouter is
                # documented to take it; Groq and the local runtimes get the
                # headroom without the cap.
                payload["reasoning"] = {"max_tokens": budget}
            elif reasoning_tokens == 0 and self.provider == OPENROUTER:
                # A caller that asked for none gets a refusal rather than
                # silence. Left to itself a thinking model under a 24-token
                # ceiling spends the ceiling thinking and returns nothing, and
                # the deployment-wide off switch (`reasoning_max_tokens = 0`)
                # deliberately sends no field at all, so this cannot ride on it.
                payload["reasoning"] = {"enabled": False}
            elif reasoning_tokens == 0 and self.provider in (OLLAMA, LMSTUDIO):
                # LMSTUDIO here points at an Ollama on pve2 (local setup).
                # Ollama's OpenAI endpoint turns thinking off with this, and
                # takes it from models that never think (checked against 0.24).
                # Without it Qwen3.5 thinks through a 24-token title ceiling and
                # answers with nothing.
                payload["reasoning_effort"] = "none"
        if self.keep_alive is not None and self.provider == OLLAMA:
            payload["keep_alive"] = self.keep_alive
        if response_format:
            payload["response_format"] = response_format
        if stream and self.provider != LMSTUDIO:
            # Ask for a final usage chunk. Ollama serves one as of 0.24 (checked
            # against a running instance), and its `prompt_tokens` is the only
            # honest way to learn that a local runtime silently truncated the
            # prompt to its window: what was sent and what was read differ, and
            # nothing else in the response says so. LM Studio is left out
            # because nothing here has verified that it accepts the option.
            payload["stream_options"] = {"include_usage": True}
        return payload

    # ------------------------------------------------------------- non-stream

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        reasoning_tokens: int | None = None,
    ) -> str:
        """`reasoning_tokens=0` denies a thinking model its scratchpad, for the
        calls where thinking is not worth what it costs. None, the default,
        leaves the deployment-wide allowance in place.

        A model that cannot stop thinking, because the provider refuses the
        switch or because it thought anyway and wrote nothing, is asked once
        more with room to think (`_MUST_REASON`).
        """
        key = (self.provider, self.model)
        if reasoning_tokens is None:
            reasoning_tokens = self.thinking
        if reasoning_tokens == 0 and key in _MUST_REASON:
            reasoning_tokens = _forced_reasoning()
        payload = self._payload(
            messages,
            stream=False,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            reasoning_tokens=reasoning_tokens,
        )
        try:
            data = await self._post_with_retry(payload)
        except LLMError as exc:
            detail = str(exc).removeprefix(f"{self.model}:")
            if reasoning_tokens != 0 or not _REASONING_REFUSAL.search(detail):
                raise
            log.info(
                "%s cannot have its reasoning switched off, retrying with room: %s",
                self.model,
                detail.strip(),
            )
            return await self._think_after_all(messages, temperature, max_tokens, response_format)
        self.usage.add(data.get("usage"))
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"{self.model} returned no choices")
        message = choices[0].get("message") or {}
        content = (message.get("content") or "").strip()
        # `reasoning` from OpenRouter and Ollama, `reasoning_content` from LM
        # Studio and others that follow DeepSeek.
        if (
            not content
            and reasoning_tokens == 0
            and (message.get("reasoning") or message.get("reasoning_content"))
        ):
            log.info("%s thought instead of answering, retrying with room", self.model)
            return await self._think_after_all(messages, temperature, max_tokens, response_format)
        return content

    async def _think_after_all(
        self,
        messages: list[dict[str, Any]],
        temperature: float,
        max_tokens: int | None,
        response_format: dict[str, Any] | None,
    ) -> str:
        _MUST_REASON.add((self.provider, self.model))
        return await self.complete(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            reasoning_tokens=_forced_reasoning(),
        )

    async def _post_with_retry(self, payload: dict[str, Any]) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(settings.llm_max_retries + 1):
            try:
                async with _gate:
                    response = await net.client().post(
                        f"{self.base_url}/chat/completions",
                        json=payload,
                        headers=self._headers(),
                        timeout=settings.llm_timeout_s,
                    )
                if response.status_code >= 400:
                    raise _from_response(response, self.model)
                return response.json()
            except (LLMRateLimitError, LLMTimeoutError) as exc:
                last = exc
            except LLMError:
                raise  # auth and config errors will not improve with a retry
            except httpx.TimeoutException as exc:
                last = LLMTimeoutError(
                    f"{self.model} timed out after {settings.llm_timeout_s:.0f}s"
                )
                log.warning("llm timeout (%s attempt %d)", self.model, attempt + 1, exc_info=exc)
            except httpx.HTTPError as exc:
                last = LLMError(f"Could not reach {self.provider}: {type(exc).__name__}")
            if attempt < settings.llm_max_retries:
                await asyncio.sleep(_backoff(attempt))
        raise last or LLMError(f"{self.model} failed for an unknown reason")

    # ----------------------------------------------------------------- stream

    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
        max_tokens: int | None = None,
        reasoning_tokens: int | None = None,
    ) -> AsyncIterator[Delta]:
        """Yield deltas as they arrive.

        Retries only until the first byte of content. Once text has reached the
        UI a retry would duplicate it, so from that point a failure is a failure.

        A stream that ends having yielded no content at all is treated as a
        failed attempt, not a successful empty answer: a provider that dropped
        the connection after one chunk would otherwise reach the reader as "The
        model returned an empty answer", with no retry and nothing to act on.

        `reasoning_tokens` is the thinking room on top of `max_tokens`; None
        takes the deployment-wide allowance. A call that writes a long report
        wants more than one that writes a findings note.

        A model that thought until it ran out of room gets two more chances,
        neither of which counts against the retry budget, because neither is a
        provider failure. First four times the room, since not every model
        honours a reasoning cap (the field is documented for Gemini, Anthropic
        and Qwen, and a DeepSeek asked for 400 tokens of findings will happily
        think through 600). Then, if it filled even that, once with thinking
        switched off: an answer written without a scratchpad beats no answer,
        and a model that thinks through 8000 tokens of ceiling is not going to
        stop at 16000.
        """
        key = (self.provider, self.model)
        if reasoning_tokens is None:
            reasoning_tokens = self.thinking
        if reasoning_tokens == UNCAPPED:
            allowance = UNCAPPED
        elif reasoning_tokens is None:
            allowance = _reasoning_budget()
        else:
            allowance = max(reasoning_tokens, 0)
        # A caller that asked for no thinking from a model known to need it.
        if allowance == 0 and reasoning_tokens == 0 and key in _MUST_REASON:
            allowance = _forced_reasoning()
        asked_off = allowance == 0 and reasoning_tokens == 0
        last: Exception | None = None
        # Nothing to widen past "as long as it likes".
        widened = allowance == UNCAPPED
        thinking_off = False
        failures = 0

        while True:
            produced = False
            trace = StreamTrace()
            sent_room = 0 if thinking_off else allowance
            payload = self._payload(
                messages,
                stream=True,
                temperature=temperature,
                max_tokens=max_tokens,
                reasoning_tokens=sent_room,
            )
            try:
                async with (
                    _gate,
                    net.client().stream(
                        "POST",
                        f"{self.base_url}/chat/completions",
                        json=payload,
                        headers=self._headers(),
                        timeout=httpx.Timeout(settings.llm_stream_timeout_s, connect=10.0),
                    ) as response,
                ):
                    if response.status_code >= 400:
                        await response.aread()
                        raise _from_response(response, self.model)
                    async for delta in _parse_sse(response, self.usage, trace):
                        produced = produced or bool(delta.content)
                        yield delta
            except (LLMAuthError, LLMConfigError):
                raise
            except (httpx.HTTPError, LLMError) as exc:
                if produced:
                    raise LLMError(f"The answer stream broke: {_brief(exc)}") from exc
                detail = str(exc).removeprefix(f"{self.model}:")
                if (thinking_off or asked_off) and _REASONING_REFUSAL.search(detail):
                    # The endpoint will not answer without thinking.
                    _MUST_REASON.add(key)
                    if thinking_off:
                        # Nothing left to try; the error that matters is the
                        # one before.
                        raise (last or LLMError(_brief(exc))) from exc
                    asked_off = False
                    allowance = _forced_reasoning()
                    log.info(
                        "%s cannot have its reasoning switched off, retrying with room", self.model
                    )
                    continue
                last = exc if isinstance(exc, LLMError) else LLMError(_brief(exc))
                log.warning("stream attempt failed for %s: %s", self.model, _brief(exc))
            else:
                self.last_finish_reason = trace.finish_reason
                if produced:
                    return
                # The ceiling that actually went out, not the answer budget the
                # caller asked for: "spent its whole 400-token budget" reads as
                # a bug in the caller when the request said 1424.
                ceiling = payload.get("max_tokens")
                empty = _empty_stream_error(
                    self.model, trace, ceiling, thinking_off=thinking_off or asked_off
                )
                log.warning(
                    "stream attempt for %s produced nothing: %s (reasoning=%d chars)",
                    self.model,
                    _brief(empty),
                    trace.reasoning_chars,
                )
                if trace.reasoning_chars:
                    last = empty
                    if not max_tokens:
                        # No ceiling, so nothing to widen and nothing to cut.
                        raise empty
                    if asked_off:
                        # Told not to think and thought anyway: give it the
                        # room it evidently insists on, and remember that.
                        _MUST_REASON.add(key)
                        asked_off = False
                        allowance = _forced_reasoning()
                        log.info("%s thought instead of answering, retrying with room", self.model)
                        continue
                    if not widened and allowance > 0:
                        widened = True
                        allowance *= _WIDENED_REASONING
                        log.info(
                            "retrying %s with %d tokens of reasoning room", self.model, allowance
                        )
                        continue  # straight away: nothing is overloaded, it is thinking
                    if not thinking_off and key not in _MUST_REASON and self._can_stop_thinking:
                        thinking_off = True
                        log.info("retrying %s with its thinking switched off", self.model)
                        continue
                    # Deterministic from here: another attempt would spend
                    # the same tokens to reach the same place.
                    raise empty
                last = empty
            failures += 1
            if failures > settings.llm_max_retries:
                raise last or LLMError(f"{self.model} produced no output")
            await asyncio.sleep(_backoff(failures - 1))

    @property
    def _can_stop_thinking(self) -> bool:
        """Whether `_payload` has a switch to send for `reasoning_tokens=0`."""
        return self.provider in (OPENROUTER, OLLAMA)

    # ------------------------------------------------------------- structured

    async def structured(
        self,
        messages: list[dict[str, Any]],
        schema: type[T],
        *,
        max_tokens: int | None = None,
    ) -> T:
        """Return a validated pydantic object.

        Native JSON-schema mode first; a model or runtime that rejects it falls
        back to asking for JSON in the prompt. Local runtimes are the usual
        reason the first path fails.

        `max_tokens` is worth passing. Without it OpenRouter reserves the
        model's entire output window against the account's balance (64k tokens
        for a call that returns a few hundred) and refuses the request outright
        when the balance is lower than that reservation, whatever the call would
        actually have cost.
        """
        json_schema = _harden(schema.model_json_schema())

        if _honours_json_schema(self.provider, self.model):
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": schema.__name__, "strict": True, "schema": json_schema},
            }
            try:
                raw = await self.complete(
                    messages,
                    temperature=0.0,
                    max_tokens=max_tokens,
                    response_format=response_format,
                )
                return schema.model_validate_json(_extract_json(raw))
            except (LLMAuthError, LLMConfigError, LLMRateLimitError):
                raise
            except LLMTimeoutError as exc:
                # A timeout or a 502 says nothing about the model's capabilities.
                # Retrying in prompt mode is still worth it; remembering the
                # provider's bad minute as a permanent limitation is not.
                log.info("structured call fell back after a transport error: %s", _brief(exc))
            except TruncatedJSON:
                # Cut off by the token ceiling, which is a fact about this call's
                # budget, not about the model. Remembering it as "no json_schema
                # mode" moved Gemini Flash, which honours the mode, to the slower
                # and less reliable prompt path for the rest of the process after
                # one long widget reply. Prompt mode below doubles the ceiling on
                # its retry, so this call still has its way out.
                log.info("structured reply was cut off in schema mode (%s)", self.model)
            except (LLMError, ValidationError, ValueError) as exc:
                _mark_prompt_mode(self.provider, self.model)
                log.info(
                    "structured call fell back to prompt mode (%s): %s", self.model, _brief(exc)
                )

        nudged = [
            *messages,
            {
                "role": "user",
                "content": (
                    "Reply with a single JSON object and nothing else: no prose, no code "
                    f"fence. It must match this JSON schema:\n{json.dumps(json_schema)}"
                ),
            },
        ]
        # Two attempts, because the two ways prompt mode fails are both worth one
        # more call: a reply that opened with a sentence, and a JSON object cut
        # off by the token ceiling. The retry shows the model its own bad reply:
        # asking again from scratch at temperature 0 mostly reproduces it, and
        # doubles the ceiling, so a truncation cannot fail the same way twice.
        budget = max_tokens
        for attempt in (1, 2):
            raw = await self.complete(nudged, temperature=0.0, max_tokens=budget)
            try:
                return schema.model_validate_json(_extract_json(raw))
            except (ValidationError, ValueError) as exc:
                log.info(
                    "structured reply %d/2 was not usable (%s): %s",
                    attempt,
                    _brief(exc),
                    _snippet(raw),
                )
                if attempt == 2:
                    raise LLMError(f"{self.model} did not return usable JSON") from exc
                nudged = [
                    *nudged,
                    {"role": "assistant", "content": raw},
                    {
                        "role": "user",
                        "content": (
                            "That reply did not parse as an object matching the schema. "
                            "Send the corrected JSON object only. It must start with `{` "
                            "and end with `}`, with no prose and no code fence."
                        ),
                    },
                ]
                budget = budget * 2 if budget else None
        raise LLMError(f"{self.model} did not return usable JSON")  # unreachable


# --------------------------------------------------------------------- helpers


def _honours_json_schema(provider: str, model: str) -> bool:
    """Optimistic until proven otherwise: a model is tried once."""
    return _JSON_SCHEMA_MODE.get((provider, model), True)


def _mark_prompt_mode(provider: str, model: str) -> None:
    if _JSON_SCHEMA_MODE.get((provider, model)) is not False:
        _JSON_SCHEMA_MODE[(provider, model)] = False
        log.info(
            "%s/%s does not honour json_schema; using prompt mode for the rest of this process",
            provider,
            model,
        )


async def _parse_sse(
    response: httpx.Response,
    usage: Usage | None = None,
    trace: StreamTrace | None = None,
) -> AsyncIterator[Delta]:
    """Decode an OpenAI-style `text/event-stream` body into deltas.

    The last chunk of an OpenRouter stream carries `usage` and no choices,
    it is the only place the answer's token count and price exist. Groq puts
    the same numbers under `x_groq` instead, so a Groq answer used to arrive
    billed at zero tokens.

    **A chunk may carry an error instead of a choice.** An upstream provider
    that fails after the response has begun cannot change the status code, so
    OpenRouter reports it in the body: HTTP 200, then `{"error": {...}}`.
    Reading only `choices` turned that into a stream that ended politely with
    nothing in it, and the run blamed the model for an empty answer.
    """
    async for line in response.aiter_lines():
        if not line or line.startswith(":"):
            # ": OPENROUTER PROCESSING" keep-alive comments land here.
            continue
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if usage is not None:
            usage.add(chunk.get("usage") or _groq_usage(chunk))
        error = _error_in(chunk)
        if error is not None:
            raise error
        if trace is not None and chunk.get("model"):
            trace.model = str(chunk["model"])
        for choice in chunk.get("choices") or []:
            if trace is not None and choice.get("finish_reason"):
                trace.finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta") or {}
            content = delta.get("content") or ""
            reasoning = delta.get("reasoning") or ""
            if trace is not None:
                trace.reasoning_chars += len(reasoning)
            if content or reasoning:
                yield Delta(content=content, reasoning=reasoning)


def _groq_usage(chunk: dict[str, Any]) -> dict[str, Any] | None:
    """Groq's token counts, which live under `x_groq` in the final chunk rather
    than at the top level. No cost is ever quoted there, so a Groq run still
    reports tokens and no price, which is the truth."""
    extra = chunk.get("x_groq")
    return extra.get("usage") if isinstance(extra, dict) else None


def _error_in(chunk: dict[str, Any]) -> LLMError | None:
    """The error a 200 response can still be carrying, at either level."""
    error = chunk.get("error")
    if error is None:
        for choice in chunk.get("choices") or []:
            if isinstance(choice, dict) and choice.get("error"):
                error = choice["error"]
                break
    if error is None:
        return None
    if not isinstance(error, dict):
        return LLMError(f"the provider aborted the stream: {str(error)[:200]}")

    message = str(error.get("message") or error.get("type") or "no reason given")[:200]
    code = error.get("code")
    status = code if isinstance(code, int) else 0
    if status in (401, 403):
        return LLMAuthError(f"the provider rejected the API key mid-stream: {message}")
    if status == 402:
        return LLMAuthError(f"out of credit at the provider: {message}")
    if status == 429:
        return LLMRateLimitError(f"rate limited mid-stream: {message}")
    if status in _RETRY_STATUS:
        return LLMTimeoutError(f"the provider aborted the stream (HTTP {status}): {message}")
    return LLMError(f"the provider aborted the stream: {message}")


def _from_response(response: httpx.Response, model: str) -> LLMError:
    """Turn a provider error body into something worth showing a human."""
    detail = ""
    try:
        body = response.json()
        error = body.get("error")
        detail = (error or {}).get("message", "") if isinstance(error, dict) else str(error or "")
    except Exception:
        detail = (response.text or "")[:200]

    status = response.status_code
    if status in (401, 403):
        return LLMAuthError(f"{model}: the provider rejected the API key ({detail or status})")
    if status == 402:
        return LLMAuthError(f"{model}: out of credit at the provider ({detail or status})")
    if status == 404:
        return LLMError(f"{model} is not available at this provider. Pick another model.")
    if status == 429:
        return LLMRateLimitError(f"{model} is rate limited{f': {detail}' if detail else ''}")
    if status in _RETRY_STATUS:
        return LLMTimeoutError(
            f"{model}: provider returned HTTP {status}{f': {detail}' if detail else ''}"
        )
    return LLMError(f"{model}: HTTP {status}{f': {detail}' if detail else ''}")


def _reasoning_budget() -> int:
    """How much thinking a call may do *on top of* its answer budget.

    A flat allowance, not a share of the answer budget. Scaling it with the
    answer was the obvious first idea and is exactly wrong: a model thinks about
    the *problem*, not about the length of the reply, so the calls that ask for
    the least prose need the most headroom relative to it. A 400-token findings
    note given 200 tokens to think in failed on the first thinking model it met.

    Zero disables the mechanism, and with it the `reasoning` field: the ceilings
    then mean what they did before, which is the right escape hatch for anyone
    who finds this costing more than it saves.
    """
    return max(settings.reasoning_max_tokens, 0)


def _forced_reasoning() -> int:
    """The allowance for a model that cannot be stopped from thinking."""
    return _reasoning_budget() or _FORCED_REASONING


# What a ceiling becomes after a model has proved it cannot write inside it.
# Four times the allowance rather than a little more, because the failure says
# the model wanted more room than it was given and says nothing about how much
# more: a 20% bump would buy one more attempt at the same wall.
_WIDENED_REASONING = 4


def _empty_stream_error(
    model: str, trace: StreamTrace, max_tokens: int | None, *, thinking_off: bool = False
) -> LLMError:
    """Why a well-formed stream contained no answer.

    The two cases need different words because they need different fixes. A
    model that filled its ceiling with reasoning wants a bigger ceiling or a
    different model; a stream that carried nothing at all wants a retry.

    Named by what actually ran, not by what was asked for: under
    `openrouter/auto` those are different models, and "openrouter/auto failed"
    sends the reader looking at their deployment instead of at the model.
    """
    ran = f"{model} → {trace.model}" if trace.model and trace.model != model else model
    where = f" (finish_reason: {trace.finish_reason})" if trace.finish_reason else ""
    if trace.reasoning_chars:
        limit = f"{max_tokens}-token" if max_tokens else "output"
        if thinking_off:
            return LLMError(
                f"{ran} kept thinking with its reasoning switched off and never began "
                f"the answer{where}. Pick a model that thinks less"
            )
        return LLMError(
            f"{ran} spent its whole {limit} budget on reasoning and never began the "
            f"answer{where}. Raise REASONING_MAX_TOKENS or pick a model that thinks less"
        )
    return LLMError(f"{ran} returned an empty stream{where}")


def _backoff(attempt: int) -> float:
    """Exponential with jitter: a synchronised retry storm helps nobody."""
    return min(8.0, 0.75 * (2**attempt)) * (0.5 + random.random() / 2)


def _brief(exc: BaseException) -> str:
    text = str(exc).strip()
    return text or type(exc).__name__


def _snippet(raw: str, limit: int = 200) -> str:
    """Enough of a bad reply to tell truncation from prose from an empty answer.

    Without it "did not return usable JSON" is a log line that cannot be acted
    on: a reasoning model that spent its whole ceiling on thinking and a model
    that opened with "Sure!" look identical from the outside.
    """
    text = " ".join((raw or "").split())
    if not text:
        return "<empty reply>"
    return text if len(text) <= limit else f"{text[:limit]}…"


class TruncatedJSON(ValueError):
    """A reply that opened a JSON object and never closed it.

    Its own type because the remedy differs from every other parse failure: this
    one is the token ceiling talking, and the model was doing what it was asked.
    """


def _extract_json(raw: str) -> str:
    """Pull the JSON object out of a reply that may be fenced or chatty."""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("```")[1] if "```" in text[3:] else text[3:]
        text = text.removeprefix("json").strip()
    start = text.find("{")
    if start == -1:
        raise ValueError("no JSON object in the reply")
    depth, in_string, escaped = 0, False, False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise TruncatedJSON("unterminated JSON object in the reply")


# Keys pydantic writes that are for people reading the schema, not for a model
# filling it. `description` is the one that mattered: it carries the class
# docstring, so every widget call shipped the design notes in this codebase,
# "the price of a panel composed from several blocks…", as instructions to the
# model, which competed with the real ones in `prompts.py`. `default` is not
# accepted by strict mode at several providers, and the prompts already say
# what an empty field means.
_SCHEMA_NOISE = ("title", "description", "default")


def _harden(schema: dict[str, Any]) -> dict[str, Any]:
    """Make a pydantic schema acceptable to OpenAI-style strict mode.

    Strict mode wants every object closed and every property required. Optional
    fields keep working because the prompts give the model an explicit empty
    value to use.

    Nested models live under `$defs`, and they are objects too. Hardening only
    the top level left every row, step and side unclosed and optional, which a
    lenient provider tolerates and a strict one rejects, costing the call.
    """
    for key in _SCHEMA_NOISE:
        schema.pop(key, None)
    for definition in (schema.get("$defs") or {}).values():
        if isinstance(definition, dict):
            _harden(definition)
    if schema.get("type") == "object":
        properties = schema.get("properties") or {}
        schema["additionalProperties"] = False
        schema["required"] = list(properties)
        for value in properties.values():
            _harden(value)
    items = schema.get("items")
    if isinstance(items, dict):
        _harden(items)
    for key in ("anyOf", "oneOf", "allOf"):
        for value in schema.get(key) or []:
            if isinstance(value, dict):
                _harden(value)
    return schema


async def ollama_make_room(keep: str) -> None:
    """Local addition: unload every model in the local Ollama except `keep`.

    The VM's GPU (6 GB) and RAM (5 GB) cannot hold router, title, embedding
    and the judge at once; without this the judge spills onto the CPU and the
    VM swaps. The unloaded models come back on their next call. Never raises:
    a failed unload only costs speed."""
    base = settings.ollama_base_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{base}/api/ps")
            resp.raise_for_status()
            for entry in resp.json().get("models", []):
                name = entry.get("name") or entry.get("model")
                if name and name != keep:
                    await client.post(f"{base}/api/generate", json={"model": name, "keep_alive": 0})
                    log.info("unloaded %s to make room for %s", name, keep)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not make room for %s in Ollama: %s", keep, exc)
