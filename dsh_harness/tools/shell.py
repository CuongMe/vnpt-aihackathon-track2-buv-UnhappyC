"""Shell execution tool modeled on @deepseek-ai/dsh-tool-bash & PDF 3.5."""

from __future__ import annotations

from typing import Any

from .environment_adapter import EnvironmentAdapter
from .registry import ToolExecutionResult, ToolRegistry


def register_shell_tools(
    registry: ToolRegistry,
    env: EnvironmentAdapter,
    *,
    default_timeout_sec: float = 60.0,
) -> None:
    async def handle_run_shell(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        command = str(args["command"])
        requested_timeout = float(args.get("timeout_sec") or default_timeout_sec)
        timeout = max(5.0, min(requested_timeout, max_timeout))

        res = await env.exec_shell(command, timeout_sec=timeout)
        body = f"exit_code: {res.exit_code}\n{res.combined_output()}"
        return ToolExecutionResult(
            content=body,
            is_error=(res.exit_code != 0 or res.timed_out),
        )

    registry.register(
        name="run_shell",
        description=(
            "Chạy lệnh shell trong container của nhiệm vụ. "
            "Nên gom nhiều thao tác hoặc chạy script Python ngắn trong 1 lệnh để tiết kiệm hạn mức 20 RPM."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Lệnh shell cần thực thi."},
                "timeout_sec": {"type": "number", "description": "Thời gian chờ tối đa (giây, mặc định 60)."},
            },
            "required": ["command"],
        },
        handler=handle_run_shell,
    )
