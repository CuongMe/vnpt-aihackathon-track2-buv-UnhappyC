"""Resilient AsyncOpenAI gateway client conforming to VNPT PDF 3.2-3.8 & Harbor INFRA_ERRORS."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import openai
from openai import AsyncOpenAI

from .config import (
    VALID_VPRO_REASONING_EFFORTS,
    HarnessConfig,
    ModelConnectionInfo,
    ModelSpec,
    ReasoningLevel,
)
from .quota import DeadlineExceededError, GlobalQuotaLimiter
from .trajectory import TrajectoryRecorder


class ServiceUnavailableError(openai.APIError):
    """Exact class name recognized by `track2` INFRA_ERRORS for automatic Harbor trial retry."""


# Exception class names that Harbor (`track2/cli.py:INFRA_ERRORS`) retries automatically (up to 2x)
HARBOR_RETRYABLE_ERROR_NAMES = frozenset(
    {"ServiceUnavailableError", "InternalServerError", "APIConnectionError", "RateLimitError"}
)


def is_harbor_infra_error(exc: BaseException) -> bool:
    return type(exc).__name__ in HARBOR_RETRYABLE_ERROR_NAMES


@dataclass
class LLMCallRequest:
    model_short: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    reasoning_level: ReasoningLevel = "off"
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    repetition_penalty: float | None = None
    response_format: dict[str, Any] | None = None
    stream: bool = False
    fallback_models: list[str] = field(default_factory=list)


@dataclass
class NormalizedLLMResponse:
    response_id: str | None
    model_short: str
    model_full: str
    content: str | None
    reasoning_content: str | None
    tool_calls: list[dict[str, Any]]
    finish_reason: str | None
    usage: dict[str, int]
    latency_ms: int
    raw_assistant_message: dict[str, Any]


def sanitize_messages_for_vnpt(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enforce PDF 3.2 & 3.4: strictly ONE system message at index 0, zero images in system."""
    system_parts: list[str] = []
    others: list[dict[str, Any]] = []

    for msg in messages:
        if msg.get("role") == "system":
            content = msg.get("content", "")
            if isinstance(content, list):
                text_bits = [
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                content = "\n".join(bit for bit in text_bits if bit)
            if isinstance(content, str) and content.strip():
                system_parts.append(content.strip())
        else:
            others.append(msg)

    system_text = "\n\n".join(system_parts) if system_parts else "Trả lời ngắn gọn, không chào hỏi."
    return [{"role": "system", "content": system_text}, *others]


def _extract_error_info(exc: openai.APIStatusError) -> tuple[int, str, str]:
    status = getattr(exc, "status_code", 0) or 0
    body = getattr(exc, "body", None)
    code = ""
    message = str(exc)
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("type") or "")
            if err.get("message"):
                message = str(err["message"])
    return status, code.lower(), message


def _is_context_overflow_error(code: str, message: str) -> bool:
    haystack = f"{code} {message}".lower()
    keywords = (
        "bad_request",
        "context",
        "maximum context",
        "too many tokens",
        "token limit",
        "exceeds",
        "prompt is too long",
        "length limit",
    )
    return any(k in haystack for k in keywords)


def _is_param_error_500(message: str) -> bool:
    lower = message.lower()
    keywords = (
        "invalid",
        "parameter",
        "reasoning_effort",
        "chat_template_kwargs",
        "extra_body",
        "unsupported",
        "schema",
        "format",
        "validation",
        "max_tokens",
    )
    return any(k in lower for k in keywords)


def _step_down_reasoning(spec: ModelSpec, current: ReasoningLevel) -> ReasoningLevel:
    if spec.reasoning_mode == "reasoning_effort":
        order: dict[str, ReasoningLevel] = {
            "xhigh": "medium",
            "medium": "low",
            "low": "off",
            "off": "off",
            "on": "low",
        }
        return order.get(current, "off")
    return "off"


