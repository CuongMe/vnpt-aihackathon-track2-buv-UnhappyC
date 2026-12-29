"""Task màn hình từ đầu tới cuối trên app mô phỏng (gui_sim.py), dùng chuột, bàn phím và ảnh chụp thật. Model là kịch bản viết sẵn."""
import glob, json, os, re, shutil, socket, subprocess, sys, time
from pathlib import Path

import pytest

from test_harness import FIN, ROOT, app, bare, call, paired, play          # noqa: F401 (app là fixture)

SIM = str(ROOT / "tests_harness/gui_sim.py")
PUBLIC = ROOT / "tasks/public"
X = all(map(shutil.which, ("Xvfb", "xdotool", "import")))
CHROME = shutil.which("chromium") or shutil.which("google-chrome")


def tk_python():
    for p in [sys.executable, *sorted(glob.glob("/usr/bin/python3*"))]:
        if not re.search(r"python3?(\.\d+)?$", p): continue
        if subprocess.run([p, "-c", "import tkinter"], capture_output=True).returncode == 0: return p


class Desk:
    """Xvfb + app mô phỏng; tự dọn khi xong."""
    def __init__(self, display, size, cmd):
        self.p = [subprocess.Popen(["Xvfb", display, "-screen", "0", size + "x24", "-nolisten", "tcp"], stderr=-3)]
        time.sleep(1)
        self.p.append(subprocess.Popen(cmd, env={**os.environ, "DISPLAY": display}, start_new_session=True, stdout=-3, stderr=-3))
        time.sleep(1.5)
    def __enter__(self): return self
    def __exit__(self, *a):
        os.killpg(self.p[1].pid, 9); self.p[0].kill()
        for p in self.p: p.wait()


def scr(*actions, **k): return call("screen", actions=list(actions), **k)
def tap(x, y): return {"action": "click", "x": x, "y": y}


def brain(steps, scale=None, size=(1280, 800), verdict=None):
    """Model giả: trả lời câu hiệu chỉnh tọa độ theo thang của nó, soát bảng thì chấp thuận, còn lại đi theo kịch bản."""
    steps, seen = list(steps), {"calibrate": 0, "critic": [], "main": []}
    def conv(m):
        if not scale: return m
        f = m["tool_calls"][0]["function"]; a = json.loads(f["arguments"])
        for b in a.get("actions", []):
            for n, side in (("x", 0), ("y", 1)):
                if n in b: b[n] = round(b[n] * scale / size[side])
        return {"content": None, "tool_calls": [{**m["tool_calls"][0], "function": {**f, "arguments": json.dumps(a)}}]}
    def route(req):
        first = req["messages"][0]["content"]
        if "4 ô vuông màu" in str(first):
            seen["calibrate"] += 1
            w, h = (scale, scale) if scale else size
            return {"content": json.dumps({k: [round(x * w), round(y * h)] for k, (x, y) in
                                           {"do": (.86, .21), "xanh_la": (.13, .62), "xanh_duong": (.57, .88), "vang": (.37, .12)}.items()})}
        if "người soát" in first:
            seen["critic"].append(req); return verdict or call("verdict", ok=True)
        seen["main"].append(req)
        return conv(steps.pop(0)) if len(steps) > 1 else conv(steps[0])
    return route, seen


@pytest.mark.skipif(not X or not tk_python(), reason="thiếu Xvfb, xdotool, import hoặc tkinter")
@pytest.mark.parametrize("scale", [None, 1000])
def test_ledger_end_to_end(app, tmp_path, monkeypatch, scale):
    task, state = PUBLIC / "d2.duyet-chi-quy.s0100", tmp_path / "state.json"
    Path("/tmp/ghi_chu.md").unlink(missing_ok=True)
    row, yes, no = (lambda i: tap(80, 51 + 20 * i)), tap(1142, 247), tap(1142, 317)
    pick = lambda k: [tap(497, 335 + 24 * k), tap(600, 443)]             # chọn mã lý do rồi xác nhận
    write = call("python", code="import json; json.dump({'tong_da_duyet': 21070000, 'so_phieu_tu_choi': 2}, open('/app/output/answer.json', 'w'))")
    steps = [scr(row(1), row(2), row(3), row(4), each=True, note="Danh sách 5 phiếu; PC2312-01 ngày 26/10 ngoài tuần 45"),
             call("commit_plan", scope="tuần 45: 4 phiếu", ids=["PC8211-02", "PC5939-03", "PC8949-04", "PC1238-05"], table="PC8211-02 | duyệt\nPC5939-03 | từ chối VUOT_HAN_MUC\nPC8949-04 | duyệt\nPC1238-05 | từ chối THIEU_CHUNG_TU"),
             scr(row(1)), scr(yes), scr(row(2), no), scr(*pick(0)), scr(row(3)), scr(yes), scr(row(4), no), scr(*pick(1)), write, FIN, scr(), FIN]
    route, seen = brain(steps, scale)
    with Desk(":99", "1280x800", [tk_python(), SIM, "tk", str(task), str(state)]):
        t0 = time.time()
        gw, traj, ctx, err = play([route], tmp_path, monkeypatch, task=(task / "instruction.md").read_text(), review="critic")
        took = time.time() - t0
    assert err is None and all(map(paired, seen["main"])) and took < 60
    assert json.loads(state.read_text()) == {"PC8211-02": "Đã duyệt", "PC5939-03": "VUOT_HAN_MUC", "PC8949-04": "Đã duyệt", "PC1238-05": "THIEU_CHUNG_TU"}
    assert seen["calibrate"] in (1, 2) and len(seen["critic"]) == 1
    c = seen["critic"][0]["messages"][1]["content"]
    assert sum(p["type"] == "image_url" for p in c) >= 4 and "ngoài tuần 45" in c[0]["text"] and "PC5939-03 | từ chối" in c[0]["text"]
    pics = [sum(p["type"] == "image_url" for m in r["messages"] if isinstance(m["content"], list) for p in m["content"]) for r in seen["main"]]
    assert pics[1] == 5 and max(pics) <= 8
    assert "xem lại phần mềm" in str(seen["main"][12]["messages"][-1]["content"]) and "PC1238-05 | từ chối" in str(seen["main"][12]["messages"][-1]["content"])


