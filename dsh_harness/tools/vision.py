"""Multimodal image inspection tool supporting single & batch (up to 4 images) + crop/resize (PDF 3.4)."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any

from .environment_adapter import EnvironmentAdapter
from .registry import ToolExecutionResult, ToolRegistry


def preprocess_image_bytes(
    raw_bytes: bytes,
    *,
    filename: str = "",
    crop_box: list[float] | None = None,
    max_side: int = 1280,
    jpeg_quality: int = 85,
) -> tuple[str, str, int, int, int]:
    """Crop/resize image to keep token count low (~1 token / 1,024 px per PDF 3.4)."""
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(raw_bytes))
        img_format = (img.format or "").upper()
        orig_w, orig_h = img.size

        if crop_box and len(crop_box) == 4:
            x1, y1, x2, y2 = [float(v) for v in crop_box]
            if all(0.0 <= v <= 1.0 for v in (x1, y1, x2, y2)):
                x1, x2 = x1 * orig_w, x2 * orig_w
                y1, y2 = y1 * orig_h, y2 * orig_h
            ix1 = max(0, min(int(x1), orig_w - 1))
            iy1 = max(0, min(int(y1), orig_h - 1))
            ix2 = max(ix1 + 1, min(int(x2), orig_w))
            iy2 = max(iy1 + 1, min(int(y2), orig_h))
            img = img.crop((ix1, iy1, ix2, iy2))

        w, h = img.size
        if max_side > 0 and max(w, h) > max_side:
            scale = max_side / float(max(w, h))
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img = img.resize((new_w, new_h), resample)
            w, h = img.size

        buf = io.BytesIO()
        if img_format == "PNG" or img.mode in ("RGBA", "LA", "P"):
            mime = "image/png"
            img.save(buf, format="PNG", optimize=True)
        else:
            mime = "image/jpeg"
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)

        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        est_tokens = max(1, int((w * h) / 1024))
        return encoded, mime, w, h, est_tokens

    except ImportError:
        mime = _detect_mime(raw_bytes, filename)
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        return encoded, mime, 0, 0, 2000


def _detect_mime(raw_bytes: bytes, filename: str = "") -> str:
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    ext = Path(filename).suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    return "image/png"


def register_vision_tools(
    registry: ToolRegistry,
    env: EnvironmentAdapter,
    *,
    default_max_side: int = 1280,
    jpeg_quality: int = 85,
) -> None:
    async def handle_inspect_image(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        raw_paths = args.get("paths")
        single_path = args.get("path")
        target_paths: list[str] = []
        if isinstance(raw_paths, list) and raw_paths:
            target_paths = [str(p) for p in raw_paths[:4]]
        elif single_path:
            target_paths = [str(single_path)]

        if not target_paths:
            return ToolExecutionResult(
                content="ERROR: Provide either `path` or non-empty `paths` (up to 4 images).",
                is_error=True,
            )

        question = str(args.get("question") or "Đọc kỹ toàn bộ chữ, số, bảng biểu trong ảnh này.")
        crop_box = args.get("crop_box") if len(target_paths) == 1 else None
        # Smaller max_side when batching multiple images to keep total tokens compact
        effective_max_side = int(
            args.get("max_side") or (1024 if len(target_paths) > 1 else default_max_side)
        )

        parts: list[dict[str, Any]] = []
        errors: list[str] = []
        for p in target_paths:
            try:
                raw = await env.read_bytes(p, timeout_sec=min(30.0, max_timeout))
                b64, mime, w, h, est_tokens = preprocess_image_bytes(
                    raw,
                    filename=p,
                    crop_box=crop_box,
                    max_side=effective_max_side,
                    jpeg_quality=jpeg_quality,
                )
                dim_note = f"{w}x{h}px (~{est_tokens} tokens)" if w and h else "unknown size"
                parts.append({"type": "text", "text": f"--- Ảnh `{p}` ({mime}, {dim_note}) ---"})
                parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
            except Exception as exc:
                errors.append(f"{p}: {exc}")

        if not parts:
            return ToolExecutionResult(content="ERROR: " + "; ".join(errors), is_error=True)

        summary_tail = f"Yêu cầu: {question}"
        if errors:
            summary_tail += "\nLỗi đọc một số ảnh: " + "; ".join(errors)
        parts.append({"type": "text", "text": summary_tail})
        return ToolExecutionResult(content=parts, is_error=False)

    registry.register(
        name="inspect_image",
        description=(
            "Đọc 1 ảnh (`path`) hoặc tối đa 4 ảnh cùng lúc (`paths`) trong container để tiết kiệm RPM "
            "(hóa đơn, phiếu thu viết tay, bảng thẩm quyền, lịch). Hỗ trợ `crop_box=[x1,y1,x2,y2]` khi đọc 1 ảnh."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn 1 tệp ảnh trong container."},
                "paths": {
                    "type": "array",
                    "description": "Danh sách tối đa 4 đường dẫn ảnh đọc cùng lúc để tiết kiệm RPM.",
                    "items": {"type": "string"},
                },
                "question": {"type": "string", "description": "Thông tin cần trích xuất từ ảnh."},
                "crop_box": {
                    "type": "array",
                    "description": "Cắt vùng [x1, y1, x2, y2] (pixel hoặc 0..1) khi đọc 1 ảnh.",
                    "items": {"type": "number"},
                },
                "max_side": {"type": "integer", "description": "Cạnh tối đa sau khi thu nhỏ (mặc định 1280)."},
            },
            "required": [],
        },
        handler=handle_inspect_image,
    )
