"""Tool registry, JSON argument repair/validation, and output spillover (dsh-tools + PDF 3.5)."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .environment_adapter import EnvironmentAdapter

ToolHandler = Callable[[dict[str, Any], float], Awaitable["ToolExecutionResult"]]

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


@dataclass
class ToolExecutionResult:
    content: str | list[dict[str, Any]]
    is_error: bool = False
    extra_user_content: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class RegisteredTool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def parse_tool_arguments(raw_args: str | dict[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
    if raw_args is None or raw_args == "":
        return {}, None
    if isinstance(raw_args, dict):
        return raw_args, None

    text = str(raw_args).strip()
    candidates = [
        text,
        _FENCE_RE.sub("", text).strip(),
        _TRAILING_COMMA_RE.sub(r"\1", _FENCE_RE.sub("", text).strip()),
    ]
    last_err = ""
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed, None
            return None, f"Tool arguments must be a JSON object, got {type(parsed).__name__}."
        except json.JSONDecodeError as exc:
            last_err = str(exc)

    return None, f"Invalid JSON in tool arguments: {last_err}"


def validate_against_schema(args: dict[str, Any], schema: dict[str, Any]) -> str | None:
    required = schema.get("required", [])
    props = schema.get("properties", {})

    missing = [key for key in required if key not in args or args[key] is None]
    if missing:
        return f"Missing required parameter(s): {', '.join(missing)}"

    type_map: dict[str, tuple[type, ...]] = {
        "string": (str,),
        "integer": (int,),
        "number": (int, float),
        "boolean": (bool,),
        "array": (list,),
        "object": (dict,),
    }
    for key, val in args.items():
        if key not in props or val is None:
            continue
        expected = props[key].get("type")
        if expected in type_map:
            if expected == "integer" and isinstance(val, bool):
                return f"Parameter '{key}' must be integer, got boolean."
            if not isinstance(val, type_map[expected]):
                return f"Parameter '{key}' must be {expected}, got {type(val).__name__}."
    return None


class ToolRegistry:
    def __init__(
        self,
        env_adapter: EnvironmentAdapter,
        *,
        max_output_chars: int = 8_000,
    ) -> None:
        self.env = env_adapter
        self.max_output_chars = max_output_chars
        self._tools: dict[str, RegisteredTool] = {}

    def register(
        self,
        *,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: ToolHandler,
    ) -> None:
        self._tools[name] = RegisteredTool(
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
        )

    def get_schemas(self) -> list[dict[str, Any]]:
        return [tool.to_openai_schema() for tool in self._tools.values()]

    async def _truncate_and_spill(self, text: str) -> str:
        if len(text) <= self.max_output_chars:
            return text
        spill_path = f"/tmp/harness_tool_out_{uuid.uuid4().hex[:8]}.txt"
        saved_note = ""
        try:
            await self.env.write_bytes(spill_path, text.encode("utf-8"))
            saved_note = f" Toàn bộ đầu ra đã lưu tại `{spill_path}`."
        except Exception:
            saved_note = ""

        head_len = int(self.max_output_chars * 0.6)
        tail_len = self.max_output_chars - head_len
        omitted = len(text) - self.max_output_chars
        return (
            f"{text[:head_len]}\n"
            f"... [đã rút gọn {omitted} ký tự.{saved_note}] ...\n"
            f"{text[-tail_len:]}"
        )

    async def execute_call(
        self,
        tool_call: dict[str, Any],
        *,
        remaining_seconds: float = 60.0,
    ) -> ToolExecutionResult:
        fn = tool_call.get("function", {})
        name = fn.get("name", "")
        raw_args = fn.get("arguments", "{}")

        tool = self._tools.get(name)
        if tool is None:
            available = ", ".join(sorted(self._tools.keys()))
            return ToolExecutionResult(
                content=f"ERROR: Unknown tool '{name}'. Available tools: {available}",
                is_error=True,
            )

        args, parse_err = parse_tool_arguments(raw_args)
        if parse_err is not None or args is None:
            return ToolExecutionResult(
                content=f"ERROR: {parse_err}. Please fix JSON formatting and retry.",
                is_error=True,
            )

        schema_err = validate_against_schema(args, tool.parameters)
        if schema_err is not None:
            return ToolExecutionResult(
                content=f"ERROR: Invalid arguments for '{name}': {schema_err}",
                is_error=True,
            )

        try:
            result = await tool.handler(args, max(5.0, remaining_seconds - 10.0))
        except Exception as exc:
            return ToolExecutionResult(
                content=f"ERROR: Tool '{name}' raised {type(exc).__name__}: {exc}",
                is_error=True,
            )

        if isinstance(result.content, str):
            result.content = await self._truncate_and_spill(result.content)
        return result
