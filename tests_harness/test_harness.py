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
    cfg.setdefault("plan", "false"); cfg.setdefault("review", "self")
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
    gw, t, *_, err = play([{"content": "KẾ HOẠCH: đọc quy chế"}, bad, WRITE, FIN, FIN], tmp_path, monkeypatch, plan="true")
    names = [r["model"].split("/")[1] for r in gw.requests]
    assert err is None and names == ["v-pro", "v-swift", "v-flash", "v-swift", "v-swift"]
    assert gw.requests[0]["reasoning_effort"] == "medium" and "tools" not in gw.requests[0]
    assert "KẾ HOẠCH" in gw.requests[1]["messages"][1]["content"] and gw.requests[2]["tool_choice"] == "required"
    assert [s["extra"]["purpose"] for s in t["steps"] if s["source"] == "agent"][0] == "plan"


def test_slow_plan_is_skipped(app, tmp_path, monkeypatch):
    def slow(req):
        import time; time.sleep(3)
        return {"content": "muộn"}
    gw, *_, err = play([slow, WRITE, FIN, FIN], tmp_path, monkeypatch, plan="true", plan_timeout=1)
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
    assert err is None and all("NOI DUNG" in part for part in got.split("##### ")[1:]) and got.count("##### ") == 7
    assert seen[2]["messages"][-1]["content"].strip() == "7"       # script python đọc lại được, không gọi model
    reads = [sum(p['type'] == 'image_url' for p in r['messages'][1]['content']) for r in gw.requests if r not in seen]
    assert max(reads) == 5 and len(reads) <= -(-sum(reads) // 5) + 1
    unique = {im for r in gw.requests if r not in seen for im in [p["image_url"]["url"] for p in r["messages"][1]["content"] if p["type"] == "image_url"]}
    assert len(unique) == sum(reads)                               # trang trùng hệt chỉ gửi một lần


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
                  task="cookie /app/.session ghi /app/output/answer.json", gate="false")
    t = gw.requests[1]["messages"][-1]["content"]
    assert hits[0] == "session=abc" and len(hits) == 2 and hits[1] == "id=1&ly_do=%C4%90%E1%BB%A7"
    assert "[PC-1](/p/1) | 5.000" in t and "FORM POST action=/duyet" in t and "*A=Lý do A" in t and "CHẶN" in t


def test_prefetch_and_finish_in_one_turn(app, tmp_path, monkeypatch):
    (app / "files/quy_che.txt").write_text("Ngưỡng duyệt 5.000.000 đồng")
    (app / "files/data.csv").write_text("ma,tien\n" + "A,1\n" * 3000)
    both = {"content": None, "tool_calls": [WRITE["tool_calls"][0], {**FIN["tool_calls"][0], "id": "c2"}]}
    gw, *_, err = play([both, FIN], tmp_path, monkeypatch)
    first = gw.requests[0]["messages"][1]["content"]
    assert err is None and len(gw.requests) == 2 and all(map(paired, gw.requests))
    assert "Ngưỡng duyệt 5.000.000" in first and "MỚI XEM" in first and len(first) < 6000


def test_finish_ignored_when_script_failed(app, tmp_path, monkeypatch):
    bad = {"content": None, "tool_calls": [call("python", code="1/0")["tool_calls"][0], {**FIN["tool_calls"][0], "id": "c2"}]}
    gw, *_, err = play([bad, WRITE, FIN, FIN], tmp_path, monkeypatch)
    assert err is None and "Chưa kết thúc" in gw.requests[1]["messages"][-1]["content"] and all(map(paired, gw.requests))


BOTH = {"content": None, "tool_calls": [WRITE["tool_calls"][0], {**FIN["tool_calls"][0], "id": "c2"}]}


