"""Unified GUI Desktop tools covering BOTH `http://gui.local:8000` (33 tasks) and X11 `DISPLAY=:99` (12 tasks).

Key optimizations:
- Batch multiple GUI actions + capture fresh screenshot in ONE LLM turn (slashes 20 RPM consumption).
- Vietnamese Unicode clipboard paste (`xclip`/`xsel` + Ctrl+V) on X11 so diacritics are never dropped.
- Pass-through JSON to `POST http://gui.local:8000/v1/action` with full HTTP error detail for instant self-correction.
"""

from __future__ import annotations

import base64
import json
import shlex
from typing import Any

from .environment_adapter import EnvironmentAdapter
from .registry import ToolExecutionResult, ToolRegistry
from .vision import preprocess_image_bytes

_GUI_LOCAL_ACTION_SCRIPT = r"""
import json, sys, time, urllib.request, urllib.error

actions = json.loads(sys.argv[1])
wait_after = float(sys.argv[2])
token = open("/app/.gui_token", "r", encoding="utf-8").read().strip()
headers = {
    "Authorization": f"Bearer {token}",
    "Content-Type": "application/json",
}

results = []
for idx, act in enumerate(actions):
    data = json.dumps(act, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request("http://gui.local:8000/v1/action", data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            results.append({"index": idx, "status": resp.status, "body": body[:300]})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        results.append({"index": idx, "status": exc.code, "error": body[:500]})
        break
    if idx + 1 < len(actions):
        time.sleep(0.25)

if wait_after > 0:
    time.sleep(min(wait_after, 10.0))

print(json.dumps(results, ensure_ascii=False))
"""

_GUI_LOCAL_SCREENSHOT_SCRIPT = r"""
import base64, sys, urllib.request

token = open("/app/.gui_token", "r", encoding="utf-8").read().strip()
req = urllib.request.Request(
    "http://gui.local:8000/v1/screenshot",
    headers={"Authorization": f"Bearer {token}"},
)
with urllib.request.urlopen(req, timeout=20) as resp:
    sys.stdout.write(base64.b64encode(resp.read()).decode("ascii"))
"""

_X11_ACTION_SCRIPT = r"""
import json, os, shutil, subprocess, sys, time

actions = json.loads(sys.argv[1])
wait_after = float(sys.argv[2])
env = {**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":99")}

def run_xdo(args):
    subprocess.run(["xdotool", *args], env=env, check=True, timeout=15)

def type_text_unicode(text, delay):
    is_ascii = all(ord(ch) < 128 for ch in text)
    if not is_ascii:
        # Prefer clipboard paste for Vietnamese UTF-8 characters so diacritics are preserved
        if shutil.which("xclip"):
            subprocess.run(
                ["xclip", "-selection", "clipboard"],
                input=text.encode("utf-8"),
                env=env,
                check=True,
                timeout=10,
            )
            run_xdo(["key", "--clearmodifiers", "ctrl+v"])
            return
        if shutil.which("xsel"):
            subprocess.run(
                ["xsel", "--clipboard", "--input"],
                input=text.encode("utf-8"),
                env=env,
                check=True,
                timeout=10,
            )
            run_xdo(["key", "--clearmodifiers", "ctrl+v"])
            return
    run_xdo(["type", "--clearmodifiers", "--delay", str(delay), "--", text])

results = []
for idx, act in enumerate(actions):
    kind = str(act.get("type") or act.get("action") or "").lower()
    if kind == "click":
        x, y = str(int(act["x"])), str(int(act["y"]))
        btn = str(act.get("button", 1))
        run_xdo(["mousemove", "--sync", x, y, "click", btn])
    elif kind == "double_click":
        x, y = str(int(act["x"])), str(int(act["y"]))
        run_xdo(["mousemove", "--sync", x, y, "click", "--repeat", "2", "--delay", "80", "1"])
    elif kind == "drag":
        x1, y1 = str(int(act["x"])), str(int(act["y"]))
        x2, y2 = str(int(act["to_x"])), str(int(act["to_y"]))
        run_xdo(["mousemove", "--sync", x1, y1, "mousedown", "1", "mousemove", "--sync", x2, y2, "mouseup", "1"])
    elif kind == "type":
        text = str(act.get("text", ""))
        delay = int(act.get("delay", 20))
        type_text_unicode(text, delay)
    elif kind == "key":
        key = str(act.get("key", ""))
        run_xdo(["key", "--clearmodifiers", key])
    elif kind == "scroll":
        clicks = int(act.get("clicks", act.get("delta", 3)))
        btn = "5" if clicks < 0 or str(act.get("direction", "")).lower() == "down" else "4"
        if "x" in act and "y" in act:
            run_xdo(["mousemove", "--sync", str(int(act["x"])), str(int(act["y"]))])
        run_xdo(["click", "--repeat", str(max(1, abs(clicks))), btn])
    elif kind == "wait":
        time.sleep(max(0.05, min(float(act.get("seconds", 1.0)), 10.0)))
    else:
        results.append({"index": idx, "error": f"Unknown X11 action: {kind}"})
        continue
    results.append({"index": idx, "ok": True, "kind": kind})
    if idx + 1 < len(actions):
        time.sleep(0.2)

if wait_after > 0:
    time.sleep(min(wait_after, 10.0))

print(json.dumps(results, ensure_ascii=False))
"""