@pytest.mark.skipif(not X or not tk_python(), reason="thiếu Xvfb, xdotool, import hoặc tkinter")
def test_document_viewer_form(app, tmp_path, monkeypatch):
    task, state = PUBLIC / "d4.xem-hop-dong.s0100", tmp_path / "state.json"
    fill = lambda y, t: {"action": "fill", "x": 1050, "y": y, "text": t}
    steps = [scr(tap(200, 40), tap(200, 40), tap(200, 40), each=True), scr(fill(103, "sai"), fill(103, "9.720.000"), fill(166, "1.718.000"), fill(229, "Phường Nguyễn Huệ ữ ợ")),
             scr(tap(600, 780)), scr(tap(600, 780)), scr(tap(600, 780)), scr(tap(958, 274)), FIN, FIN]
    route, seen = brain(steps)
    with Desk(":99", "1280x800", [tk_python(), SIM, "tk", str(task), str(state)]):
        *_, err = play([route], tmp_path, monkeypatch, task=(task / "instruction.md").read_text(), review="critic")
    assert err is None and json.loads(state.read_text()) == {"luong_chinh_thuc": "9.720.000", "phu_cap_trach_nhiem": "1.718.000", "tong_thu_nhap": "Phường Nguyễn Huệ ữ ợ"}
    said = [str(r["messages"][-1]["content"][0]["text"]) for r in seen["main"][1:6]]
    assert "2 ảnh" in said[0] or "không đổi nữa" in said[0]
    assert "KHÔNG có gì thay đổi" in said[4] and "Hai lần liền" in said[4]


@pytest.mark.skipif(not X or not CHROME, reason="thiếu Xvfb, xdotool, import hoặc Chromium")
@pytest.mark.parametrize("style", ["type", "loose"])
def test_browser_end_to_end(app, tmp_path, monkeypatch, style):
    """Hai kiểu API: báo lỗi khi sai tên trường, và im lặng nhận cả JSON sai."""
    task, state = PUBLIC / "d1.duyet-phieu-chi-gui.s0104", tmp_path / "state.json"
    (app / ".gui_token").write_text("tok")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    write = call("python", code="import json; json.dump({'da_duyet': ['PC-4442'], 'tu_choi': {'PC-4441': 'VUOT_HAN_MUC'}, 'tong_tien_duyet': 13000000}, open('/app/output/answer.json', 'w'))")
    down = {"action": "scroll", "amount": 5}
    steps = [scr(tap(168, 161)), scr(down, down, down, each=True, note="Điều 2: quá 15.000.000 thì VUOT_HAN_MUC"), scr({"action": "key", "key": "Alt+ArrowLeft"}), scr(tap(64, 325)),
             scr({"action": "fill", "x": 260, "y": 327, "text": "VUOT_HAN_MUC"}), scr(tap(416, 328)), scr(tap(40, 161)), scr(tap(64, 325)), scr(tap(44, 328)), write, FIN, FIN]
    route, seen = brain(steps, size=(1280, 720))
    with Desk(":97", "1280x720", [sys.executable, SIM, "web", str(task), str(state), str(port), style]):
        time.sleep(1.5)
        gw, *_, err = play([route], tmp_path, monkeypatch, task=(task / "instruction.md").read_text(), review="critic", env={"BOX_GUI": "http://127.0.0.1:%d" % port})
    assert err is None and json.loads(state.read_text())["phieu"] == {"PC-4441": ["VUOT_HAN_MUC"], "PC-4442": ["duyet"]}
    assert "Vùng thay đổi" in seen["main"][2]["messages"][-1]["content"][0]["text"]


@pytest.mark.skipif(not X or not tk_python(), reason="thiếu Xvfb, xdotool, import hoặc tkinter")
def test_screen_without_pillow(app, tmp_path, monkeypatch, bare):
    task, state = PUBLIC / "d2.duyet-chi-quy.s0100", tmp_path / "state.json"
    route, seen = brain([scr(tap(80, 71)), scr(tap(1142, 247)), FIN, FIN])
    with Desk(":99", "1280x800", [tk_python(), SIM, "tk", str(task), str(state)]):
        *_, err = play([route], tmp_path, monkeypatch, task=(task / "instruction.md").read_text(), env=bare)
    assert err is None and json.loads(state.read_text()) == {"PC8211-02": "Đã duyệt"}