def test_critic_approves(app, tmp_path, monkeypatch):
    gw, t, _, err = play([BOTH, call("verdict", ok=True)], tmp_path, monkeypatch, review="critic")
    c = gw.requests[1]
    assert err is None and len(gw.requests) == 2 and c["model"].endswith("v-pro") and len(c["messages"]) == 2
    assert "echo" not in str(c["messages"]) and '"a":1' in c["messages"][1]["content"]     # thấy kết quả, không thấy cách làm
    assert "finish" not in [x["function"]["name"] for x in c["tools"]]


def test_critic_findings_return_and_cannot_write(app, tmp_path, monkeypatch):
    vandal = call("python", code="open('/app/output/answer.json','w').write('hong')\nopen('/app/output/la.txt','w').write('x')\n"
                                 "from box import web\nprint(web('http://127.0.0.1:9/x','POST',form={'a':1}))")
    fix = call("shell", command="echo '{\"a\":2}' > /app/output/answer.json")
    gw, *_, err = play([BOTH, vandal, call("verdict", ok=False, findings=["a phải là 2"]), fix, FIN], tmp_path, monkeypatch, review="critic")
    assert err is None and all(map(paired, gw.requests)) and len(gw.requests) == 5
    assert "chỉ được đọc" in gw.requests[2]["messages"][-1]["content"]
    assert "a phải là 2" in gw.requests[3]["messages"][-1]["content"]
    assert [p.name for p in (app / "output").iterdir()] == ["answer.json"] and json.loads((app / "output/answer.json").read_text()) == {"a": 2}


def test_critic_findings_need_evidence(app, tmp_path, monkeypatch):
    weak = [{"item": "a", "current": "1", "correct": "2", "basis": ""}, {"item": "b", "current": "3", "correct": "3", "basis": "Điều 5 quy chế"}]
    gw, *_, err = play([BOTH, call("verdict", ok=False, findings=weak)], tmp_path, monkeypatch, review="critic")
    assert err is None and len(gw.requests) == 2                   # không căn cứ, hoặc không khác giá trị đang có: bỏ


class Shop:
    """Phần mềm web giả: GET trả trang, POST được ghi lại; /treo ngắt kết nối giữa chừng."""
    def __init__(self):
        self.posts = posts = []
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def out(self, b):
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            def do_GET(self): self.out("<p><s>Hạn cũ</s> <span style='text-decoration: line-through'>5%</span></p><button formaction='/tu-choi'>Từ chối</button>".encode())
            def do_POST(self):
                posts.append((self.path, self.rfile.read(int(self.headers["Content-Length"])).decode()))
                if self.path == "/treo": self.connection.close()
                else: self.out(b"ok")
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_port


WEBTASK = "cookie /app/.session ghi /app/output/answer.json"


def test_first_write_waits_for_reviewed_plan(app, tmp_path, monkeypatch):
    shop = Shop(); (app / ".session").write_text("s=1")
    duyet = lambda i: call("web", requests=[{"url": shop.url + "/duyet", "method": "POST", "form": {"id": i}}])
    loop = call("python", code="from box import web\nfor i in range(5): web('%s/duyet','POST',form={'id':i})" % shop.url)
    plan = call("commit_plan", scope="1 phiếu", table="PC-1 | duyệt | 5tr | Điều 2", ids=["PC-1"])
    find = {"item": "PC-1", "current": "duyệt", "correct": "từ chối", "basis": "Điều 3, phiếu ghi 7tr"}
    before = []
    def critic(req):
        before.append(len(shop.posts)); return call("verdict", ok=False, findings=[find])
    gw, *_, err = play([duyet(1), loop, plan, critic, duyet(1), BOTH, call("verdict", ok=True)], tmp_path, monkeypatch, task=WEBTASK, review="critic")
    text = lambda i: gw.requests[i]["messages"][-1]["content"]
    assert err is None and all(map(paired, gw.requests)) and before == [0]
    assert "commit_plan" in text(1) and "commit_plan" in text(2)
    c = gw.requests[3]
    assert c["model"].endswith("v-pro") and "PC-1 | duyệt" in c["messages"][1]["content"] and "BẢNG QUYẾT ĐỊNH" in c["messages"][0]["content"]
    assert "đúng phải là từ chối" in text(4) and shop.posts == [("/duyet", "id=1")]
    assert "BẢNG QUYẾT ĐỊNH ĐÃ SOÁT" in gw.requests[6]["messages"][1]["content"]


