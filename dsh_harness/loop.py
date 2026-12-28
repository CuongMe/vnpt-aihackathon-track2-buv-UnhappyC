"""Modular plugin hook pipeline & core agent loop inspired by @deepseek-ai/dsh-agent-loop."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import openai

from .compaction import CompactionEngine, estimate_context_tokens
from .config import HarnessConfig
from .gateway import (
    LLMCallRequest,
    NormalizedLLMResponse,
    ResilientGatewayClient,
    is_harbor_infra_error,
)
from .prompt import SystemPromptAssembler
from .quota import DeadlineExceededError
from .router import ModelRouter, RouteDecision
from .tools.registry import ToolRegistry
from .trajectory import TrajectoryRecorder
from .verifier import OutputVerifier

HookFn = Callable[["SessionState", dict[str, Any]], Awaitable[None]]

_SHELL_CODEBLOCK_RE = re.compile(r"```(?:bash|sh|shell|zsh)\n.+?```", re.DOTALL | re.IGNORECASE)


@dataclass
class SessionState:
    instruction: str
    messages: list[dict[str, Any]]
    deadline_monotonic: float
    workdir: str = "/app"
    step: int = 0
    consecutive_errors: int = 0
    last_prompt_tokens: int = 0
    text_tool_nudges: int = 0
    verification_nudges: int = 0
    wrap_up_injected: bool = False
    done: bool = False
    status: str = "running"
    final_answer: str = ""
    last_command_signatures: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_monotonic - time.monotonic())


class HookPipeline:
    """Cordis-inspired async waterfall hook registry (`pre_step`, `prepare_request`, `post_step`, `on_error`)."""

    def __init__(self) -> None:
        self._hooks: dict[str, list[tuple[int, str, HookFn]]] = {
            "pre_step": [],
            "prepare_request": [],
            "post_step": [],
            "on_error": [],
        }

    def register(self, event: str, name: str, fn: HookFn, *, priority: int = 0) -> None:
        if event not in self._hooks:
            raise ValueError(f"Unknown hook event: {event}")
        self._hooks[event].append((priority, name, fn))
        self._hooks[event].sort(key=lambda item: (item[0], item[1]))

    async def emit(self, event: str, state: SessionState, payload: dict[str, Any]) -> None:
        for _, _, fn in self._hooks.get(event, []):
            await fn(state, payload)


class AgentLoop:
    """Core execution loop (Session -> Turn -> Step) modeled on dsh-agent-loop."""

    def __init__(
        self,
        *,
        config: HarnessConfig,
        gateway: ResilientGatewayClient,
        router: ModelRouter,
        prompt_assembler: SystemPromptAssembler,
        tools: ToolRegistry,
        compactor: CompactionEngine,
        recorder: TrajectoryRecorder,
        hooks: HookPipeline | None = None,
        verifier: OutputVerifier | None = None,
        reraise_harbor_infra_errors: bool = True,
    ) -> None:
        self.config = config
        self.gateway = gateway
        self.router = router
        self.prompt_assembler = prompt_assembler
        self.tools = tools
        self.compactor = compactor
        self.recorder = recorder
        self.hooks = hooks or HookPipeline()
        self.verifier = verifier
        self.reraise_harbor_infra_errors = reraise_harbor_infra_errors
        self._register_builtin_hooks()

    def _register_builtin_hooks(self) -> None:
        self.hooks.register("pre_step", "deadline_guard", self._hook_deadline_guard, priority=-100)
        self.hooks.register("pre_step", "compaction_pressure", self._hook_compaction, priority=100)
        self.hooks.register("post_step", "stuck_detector", self._hook_stuck_detector, priority=100)

    async def _hook_deadline_guard(self, state: SessionState, payload: dict[str, Any]) -> None:
        remaining = state.remaining_seconds()
        if remaining <= self.config.wrap_up_buffer_sec and not state.wrap_up_injected:
            state.wrap_up_injected = True
            state.messages.append(
                {
                    "role": "user",
                    "content": (
                        f"[CẢNH BÁO THỜI GIAN] Chỉ còn khoảng {int(remaining)} giây. "
                        "Hãy lưu ngay mọi tệp kết quả bắt buộc (`/app/output/...` hoặc bấm lưu trên app) "
                        "và kiểm tra nhanh rồi kết thúc."
                    ),
                }
            )

    async def _hook_compaction(self, state: SessionState, payload: dict[str, Any]) -> None:
        tool_schemas = self.tools.get_schemas()
        est = estimate_context_tokens(state.messages, tool_schemas)
        target_model = payload.get("target_model", "v-swift")
        if target_model not in self.config.models:
            target_model = self.config.available_model_names()[0]

        state.messages = await self.compactor.compact_if_needed(
            state.messages,
            model_short=target_model,
            tools=tool_schemas,
            deadline_monotonic=state.deadline_monotonic,
            last_real_prompt_tokens=max(state.last_prompt_tokens, est),
        )

    async def _hook_stuck_detector(self, state: SessionState, payload: dict[str, Any]) -> None:
        if len(state.last_command_signatures) >= 3:
            recent = state.last_command_signatures[-3:]
            if len(set(recent)) == 1:
                state.consecutive_errors = max(state.consecutive_errors, 2)
                state.messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[NHẮC NHỞ] Bạn vừa lặp lại cùng một thao tác 3 lần liên tiếp. "
                            "Hãy dừng lặp lại, phân tích nguyên nhân gốc rễ và đổi cách tiếp cận."
                        ),
                    }
                )
                state.last_command_signatures.clear()

    def _looks_like_unexecuted_shell_reply(self, state: SessionState, resp: NormalizedLLMResponse) -> bool:
        if resp.tool_calls:
            return False
        text = (resp.content or "").strip()
        if not text:
            return True
        if state.step == 0 and _SHELL_CODEBLOCK_RE.search(text):
            return True
        if state.text_tool_nudges == 0 and _SHELL_CODEBLOCK_RE.search(text) and state.step < 3:
            return True
        return False

    async def run(
        self,
        instruction: str,
        *,
        workdir: str = "/app",
        enable_gui_tools: bool = False,
    ) -> SessionState:
        system_prompt = self.prompt_assembler.render(
            {
                "workdir": workdir,
                "max_steps": self.config.max_steps,
                "enable_gui_tools": enable_gui_tools,
            }
        )
        state = SessionState(
            instruction=instruction,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": instruction},
            ],
            deadline_monotonic=time.monotonic() + self.config.task_timeout_sec,
            workdir=workdir,
        )
        tool_schemas = self.tools.get_schemas()

        try:
            while not state.done and state.step < self.config.max_steps:
                if state.remaining_seconds() <= self.config.min_call_buffer_sec:
                    state.status = "timeout_graceful"
                    state.final_answer = (
                        state.final_answer
                        or "Đã chạm giới hạn thời gian nhiệm vụ; trạng thái hiện tại đã được lưu."
                    )
                    break

                est_tokens = estimate_context_tokens(state.messages, tool_schemas)
                force_tool = bool(state.metadata.pop("force_tool_next", False))
                wrapping_up = state.remaining_seconds() <= self.config.wrap_up_buffer_sec * 0.45

                decision: RouteDecision = self.router.choose_for_step(
                    step=state.step,
                    instruction=state.instruction,
                    messages=state.messages,
                    estimated_tokens=est_tokens,
                    consecutive_errors=state.consecutive_errors,
                    force_tool_call=force_tool,
                    wrapping_up=wrapping_up,
                )

                await self.hooks.emit(
                    "pre_step",
                    state,
                    {"target_model": decision.model_short, "decision": decision},
                )

                est_tokens = estimate_context_tokens(state.messages, tool_schemas)

                req = LLMCallRequest(
                    model_short=decision.model_short,
                    messages=state.messages,
                    tools=tool_schemas if decision.tool_choice != "none" else None,
                    tool_choice=decision.tool_choice if decision.tool_choice != "none" else None,
                    parallel_tool_calls=self.config.parallel_tool_calls,
                    reasoning_level=decision.reasoning_level,
                    max_tokens=decision.max_tokens,
                    stream=self.config.enable_streaming,
                    fallback_models=decision.fallback_models,
                )
                req_payload: dict[str, Any] = {"request": req, "decision": decision}
                await self.hooks.emit("prepare_request", state, req_payload)
                req = req_payload["request"]

                async def _on_overflow() -> list[dict[str, Any]]:
                    state.messages = await self.compactor.force_compact(
                        state.messages,
                        deadline_monotonic=state.deadline_monotonic,
                    )
                    return state.messages

                resp = await self.gateway.chat(
                    req,
                    deadline_monotonic=state.deadline_monotonic,
                    estimated_prompt_tokens=est_tokens,
                    on_context_overflow=_on_overflow,
                )

                state.last_prompt_tokens = resp.usage.get("prompt_tokens", est_tokens)

                # Immediately persist step + response.id to self.logs_dir/trajectory.json
                self.recorder.record_llm_step(
                    step=state.step,
                    model=resp.model_full,
                    response_id=resp.response_id,
                    content=resp.content,
                    reasoning_content=resp.reasoning_content,
                    tool_calls=resp.tool_calls or None,
                    finish_reason=resp.finish_reason,
                    usage=resp.usage,
                    latency_ms=resp.latency_ms,
                )

                state.messages.append(resp.raw_assistant_message)

                if not resp.tool_calls:
                    if (
                        self._looks_like_unexecuted_shell_reply(state, resp)
                        and state.text_tool_nudges < 2
                        and not wrapping_up
                    ):
                        state.text_tool_nudges += 1
                        state.metadata["force_tool_next"] = True
                        state.messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "Hãy gọi công cụ trực tiếp qua `tool_calls` để thực thi nhiệm vụ, "
                                    "không chỉ in câu lệnh dưới dạng văn bản."
                                ),
                            }
                        )
                        state.step += 1
                        continue

                    # Deterministic pre-finish verification gate (zero extra RPM when outputs are valid!)
                    if (
                        self.verifier is not None
                        and state.verification_nudges < 2
                        and not wrapping_up
                        and state.remaining_seconds() > self.config.min_call_buffer_sec + 15.0
                    ):
                        issues = await self.verifier.verify(state.instruction)
                        if issues:
                            state.verification_nudges += 1
                            state.metadata["force_tool_next"] = True
                            self.recorder.record_event(
                                "pre_finish_verification_failed",
                                {"step": state.step, "issues": issues},
                            )
                            state.messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        "[KIỂM CHỨNG ĐẦU RA THẤT BẠI] Trước khi kết thúc, phát hiện lỗi sau:\n- "
                                        + "\n- ".join(issues)
                                        + "\nHãy khắc phục ngay bằng công cụ rồi mới hoàn tất."
                                    ),
                                }
                            )
                            state.step += 1
                            continue

                    state.done = True
                    state.status = "completed"
                    state.final_answer = (resp.content or "").strip()
                    await self.hooks.emit("post_step", state, {"response": resp, "tool_results": []})
                    break

                exec_tasks = [
                    self.tools.execute_call(tc, remaining_seconds=state.remaining_seconds())
                    for tc in resp.tool_calls
                ]
                results = await asyncio.gather(*exec_tasks)

                step_had_error = False
                recorded_results: list[dict[str, Any]] = []
                followup_user_images: list[dict[str, Any]] = []

                for tc, res in zip(resp.tool_calls, results):
                    call_id = tc["id"]
                    fn_name = tc.get("function", {}).get("name", "")
                    fn_args = tc.get("function", {}).get("arguments", "")
                    state.last_command_signatures.append(f"{fn_name}:{fn_args[:200]}")

                    if res.is_error:
                        step_had_error = True

                    state.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": res.content,
                        }
                    )

                    if res.extra_user_content:
                        followup_user_images.extend(res.extra_user_content)

                    recorded_results.append(
                        {
                            "tool_call_id": call_id,
                            "name": fn_name,
                            "is_error": res.is_error,
                            "content_preview": (
                                res.content[:500]
                                if isinstance(res.content, str)
                                else "[multimodal_tool_result]"
                            ),
                        }
                    )

                if followup_user_images:
                    state.messages.append({"role": "user", "content": followup_user_images})

                self.recorder.attach_tool_results(state.step, recorded_results)
                state.consecutive_errors = state.consecutive_errors + 1 if step_had_error else 0

                await self.hooks.emit(
                    "post_step",
                    state,
                    {"response": resp, "tool_results": recorded_results},
                )
                state.step += 1

            if not state.done and state.status == "running":
                state.status = "max_steps_reached"
                state.final_answer = (
                    state.final_answer
                    or "Đã đạt số bước tối đa; vui lòng xem trajectory.json."
                )

        except (DeadlineExceededError, openai.APIError, Exception) as exc:
            self.recorder.record_event(
                "harness_exception",
                {"type": type(exc).__name__, "message": str(exc)[:500]},
            )
            await self.hooks.emit("on_error", state, {"error": exc})

            # Kit README.md & track2/cli.py INFRA_ERRORS:
            # If gateway infrastructure is completely down after all retries/fallbacks,
            # propagate the exact Harbor-retryable exception class so Harbor retries the trial (up to 2x)
            # AND `track2 batch resume` can resume it!
            if self.reraise_harbor_infra_errors and is_harbor_infra_error(exc):
                self.recorder.finalize(
                    status=f"infra_retry_{type(exc).__name__}",
                    final_answer=f"Gateway infra error propagated for Harbor retry: {type(exc).__name__}",
                )
                raise

            state.status = (
                "timeout_graceful"
                if isinstance(exc, DeadlineExceededError)
                else "error_graceful"
            )
            if not state.final_answer:
                state.final_answer = f"Harness dừng an toàn sau lỗi: {type(exc).__name__}"

        self.recorder.finalize(status=state.status, final_answer=state.final_answer)
        return state