def register_gui_tools(
    registry: ToolRegistry,
    env: EnvironmentAdapter,
    *,
    default_max_side: int = 1280,
    jpeg_quality: int = 85,
) -> None:
    async def _detect_source(requested: str) -> str:
        if requested in ("gui_local", "x11"):
            return requested
        chk = await env.exec_shell("test -f /app/.gui_token && echo gui_local || echo x11", timeout_sec=10.0)
        return "gui_local" if "gui_local" in chk.stdout else "x11"

    async def _capture_png_bytes(source: str, max_timeout: float) -> bytes:
        if source == "gui_local":
            cmd = f"python3 -c {shlex.quote(_GUI_LOCAL_SCREENSHOT_SCRIPT)}"
            res = await env.exec_shell(cmd, timeout_sec=min(30.0, max_timeout))
            if res.exit_code != 0 or not res.stdout.strip():
                raise RuntimeError(f"gui.local screenshot failed: {res.stderr or res.stdout}")
            return base64.b64decode(res.stdout.strip())

        cmd = (
            "DISPLAY=${DISPLAY:-:99} import -window root /tmp/_harness_screen.png "
            "&& python3 -c 'import base64,sys; sys.stdout.write(base64.b64encode(open(\"/tmp/_harness_screen.png\",\"rb\").read()).decode())'"
        )
        res = await env.exec_shell(cmd, timeout_sec=min(30.0, max_timeout))
        if res.exit_code != 0 or not res.stdout.strip():
            raise RuntimeError(f"X11 screenshot failed: {res.stderr or res.stdout}")
        return base64.b64decode(res.stdout.strip())

    async def handle_desktop_screenshot(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        source = await _detect_source(str(args.get("source") or "auto"))
        crop_box = args.get("crop_box")
        max_side = int(args.get("max_side") or default_max_side)
        note = str(args.get("note") or "")

        try:
            raw = await _capture_png_bytes(source, max_timeout)
        except Exception as exc:
            return ToolExecutionResult(content=f"ERROR: {exc}", is_error=True)

        b64, mime, w, h, est_tokens = preprocess_image_bytes(
            raw,
            filename="screen.png",
            crop_box=crop_box,
            max_side=max_side,
            jpeg_quality=jpeg_quality,
        )
        res_info = "1280x720" if source == "gui_local" else "1280x800"
        return ToolExecutionResult(
            content=[
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                {
                    "type": "text",
                    "text": (
                        f"Ảnh màn hình ({source}, gốc {res_info}, đã gửi {w}x{h}px ~{est_tokens} tokens)."
                        + (f" {note}" if note else "")
                    ),
                },
            ],
            is_error=False,
        )

    async def handle_desktop_action(args: dict[str, Any], max_timeout: float) -> ToolExecutionResult:
        source = await _detect_source(str(args.get("source") or "auto"))
        actions = args["actions"]
        if not isinstance(actions, list) or not actions:
            return ToolExecutionResult(content="ERROR: `actions` must be a non-empty list.", is_error=True)

        wait_after = float(args.get("wait_after_sec", 0.7))
        take_shot = bool(args.get("take_screenshot", True))
        crop_box = args.get("crop_box")
        max_side = int(args.get("max_side") or default_max_side)

        script = _GUI_LOCAL_ACTION_SCRIPT if source == "gui_local" else _X11_ACTION_SCRIPT
        cmd = (
            f"python3 -c {shlex.quote(script)} "
            f"{shlex.quote(json.dumps(actions, ensure_ascii=False))} {wait_after}"
        )
        res = await env.exec_shell(cmd, timeout_sec=min(45.0, max_timeout))
        if res.exit_code != 0:
            return ToolExecutionResult(content=f"ERROR: GUI action failed: {res.combined_output()}", is_error=True)

        action_had_error = '"error"' in res.stdout
        summary = f"Executed {len(actions)} {source} action(s): {res.stdout.strip()}"
        if not take_shot:
            return ToolExecutionResult(content=summary, is_error=action_had_error)

        try:
            raw = await _capture_png_bytes(source, max_timeout)
            b64, mime, w, h, est_tokens = preprocess_image_bytes(
                raw,
                filename="screen.png",
                crop_box=crop_box,
                max_side=max_side,
                jpeg_quality=jpeg_quality,
            )
            return ToolExecutionResult(
                content=[
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                    {"type": "text", "text": f"{summary}\nẢnh màn hình sau thao tác ({w}x{h}px, ~{est_tokens} tokens)."},
                ],
                is_error=action_had_error,
            )
        except Exception as exc:
            return ToolExecutionResult(content=f"{summary}\n[Screenshot failed: {exc}]", is_error=action_had_error)

    registry.register(
        name="desktop_screenshot",
        description=(
            "Chụp màn hình desktop ảo (`gui.local:8000` 1280x720 hoặc X11 `DISPLAY=:99` 1280x800). "
            "Hỗ trợ crop_box=[x1,y1,x2,y2] để đọc rõ chữ nhỏ."
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "'auto' (mặc định), 'gui_local', hoặc 'x11'."},
                "crop_box": {
                    "type": "array",
                    "description": "Cắt vùng [x1, y1, x2, y2] (pixel hoặc 0..1).",
                    "items": {"type": "number"},
                },
                "max_side": {"type": "integer", "description": "Cạnh tối đa sau khi thu nhỏ (mặc định 1280)."},
            },
            "required": [],
        },
        handler=handle_desktop_screenshot,
    )

    registry.register(
        name="desktop_action",
        description=(
            "Thực thi 1 hoặc chuỗi thao tác GUI (`click`, `double_click`, `drag`, `type`, `key`, `scroll`, `wait`) "
            "trên `gui.local:8000` hoặc X11 `DISPLAY=:99` (hỗ trợ gõ tiếng Việt có dấu qua clipboard), "
            "và tự chụp lại màn hình sau thao tác để tiết kiệm RPM."
        ),
        parameters={
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "description": "Danh sách object thao tác theo thứ tự.",
                    "items": {"type": "object"},
                },
                "source": {"type": "string", "description": "'auto' (mặc định), 'gui_local', hoặc 'x11'."},
                "wait_after_sec": {"type": "number", "description": "Chờ sau thao tác trước khi chụp (mặc định 0.7s)."},
                "take_screenshot": {"type": "boolean", "description": "Tự chụp lại màn hình sau thao tác (mặc định true)."},
                "crop_box": {
                    "type": "array",
                    "description": "Tùy chọn cắt vùng ảnh màn hình trả về.",
                    "items": {"type": "number"},
                },
            },
            "required": ["actions"],
        },
        handler=handle_desktop_action,
    )
