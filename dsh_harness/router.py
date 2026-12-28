"""Multi-model routing strategy across V Flash, V Swift, and V Pro (PDF 3.1, 3.3, 3.8)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import HarnessConfig, ReasoningLevel
from .quota import GlobalQuotaLimiter


@dataclass
class RouteDecision:
    model_short: str
    reasoning_level: ReasoningLevel
    max_tokens: int
    tool_choice: str | None = "auto"
    fallback_models: list[str] = field(default_factory=list)
    reason: str = ""


def _has_recent_image(messages: list[dict[str, Any]], lookback: int = 3) -> bool:
    for msg in messages[-lookback:]:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


def _is_complex_instruction(instruction: str) -> bool:
    if len(instruction) >= 500:
        return True
    keywords = (
        "quy chế",
        "quy ước",
        "chính sách",
        "đối chiếu",
        "xếp lịch",
        "hiệu chỉnh",
        "phân tích",
        "tối ưu",
        "nhiều bước",
        "debug",
        "fix",
        "refactor",
    )
    lower = instruction.lower()
    return sum(1 for k in keywords if k in lower) >= 2


class ModelRouter:
    """Selects V Pro, V Swift, or V Flash per step respecting context window & 6:5:4 TPM share."""

    def __init__(self, config: HarnessConfig, quota: GlobalQuotaLimiter) -> None:
        self.config = config
        self.quota = quota

    def _pick_available(self, preferred: list[str]) -> tuple[str, list[str]]:
        available = [m for m in preferred if m in self.config.models]
        if not available:
            available = self.config.available_model_names()
        return available[0], available[1:]

    def choose_for_step(
        self,
        *,
        step: int,
        instruction: str,
        messages: list[dict[str, Any]],
        estimated_tokens: int,
        consecutive_errors: int = 0,
        force_tool_call: bool = False,
        wrapping_up: bool = False,
    ) -> RouteDecision:
        tool_choice = "required" if force_tool_call else "auto"

        # 1. Large context (>44K tokens): automatically route to V Flash (128K!)
        if estimated_tokens >= 44_000 and "v-flash" in self.config.models:
            primary, fallbacks = self._pick_available(["v-flash", "v-swift", "v-pro"])
            reasoning: ReasoningLevel = "on" if consecutive_errors >= 2 else "off"
            return RouteDecision(
                model_short=primary,
                reasoning_level=reasoning,
                max_tokens=8192 if reasoning != "off" else 3072,
                tool_choice=tool_choice,
                fallback_models=fallbacks,
                reason="large_context_128k",
            )

        # 2. Wrap-up near 10-min deadline
        if wrapping_up:
            primary, fallbacks = self._pick_available(["v-swift", "v-flash", "v-pro"])
            return RouteDecision(
                model_short=primary,
                reasoning_level="off",
                max_tokens=2048,
                tool_choice="none",
                fallback_models=fallbacks,
                reason="deadline_wrap_up",
            )

        # 3. Stuck / repeated failures: escalate to V Pro with reasoning
        if consecutive_errors >= 2:
            primary, fallbacks = self._pick_available(["v-pro", "v-swift", "v-flash"])
            level: ReasoningLevel = (
                ("xhigh" if consecutive_errors >= 4 else "medium") if primary == "v-pro" else "on"
            )
            return RouteDecision(
                model_short=primary,
                reasoning_level=level,
                max_tokens=8192,
                tool_choice=tool_choice,
                fallback_models=fallbacks,
                reason=f"error_escalation_{consecutive_errors}",
            )

        # 4. Vision / GUI screenshot step: V Swift (fast + strong vision) or V Pro for complex visual reasoning
        if _has_recent_image(messages):
            preferred = ["v-swift", "v-pro", "v-flash"]
            if self.quota.is_model_hot("v-swift"):
                preferred = ["v-pro", "v-flash", "v-swift"]
            primary, fallbacks = self._pick_available(preferred)
            return RouteDecision(
                model_short=primary,
                reasoning_level="off",
                max_tokens=2048,
                tool_choice=tool_choice,
                fallback_models=fallbacks,
                reason="vision_turn",
            )

        # 5. Initial complex planning: V Pro medium reasoning
        if step == 0 and _is_complex_instruction(instruction) and not self.quota.is_model_hot("v-pro"):
            primary, fallbacks = self._pick_available(["v-pro", "v-swift", "v-flash"])
            level = "medium" if primary == "v-pro" else "on"
            return RouteDecision(
                model_short=primary,
                reasoning_level=level,
                max_tokens=8192,
                tool_choice=tool_choice,
                fallback_models=fallbacks,
                reason="initial_complex_planning",
            )

        # 6. Default execution: load-balance V Swift & V Flash per 6:5:4 quota share
        if self.quota.is_model_hot("v-swift") and not self.quota.is_model_hot("v-flash"):
            preferred = ["v-flash", "v-swift", "v-pro"]
            reason = "quota_balance_flash"
        else:
            preferred = ["v-swift", "v-flash", "v-pro"]
            reason = "default_execution"

        primary, fallbacks = self._pick_available(preferred)
        return RouteDecision(
            model_short=primary,
            reasoning_level="off",
            max_tokens=2048,
            tool_choice=tool_choice,
            fallback_models=fallbacks,
            reason=reason,
        )

    def choose_for_compaction(self) -> tuple[str, list[str]]:
        return self._pick_available(["v-flash", "v-swift", "v-pro"])
