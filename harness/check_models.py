"""Kiểm cả ba model của BTC bằng đúng cách harness gọi. Chạy ở gốc kit, không cần Docker:

    python -m harness.check_models

Mỗi model hai request: (1) bật suy luận và gọi công cụ, (2) nhận kết quả công cụ kèm ảnh. Tổng sáu request.
"""
import asyncio
import base64
import json
import struct
import sys
import time
import zlib
from pathlib import Path

from .config import Config
from .llm import LLM, message_of

WANT = ("v-swift", "v-flash", "v-pro")
TOOL = [{"type": "function", "function": {"name": "run_shell", "description": "Chạy một lệnh shell.", "parameters": {
    "type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}]


def red_png(n=64):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = (b"\0" + b"\xff\0\0" * n) * n
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0))
                            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")).decode()


async def check(llm, short):
    # chỉ để lại model đang kiểm, để không âm thầm đổi sang model khác
    llm.dead = {s for s in llm.models if s != short}
    msgs = [{"role": "system", "content": "Dùng công cụ để làm việc. Trả lời ngắn gọn."},
            {"role": "user", "content": "Dùng run_shell để liệt kê tệp trong /app."}]
    r, _ = await llm.chat(msgs, model=short, est=500, tools=TOOL, force_tool=True)
    calls = r.choices[0].message.tool_calls or []
    if not calls or "command" not in json.loads(calls[0].function.arguments):
        return False, "không gọi công cụ đúng định dạng"
    think = "có suy luận" if getattr(r.choices[0].message, "reasoning_content", None) else "không thấy phần suy luận"
    msgs.append({"role": "assistant", "content": r.choices[0].message.content or "", "tool_calls": [
        {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}} for c in calls]})
    msgs += [{"role": "tool", "tool_call_id": c.id, "content": [
        {"type": "text", "text": "Trong /app có một ảnh:"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + red_png()}}]} for c in calls]
    msgs.append({"role": "user", "content": "Ảnh đó màu gì? Trả lời một từ, không gọi công cụ."})
    r, _ = await llm.chat(msgs, model=short, est=800, tools=TOOL)
    text = (r.choices[0].message.content or "").strip()
    ok = "đỏ" in text.lower() or "red" in text.lower()
    return ok, "gọi công cụ được, %s, %s" % (think, "đọc ảnh đúng" if ok else "đọc ảnh sai: %r" % text[:80])


async def main():
    env = {}
    for line in Path(".env.team").read_text(encoding="utf-8").splitlines():
        k, eq, v = line.partition("=")
        if eq and not k.strip().startswith("#"):
            env[k.strip()] = v.strip().strip("'\"")
    names = [n.strip() for n in env["VNPTAI_MODELS"].split(",") if n.strip()]
    bad = 0
    for short in WANT:
        t = time.monotonic()
        llm = LLM(env["VNPTAI_BASE_URL"].rstrip("/"), env["VNPTAI_API_KEY"], names, Config(), t + 240)
        try:
            ok, note = await check(llm, short) if short in llm.models else (False, "thiếu trong VNPTAI_MODELS")
        except Exception as e:
            ok, note = False, "%s: %s" % (type(e).__name__, message_of(e)[:300])
        await llm.client.close()
        bad += not ok
        print("%-4s %-8s %4.0fs  %s" % ("OK" if ok else "LỖI", short, time.monotonic() - t, note), flush=True)
    return bad


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)