def test_missing_items_are_caught(app, tmp_path, monkeypatch):
    """Bảng thiếu mã thì chưa nhận; làm thiếu mục so với bảng thì finish nhắc một lần."""
    shop = Shop(); (app / ".session").write_text("s=1")
    duyet = lambda i: call("web", requests=[{"url": shop.url + "/phieu/" + i, "method": "POST", "form": {"viec": "duyet"}}])
    short = call("commit_plan", scope="2", table="PC-1 | duyệt", ids=["PC-1", "PC-2"])
    full = call("commit_plan", scope="2", table="PC-1 | duyệt\nPC-2 | duyệt", ids=["PC-1", "PC-2"])
    gw, *_, err = play([short, duyet("PC-1"), full, duyet("PC-1"), BOTH, duyet("PC-2"), FIN, FIN], tmp_path, monkeypatch, task=WEBTASK)
    text = lambda i: str(gw.requests[i]["messages"][-1]["content"])
    assert err is None and "thiếu quyết định cho PC-2" in text(1) and "commit_plan" in text(2)
    assert "không thấy trong thao tác" in text(5) and "PC-2" in text(5) and [p for p, _ in shop.posts] == ["/phieu/PC-1", "/phieu/PC-2"]


def test_gate_opens_by_itself(app, tmp_path, monkeypatch):
    shop = Shop(); (app / ".session").write_text("s=1")
    duyet = call("web", requests=[{"url": shop.url + "/duyet", "method": "POST", "form": {"id": 1}}])
    play([duyet, duyet, duyet, WRITE, FIN, FIN], tmp_path, monkeypatch, task=WEBTASK)
    assert len(shop.posts) == 1


def test_web_write_guards(app, tmp_path, monkeypatch):
    shop = Shop(); (app / ".session").write_text("s=1")
    thu = lambda chu, **k: {"url": shop.url + "/gui", "method": "POST", "form": {"to": "an@x.vn", "noi_dung": chu * 30}, **k}
    treo = call("web", requests=[{"url": shop.url + "/treo", "method": "POST", "form": {"id": 1}}])
    raw = call("python", code="import requests\nrequests.post('%s/gui', data={'a':1})" % shop.url)
    gw, *_ = play([call("web", requests=[{"url": shop.url}, thu("xin chào "), thu("kính gửi ")]), treo, raw,
                   call("web", requests=[thu("kính gửi ", repeat=True)]), WRITE, FIN, FIN], tmp_path, monkeypatch, task=WEBTASK, gate="false")
    text = lambda i: gw.requests[i]["messages"][-1]["content"]
    assert "~~Hạn cũ~~" in text(1) and "~~5%~~" in text(1) and "gửi tới=/tu-choi" in text(1) and "chỉ khác câu chữ" in text(1)
    assert "KHÔNG RÕ" in text(2) and "CHƯA chạy" in text(3)
    assert [p for p, _ in shop.posts] == ["/gui", "/treo", "/gui"]


@pytest.fixture
def box(app, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "harness"))
    import box as b
    Path("/tmp/.agent").mkdir(exist_ok=True)
    b.APP, b.HOME = "/app", "/tmp/.agent"
    return b


def test_drawn_marks_become_text(box):
    pytest.importorskip("pdfplumber")
    f = next((ROOT / "tasks/public/d3.don-thu-muc-chung.s0102/environment/chia_se").rglob("van_ban_20.pdf"))
    t = box.doc(str(f))
    assert "ĐÃ DUYỆT LƯU KHO | ✓" in t and "~~CHỜ RÀ SOÁT CŨ~~ | ✗" in t


