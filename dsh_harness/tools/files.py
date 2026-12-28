"""Filesystem & precise edit tools with read-only input-directory protection (grader gate guard)."""

from __future__ import annotations

import posixpath
import shlex
from typing import Any

from .environment_adapter import EnvironmentAdapter
from .registry import ToolExecutionResult, ToolRegistry

# Directories strictly checked by grader `inputs_intact()` / `File quy ước còn nguyên` gates
_PROTECTED_INPUT_PREFIXES = (
    "/app/files/",
    "/app/du_lieu_cu/",
    "/app/backup/",
)


def _is_protected_input_path(path: str) -> bool:
    norm = posixpath.normpath(path)
    if norm in ("/app/files", "/app/du_lieu_cu", "/app/backup"):
        return True
    return any(norm.startswith(prefix) for prefix in _PROTECTED_INPUT_PREFIXES)


def register_file_tools(
    registry: ToolRegistry,
    env: EnvironmentAdapter,
    *,
    protect_input_dirs: bool = True,
) -> None:
    async def handle_read_file(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        path = str(args["path"])
        start_line = max(1, int(args.get("start_line") or 1))
        end_line = int(args.get("end_line") or (start_line + 199))
        if end_line < start_line:
            return ToolExecutionResult(content="ERROR: end_line must be >= start_line.", is_error=True)
        try:
            raw = await env.read_bytes(path, timeout_sec=min(30.0, max_timeout))
        except Exception as exc:
            return ToolExecutionResult(content=f"ERROR: {exc}", is_error=True)

        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        slice_lines = lines[start_line - 1 : end_line]
        numbered = [f"{i}: {line}" for i, line in enumerate(slice_lines, start=start_line)]
        header = f"File: {path} (lines {start_line}-{min(end_line, total)} of {total})"
        return ToolExecutionResult(content=header + "\n" + "\n".join(numbered))

    async def handle_write_file(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        path = str(args["path"])
        content = str(args["content"])
        if protect_input_dirs and _is_protected_input_path(path):
            return ToolExecutionResult(
                content=(
                    f"ERROR: Refused to modify protected input path '{path}'. "
                    "Write outputs to `/app/output/...` or temp files to `/tmp/...` to keep input files intact."
                ),
                is_error=True,
            )
        try:
            await env.write_bytes(path, content.encode("utf-8"), timeout_sec=min(30.0, max_timeout))
        except Exception as exc:
            return ToolExecutionResult(content=f"ERROR: {exc}", is_error=True)
        return ToolExecutionResult(content=f"Wrote {len(content)} chars to {path}.")

    async def handle_str_replace(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        path = str(args["path"])
        old_str = str(args["old_str"])
        new_str = str(args["new_str"])
        replace_all = bool(args.get("replace_all", False))

        if protect_input_dirs and _is_protected_input_path(path):
            return ToolExecutionResult(
                content=(
                    f"ERROR: Refused to edit protected input path '{path}'. "
                    "Copy to `/app/output/...` or `/tmp/...` instead."
                ),
                is_error=True,
            )

        if not old_str:
            return ToolExecutionResult(content="ERROR: old_str must not be empty.", is_error=True)
        try:
            raw = await env.read_bytes(path, timeout_sec=min(30.0, max_timeout))
        except Exception as exc:
            return ToolExecutionResult(content=f"ERROR: {exc}", is_error=True)

        text = raw.decode("utf-8", errors="replace")
        count = text.count(old_str)
        if count == 0:
            return ToolExecutionResult(
                content=f"ERROR: old_str not found in {path}. Read the file to verify exact text.",
                is_error=True,
            )
        if count > 1 and not replace_all:
            return ToolExecutionResult(
                content=(
                    f"ERROR: old_str matched {count} locations in {path}. "
                    "Provide more context or set replace_all=true."
                ),
                is_error=True,
            )

        updated = text.replace(old_str, new_str) if replace_all else text.replace(old_str, new_str, 1)
        try:
            await env.write_bytes(path, updated.encode("utf-8"), timeout_sec=min(30.0, max_timeout))
        except Exception as exc:
            return ToolExecutionResult(content=f"ERROR: {exc}", is_error=True)
        return ToolExecutionResult(
            content=f"Replaced {count if replace_all else 1} occurrence(s) in {path}."
        )

    async def handle_search_files(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        pattern = str(args["pattern"])
        path = str(args.get("path") or "/app")
        quoted_pat = shlex.quote(pattern)
        quoted_path = shlex.quote(path)
        cmd = (
            f"(command -v rg >/dev/null 2>&1 && rg -n --max-count 50 {quoted_pat} {quoted_path}) "
            f"|| grep -rn -m 50 -- {quoted_pat} {quoted_path}"
        )
        res = await env.exec_shell(cmd, timeout_sec=min(30.0, max_timeout))
        if res.exit_code == 1 and not res.stderr:
            return ToolExecutionResult(content=f"No matches found for '{pattern}' in {path}.")
        return ToolExecutionResult(
            content=res.combined_output(),
            is_error=(res.exit_code not in (0, 1)),
        )

    registry.register(
        name="read_file",
        description="Đọc tệp văn bản trong container theo khoảng dòng (có đánh số dòng).",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tệp."},
                "start_line": {"type": "integer", "description": "Dòng bắt đầu (từ 1)."},
                "end_line": {"type": "integer", "description": "Dòng kết thúc (mặc định +200 dòng)."},
            },
            "required": ["path"],
        },
        handler=handle_read_file,
    )

    registry.register(
        name="write_file",
        description="Tạo hoặc ghi đè tệp văn bản trong container (chỉ ghi vào `/app/output/...`, `/tmp/...` hoặc thư mục đích, KHÔNG sửa `/app/files/`).",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tệp đích."},
                "content": {"type": "string", "description": "Nội dung đầy đủ cần ghi."},
            },
            "required": ["path", "content"],
        },
        handler=handle_write_file,
    )

    registry.register(
        name="str_replace_edit",
        description="Thay thế chính xác một đoạn chuỗi trong tệp hiện có (ví dụ tệp cấu hình trong `/app/config/`).",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tệp cần sửa."},
                "old_str": {"type": "string", "description": "Chuỗi gốc cần thay."},
                "new_str": {"type": "string", "description": "Chuỗi mới."},
                "replace_all": {"type": "boolean", "description": "Thay tất cả vị trí nếu true."},
            },
            "required": ["path", "old_str", "new_str"],
        },
        handler=handle_str_replace,
    )

    registry.register(
        name="search_files",
        description="Tìm kiếm chuỗi/regex trong thư mục hoặc tệp bằng ripgrep/grep.",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Chuỗi hoặc regex cần tìm."},
                "path": {"type": "string", "description": "Thư mục hoặc tệp gốc (mặc định `/app`)."},
            },
            "required": ["pattern"],
        },
        handler=handle_search_files,
    )
