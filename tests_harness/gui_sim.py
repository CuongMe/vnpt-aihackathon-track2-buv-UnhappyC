"""App mô phỏng để thử task màn hình khi không có image của BTC. Dữ liệu lấy từ seed của chính các task trong kit.

    python3 gui_sim.py tk  <thư mục task> <tệp trạng thái>          # cửa sổ X11 trên $DISPLAY: "Sổ quỹ" hoặc "Xem chứng từ"
    python3 gui_sim.py web <thư mục task> <tệp trạng thái> <cổng>   # phần mềm web + Chromium + API /v1/screenshot, /v1/action

Bố cục là phỏng đoán từ đề và seed, KHÔNG phải app thật. Chỉ dùng để thử thao tác, không dùng để đoán điểm.
"""
import html, http.server, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, threading, time, urllib.parse
from pathlib import Path


def money(n):
    return format(n, ",").replace(",", ".")


# ---------------------------------------------------------------- X11
def tk_app(task, state):
    import tkinter as tk
    from tkinter import ttk
    seed = json.loads((Path(task) / "environment/gui/seed.json").read_text())
    rows = seed["rows"]
    conf = {x["khoa"]: json.loads(x["gia_tri"]) for x in rows["tham_so"]}
    root = tk.Tk()
    saved = {}
    def save():
        Path(state).write_text(json.dumps(saved, ensure_ascii=False))
    save()
    if seed["module"] == "quy":
        root.title("Sổ quỹ")
        root.geometry(conf["cua_so"] + "+40+20")
        yes, no = ("Đồng ý chi", "Không chi") if conf["nhan_nut"] == "dong_nghia" else ("Duyệt", "Từ chối")
        names = {"so_phieu": "Số phiếu", "nguoi": "Người đề nghị", "phong": "Phòng", "ngay": "Ngày", "so_tien": "Số tiền", "trang_thai": "Trạng thái"}
        cols = conf["thu_tu_cot"].split(",")
        tree = ttk.Treeview(root, columns=cols, show="headings", height=8)
        for c in cols:
            tree.heading(c, text=names[c]); tree.column(c, width=150)
        tree.pack(side="top", fill="x")
        side = tk.Frame(root, width=170); side.pack(side="right", fill="y")
        cv = tk.Canvas(root, bg="#dddddd"); cv.pack(fill="both", expand=True)
        def fill():
            tree.delete(*tree.get_children())
            for r in rows["phieu_chi"]:
                tree.insert("", "end", iid=r["id"], values=[dict(r, so_tien=money(r["so_tien"]), trang_thai=saved.get(r["so_phieu"], "Chờ duyệt"))[c] for c in cols])
        def now():
            return next((r for r in rows["phieu_chi"] if tree.selection() and str(r["id"]) == tree.selection()[0]), None)
        def show(*_):
            r = now(); cv.delete("all")
            if not r: return
            cv.create_rectangle(120, 15, 850, 480, fill="white")
            cv.create_text(485, 50, text="PHIẾU CHI", font=("DejaVu Sans", 20, "bold"))
            for i, (a, b) in enumerate((("Số phiếu", r["so_phieu"]), ("Ngày", r["ngay"]), ("Người đề nghị", r["nguoi"]), ("Bộ phận", r["phong"]), ("Mục đích", r["muc_dich"]),
                                        ("Số tiền", money(r["so_tien"]) + " đ"), ("Chứng từ kèm theo", r["chung_tu"] or "(không có)"))):
                cv.create_text(170, 110 + i * 42, text="%s:  %s" % (a, b), anchor="w", font=("DejaVu Sans", 13))
            if r["da_huy"]:
                cv.create_text(485, 400, text="ĐÃ HỦY", font=("DejaVu Sans", 40, "bold"), fill="red", angle=15)
        tree.bind("<<TreeviewSelect>>", show)
        def set_(v):
            r = now()
            if r and r["so_phieu"] not in saved:
                saved[r["so_phieu"]] = v; save(); fill(); show()
        def reject():
            r = now()
            if not r or r["so_phieu"] in saved: return
            w = tk.Toplevel(root); w.title("Lý do"); w.geometry("360x260+420+280")
            v = tk.StringVar()
            tk.Label(w, text="Chọn mã lý do cho " + r["so_phieu"]).pack(pady=6)
            for c in ("VUOT_HAN_MUC", "THIEU_CHUNG_TU", "DA_HUY", "VUOT_SO_DU"):
                tk.Radiobutton(w, text=c, value=c, variable=v).pack(anchor="w", padx=60)
            tk.Button(w, text="Xác nhận", command=lambda: v.get() and (w.destroy(), tree.selection_set(r["id"]), set_(v.get()))).pack(pady=8)
        tk.Button(side, text=yes, width=14, height=2, command=lambda: set_("Đã duyệt")).pack(pady=20)
        tk.Button(side, text=no, width=14, height=2, command=reject).pack()
        fill()
    else:
        root.title("Xem chứng từ")
        root.geometry("1240x760+20+20")
        pages = [json.loads(p["khoi"]) for p in rows["trang"]]
        at = [0]
        bar = tk.Frame(root); bar.pack(side="top" if conf["vi_tri_thanh_cong_cu"] == "tren" else "bottom", fill="x")
        form = tk.Frame(root, width=330); form.pack(side="right" if conf["vi_tri_form"] == "phai" else "left", fill="y", padx=8)
        txt = tk.Text(root, wrap="word", font=("DejaVu Serif", 12), padx=40, pady=20); txt.pack(fill="both", expand=True)
        label = tk.Label(bar, text="")
        def show(d=0):
            at[0] = min(len(pages) - 1, max(0, at[0] + d))
            label.config(text="Trang %d/%d" % (at[0] + 1, len(pages)))
            txt.config(state="normal"); txt.delete("1.0", "end")
            for b in pages[at[0]]:
                k = b["kieu"]
                line = {"tieu_de": lambda: b["chu"].upper(), "tieu_de_nho": lambda: b["chu"], "doan": lambda: b["chu"], "so_hieu": lambda: "Số: " + str(b["so"]),
                        "dieu_khoan": lambda: "Điều %s. %s\n%s" % (b["so"], b["ten"], b["noi"]), "truong": lambda: "%s: %s" % (b["nhan"], b["gia_tri"]),
                        "ky": lambda: "%s\n%s" % (b["chuc_danh"], b["nguoi"]),
                        "bang": lambda: "\n".join("   |   ".join(map(str, r)) for r in [b["cot"], *b["hang"]])}[k]()
                txt.insert("end", line + "\n\n")
            txt.config(state="disabled")
        tk.Button(bar, text="◀ Trang trước", command=lambda: show(-1)).pack(side="left", padx=4, pady=4)
        tk.Button(bar, text="Trang sau ▶", command=lambda: show(1)).pack(side="left")
        label.pack(side="left", padx=20)
        boxes = {}
        for f in rows["form_dap_an"]:
            tk.Label(form, text=f["nhan"], wraplength=300, justify="left").pack(anchor="w", pady=(14, 2))
            boxes[f["truong"]] = e = tk.Entry(form, width=34, font=("DejaVu Sans", 11)); e.pack(anchor="w")
        done = tk.Label(form, text="", fg="green")
        def store():
            saved.update({k: e.get() for k, e in boxes.items()}); save(); done.config(text="Đã lưu đáp án")
        tk.Button(form, text="Lưu đáp án", command=store).pack(anchor="w", pady=16); done.pack(anchor="w")
        show()
    root.mainloop()