class ResilientGatewayClient:
    """AsyncOpenAI wrapper with VNPT parameter formatting, quota guard, and Harbor retry awareness."""

    def __init__(
        self,
        *,
        connection: ModelConnectionInfo,
        config: HarnessConfig,
        quota: GlobalQuotaLimiter,
        recorder: TrajectoryRecorder | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.config = config
        self.quota = quota
        self.recorder = recorder
        self._client = client or AsyncOpenAI(
            base_url=connection.resolved_base_url,
            api_key=connection.api_key,
            timeout=config.request_timeout_sec,
            max_retries=0,
        )
        self._owns_client = client is None

    async def close(self) -> None:
        if self._owns_client:
            await self._client.close()

    def build_api_kwargs(
        self,
        req: LLMCallRequest,
        spec: ModelSpec,
        *,
        effective_timeout: float,
        strip_extra_body: bool = False,
    ) -> dict[str, Any]:
        reasoning_on = req.reasoning_level != "off"
        temperature = (
            req.temperature if req.temperature is not None else (1.0 if reasoning_on else 0.7)
        )
        top_p = req.top_p if req.top_p is not None else (0.95 if reasoning_on else 0.8)

        if req.max_tokens is not None:
            max_tokens = max(req.max_tokens, 8192) if reasoning_on else req.max_tokens
        else:
            max_tokens = 8192 if reasoning_on else 2048

        kwargs: dict[str, Any] = {
            "model": spec.full_name,
            "messages": sanitize_messages_for_vnpt(req.messages),
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": top_p,
            "stream": bool(req.stream),
            "timeout": effective_timeout,
        }

        if req.stream:
            kwargs["stream_options"] = {"include_usage": True}

        if req.tools:
            kwargs["tools"] = req.tools
            if req.tool_choice is not None:
                kwargs["tool_choice"] = req.tool_choice
            if req.parallel_tool_calls is not None:
                kwargs["parallel_tool_calls"] = req.parallel_tool_calls

        if req.response_format is not None:
            kwargs["response_format"] = req.response_format

        extra_body: dict[str, Any] = {}
        if not strip_extra_body:
            if req.top_k is not None:
                extra_body["top_k"] = req.top_k
            if req.repetition_penalty is not None:
                extra_body["repetition_penalty"] = req.repetition_penalty

        if spec.reasoning_mode == "reasoning_effort":
            if reasoning_on:
                effort = (
                    req.reasoning_level
                    if req.reasoning_level in VALID_VPRO_REASONING_EFFORTS
                    else "medium"
                )
                kwargs["reasoning_effort"] = effort
        else:
            if not strip_extra_body:
                extra_body["chat_template_kwargs"] = {"enable_thinking": reasoning_on}

        if extra_body:
            kwargs["extra_body"] = extra_body

        return kwargs

    async def _execute_once(
        self,
        kwargs: dict[str, Any],
        spec: ModelSpec,
        *,
        stream: bool,
    ) -> NormalizedLLMResponse:
        t0 = time.monotonic()
        if not stream:
            resp = await self._client.chat.completions.create(**kwargs)
            latency_ms = int((time.monotonic() - t0) * 1000)
            return self._normalize_non_stream(resp, spec, latency_ms)

        stream_iter = await self._client.chat.completions.create(**kwargs)
        return await self._consume_stream(stream_iter, spec, t0)

    def _normalize_non_stream(
        self,
        resp: Any,
        spec: ModelSpec,
        latency_ms: int,
    ) -> NormalizedLLMResponse:
        choice = resp.choices[0]
        msg = choice.message
        content = getattr(msg, "content", None)
        reasoning_content = getattr(msg, "reasoning_content", None)
        finish_reason = getattr(choice, "finish_reason", None)

        raw_tool_calls = getattr(msg, "tool_calls", None) or []
        tool_calls: list[dict[str, Any]] = []
        for tc in raw_tool_calls:
            if isinstance(tc, dict):
                tool_calls.append(tc)
            else:
                tool_calls.append(
                    {
                        "id": tc.id,
                        "type": getattr(tc, "type", "function"),
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                )

        usage_obj = getattr(resp, "usage", None)
        usage = {
            "prompt_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
            "completion_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
            "total_tokens": int(getattr(usage_obj, "total_tokens", 0) or 0),
        }

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls

        return NormalizedLLMResponse(
            response_id=getattr(resp, "id", None),
            model_short=spec.short_name,
            model_full=spec.full_name,
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            latency_ms=latency_ms,
            raw_assistant_message=assistant_msg,
        )

    async def _consume_stream(
        self,
        stream_iter: Any,
        spec: ModelSpec,
        t0: float,
    ) -> NormalizedLLMResponse:
        response_id: str | None = None
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish_reason: str | None = None
        usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        tc_acc: dict[int, dict[str, Any]] = {}

        async for chunk in stream_iter:
            if getattr(chunk, "id", None) and response_id is None:
                response_id = chunk.id
            if getattr(chunk, "usage", None):
                u = chunk.usage
                usage = {
                    "prompt_tokens": int(getattr(u, "prompt_tokens", 0) or 0),
                    "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
                    "total_tokens": int(getattr(u, "total_tokens", 0) or 0),
                }
            if not getattr(chunk, "choices", None):
                continue
            choice = chunk.choices[0]
            if getattr(choice, "finish_reason", None):
                finish_reason = choice.finish_reason
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            if getattr(delta, "content", None):
                content_parts.append(delta.content)
            if getattr(delta, "reasoning_content", None):
                reasoning_parts.append(delta.reasoning_content)
            for tc_delta in getattr(delta, "tool_calls", None) or []:
                idx = getattr(tc_delta, "index", 0)
                slot = tc_acc.setdefault(
                    idx,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if getattr(tc_delta, "id", None):
                    slot["id"] = tc_delta.id
                fn = getattr(tc_delta, "function", None)
                if fn is not None:
                    if getattr(fn, "name", None):
                        slot["function"]["name"] += fn.name
                    if getattr(fn, "arguments", None):
                        slot["function"]["arguments"] += fn.arguments

        latency_ms = int((time.monotonic() - t0) * 1000)
        content = "".join(content_parts) if content_parts else None
        reasoning = "".join(reasoning_parts) if reasoning_parts else None
        tool_calls = [tc_acc[i] for i in sorted(tc_acc.keys())]

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls

        return NormalizedLLMResponse(
            response_id=response_id,
            model_short=spec.short_name,
            model_full=spec.full_name,
            content=content,
            reasoning_content=reasoning,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            latency_ms=latency_ms,
            raw_assistant_message=assistant_msg,
        )

    async def chat(
        self,
        req: LLMCallRequest,
        *,
        deadline_monotonic: float,
        estimated_prompt_tokens: int = 2000,
        on_context_overflow: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        max_attempts: int = 6,
    ) -> NormalizedLLMResponse:
        model_candidates = [req.model_short] + [
            m for m in req.fallback_models if m != req.model_short and m in self.config.models
        ]
        candidate_idx = 0
        reasoning_level: ReasoningLevel = req.reasoning_level
        max_tokens = req.max_tokens
        messages = req.messages
        strip_extra_body = False
        last_error: Exception | None = None

        for attempt in range(max_attempts):
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= self.config.min_call_buffer_sec:
                if last_error is not None and is_harbor_infra_error(last_error):
                    raise last_error
                raise DeadlineExceededError(
                    f"Only {remaining:.1f}s left in task deadline; aborting API call."
                )

            current_model = model_candidates[min(candidate_idx, len(model_candidates) - 1)]
            spec = self.config.get_model(current_model)
            effective_timeout = min(self.config.request_timeout_sec, max(10.0, remaining - 5.0))

            est_total = estimated_prompt_tokens + (max_tokens or 2048) // 2
            reservation = await self.quota.acquire(
                spec.short_name,
                est_total,
                deadline_monotonic=deadline_monotonic,
            )

            attempt_req = LLMCallRequest(
                model_short=spec.short_name,
                messages=messages,
                tools=req.tools,
                tool_choice=req.tool_choice,
                parallel_tool_calls=req.parallel_tool_calls,
                reasoning_level=reasoning_level,
                max_tokens=max_tokens,
                temperature=req.temperature,
                top_p=req.top_p,
                top_k=req.top_k,
                repetition_penalty=req.repetition_penalty,
                response_format=req.response_format,
                stream=req.stream,
                fallback_models=req.fallback_models,
            )
            kwargs = self.build_api_kwargs(
                attempt_req,
                spec,
                effective_timeout=effective_timeout,
                strip_extra_body=strip_extra_body,
            )

            try:
                result = await self._execute_once(kwargs, spec, stream=req.stream)
                await self.quota.record_actual_usage(
                    reservation,
                    result.usage.get("total_tokens", 0),
                )

                if (
                    result.finish_reason == "length"
                    and not (result.content or "").strip()
                    and not result.tool_calls
                    and attempt < max_attempts - 1
                ):
                    if self.recorder:
                        self.recorder.record_event(
                            "reasoning_length_recovery",
                            {
                                "model": spec.short_name,
                                "response_id": result.response_id,
                                "prev_reasoning": reasoning_level,
                                "prev_max_tokens": kwargs["max_tokens"],
                            },
                        )
                    if kwargs["max_tokens"] < 12_288:
                        max_tokens = 12_288
                    else:
                        reasoning_level = _step_down_reasoning(spec, reasoning_level)
                        max_tokens = 8192 if reasoning_level != "off" else 4096
                    continue

                return result

            except openai.RateLimitError as exc:
                last_error = exc
                retry_after = None
                resp_headers = getattr(getattr(exc, "response", None), "headers", None)
                if resp_headers and "retry-after" in resp_headers:
                    try:
                        retry_after = float(resp_headers["retry-after"])
                    except ValueError:
                        retry_after = None
                wait_sec = await self.quota.on_rate_limit_429(
                    spec.short_name,
                    retry_after_sec=retry_after,
                    scope_global=True,
                )
                if self.recorder:
                    self.recorder.record_event(
                        "rate_limit_429",
                        {"model": spec.short_name, "wait_sec": round(wait_sec, 1), "attempt": attempt},
                    )
                continue

            except openai.BadRequestError as exc:
                last_error = exc
                _, code, msg = _extract_error_info(exc)
                if self.recorder:
                    self.recorder.record_event(
                        "bad_request_400",
                        {"model": spec.short_name, "code": code, "message": msg[:400]},
                    )
                if code in ("policy_service_error", "idg-00000418"):
                    raise
                if _is_context_overflow_error(code, msg) and on_context_overflow is not None:
                    messages = await on_context_overflow()
                    if spec.context_limit < 128_000 and "v-flash" in self.config.models:
                        if "v-flash" not in model_candidates:
                            model_candidates.append("v-flash")
                    continue
                if not strip_extra_body:
                    strip_extra_body = True
                    reasoning_level = "off"
                    continue
                raise

            except openai.PermissionDeniedError as exc:
                last_error = exc
                _, code, msg = _extract_error_info(exc)
                if self.recorder:
                    self.recorder.record_event(
                        "permission_denied_403",
                        {"model": spec.short_name, "code": code, "message": msg[:300]},
                    )
                if candidate_idx + 1 < len(model_candidates):
                    candidate_idx += 1
                    continue
                raise

            except openai.NotFoundError as exc:
                last_error = exc
                _, code, msg = _extract_error_info(exc)
                if self.recorder:
                    self.recorder.record_event(
                        "not_found_404",
                        {"model": spec.short_name, "code": code, "message": msg[:300]},
                    )
                raise

            except openai.InternalServerError as exc:
                last_error = exc
                status, code, msg = _extract_error_info(exc)
                if self.recorder:
                    self.recorder.record_event(
                        "server_error_5xx",
                        {"status": status, "model": spec.short_name, "code": code, "message": msg[:400]},
                    )
                if status == 500 and _is_param_error_500(msg) and not strip_extra_body:
                    strip_extra_body = True
                    reasoning_level = "off"
                    continue
                if candidate_idx + 1 < len(model_candidates):
                    candidate_idx += 1
                backoff = min(2.0 * (attempt + 1), max(0.5, deadline_monotonic - time.monotonic() - 10.0))
                await asyncio.sleep(backoff)
                continue

            except (openai.APITimeoutError, openai.APIConnectionError, openai.APIStatusError) as exc:
                # Preserve exact Harbor-retryable error class when 503 occurs
                if isinstance(exc, openai.APIStatusError) and getattr(exc, "status_code", 0) == 503:
                    last_error = ServiceUnavailableError(
                        str(exc),
                        request=getattr(exc, "request", None),
                        body=getattr(exc, "body", None),
                    )
                else:
                    last_error = exc
                if self.recorder:
                    self.recorder.record_event(
                        "transient_api_error",
                        {"model": spec.short_name, "type": type(last_error).__name__, "detail": str(exc)[:300]},
                    )
                if candidate_idx + 1 < len(model_candidates):
                    candidate_idx += 1
                backoff = min(2.0 * (attempt + 1), max(0.5, deadline_monotonic - time.monotonic() - 10.0))
                await asyncio.sleep(backoff)
                continue

        if last_error is not None and is_harbor_infra_error(last_error):
            raise last_error
        raise RuntimeError(f"Exhausted {max_attempts} API attempts: {last_error}") from last_error
