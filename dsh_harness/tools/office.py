"""Office document inspection tools (Excel `.xlsx` and Word `.docx`) for Track 2 domains d2/d3/d5."""

from __future__ import annotations

import shlex
from typing import Any

from .environment_adapter import EnvironmentAdapter
from .registry import ToolExecutionResult, ToolRegistry

_INSPECT_EXCEL_SCRIPT = r"""
import json, sys, warnings
import openpyxl

path = sys.argv[1]
sheet_req = sys.argv[2]
max_rows = int(sys.argv[3])

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    wb_val = openpyxl.load_workbook(path, data_only=True)
    wb_fml = openpyxl.load_workbook(path, data_only=False)

sheets = [sheet_req] if sheet_req and sheet_req in wb_val.sheetnames else wb_val.sheetnames
out = [f"Workbook: {path} | Sheets: {wb_val.sheetnames}"]

for name in sheets:
    ws_v = wb_val[name]
    ws_f = wb_fml[name]
    out.append(f"\n=== Sheet: {name} (rows={ws_v.max_row}, cols={ws_v.max_column}) ===")
    limit_r = min(ws_v.max_row or 0, max_rows)
    for r in range(1, limit_r + 1):
        cells = []
        has_any = False
        for c in range(1, (ws_v.max_column or 0) + 1):
            col_letter = openpyxl.utils.get_column_letter(c)
            v = ws_v.cell(r, c).value
            f = ws_f.cell(r, c).value
            if v is not None or f is not None:
                has_any = True
                if isinstance(f, str) and f.startswith("="):
                    cells.append(f"{col_letter}{r}={v!r} [formula:{f}]")
                else:
                    cells.append(f"{col_letter}{r}={v!r}")
        if has_any:
            out.append(f"Row {r}: " + " | ".join(cells))
    if (ws_v.max_row or 0) > limit_r:
        out.append(f"... ({ws_v.max_row - limit_r} more rows omitted)")

print("\n".join(out))
"""

_READ_DOCX_SCRIPT = r"""
import sys, xml.etree.ElementTree as ET, zipfile

path = sys.argv[1]
try:
    import docx
    doc = docx.Document(path)
    lines = [p.text for p in doc.paragraphs if p.text.strip()]
    for t_idx, tbl in enumerate(doc.tables, 1):
        lines.append(f"\n--- Table {t_idx} ---")
        for row in tbl.rows:
            lines.append(" | ".join(c.text.strip().replace("\n", " ") for c in row.cells))
    print("\n".join(lines))
except Exception:
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    lines = []
    for p in root.findall(".//w:p", ns):
        txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
        if txt:
            lines.append(txt)
    print("\n".join(lines))
"""


def register_office_tools(registry: ToolRegistry, env: EnvironmentAdapter) -> None:
    """Register `inspect_excel` and `read_docx`."""

    async def handle_inspect_excel(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        path = str(args["path"])
        sheet = str(args.get("sheet") or "")
        max_rows = max(1, min(int(args.get("max_rows") or 80), 300))
        cmd = (
            f"python3 -c {shlex.quote(_INSPECT_EXCEL_SCRIPT)} "
            f"{shlex.quote(path)} {shlex.quote(sheet)} {max_rows}"
        )
        res = await env.exec_shell(cmd, timeout_sec=min(30.0, max_timeout))
        if res.exit_code != 0:
            return ToolExecutionResult(content=f"ERROR: {res.combined_output()}", is_error=True)
        return ToolExecutionResult(content=res.stdout, is_error=False)

    async def handle_read_docx(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        path = str(args["path"])
        cmd = f"python3 -c {shlex.quote(_READ_DOCX_SCRIPT)} {shlex.quote(path)}"
        res = await env.exec_shell(cmd, timeout_sec=min(30.0, max_timeout))
        if res.exit_code != 0:
            return ToolExecutionResult(content=f"ERROR: {res.combined_output()}", is_error=True)
        return ToolExecutionResult(content=res.stdout, is_error=False)

    registry.register(
        name="inspect_excel",
        description=(
            "Đọc cấu trúc bảng tính `.xlsx` (tên sheet, tọa độ ô, giá trị và công thức). "
            "Hữu ích để xem nhanh dữ liệu đầu vào trước khi ghi kết quả bằng openpyxl."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tệp .xlsx trong container."},
                "sheet": {"type": "string", "description": "Tên sheet cụ thể (bỏ trống để đọc tất cả)."},
                "max_rows": {"type": "integer", "description": "Số dòng tối đa mỗi sheet (mặc định 80)."},
            },
            "required": ["path"],
        },
        handler=handle_inspect_excel,
    )

    registry.register(
        name="read_docx",
        description="Trích xuất toàn bộ đoạn văn và bảng biểu từ tệp Word `.docx` trong container.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tệp .docx trong container."},
            },
            "required": ["path"],
        },
        handler=handle_read_docx,
    )