def test_words_to_number(box):
    for chu, so in (("Ba mươi sáu triệu năm trăm nghìn đồng", 36500000), ("một tỷ hai trăm linh năm triệu", 1205000000),
                    ("hai mươi mốt triệu không trăm linh ba nghìn một trăm", 21003100), ("bốn trăm ba mươi lăm nghìn đồng chẵn", 435000), ("không rõ", None)):
        assert box.so_chu(chu) == so
    assert "36.500.000" in box.amount_note("Số tiền: 39.500.000 đ (Viết bằng chữ): Ba mươi sáu triệu năm trăm nghìn đồng")
    assert not box.amount_note("Số tiền: 36.500.000 đ (Viết bằng chữ): Ba mươi sáu triệu năm trăm nghìn đồng")


def test_output_is_compared_with_template(box, app):
    task = 'Ghi /app/output/answer.json:\n```json\n{"YC-...": {"status": "DONE" | "REFUSED", "tien": <số tiền, số nguyên đồng>, "ly_do": <mã, hoặc null>}}\n```\n'
    out = app / "output/answer.json"
    def bad(v):
        out.write_text(json.dumps(v)); return box.check(["/app/output/answer.json"], task)[0]
    assert not bad({"YC-1": {"status": "DONE", "tien": 5000, "ly_do": None}})
    got = " ".join(bad({"YC-1": {"status": "XONG", "tien": "5.000", "thua": 1}}))
    assert "đề chỉ nêu DONE / REFUSED" in got and "phải là số" in got and "thiếu khóa 'ly_do'" in got and "thừa khóa 'thua'" in got


def test_workbook_is_compared_with_original(box, app):
    openpyxl = pytest.importorskip("openpyxl")
    w = openpyxl.Workbook(); w.active["A1"] = 5; w.active["B1"] = "=A1*2"; w.create_sheet("Khác"); w.save(app / "files/data.xlsx")
    del w["Khác"]; w.active["B1"] = 10; w.save(app / "output/data.xlsx")
    bad, seen = box.check(["/app/output/data.xlsx"])
    assert "mất sheet" in " ".join(bad) and "'=A1*2' -> 10" in seen and "CÔNG THỨC GỐC BỊ THAY" in seen


