"""3-tier context compaction engine inspired by @deepseek-ai/dsh-compaction (PDF 3.1 & 3.5)."""

from __future__ import annotations

import copy
import json
import time
from typing import Any

from .config import HarnessConfig
from .gateway import LLMCallRequest, ResilientGatewayClient
from .router import ModelRouter
from .trajectory import TrajectoryRecorder


def estimate_message_tokens(msg: dict[str, Any]) -> int:
    tokens = 6
    content = msg.get("content")
    if isinstance(content, str):
        tokens += max(1, int(len(content) / 3.2))
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                tokens += max(1, int(len(part.get("text", "")) / 3.2))
            elif ptype == "image_url":
                tokens += 2_000
    tool_calls = msg.get("tool_calls")
    if tool_calls:
        tokens += max(10, int(len(json.dumps(tool_calls, ensure_ascii=False)) / 3.2))
    return tokens


def estimate_context_tokens(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> int:
    total = sum(estimate_message_tokens(m) for m in messages)
    if tools:
        total += int(len(json.dumps(tools, ensure_ascii=False)) / 3.2)
    return total


def group_into_atomic_turns(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    if len(messages) <= 2:
        return list(messages), []

    pinned = list(messages[:2])
    tail = messages[2:]
    turns: list[list[dict[str, Any]]] = []
    idx = 0
    n = len(tail)

    while idx < n:
        msg = tail[idx]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            group = [msg]
            idx += 1
            while idx < n and tail[idx].get("role") == "tool":
                group.append(tail[idx])
                idx += 1
            turns.append(group)
        else:
            turns.append([msg])
            idx += 1

    return pinned, turns


def validate_tool_call_pairing(messages: list[dict[str, Any]]) -> bool:
    idx = 0
    n = len(messages)
    while idx < n:
        msg = messages[idx]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            expected = [tc["id"] for tc in msg["tool_calls"] if isinstance(tc, dict) and "id" in tc]
            found: list[str] = []
            idx += 1
            while idx < n and messages[idx].get("role") == "tool":
                found.append(str(messages[idx].get("tool_call_id", "")))
                idx += 1
            if set(expected) != set(found) or len(expected) != len(found):
                return False
        else:
            if msg.get("role") == "tool":
                return False
            idx += 1
    return True


def _truncate_head_tail(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.6)
    tail_len = max_chars - head_len
    omitted = len(text) - max_chars
    return (
        f"{text[:head_len]}\n"
        f"... [đã rút gọn {omitted} ký tự trong lịch sử cũ] ...\n"
        f"{text[-tail_len:]}"
    )


class CompactionEngine:
    """3-tier compaction preserving system prompt, instruction, and atomic tool_call_id pairs."""

    def __init__(
        self,
        *,
        config: HarnessConfig,
        gateway: ResilientGatewayClient,
        router: ModelRouter,
        recorder: TrajectoryRecorder | None = None,
    ) -> None:
        self.config = config
        self.gateway = gateway
        self.router = router
        self.recorder = recorder

    def prune_old_artifacts(
        self,
        messages: list[dict[str, Any]],
        *,
        keep_recent_images: int = 2,
        prune_after_turns: int | None = None,
        max_old_tool_chars: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        pinned, turns = group_into_atomic_turns(copy.deepcopy(messages))
        if not turns:
            return messages, False

        cutoff_tool = len(turns) - (
            prune_after_turns if prune_after_turns is not None else self.config.prune_after_turns
        )
        cutoff_img = len(turns) - keep_recent_images
        char_limit = (
            max_old_tool_chars
            if max_old_tool_chars is not None
            else self.config.prune_old_tool_output_chars
        )

        changed = False
        for t_idx, group in enumerate(turns):
            for msg in group:
                content = msg.get("content")
                if t_idx < cutoff_img and isinstance(content, list):
                    new_parts: list[dict[str, Any]] = []
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "image_url":
                            new_parts.append(
                                {
                                    "type": "text",
                                    "text": "[Ảnh/màn hình ở lượt trước đã rút gọn để tiết kiệm ngữ cảnh]",
                                }
                            )
                            changed = True
                        else:
                            new_parts.append(part)
                    msg["content"] = new_parts

                if t_idx < cutoff_tool and msg.get("role") == "tool" and isinstance(content, str):
                    if len(content) > char_limit:
                        msg["content"] = _truncate_head_tail(content, char_limit)
                        changed = True

        rebuilt = pinned + [m for group in turns for m in group]
        return rebuilt, changed

    async def compact_if_needed(
        self,
        messages: list[dict[str, Any]],
        *,
        model_short: str,
        tools: list[dict[str, Any]] | None,
        deadline_monotonic: float,
        last_real_prompt_tokens: int = 0,
    ) -> list[dict[str, Any]]:
        spec = self.config.get_model(model_short)
        threshold = int(spec.context_limit * self.config.compaction_trigger_ratio)

        # Always prune very stale screenshots (keep at most 2 recent images to protect 64K window!)
        pruned, changed = self.prune_old_artifacts(messages, keep_recent_images=2)
        if changed:
            messages = pruned

        est = max(estimate_context_tokens(messages, tools), last_real_prompt_tokens)
        if est < threshold:
            return messages

        return await self._summarize_middle_turns(
            messages,
            keep_recent=self.config.keep_recent_turns,
            deadline_monotonic=deadline_monotonic,
            tier="tier2_proactive",
        )

    async def force_compact(
        self,
        messages: list[dict[str, Any]],
        *,
        deadline_monotonic: float,
    ) -> list[dict[str, Any]]:
        pruned, _ = self.prune_old_artifacts(
            messages,
            keep_recent_images=1,
            prune_after_turns=1,
            max_old_tool_chars=500,
        )
        return await self._summarize_middle_turns(
            pruned,
            keep_recent=2,
            deadline_monotonic=deadline_monotonic,
            tier="tier3_overflow_recovery",
        )

    async def _summarize_middle_turns(
        self,
        messages: list[dict[str, Any]],
        *,
        keep_recent: int,
        deadline_monotonic: float,
        tier: str,
    ) -> list[dict[str, Any]]:
        pinned, turns = group_into_atomic_turns(messages)
        if len(turns) <= keep_recent:
            return messages

        to_summarize = turns[:-keep_recent]
        recent = turns[-keep_recent:]

        transcript_lines: list[str] = []
        for idx, group in enumerate(to_summarize, start=1):
            for msg in group:
                role = msg.get("role", "unknown")
                content = msg.get("content")
                if isinstance(content, list):
                    text_only = " ".join(
                        p.get("text", "[image]") for p in content if isinstance(p, dict)
                    )
                else:
                    text_only = str(content or "")
                snippet = _truncate_head_tail(text_only, 600)
                if msg.get("tool_calls"):
                    names = [tc.get("function", {}).get("name", "?") for tc in msg["tool_calls"]]
                    transcript_lines.append(
                        f"[Turn {idx}][assistant->tools:{','.join(names)}] {snippet}"
                    )
                else:
                    transcript_lines.append(f"[Turn {idx}][{role}] {snippet}")

        transcript = _truncate_head_tail("\n".join(transcript_lines), 18_000)

        summary_text = ""
        if deadline_monotonic - time.monotonic() > 40.0:
            try:
                model_short, fallbacks = self.router.choose_for_compaction()
                resp = await self.gateway.chat(
                    LLMCallRequest(
                        model_short=model_short,
                        messages=[
                            {
                                "role": "system",
                                "content": (
                                    "Tóm tắt ngắn gọn lịch sử thực thi của agent để tiếp tục công việc. "
                                    "Ghi rõ 4 mục: (1) Đã làm, (2) Tệp/kết quả/trạng thái đã tạo hoặc kiểm tra, "
                                    "(3) Lỗi đã gặp, (4) Bước cần làm tiếp. Không chào hỏi."
                                ),
                            },
                            {"role": "user", "content": transcript},
                        ],
                        reasoning_level="off",
                        max_tokens=1024,
                        fallback_models=fallbacks,
                    ),
                    deadline_monotonic=deadline_monotonic,
                    estimated_prompt_tokens=int(len(transcript) / 3.2) + 200,
                    max_attempts=2,
                )
                summary_text = (resp.content or "").strip()
            except Exception:
                summary_text = ""

        if not summary_text:
            summary_text = (
                "Tóm tắt rút gọn tự động các bước trước:\n"
                + _truncate_head_tail("\n".join(transcript_lines[-12:]), 2_500)
            )

        summary_msg = {
            "role": "user",
            "content": (
                f"[TÓM TẮT NGỮ CẢNH ({len(to_summarize)} lượt trước đã được nén)]\n"
                f"{summary_text}\n"
                "[HẾT TÓM TẮT — tiếp tục hoàn thành nhiệm vụ gốc ở trên]"
            ),
        }

        rebuilt = pinned + [summary_msg] + [m for group in recent for m in group]
        if self.recorder:
            self.recorder.record_event(
                f"compaction_{tier}",
                {
                    "compressed_turns": len(to_summarize),
                    "kept_recent_turns": len(recent),
                    "after_est": estimate_context_tokens(rebuilt),
                },
            )
        return rebuilt
