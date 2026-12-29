"""Gateway giả chạy tại chỗ, nói cùng định dạng với gateway của BTC. Không gọi model thật, không tốn token."""
import json, re, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness import prompts

MODELS = [f"vnptai-hackathon-2026/v-{kind}" for kind in ("flash", "swift", "pro")]


class FakeGateway:
    """`script` là danh sách câu trả lời dùng lần lượt cho vòng chính; mỗi mục là dict hoặc hàm nhận body trả dict.

    Khóa của một câu trả lời: calls [(tên, tham số)], text, reasoning, finish, usage, delay; hoặc status và error để giả lỗi.
    Yêu cầu có response_format đi vào `reader` (lớp đọc trang), không tính vào script.
    Yêu cầu lập phiếu nhắc đi vào `planner` và nằm ở `plans`, không tính vào script lẫn requests.
    """
    def __init__(self, script=(), reader=None, planner=None):
        self.script, self.reader, self.planner, self.requests, self.plans, self.lock = list(script), reader, planner or {"text": "- phiếu giả"}, [], [], threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with outer.lock:
                    is_plan = body["messages"][0]["content"] == prompts.PLANNER
                    (outer.plans if is_plan else outer.requests).append(body)
                    n = len(outer.requests) + 1_000 * len(outer.plans)
                    is_read = "response_format" in body and outer.reader
                    item = outer.planner if is_plan else outer.reader if is_read else outer.script.pop(0) if outer.script else {"calls": [("finish", {"note": "", "summary": "hết kịch bản"})]}
                spec = item(body) if callable(item) else item
                time.sleep(spec.get("delay", 0))
                status, data = spec.get("status", 200), {"error": spec.get("error", {"code": "http_500", "message": "internal"})}
                if status == 200:
                    calls = [{"id": f"c{n}_{i}", "type": "function", "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)}} for i, (name, args) in enumerate(spec.get("calls", []))]
                    message = {"role": "assistant", "content": spec.get("text", ""), "reasoning_content": spec.get("reasoning"), **({"tool_calls": calls} if calls else {})}
                    prompt, completion = spec.get("usage", (len(re.sub(r"base64,[^\"]+", "x" * 3000, json.dumps(body, ensure_ascii=False))) // 3, 50))  # mỗi ảnh khoảng 1.000 token
                    data = {"id": f"resp-{n}", "object": "chat.completion", "created": 0, "model": body["model"], "choices": [{"index": 0, "message": message, "finish_reason": spec.get("finish", "tool_calls" if calls else "stop")}], "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}}
                raw = json.dumps(data).encode()
                try:
                    self.send_response(status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
                except OSError: pass  # phía gọi đã hết kiên nhẫn và ngắt kết nối

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def __enter__(self): threading.Thread(target=self.server.serve_forever, daemon=True).start(); return self
    def __exit__(self, *exc): self.server.shutdown(); self.server.server_close()