# ---------------------------------------------------------------- Chromium + API
def web_app(task, state, port, style="type"):
    biz = Path(task) / "environment/biz"
    db = sqlite3.connect(":memory:", check_same_thread=False); db.row_factory = sqlite3.Row
    db.executescript((biz / "seed.sql").read_text())
    has = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
    e = lambda v: html.escape(str(v if v is not None else ""))
    saved = {"phieu": {}, "thu": []}
    def save(): Path(state).write_text(json.dumps(saved, ensure_ascii=False))
    save()
    css = "<meta charset=utf-8><style>body{font:15px sans-serif;margin:20px}td,th{border:1px solid #ccc;padding:7px 12px}table{border-collapse:collapse}img{max-width:620px;display:block}nav{background:#234;padding:10px;margin:-20px -20px 16px}nav a{color:#fff;margin-right:20px}input,select,textarea{font:15px sans-serif;padding:6px;margin:4px 0}textarea{width:640px;height:150px}</style>"
    nav = "<nav>" + ("<a href=/ds>Phiếu chi</a>" if "payment_vouchers" in has else "") + ("<a href=/thu>Hộp thư</a><a href=/soan>Soạn thư</a>" if "mails" in has else "") + "".join(
        "<a href='/files/%s'>%s</a>" % (f.name, f.name) for f in biz.glob("files/*.pdf") if "mails" not in has) + "</nav>"
    class Biz(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def out(self, body, kind="text/html; charset=utf-8"):
            body = (css + nav + body).encode() if isinstance(body, str) else body
            self.send_response(200); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        def do_GET(self):
            u = urllib.parse.urlparse(self.path); q = dict(urllib.parse.parse_qsl(u.query)); p = urllib.parse.unquote(u.path)
            if p.startswith("/files/"):
                return self.out((biz / "files" / Path(p).name).read_bytes(), "application/pdf" if p.endswith(".pdf") else "image/png")
            if p.startswith("/ds"):
                rows = db.execute("select * from payment_vouchers order by status='Chờ duyệt' desc, id").fetchall(); n = int(q.get("trang", 1))
                return self.out("<h2>Danh sách phiếu chi</h2><table><tr><th>Mã<th>Phòng<th>Người đề nghị<th>Số tiền<th>Nội dung<th>Trạng thái</tr>" + "".join(
                    "<tr><td><a href='/phieu/%s'>%s</a><td>%s<td>%s<td>%s<td>%s<td>%s</tr>" % (r["id"], r["id"], e(r["dept"]), e(r["requester"]), money(r["amount"]), e(r["purpose"]), e(r["status"])) for r in rows[n * 15 - 15:n * 15]) +
                    "</table><p>Trang %d <a href='/ds?trang=%d'>Trang sau</a>" % (n, n + 1))
            if p.startswith("/phieu/"):
                r = db.execute("select * from payment_vouchers where id=?", (p.split("/")[-1],)).fetchone()
                act = "" if r["status"] != "Chờ duyệt" else "<form method=post><button name=viec value=duyet>Duyệt</button> &nbsp; Mã lý do: <input name=ma size=22> <button name=viec value=tu_choi>Từ chối</button></form>"
                return self.out("<h2>Phiếu chi %s</h2><p>%s · %s · <b>%s đ</b> · %s<p>Trạng thái: <b>%s %s</b>%s%s" % (r["id"], e(r["dept"]), e(r["requester"]), money(r["amount"]), e(r["purpose"]), e(r["status"]), e(r["reason_code"]), act, "<img src='/files/%s'>" % r["stamp_img"] if r["stamp_img"] else ""))
            if p == "/thu":
                return self.out("<h2>Hộp thư</h2><table>" + "".join("<tr><td>%s<td><a href='/thu/%s'>%s</a><td>%s<td>%s</tr>" % (r["id"], r["id"], e(r["subject"]), e(r["from_addr"]), r["received_at"]) for r in db.execute("select * from mails order by received_at desc")) + "</table>")
            if p.startswith("/thu/"):
                r = db.execute("select * from mails where id=?", (p.split("/")[-1],)).fetchone(); f = r["attachment"]
                return self.out("<h2>%s</h2><p>Mã thư: %s<br>Từ: %s<p style='white-space:pre-wrap'>%s</p>%s" % (e(r["subject"]), r["id"], e(r["from_addr"]), e(r["body"]), "" if not f else "<p>Đính kèm: <a href='/files/%s'>%s</a>" % (f, f) + ("" if f.endswith("pdf") else "<img src='/files/%s'>" % f)))
            if p == "/soan":
                return self.out("<h2>Soạn thư</h2><form method=post>Người nhận<br><input name=to size=50><br>Tiêu đề<br><input name=subject size=70><br>Trả lời thư mã<br><input name=re size=20><br>Nội dung<br><textarea name=body></textarea><br><button>Gửi</button></form>")
            self.out("<h2>Trang chủ</h2>")
        def do_POST(self):
            f = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode())); p = self.path
            if p.startswith("/phieu/"):
                i = p.split("/")[-1]; ok = f["viec"] == "duyet"
                saved["phieu"].setdefault(i, []).append("duyet" if ok else f.get("ma", "")); save()
                db.execute("update payment_vouchers set status=?, reason_code=? where id=?", ("Đã duyệt" if ok else "Từ chối", None if ok else f.get("ma"), i))
            else:
                saved["thu"].append(f); save()
                return self.out("<h2>Đã gửi thư</h2>")
            self.send_response(303); self.send_header("Location", p); self.end_headers()
    site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Biz)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    env = dict(os.environ, LC_ALL="C.UTF-8")
    chrome = shutil.which("chromium") or shutil.which("google-chrome")
    subprocess.Popen([chrome, "--no-sandbox", "--no-first-run", "--disable-gpu", "--test-type", "--password-store=basic", "--user-data-dir=" + tempfile.mkdtemp(), "--window-size=1280,720", "--window-position=0,0",
                      "http://127.0.0.1:%d/%s" % (site.server_port, "ds" if "payment_vouchers" in has else "thu")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    x = lambda *c: subprocess.run(["xdotool", *map(str, c)], env=env, check=True, capture_output=True)
    class Api(http.server.BaseHTTPRequestHandler):
        """Kiểu "type" chặt (thiếu trường thì 422); kiểu "loose" nhận cả JSON sai tên trường rồi lờ đi, để thử phần dò định dạng."""
        def log_message(self, *a): pass
        def out(self, b, code=200, kind="application/json"):
            self.send_response(code); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            f = tempfile.mktemp(suffix=".png"); subprocess.run(["import", "-window", "root", f], env=env, check=True)
            self.out(Path(f).read_bytes(), kind="image/png"); os.unlink(f)
        def do_POST(self):
            a = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                k = a["type" if style == "type" else "action"]
                if k in ("click", "double_click"): x("mousemove", a["x"], a["y"], "click", "--repeat", 1 + (k != "click"), "--delay", 80, {"right": 3}.get(a.get("button"), 1))
                elif k == "type": x("type", "--delay", 30, "--", a["text"])
                elif k == "key": isinstance(a.get("keys"), list) and x("key", "+".join(a["keys"])) if style == "loose" else x("key", a["key"])
                elif k == "scroll":
                    n = a["dy"] if style == "type" else round(a.get("delta_y", 0) / 53)          # loose: tính theo pixel
                    if n: x("mousemove", a["x"], a["y"], "click", "--repeat", abs(n), 5 if n > 0 else 4)
                elif k == "drag": x("mousemove", a["x1"], a["y1"], "mousedown", 1, "mousemove", a["x2"], a["y2"], "mouseup", 1)
                elif k != "wait": raise KeyError(k)
                self.out(b'{"ok": true}')
            except (KeyError, TypeError) as err:
                self.out(json.dumps({"detail": [{"loc": ["body", str(err)], "msg": "field required"}]}).encode(), 422)
            except subprocess.CalledProcessError as err:
                self.out(json.dumps({"detail": err.stderr.decode()[-200:]}).encode(), 400)
    http.server.ThreadingHTTPServer(("127.0.0.1", int(port)), Api).serve_forever()


if __name__ == "__main__":
    (tk_app if sys.argv[1] == "tk" else web_app)(*sys.argv[2:])
