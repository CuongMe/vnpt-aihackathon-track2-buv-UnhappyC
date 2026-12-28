"""Test không cần Docker hay gateway: gateway giả lập HTTP, container giả lập chạy trên máy. Chạy: pytest tests_harness"""
import asyncio, base64, http.server, json, os, shutil, subprocess, sys, threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harbor.models.trajectories.trajectory import Trajectory as Atif
from harness import context as ctx
from harness.agent import VAgent
from harness.llm import Gate

KEY = "sk-bi-mat-123456"
MODELS = "vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro"


def call(name, _id="c1", **args):
    return {"content": None, "tool_calls": [{"id": _id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


class Gateway:
    """script: list các phần tử (status, body) | message dict | hàm(request) -> message dict"""
    def __init__(self, script):
        self.script, self.requests, outer = list(script), [], self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(req)
                item = outer.script.pop(0) if len(outer.script) > 1 else outer.script[0]
                item = item(req) if callable(item) else item
                code, body = item if isinstance(item, tuple) else (200, {
                    "id": "chatcmpl-%d" % len(outer.requests), "object": "chat.completion", "created": 1, "model": req["model"],
                    "choices": [{"index": 0, "finish_reason": item.pop("_finish", "tool_calls" if item.get("tool_calls") else "stop"),
                                 "message": {"role": "assistant", **item}}],
                    "usage": {"prompt_tokens": ctx.size(req["messages"]), "completion_tokens": 50, "total_tokens": ctx.size(req["messages"]) + 50}})
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                if code == 429: self.send_header("Retry-After", "1")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/llm/v1" % self.srv.server_port


class Env:
    def __init__(self, app, extra): self.env = {**os.environ, "BOX_APP": str(app), **extra}
    async def exec(self, command, timeout_sec=None, **kw):
        p = await asyncio.create_subprocess_shell(command, stdout=-1, stderr=-1, env=self.env, executable="/bin/bash")
        o, e = await asyncio.wait_for(p.communicate(), timeout_sec)
        return SimpleNamespace(stdout=o.decode(), stderr=e.decode(), return_code=p.returncode)
    async def upload_file(self, a, b): shutil.copy(a, b)


@pytest.fixture
def app(tmp_path):
    shutil.rmtree("/tmp/.agent", ignore_errors=True)
    shutil.rmtree("/app", ignore_errors=True)
    Path("/app/files").mkdir(parents=True); Path("/app/output").mkdir()
    Path("/app/files/a.txt").write_text("gốc")
    yield Path("/app")
    shutil.rmtree("/app", ignore_errors=True)


def play(script, tmp_path, monkeypatch, task="Ghi `/app/output/answer.json`.", env=None, **cfg):
    cfg.setdefault("plan", False)
    monkeypatch.setenv("VNPTAI_MODELS", MODELS); monkeypatch.setenv("VNPTAI_API_KEY", KEY)
    gw, logs = Gateway(script), tmp_path / "agent"
    logs.mkdir()
    a = VAgent(logs_dir=logs, model_name="openai/" + MODELS.split(",")[0], base_url=gw.url,
               model_api_key_name="VNPTAI_API_KEY", model_api_format="openai_chat_completions", **cfg)
    e, c = Env("/app", env or {}), SimpleNamespace()
    async def go():
        await a.setup(e); await a.run(task, e, c)
    err = None
    try: asyncio.run(go())
    except Exception as x: err = x
    text = (logs / "trajectory.json").read_text()
    Atif.model_validate_json(text)
    assert KEY not in text
    return gw, json.loads(text), c, err


WRITE = call("shell", command="echo '{\"a\":1}' > /app/output/answer.json")
FIN = call("finish", summary="xong")


def paired(req):
    want = []
    for m in req["messages"]:
        if m["role"] == "assistant":
            assert not want; want = [c["id"] for c in m.get("tool_calls") or []]
        elif m["role"] == "tool": want.remove(m["tool_call_id"])
    return not want


def test_happy_path(app, tmp_path, monkeypatch):
    gw, t, c, err = play([WRITE, FIN, FIN], tmp_path, monkeypatch)
    assert err is None and json.loads((app / "output/answer.json").read_text()) == {"a": 1}
    assert len(gw.requests) == 3 and all(map(paired, gw.requests))
    r = gw.requests[0]
    assert r["model"].endswith("v-swift") and r["stream"] is False and r["max_tokens"] >= 8192
    assert r["chat_template_kwargs"] == {"enable_thinking": True}
    assert [m["role"] for m in r["messages"]].count("system") == 1 and r["messages"][0]["role"] == "system"
    assert "Soát" in gw.requests[2]["messages"][-1]["content"] or "soát" in gw.requests[2]["messages"][-1]["content"]
    ids = [s["extra"]["response_id"] for s in t["steps"] if s["source"] == "agent"]
    assert ids == ["chatcmpl-1", "chatcmpl-2", "chatcmpl-3"] and c.n_output_tokens == 150


def test_gateway_errors_recover(app, tmp_path, monkeypatch):
    e = lambda c, m: {"error": {"code": c, "message": m}}
    gw, *_, err = play([(429, e("x", "limit")), (503, e("x", "down")), (500, e("internal_error", "invalid parameter top_p")),
                        WRITE, FIN, FIN], tmp_path, monkeypatch)
    assert err is None and (app / "output/answer.json").exists()
    assert "top_p" not in gw.requests[3]


def bigs(n):
    return [call("shell", command="yes 'dữ liệu %d' | head -900" % i) for i in range(n)]


def scripted(items):
    left = list(items)
    return lambda req: {"content": "TÓM TẮT"} if req["messages"][0]["content"].startswith("Tóm tắt nhật ký") else left.pop(0)


def test_overflow_recovers(app, tmp_path, monkeypatch):
    over = (400, {"error": {"code": "bad_request", "message": "maximum context length exceeded"}})
    gw, *_, err = play([scripted([*bigs(6), over, WRITE, FIN, FIN])], tmp_path, monkeypatch)
    assert err is None and (app / "output/answer.json").exists() and all(map(paired, gw.requests))
    assert ctx.size(gw.requests[-1]["messages"]) < ctx.size(gw.requests[6]["messages"]) * 0.8


def test_long_history_is_summarized(app, tmp_path, monkeypatch):
    note = call("shell", command="echo 'PC-1 da duyet' > /tmp/ghi_chu.md")
    route = scripted([note, *bigs(12), WRITE, FIN, FIN])
    gw, *_, err = play([route], tmp_path, monkeypatch, context_soft=9000)
    sums = [r for r in gw.requests if r["messages"][0]["content"].startswith("Tóm tắt nhật ký")]
    assert err is None and sums and all(r["model"].endswith("v-flash") for r in sums) and all(map(paired, gw.requests))
    assert any("TÓM TẮT" in str(m["content"]) and "PC-1 da duyet" in m["content"] for m in gw.requests[-1]["messages"])
    os.remove("/tmp/ghi_chu.md")


def test_bad_calls_and_text_only(app, tmp_path, monkeypatch):
    broken = {"content": None, "tool_calls": [{"id": "x", "type": "function", "function": {"name": "shell", "arguments": '{"command": '}}]}
    gw, *_, err = play([broken, call("khong_co"), call("shell"), {"content": "```ls```"}, WRITE, FIN, FIN], tmp_path, monkeypatch)
    assert err is None and all(map(paired, gw.requests))
    assert gw.requests[3]["model"].endswith("v-pro") and gw.requests[3]["reasoning_effort"] == "medium"
    assert gw.requests[4]["tool_choice"] == "required"
    json.loads(gw.requests[1]["messages"][2]["tool_calls"][0]["function"]["arguments"])


def test_plan_by_pro_and_script_fix_by_flash(app, tmp_path, monkeypatch):
    bad = call("python", code="print(1/0)")
    gw, t, *_, err = play([{"content": "KẾ HOẠCH: đọc quy chế"}, bad, WRITE, FIN, FIN], tmp_path, monkeypatch, plan=True)
    names = [r["model"].split("/")[1] for r in gw.requests]
    assert err is None and names == ["v-pro", "v-swift", "v-flash", "v-swift", "v-swift"]
    assert gw.requests[0]["reasoning_effort"] == "medium" and "tools" not in gw.requests[0]
    assert "KẾ HOẠCH" in gw.requests[1]["messages"][1]["content"] and gw.requests[2]["tool_choice"] == "required"
    assert [s["extra"]["purpose"] for s in t["steps"] if s["source"] == "agent"][0] == "plan"


def test_slow_plan_is_skipped(app, tmp_path, monkeypatch):
    def slow(req):
        import time; time.sleep(3)
        return {"content": "muộn"}
    gw, *_, err = play([slow, WRITE, FIN, FIN], tmp_path, monkeypatch, plan=True, plan_timeout=1)
    assert err is None and (app / "output/answer.json").exists() and "muộn" not in str(gw.requests[1]["messages"])


def test_errors_are_logged_and_404_stops(app, tmp_path, monkeypatch):
    e = lambda c, m: {"error": {"code": c, "message": m}}
    gw, *_, err = play([(503, e("x", "down " + KEY)), (404, e("nf", "sai duong dan"))], tmp_path, monkeypatch)
    raw = (tmp_path / "agent/gateway_errors.jsonl").read_text()
    rows = [json.loads(l) for l in raw.splitlines()]
    assert type(err).__name__ == "NotFoundError" and len(gw.requests) == 2 and KEY not in raw
    assert [r["http"] for r in rows] == [503, 404] and all(r["time"] and "/v-" in r["model"] and r["error"] for r in rows)


def test_length_disables_thinking(app, tmp_path, monkeypatch):
    gw, *_ = play([{"content": "", "_finish": "length"}, WRITE, FIN, FIN], tmp_path, monkeypatch)
    assert "chat_template_kwargs" not in gw.requests[1]


def test_infra_error_surfaces_without_output(app, tmp_path, monkeypatch):
    *_, err = play([(503, {"error": {"message": "down"}})], tmp_path, monkeypatch, time_limit=16)
    assert type(err).__name__ == "InternalServerError"


def test_infra_error_keeps_output(app, tmp_path, monkeypatch):
    *_, err = play([WRITE, (503, {"error": {"message": "down"}})], tmp_path, monkeypatch, time_limit=18)
    assert err is None


def test_finish_reports_problems(app, tmp_path, monkeypatch):
    dirty = call("shell", command="echo x >> /app/files/a.txt; echo '{' > /app/output/answer.json")
    fix = call("shell", command="cp /tmp/.agent/orig/files/a.txt /app/files/a.txt; echo '{}' > /app/output/answer.json")
    gw, *_, err = play([dirty, FIN, fix, FIN], tmp_path, monkeypatch)
    m = gw.requests[2]["messages"][-1]["content"]
    assert err is None and "a.txt" in m and "bị sửa" in m and "answer.json không đọc được" in m
    assert (app / "files/a.txt").read_text() == "gốc"


def test_scans_are_batched(app, tmp_path, monkeypatch):
    src = sorted((ROOT / "tasks/public/d5.ho-so-du-thau.s0100/environment/ho_so").glob("*.pdf"))[:7]
    for f in src: shutil.copy(f, app / "files")
    def read(req):
        names = [p["text"] for p in req["messages"][1]["content"] if p["type"] == "text"]
        return {"content": "\n".join("##### %s\nNOI DUNG %s" % (n, n) for n in names)}
    seen = []
    def route(req):
        if "Chép lại" in req["messages"][0]["content"]: return read(req)
        seen.append(req)
        again = call("python", code="from box import doc\nprint(sum('NOI DUNG' in doc('/app/files/' + n) for n in %r))" % [f.name for f in src])
        return [call("read_docs", paths=["/app/files/" + f.name for f in src]), again, WRITE, FIN, FIN][len(seen) - 1]
    gw, *_, err = play([route], tmp_path, monkeypatch)
    got = seen[1]["messages"][-1]["content"]
    assert err is None and all("NOI DUNG /app/files/%s" % f.name in got for f in src)
    assert seen[2]["messages"][-1]["content"].strip() == "7"       # script python đọc lại được, không gọi model
    reads = [sum(p['type'] == 'image_url' for p in r['messages'][1]['content']) for r in gw.requests if r not in seen]
    assert max(reads) == 5 and len(reads) == -(-sum(reads) // 5)


def test_web_tool(app, tmp_path, monkeypatch):
    hits = []
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def out(self, b, t="text/html; charset=utf-8"):
            self.send_response(200); self.send_header("Content-Type", t); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            hits.append(self.headers.get("Cookie"))
            self.out("""<table><tr><th>Mã</th><th>Tiền</th></tr><tr><td><a href="/p/1">PC-1</a></td><td>5.000</td></tr></table>
            <form method=post action="/duyet"><input type=hidden name=id value=1><select name=ly_do><option value=A selected>Lý do A</option></select></form>""".encode())
        def do_POST(self):
            hits.append(self.rfile.read(int(self.headers["Content-Length"])).decode()); self.out(b"ok")
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    (app / ".session").write_text("session=abc")
    u = "http://127.0.0.1:%d/" % s.server_port
    post = {"url": u + "duyet", "method": "POST", "form": {"id": 1, "ly_do": "Đủ"}}
    gw, *_ = play([call("web", requests=[{"url": u + "ds?tt=Đã giao"}, post, post]), WRITE, FIN, FIN], tmp_path, monkeypatch,
                  task="cookie /app/.session ghi /app/output/answer.json")
    t = gw.requests[1]["messages"][-1]["content"]
    assert hits[0] == "session=abc" and len(hits) == 2 and hits[1] == "id=1&ly_do=%C4%90%E1%BB%A7"
    assert "[PC-1](/p/1) | 5.000" in t and "FORM POST action=/duyet" in t and "*A=Lý do A" in t and "CHẶN" in t


@pytest.mark.parametrize("kind", ["type", "action"])
def test_gui_http(app, tmp_path, monkeypatch, kind):
    png, acts = (ROOT / "tasks/public/d3.sua-cau-hinh.s0100/environment/files/bang_tham_quyen.png").read_bytes(), []
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def out(self, c, b):
            self.send_response(c); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_GET(self): self.out(200, png)
        def do_POST(self):
            b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers["Authorization"] != "Bearer tok" or kind not in b or (b[kind] == "drag" and "to_x" not in b): return self.out(422, b'{"detail":"sai"}')
            acts.append(b); self.out(200, b'{"ok":true}')
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    (app / ".gui_token").write_text("tok")
    a = [{"action": "click", "x": 5, "y": 6}, {"action": "type", "text": "Từ chối"}, {"action": "drag", "x": 1, "y": 2, "x2": 3, "y2": 4}]
    gw, *_ = play([call("screen", actions=a), WRITE, FIN, FIN], tmp_path, monkeypatch, env={"BOX_GUI": "http://127.0.0.1:%d" % s.server_port},
                  task="màn hình http://gui.local:8000 token /app/.gui_token; ghi /app/output/answer.json")
    assert acts[0] == {kind: "click", "x": 5, "y": 6} and acts[1]["text"] == "Từ chối" and acts[2]["to_x"] == 3
    assert gw.requests[1]["messages"][-1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.mark.skipif(not (shutil.which("xdotool") and shutil.which("Xvfb") and shutil.which("import") and shutil.which("xterm")), reason="thiếu X11")
def test_gui_x11(app, tmp_path, monkeypatch):
    x = subprocess.Popen(["Xvfb", ":99", "-screen", "0", "1280x800x24", "-nolisten", "tcp"], stderr=-3)
    import time; time.sleep(1.5)
    t = subprocess.Popen(["xterm", "-geometry", "80x20+0+0", "-e", "cat > /tmp/xt.txt"], env={**os.environ, "DISPLAY": ":99"}, stderr=-3); time.sleep(1.5)
    try:
        a = [{"action": "click", "x": 100, "y": 100}, {"action": "type", "text": "xin chao 123"}, {"action": "key", "key": "Return"}]
        gw, *_ = play([call("screen", actions=a), FIN, FIN], tmp_path, monkeypatch, task="Màn hình DISPLAY=:99")
        c = gw.requests[1]["messages"][-1]["content"]
        assert "1280x800" in c[0]["text"] and "lỗi" not in c[0]["text"]
        assert Path("/tmp/xt.txt").read_text() == "xin chao 123\n"
    finally: t.kill(); x.kill()


def test_gate_limits():
    g = Gate(20, 200000)
    for _ in range(20): g.take("v-swift", 100)
    assert g.delay("v-pro", 100) > 50
    g = Gate(20, 200000); g.take("v-swift", 60000)
    assert g.delay("v-swift", 60000) == 0
    g.hit_429("v-pro", 1); assert g.per_model and g.delay("v-swift", 60000) > 50 and g.delay("v-flash", 60000) == 0


def test_no_hardcoded_answers():
    code = "".join(p.read_text() for p in (ROOT / "harness").glob("*.py"))
    names = {d.name.split(".")[1] for d in (ROOT / "tasks/public").iterdir()}
    assert not [n for n in names if n in code] and "api.genai.vnpt.vn" not in code and "vnptai-hackathon-2026/" not in code
