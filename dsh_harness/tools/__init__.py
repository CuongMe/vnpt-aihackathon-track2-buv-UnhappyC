"""Async toolset for VNPT Track 2 (dsh tools + PDF + Office + Vision + GUI Desktop)."""

from .environment_adapter import CommandResult, EnvironmentAdapter
from .files import register_file_tools
from .gui import register_gui_tools
from .office import register_office_tools
from .pdf import register_pdf_tools
from .registry import ToolExecutionResult, ToolRegistry, parse_tool_arguments
from .shell import register_shell_tools
from .vision import register_vision_tools

__all__ = [
    "CommandResult",
    "EnvironmentAdapter",
    "ToolExecutionResult",
    "ToolRegistry",
    "parse_tool_arguments",
    "register_shell_tools",
    "register_file_tools",
    "register_office_tools",
    "register_pdf_tools",
    "register_vision_tools",
    "register_gui_tools",
]