def test_folder_listing_hides_nothing(box, app):
    import tarfile
    for n, b in ((".env", b"KEY=1"), ("a.service", b"[Unit]"), ("con/ghi.log.1", b"dong 1"), ("con/anh.bin", b"\0\1")):
        (app / "files" / n).parent.mkdir(exist_ok=True); (app / "files" / n).write_bytes(b)
    with tarfile.open(app / "files/goi.tar.gz", "w:gz") as t: t.add(app / "files/a.txt", "trong/a.txt")
    files, note = box.inside("/app/files")
    assert {os.path.basename(f) for f in files} == {".env", "a.service", "ghi.log.1", "a.txt", "goi.tar.gz"} and "con/anh.bin" in note
    t = box.doc("/app/files/goi.tar.gz")
    assert "trong/a.txt" in t and __import__("hashlib").sha256((app / "files/goi.tar.gz").read_bytes()).hexdigest() in t
    raw = (app / "files/goi.tar.gz").read_bytes(); (app / "files/goi.tar.gz").write_bytes(raw[:len(raw) // 2])
    assert "HỎNG" in box.doc("/app/files/goi.tar.gz")


def test_prefetch_puts_rules_first(box, app):
    (app / "chia_se").mkdir()
    for i in range(12): (app / "chia_se" / ("thu_%02d.txt" % i)).write_text("thư %d " % i + "x" * 200)
    (app / "files/phu_luc.txt").write_text("PHỤ LỤC " + "y" * 3000)
    (app / "files/bang.csv").write_text("ma,tien\n" + "A,1\n" * 1000)
    t = box.prefetch("đọc thư", 16000)
    assert t.index("PHỤ LỤC") < t.index("thư 0 ") and all("thư %d " % i in t for i in range(12)) and "MỚI XEM" not in t
    for i in range(40): (app / "chia_se" / ("them_%02d.txt" % i)).write_text("z")
    t = box.prefetch("đọc thư", 16000)
    assert "PHỤ LỤC" in t and "tệp khác CHƯA đọc" in t and "chia_se/them_00.txt" in t


def test_critic_failure_does_not_block(app, tmp_path, monkeypatch):
    def slow(req):
        import time; time.sleep(3)
        return {"content": "x"}
    gw, *_, err = play([BOTH, slow], tmp_path, monkeypatch, review="critic", critic_time=1)
    assert err is None and (app / "output/answer.json").exists()


def test_crawl_pages_and_details(app, tmp_path, monkeypatch):
    hits = []
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            hits.append(self.path); p = self.path
            if p.startswith("/phieu/"): b = "<p>MENU CHUNG</p><p>chi tiet %s</p>" % p
            else:
                n = int(p.partition("page=")[2] or 1)
                b = "<p>MENU CHUNG</p><a href='/dang-xuat'>x</a><a href='/phieu/%d'>a</a><a href='/phieu/%d'>b</a>" % (n * 2 - 1, n * 2)
                if n < 3: b += "<a href='?page=%d'>sau</a>" % (n + 1)
            b = b.encode(); self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    (app / ".session").write_text("session=abc")
    u = "http://127.0.0.1:%d/phieu" % s.server_port
    gw, *_ = play([call("web", requests=[{"url": u, "follow": r"/phieu/\d+$"}]), WRITE, FIN, FIN], tmp_path, monkeypatch,
                  task="cookie /app/.session ghi /app/output/answer.json")
    got = gw.requests[1]["messages"][-1]["content"]
    assert all("chi tiet /phieu/%d" % i in got for i in range(1, 7)) and got.count("MENU CHUNG") == 1
    assert "/dang-xuat" not in hits and len(hits) == 9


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
    gw, *_ = play([call("screen", actions=a), WRITE, FIN, FIN], tmp_path, monkeypatch, env={"BOX_GUI": "http://127.0.0.1:%d" % s.server_port}, calibrate="false",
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
        gw, *_ = play([call("screen", actions=a), FIN, FIN], tmp_path, monkeypatch, task="Màn hình DISPLAY=:99", calibrate="false")
        c = gw.requests[1]["messages"][-1]["content"]
        assert "1280x800" in c[0]["text"] and "lỗi" not in c[0]["text"]
        assert Path("/tmp/xt.txt").read_text() == "xin chao 123\n"
    finally: t.kill(); x.kill()


def test_gate_limits():
    g = Gate(20, 200000)
    for _ in range(20): g.take("v-swift", 100)
    assert g.delay("v-pro", 100) > 50
    g = Gate(20, 200000); g.take("v-swift", 60000)           # mục 3.8: mỗi model có phần token riêng trong 200.000
    assert g.delay("v-swift", 60000) > 50 and g.delay("v-flash", 60000) == 0
    g.hit_429("v-flash", 5); assert 4 < g.delay("v-flash", 100) <= 5


def test_no_hardcoded_answers():
    code = "".join(p.read_text() for p in (ROOT / "harness").glob("*.py"))
    names = {d.name.split(".")[1] for d in (ROOT / "tasks/public").iterdir()}
    assert not [n for n in names if n in code] and "api.genai.vnpt.vn" not in code and "vnptai-hackathon-2026/" not in code


def test_quality_report(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from harness import quality
    task = 'Ghi `/app/output/answer.json`:\n```json\n{"tong": <số>, "ma": "..."}\n```'
    for name, value in (("d2.a.s1", {"tong": 5, "ma": "A"}), ("d2.b.s1", {"tong": "5"}), ("d2.c.s1", None)):
        d = tmp_path / "job" / name; (d / "agent").mkdir(parents=True); (d / "artifacts/app/output").mkdir(parents=True)
        (d / "result.json").write_text(json.dumps({"task_name": name}))
        (d / "agent/trajectory.json").write_text(json.dumps({"steps": [{"source": "user", "message": task}, {"source": "agent", "tool_calls": [{"function_name": "finish"}]}]}))
        if value: (d / "artifacts/app/output/answer.json").write_text(json.dumps(value))
    before = sorted(p for p in (tmp_path / "job").rglob("*"))
    quality.main(str(tmp_path / "job"))
    assert sorted(p for p in (tmp_path / "job").rglob("*")) == before           # thể lệ cấm sửa thư mục job
    out = capsys.readouterr().out
    assert "SAI 2, NGHI 0, CHƯA RÕ 1" in out and "thiếu khóa 'ma'" in out and "thiếu /app/output/answer.json" in out
    assert '"tong": 5' in (tmp_path / "chat_luong_job.md").read_text()


def test_slow_model_is_retried_lighter(app, tmp_path, monkeypatch):
    def slow(req):
        import time; time.sleep(2.5)
        return {"content": "x"}
    gw, _, c, err = play([slow, WRITE, FIN, FIN], tmp_path, monkeypatch, call_timeout=1)
    first, second = gw.requests[:2]
    assert err is None and first["chat_template_kwargs"]["enable_thinking"] and first["max_tokens"] == 8192
    assert "chat_template_kwargs" not in second and second["max_tokens"] == 4096
    assert c.metadata["time"]["qua_gio"] == 1 and c.metadata["time"]["goi_model"] >= 1


def test_doubtful_scan_is_read_again_by_another_model(app, tmp_path, monkeypatch):
    src = sorted((ROOT / "tasks/public/d4.hoa-don-viet-tay.s0102/environment").rglob("*.jpg"))[:2] or sorted((ROOT / "tasks/public/d4.hoa-don-viet-tay.s0102/environment").rglob("*.png"))[:2]
    for i, f in enumerate(src): shutil.copy(f, app / ("files/p%d%s" % (i, f.suffix)))
    seen = {"reread": [], "main": []}
    def route(req):
        first = str(req["messages"][0]["content"])
        if first.startswith("Chép lại"):
            names = [p["text"] for p in req["messages"][1]["content"] if p["type"] == "text"]
            said = ["Số tiền: 39.500.000 đ (Viết bằng chữ): Ba mươi sáu triệu năm trăm nghìn đồng", "Số tiền: 5.000 đ"]
            return {"content": "\n".join("##### %s\n%s" % (n, t) for n, t in zip(names, said))}
        if "phóng to" in first and "Mỗi nhóm ảnh" in first:
            seen["reread"].append(req); return {"content": "##### x\nSố tiền 36.500.000 đ"}
        seen["main"].append(req)
        return [WRITE, FIN, FIN][min(len(seen["main"]), 3) - 1]
    *_, err = play([route], tmp_path, monkeypatch)
    text = seen["main"][0]["messages"][1]["content"]
    assert err is None and len(seen["reread"]) == 1                    # chỉ trang lệch mới đọc lại
    r = seen["reread"][0]
    assert r["model"].endswith("v-flash") and sum(p["type"] == "image_url" for p in r["messages"][1]["content"]) == 3 and "39.500" not in str(r["messages"][1]["content"][0])
    assert "ĐỌC LẦN HAI" in text and "36.500.000 đ" in text and text.count("ĐỌC LẦN HAI") == 1


def test_red_ink_and_server_warnings(box, app, monkeypatch):
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (600, 600), "white"); ImageDraw.Draw(im).ellipse((420, 430, 560, 570), outline=(200, 30, 40), width=12)
    assert box.red_ink(im) == "dưới-phải" and box.red_ink(Image.new("RGB", (300, 300), "white")) == ""
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            if self.path == "/ds": self.send_response(302); self.send_header("Location", "/login"); self.end_headers(); return
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(b"dang nhap")
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"])); self.send_response(500 if self.path == "/loi" else 200)
            self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers(); self.wfile.write("<p>Mã lý do không hợp lệ</p>".encode())
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=s.serve_forever, daemon=True).start()
    u = "http://127.0.0.1:%d" % s.server_port
    Path("/tmp/.agent/lock").unlink(missing_ok=True); Path("/tmp/.agent/posts.json").unlink(missing_ok=True)
    assert "trang đăng nhập" in box.web(u + "/ds") and "KHÔNG RÕ" in box.web(u + "/loi", "POST", form={"a": 1}) and "có vẻ báo lỗi" in box.web(u + "/ok", "POST", form={"a": 1})


@pytest.fixture
def bare(tmp_path, monkeypatch):
    """Container không có thư viện nào và không ra được PyPI."""
    lib = tmp_path / "lib"
    for m in ("pdfplumber", "pypdfium2", "PIL"):
        (lib / m).mkdir(parents=True); (lib / m / "__init__.py").write_text("raise ImportError('khong co')")
    return {"PYTHONPATH": str(lib), "PIP_INDEX_URL": "http://127.0.0.1:9/x", "PIP_NO_INPUT": "1"}


@pytest.mark.skipif(not (shutil.which("pdftotext") and shutil.which("pdftoppm")), reason="thiếu poppler")
def test_documents_without_any_library(app, tmp_path, monkeypatch, bare):
    text = next((ROOT / "tasks/public").glob("d2.duyet-chi-quy.s0100/environment/files/*.pdf"))
    scan = sorted((ROOT / "tasks/public/d5.ho-so-du-thau.s0100/environment/ho_so").glob("*.pdf"))[0]
    shutil.copy(text, app / "files/quy_che.pdf"); shutil.copy(scan, app / "files/quet.pdf")
    seen = []
    def route(req):
        if "Chép lại" in str(req["messages"][0]["content"]):
            names = [p["text"] for p in req["messages"][1]["content"] if p["type"] == "text"]
            assert all(p["image_url"]["url"].startswith("data:image/png;base64,iVBOR") for p in req["messages"][1]["content"] if p["type"] == "image_url")
            return {"content": "\n".join("##### %s\nNOI DUNG QUET" % n for n in names)}
        seen.append(req)
        return [call("view_image", path="/app/files/quet.pdf", page=1, crop=[0, 0, 1, 0.5]), WRITE, FIN, FIN][min(len(seen), 4) - 1]
    *_, err = play([route], tmp_path, monkeypatch, env=bare)
    first = str(seen[0]["messages"][1]["content"])
    assert err is None and "tiền mặt" in first and "NOI DUNG QUET" in first and "LỖI" not in first
    assert seen[1]["messages"][-1]["content"][1]["type"] == "image_url"


def test_diagnosis_never_prints_key(tmp_path):
    (tmp_path / ".env.team").write_text("VNPTAI_API_KEY=%s\nVNPTAI_BASE_URL=http://127.0.0.1:9/v1\nVNPTAI_MODELS=%s\n" % (KEY, MODELS))
    d = tmp_path / "jobs/x/t1"; (d / "agent").mkdir(parents=True)
    (d / "result.json").write_text(json.dumps({"exception_info": {"exception_type": "BadRequestError", "exception_message": "sai key " + KEY}}))
    r = subprocess.run([sys.executable, "-m", "harness"], cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True)
    assert r.returncode == 1 and "CHỈ chứa harness" in r.stdout and "BadRequestError" in r.stdout and KEY not in r.stdout + r.stderr
