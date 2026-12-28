"""PDF reading tool covering 76% of VNPT Track 2 public tasks (text extraction + scanned fallback)."""

from __future__ import annotations

import shlex
from typing import Any

from .environment_adapter import EnvironmentAdapter
from .registry import ToolExecutionResult, ToolRegistry

_PDF_EXTRACT_SCRIPT = r"""
import os, subprocess, sys

pdf_path = sys.argv[1]
if not os.path.isfile(pdf_path):
    print(f"ERROR: File not found: {pdf_path}", file=sys.stderr)
    sys.exit(1)

text = ""

# 1. Try pdftotext -layout (fastest and preserves tables)
try:
    p = subprocess.run(["pdftotext", "-layout", pdf_path, "-"], capture_output=True, text=True, timeout=20)
    if p.returncode == 0 and p.stdout.strip():
        text = p.stdout
except Exception:
    pass

# 2. Fallback to PyMuPDF (fitz) / pypdf / pdfplumber
if not text.strip():
    for mod in ("fitz", "pypdf", "pdfplumber"):
        try:
            if mod == "fitz":
                import fitz
                doc = fitz.open(pdf_path)
                text = "\n\n".join(f"--- Page {i+1} ---\n{page.get_text('text')}" for i, page in enumerate(doc))
            elif mod == "pypdf":
                from pypdf import PdfReader
                reader = PdfReader(pdf_path)
                text = "\n\n".join(f"--- Page {i+1} ---\n{page.extract_text() or ''}" for i, page in enumerate(reader.pages))
            elif mod == "pdfplumber":
                import pdfplumber
                with pdfplumber.open(pdf_path) as pdf:
                    text = "\n\n".join(f"--- Page {i+1} ---\n{p.extract_text() or ''}" for i, p in enumerate(pdf.pages))
            if text.strip():
                break
        except Exception:
            continue

if text.strip():
    print(text)
else:
    # Scanned PDF: render pages to /tmp/pdf_pages so agent can call inspect_image
    out_dir = "/tmp/pdf_pages"
    os.makedirs(out_dir, exist_ok=True)
    prefix = os.path.join(out_dir, os.path.splitext(os.path.basename(pdf_path))[0])
    try:
        subprocess.run(["pdftoppm", "-png", "-r", "150", pdf_path, prefix], check=True, timeout=30)
        imgs = sorted(
            os.path.join(out_dir, f)
            for f in os.listdir(out_dir)
            if f.startswith(os.path.basename(prefix)) and f.endswith(".png")
        )
        print("SCANNED_PDF_RENDERED_IMAGES:\n" + "\n".join(imgs))
    except Exception as exc:
        print(f"ERROR: PDF has no extractable text and pdftoppm failed: {exc}", file=sys.stderr)
        sys.exit(2)
"""


def register_pdf_tools(registry: ToolRegistry, env: EnvironmentAdapter) -> None:
    async def handle_read_pdf(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        path = str(args["path"])
        cmd = f"python3 -c {shlex.quote(_PDF_EXTRACT_SCRIPT)} {shlex.quote(path)}"
        res = await env.exec_shell(cmd, timeout_sec=min(40.0, max_timeout))
        if res.exit_code != 0:
            return ToolExecutionResult(content=f"ERROR: {res.combined_output()}", is_error=True)
        return ToolExecutionResult(content=res.stdout, is_error=False)

    registry.register(
        name="read_pdf",
        description=(
            "Trích xuất toàn bộ văn bản (giữ bố cục bảng) từ tệp PDF trong container (quy chế, phụ lục, phiếu thay đổi). "
            "Nếu PDF dạng ảnh scan, tự xuất sang ảnh PNG trong `/tmp/pdf_pages/` để đọc bằng `inspect_image`."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tệp PDF trong container."},
            },
            "required": ["path"],
        },
        handler=handle_read_pdf,
    )
