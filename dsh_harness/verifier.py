"""Programmatic pre-finish output verifier (zero LLM cost when valid; catches missing/corrupt files)."""

from __future__ import annotations

import json
import re
import shlex
from typing import Any

from .tools.environment_adapter import EnvironmentAdapter

# Match explicit `/app/output/<file>` paths mentioned in instruction.md
_OUTPUT_FILE_RE = re.compile(r"/app/output/[A-Za-z0-9._/\-]+\.(?:json|csv|xlsx|txt|md)", re.IGNORECASE)

_VERIFY_SCRIPT = r"""
import csv, json, os, sys

paths = json.loads(sys.argv[1])
issues = []

for path in paths:
    if not os.path.isfile(path):
        issues.append(f"Thiếu tệp đầu ra bắt buộc: {path}")
        continue
    size = os.path.getsize(path)
    if size == 0:
        issues.append(f"Tệp đầu ra rỗng (0 bytes): {path}")
        continue

    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        try:
            with open(path, "r", encoding="utf-8") as f:
                json.load(f)
        except Exception as exc:
            issues.append(f"Tệp JSON không hợp lệ ({path}): {exc}")
    elif ext == ".csv":
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            if not rows or not any(cell.strip() for cell in rows[0]):
                issues.append(f"Tệp CSV thiếu dòng tiêu đề ({path}).")
        except Exception as exc:
            issues.append(f"Tệp CSV không hợp lệ ({path}): {exc}")
    elif ext == ".xlsx":
        try:
            import openpyxl
            wb = openpyxl.load_workbook(path, read_only=True)
            if not wb.sheetnames:
                issues.append(f"Tệp Excel không có sheet nào ({path}).")
            wb.close()
        except ImportError:
            pass
        except Exception as exc:
            issues.append(f"Tệp Excel bị hỏng ({path}): {exc}")

print(json.dumps({"issues": issues}, ensure_ascii=False))
"""


def extract_expected_output_files(instruction: str) -> list[str]:
    """Extract distinct concrete `/app/output/...` file paths referenced in the task instruction.

    Ignores instructions that explicitly state NOT to write to `/app/output/` (e.g. X11 GUI tasks).
    """
    lower = instruction.lower()
    if "không cần ghi file nào vào `/app/output/`" in lower or "không cần ghi gì ở đó" in lower:
        return []

    found: list[str] = []
    for match in _OUTPUT_FILE_RE.findall(instruction):
        cleaned = match.rstrip(".,;:)")
        if "<" in cleaned or ">" in cleaned or "..." in cleaned:
            continue
        if cleaned not in found:
            found.append(cleaned)
    return found


class OutputVerifier:
    """Runs deterministic container-side validation before letting the agent finish."""

    def __init__(self, env: EnvironmentAdapter) -> None:
        self.env = env

    async def verify(self, instruction: str, *, timeout_sec: float = 20.0) -> list[str]:
        expected = extract_expected_output_files(instruction)
        if not expected:
            return []

        cmd = f"python3 -c {shlex.quote(_VERIFY_SCRIPT)} {shlex.quote(json.dumps(expected))}"
        res = await self.env.exec_shell(cmd, timeout_sec=timeout_sec)
        if res.exit_code != 0 or not res.stdout.strip():
            return []
        try:
            data = json.loads(res.stdout.strip())
            issues = data.get("issues", [])
            return [str(x) for x in issues] if isinstance(issues, list) else []
        except Exception:
            return []
