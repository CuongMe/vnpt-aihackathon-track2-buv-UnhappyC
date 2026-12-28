"""Configuration, BTC model whitelist, and connection resolution (PDF 2, 3.1, 3.3, 3.8, 4.1 + Harbor)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Literal, Mapping

ReasoningMode = Literal["chat_template_kwargs", "reasoning_effort"]
ReasoningLevel = Literal["off", "low", "medium", "xhigh", "on"]

# Official V Pro reasoning_effort values (PDF 3.3: minimal, high, max are NOT supported)
VALID_VPRO_REASONING_EFFORTS = frozenset({"low", "medium", "xhigh"})


@dataclass(frozen=True)
class ModelSpec:
    """Capabilities and quota limits of an allowed VNPT Track 2 model."""

    short_name: str
    full_name: str
    context_limit: int
    tpm_share: int
    daily_token_limit: int
    reasoning_mode: ReasoningMode


DEFAULT_MODEL_SPECS: dict[str, ModelSpec] = {
    "v-flash": ModelSpec(
        short_name="v-flash",
        full_name="vnptai-hackathon-2026/v-flash",
        context_limit=128_000,
        tpm_share=80_000,
        daily_token_limit=60_000_000,
        reasoning_mode="chat_template_kwargs",
    ),
    "v-swift": ModelSpec(
        short_name="v-swift",
        full_name="vnptai-hackathon-2026/v-swift",
        context_limit=64_000,
        tpm_share=66_700,
        daily_token_limit=50_000_000,
        reasoning_mode="chat_template_kwargs",
    ),
    "v-pro": ModelSpec(
        short_name="v-pro",
        full_name="vnptai-hackathon-2026/v-pro",
        context_limit=64_000,
        tpm_share=53_300,
        daily_token_limit=40_000_000,
        reasoning_mode="reasoning_effort",
    ),
}


@dataclass(frozen=True)
class ModelConnectionInfo:
    """Resolved gateway connection info read from self.model_connection."""

    resolved_base_url: str
    api_key: str
    default_model_id: str | None = None


@dataclass
class HarnessConfig:
    """Runtime configuration for VNPTDSHAgent."""

    # Task & request timing budgets (task.toml timeout_sec = 600.0)
    task_timeout_sec: float = 570.0
    wrap_up_buffer_sec: float = 75.0
    min_call_buffer_sec: float = 15.0
    request_timeout_sec: float = 90.0
    max_steps: int = 45

    # Shared team quota limits (PDF 3.8: 20 RPM, 200,000 TPM across all 3 models)
    global_rpm_limit: int = 18
    global_tpm_limit: int = 185_000
    rate_limit_window_sec: float = 60.0

    # Context management (PDF 3.1 & dsh-compaction)
    compaction_trigger_ratio: float = 0.70
    keep_recent_turns: int = 5
    max_tool_output_chars: int = 8_000
    prune_old_tool_output_chars: int = 1_200
    prune_after_turns: int = 4

    # Vision preprocessing (PDF 3.4: ~1 token per 1,024 pixels)
    image_max_side: int = 1280
    image_jpeg_quality: int = 85

    # Execution & API defaults (README.md: stream=false recommended)
    shell_default_timeout_sec: float = 60.0
    enable_streaming: bool = False
    parallel_tool_calls: bool = True

    # Allowed models map (populated dynamically from VNPTAI_MODELS)
    models: dict[str, ModelSpec] = field(default_factory=dict)

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        default_model_id: str | None = None,
        **overrides: object,
    ) -> HarnessConfig:
        """Resolve allowed models strictly from VNPTAI_MODELS (PDF 4.1 & kit README)."""
        environ = env if env is not None else os.environ
        raw_models = environ.get("VNPTAI_MODELS", "").strip()
        items = [x.strip() for x in raw_models.split(",") if x.strip()]
        if not items and default_model_id:
            items = [default_model_id.strip()]

        resolved_models: dict[str, ModelSpec] = {}
        if items:
            for full_name in items:
                short = full_name.split("/")[-1].strip().lower()
                base = DEFAULT_MODEL_SPECS.get(short)
                if base is not None:
                    resolved_models[short] = ModelSpec(
                        short_name=short,
                        full_name=full_name,
                        context_limit=base.context_limit,
                        tpm_share=base.tpm_share,
                        daily_token_limit=base.daily_token_limit,
                        reasoning_mode=base.reasoning_mode,
                    )
                else:
                    resolved_models[short] = ModelSpec(
                        short_name=short,
                        full_name=full_name,
                        context_limit=64_000,
                        tpm_share=53_300,
                        daily_token_limit=40_000_000,
                        reasoning_mode="chat_template_kwargs",
                    )
        else:
            resolved_models = dict(DEFAULT_MODEL_SPECS)

        cfg = cls(models=resolved_models)
        for key, value in overrides.items():
            if hasattr(cfg, key):
                setattr(cfg, key, value)
        return cfg

    def get_model(self, short_name: str) -> ModelSpec:
        if short_name in self.models:
            return self.models[short_name]
        for spec in self.models.values():
            if spec.full_name == short_name:
                return spec
        raise ValueError(
            f"Model '{short_name}' is not in allowed VNPTAI_MODELS: {list(self.models.keys())}"
        )

    def available_model_names(self) -> list[str]:
        return list(self.models.keys())


def resolve_connection(
    model_connection: object | None,
    env: Mapping[str, str] | None = None,
) -> ModelConnectionInfo:
    """Resolve gateway base URL, API key, and default model_id from self.model_connection."""
    environ = env if env is not None else os.environ
    base_url = ""
    api_key = ""
    model_id = None

    if model_connection is not None:
        base_url = (
            getattr(model_connection, "resolved_base_url", None)
            or getattr(model_connection, "base_url", None)
            or ""
        )
        api_key = getattr(model_connection, "api_key", None) or ""
        model_id = getattr(model_connection, "model_id", None)

    if not base_url:
        base_url = environ.get("VNPTAI_BASE_URL", "https://api.genai.vnpt.vn/llm/v1")
    if not api_key:
        api_key = environ.get("VNPTAI_API_KEY", "")

    if not api_key:
        raise RuntimeError(
            "Missing VNPT AI API key: provide self.model_connection.api_key or VNPTAI_API_KEY."
        )

    return ModelConnectionInfo(
        resolved_base_url=str(base_url).rstrip("/"),
        api_key=str(api_key),
        default_model_id=str(model_id) if model_id else None,
    )
