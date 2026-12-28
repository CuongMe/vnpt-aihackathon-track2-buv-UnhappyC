"""Harbor 0.27.0 BaseAgent implementation for VNPT AI Hackathon Track 2.

Usage with `track2`:
    track2 run -p tasks/examples/<task> --agent-import-path dsh_harness.agent:VNPTDSHAgent
    track2 batch run --batch-id b0001 --agent-import-path dsh_harness.agent:VNPTDSHAgent -n 2
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext, ModelUsage

from .compaction import CompactionEngine
from .config import HarnessConfig, resolve_connection
from .gateway import ResilientGatewayClient
from .loop import AgentLoop, HookPipeline, SessionState
from .prompt import SystemPromptAssembler, create_default_prompt_assembler
from .quota import GlobalQuotaLimiter, get_global_quota_limiter
from .router import ModelRouter
from .tools import (
    EnvironmentAdapter,
    ToolRegistry,
    register_file_tools,
    register_gui_tools,
    register_office_tools,
    register_pdf_tools,
    register_shell_tools,
    register_vision_tools,
)
from .trajectory import SecretRedactor, TrajectoryRecorder
from .verifier import OutputVerifier

_GUI_KEYWORDS = (
    "gui.local",
    "display=:99",
    "xdotool",
    "màn hình desktop",
    "màn hình ảo",
    "trình duyệt chromium",
    "xem chứng từ",
    ".gui_token",
    "/v1/screenshot",
)


def _needs_gui_tools(instruction: str) -> bool:
    lower = instruction.lower()
    return any(kw in lower for kw in _GUI_KEYWORDS)


class VNPTDSHAgent(BaseAgent):
    """VNPT Track 2 Harness inheriting Harbor BaseAgent and following dsh architecture."""

    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        *args: Any,
        harness_config: HarnessConfig | None = None,
        prompt_assembler: SystemPromptAssembler | None = None,
        hooks: HookPipeline | None = None,
        quota_limiter: GlobalQuotaLimiter | None = None,
        openai_client: Any | None = None,
        reraise_harbor_infra_errors: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(logs_dir=logs_dir, model_name=model_name, *args, **kwargs)
        self._explicit_config = harness_config
        self._prompt_assembler = prompt_assembler
        self._hooks = hooks
        self._quota_limiter = quota_limiter
        self._openai_client = openai_client
        self._reraise_harbor_infra_errors = reraise_harbor_infra_errors

    @staticmethod
    def name() -> str:
        return "vnpt-dsh-harness"

    def version(self) -> str | None:
        return "0.2.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        # Container already comes pre-built; ensure /app/output exists cleanly.
        try:
            await environment.exec("mkdir -p /app/output", timeout_sec=15)
        except Exception:
            pass

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        """Execute task inside Harbor `environment` and write `self.logs_dir/trajectory.json`."""
        connection = resolve_connection(getattr(self, "model_connection", None))
        config = self._explicit_config or HarnessConfig.from_env(
            default_model_id=connection.default_model_id
        )

        # Kit README.md & pack.py line 74: MUST write trajectory.json into self.logs_dir!
        traj_path = Path(self.logs_dir) / "trajectory.json"
        redactor = SecretRedactor(secrets=[connection.api_key])
        recorder = TrajectoryRecorder(
            output_path=traj_path,
            redactor=redactor,
            instruction=instruction,
        )

        quota = self._quota_limiter or get_global_quota_limiter(
            rpm_limit=config.global_rpm_limit,
            tpm_limit=config.global_tpm_limit,
            window_sec=config.rate_limit_window_sec,
        )

        gateway = ResilientGatewayClient(
            connection=connection,
            config=config,
            quota=quota,
            recorder=recorder,
            client=self._openai_client,
        )

        router = ModelRouter(config=config, quota=quota)
        prompt_assembler = self._prompt_assembler or create_default_prompt_assembler()

        env_adapter = EnvironmentAdapter(environment=environment, default_cwd="/app")
        tools = ToolRegistry(env_adapter, max_output_chars=config.max_tool_output_chars)
        register_shell_tools(tools, env_adapter, default_timeout_sec=config.shell_default_timeout_sec)
        register_file_tools(tools, env_adapter, protect_input_dirs=True)
        register_office_tools(tools, env_adapter)
        register_pdf_tools(tools, env_adapter)
        register_vision_tools(
            tools,
            env_adapter,
            default_max_side=config.image_max_side,
            jpeg_quality=config.image_jpeg_quality,
        )

        enable_gui = _needs_gui_tools(instruction)
        if enable_gui:
            register_gui_tools(
                tools,
                env_adapter,
                default_max_side=config.image_max_side,
                jpeg_quality=config.image_jpeg_quality,
            )

        compactor = CompactionEngine(
            config=config,
            gateway=gateway,
            router=router,
            recorder=recorder,
        )
        verifier = OutputVerifier(env_adapter)

        loop = AgentLoop(
            config=config,
            gateway=gateway,
            router=router,
            prompt_assembler=prompt_assembler,
            tools=tools,
            compactor=compactor,
            recorder=recorder,
            hooks=self._hooks,
            verifier=verifier,
            reraise_harbor_infra_errors=self._reraise_harbor_infra_errors,
        )

        try:
            state: SessionState = await loop.run(
                instruction,
                workdir="/app",
                enable_gui_tools=enable_gui,
            )
            usage = recorder.data.get("total_usage", {})
            context.n_input_tokens = int(usage.get("prompt_tokens", 0) or 0)
            context.n_output_tokens = int(usage.get("completion_tokens", 0) or 0)
            by_model = recorder.data.get("usage_by_model", {})
            if by_model:
                context.model_usage = {
                    model_name: ModelUsage(
                        n_input_tokens=int(m.get("prompt_tokens", 0) or 0),
                        n_output_tokens=int(m.get("completion_tokens", 0) or 0),
                    )
                    for model_name, m in by_model.items()
                }
            context.metadata = {
                **(context.metadata or {}),
                "harness_status": state.status,
                "steps": state.step,
                "llm_calls": usage.get("llm_calls", 0),
                "gui_tools_enabled": enable_gui,
            }
        finally:
            await gateway.close()
