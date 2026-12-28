"""Gateway giả lập cho test offline: phát lệnh theo kịch bản, KHÔNG phải model. Chạy: python mock_gateway.py <cổng>"""
import http.server
import json
import re
import sys

NAMES = ("v-swift", "v-flash", "v-pro")
COUNT = [0]


def call(name, **args):
    return {"content": None, "tool_calls": [{"id": "call_%d" % COUNT[0], "type": "function",
                                             "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def decide(req):
    msgs = req["messages"]
    if msgs[0]["content"].startswith("Chép lại"):
        names = [p["text"] for p in msgs[1]["content"] if p["type"] == "text"]
        return {"content": "\n".join("##### %s\nnội dung" % n for n in names)}
    if msgs[0]["content"].startswith("Bạn lập kế hoạch"):
        return {"content": "1. đọc tài liệu 2. ghi kết quả"}
    if msgs[0]["content"].startswith("Tóm tắt"):
        return {"content": "tóm tắt"}
    task, step = msgs[1]["content"], sum(m["role"] == "assistant" for m in msgs)
    tools = {t["function"]["name"] for t in req.get("tools", [])}
    plan = [call("read_docs", paths=["/app/files"])]
    if "web" in tools:
        url = re.search(r"https?://[\w.\-]+\.local:\d+[\w/\-]*", task).group(0)
        plan.append(call("web", requests=[{"url": url}]))
    if "screen" in tools:
        plan += [call("screen"), call("screen", actions=[
            {"action": "wait", "seconds": 1}, {"action": "click", "x": 640, "y": 400}, {"action": "scroll", "x": 640, "y": 400, "amount": 1},
            {"action": "key", "key": "Escape"}]), call("screen", crop=[0, 0, 0.5, 0.5])]
    outs = sorted(set(re.findall(r"/app/output/[\w.\-]+\.(?:json|csv|txt)", task)))
    plan.append(call("python", code="for p in %r:\n    open(p, 'w').write('{}' if p.endswith('json') else 'x')\nprint('ok')" % outs))
    return plan[step] if step < len(plan) else call("finish", summary="xong")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.out({"object": "list", "data": [{"id": "gia-lap/" + n, "object": "model"} for n in NAMES]})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        COUNT[0] += 1
        msg = decide(req)
        self.out({"id": "chatcmpl-gia-lap-%d" % COUNT[0], "object": "chat.completion", "created": 1, "model": req["model"],
                  "choices": [{"index": 0, "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop",
                               "message": {"role": "assistant", **msg}}],
                  "usage": {"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550}})


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
