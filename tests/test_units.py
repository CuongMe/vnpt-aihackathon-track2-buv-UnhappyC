"""Kiểm từng phần, không cần Docker, không gọi model. Chạy: python -m unittest discover -s tests"""
import asyncio, base64, contextlib, gzip, hashlib, http.client, io, json, logging, os, re, shutil, tarfile, tempfile, time, unittest, zipfile
from pathlib import Path
from unittest import mock

import httpx, openai, openpyxl
from fake_gateway import MODELS, FakeGateway
from openpyxl.styles import Font
from openpyxl.worksheet.formula import ArrayFormula
from PIL import Image, ImageDraw

import evaluate
from harness import checks, config, documents, guard, helpers, prompts, tools
from harness.agent import HarnessAgent, Loop
from harness.model import TRIAL, ContextOverflow, Gateway, GatewayDown, Limiter, Trajectory, classify, make_limiter, parse_arguments, rescue_calls

NOTE = {"note": "x"}
logging.disable(logging.CRITICAL)
SPECS = tools.TOOLSETS["file"]


def gateway(url: str, seconds: float = 300, logs: str = "") -> Gateway:
    logs_dir, start = Path(logs or tempfile.mkdtemp()), time.monotonic()
    return Gateway(url, "sk-bi-mat", MODELS, Limiter(**config.LIMITS[2]), Trajectory(logs_dir, "t", "1", MODELS[1], "sk-bi-mat"), lambda: seconds - (time.monotonic() - start), logs_dir)


class Helpers(unittest.TestCase):
    def test_same_name_files_are_kept_apart(self):
        """Hai phiếu cùng có tệp cv.pdf: tải cùng lúc thì tệp sau không đè tệp trước; tải lại đúng địa chỉ cũ thì vẫn là tệp cũ."""
        with mock.patch.object(helpers, "WORK", Path(tempfile.mkdtemp())), mock.patch.object(helpers, "SAVED", {}), mock.patch.object(helpers, "request", lambda url, *_, **__: {"status": 200, "type": "application/pdf", "url": url, "body": url.encode()}):
            one, two, again = (row["file"] for row in helpers.fetch_files(["http://a/1/cv.pdf", "http://a/2/cv.pdf", "http://a/1/cv.pdf"]))
            self.assertEqual((Path(one).name, one, Path(one).read_bytes(), Path(two).read_bytes()), ("cv.pdf", again, b"http://a/1/cv.pdf", b"http://a/2/cv.pdf"))

    def test_numbers(self):
        for text, want in {"1.250.000 ₫": 1250000, "(5.000)": -5000, "-7.500 đ": -7500, "": None, "chưa có": None, "1,250,000": 1250000, "0": 0, "1.250.000,00": 1250000, "12,5": 125}.items(): self.assertEqual(helpers.to_int(text), want, text)

    def test_amount_words(self):
        cases = {"Hai mươi ba triệu bốn trăm năm mươi nghìn đồng": 23450000, "Một tỷ hai trăm linh năm triệu đồng": 1205000000, "Mười lăm nghìn đồng chẵn": 15000, "Ba triệu không trăm hai mươi mốt nghìn đồng": 3021000, "Chín trăm chín mươi chín nghìn đồng": 999000, "Hai trăm nghìn đồng": 200000, "Một triệu rưỡi": 1500000, "Bốn mươi tư triệu sáu trăm nghìn": 44600000}
        for text, want in cases.items(): self.assertEqual(helpers.parse_amount_words(text), want, text)

    def test_dates(self):
        for text in ("2026-09-05T11:30:00", "5/9/2026", "05-09-2026 10:00", "Hà Nội, ngày 5 tháng 9 năm 2026"): self.assertEqual(helpers.to_date(text), "2026-09-05", text)

    def test_note_values(self):
        """Lỗi thật đã gặp (d2): lọc ghi chú bằng từ khóa nên hiểu ngược câu phủ định. Liệt kê đủ giá trị của cột ghi chú; cột tên, cột mã ngắn, cột quá nhiều giá trị thì thôi."""
        notes = ["Hết tạm tính, số chính thức"] * 3 + ["Số tạm, chờ chốt", "Đã đối chiếu xong", "Kế toán chi nhánh gửi"]
        self.assertIn("Hết tạm tính, số chính thức ×3", helpers.note_values("Ghi chú", notes))
        for name, values in (("Họ tên", notes), (None, notes), ("Trạng thái", ["Đang bán", "Ngừng bán"]), ("Ghi chú", [f"Ghi chú số {i} của phiếu" for i in range(60)])): self.assertEqual(helpers.note_values(name, values), "", name)

    def test_raw_html(self):
        """Code in HTML thô thì harness tách sẵn: bảng, liên kết tuyệt đối, chữ in kèm vẫn còn."""
        path = Path(tempfile.mkdtemp()) / "step_1.out"
        path.write_text("== trang 1<p>Kho A</p><table><tr><th>Mã</th></tr><tr><td><a href='/x/1'>SP1</a></td></tr></table><a href='/kho'>Kho</a>", encoding="utf-8")
        text = helpers.parse_html(str(path), "http://a/")["text"]
        for want in ("== trang 1", "BẢNG", "SP1", "http://a/x/1", "Kho -> http://a/kho"): self.assertIn(want, text)

    def test_select_all(self):
        """Lỗi thật đã gặp (GUI Tk): ctrl+a chỉ đưa con trỏ về đầu ô nên chữ mới dính vào giá trị cũ."""
        with mock.patch("harness.helpers.subprocess.run") as run: helpers._xdo({"type": "key", "keys": ["ctrl", "a"]})
        self.assertEqual(run.call_args.args[0], ["xdotool", "key", "--", "ctrl+a", "Home", "shift+End"])

    def test_risky_links(self):
        self.assertTrue(helpers.RISKY_LINK.search("/admin/orders/1/huy")); self.assertFalse(helpers.RISKY_LINK.search("/quan-ly/khuyen-mai"))

    def test_page(self):
        parser = helpers.PageParser("http://a/x?m=1")
        parser.feed("<h1>Đơn A1</h1><p>Trạng thái: Đã giao · Ngày giao: 2026-09-30</p><dl><dt>Giá bán</dt><dd><input name='GB[1]' value='500'></dd></dl><table><tr><th>Mã</th><th>TT</th></tr><tr><td><a href='/x/1'>SP1</a></td><td><span title='Đang bán'>DB</span></td></tr></table><form method='post' action='/luu'><input type='hidden' name='m' value='h'>Lý do <select name='r'><option value='a'>Hỏng</option><option value='b' selected>Đổi ý</option></select><button>Lưu</button></form>")
        page = parser.result()
        self.assertEqual(page["fields"], {"Giá bán": "500", "Trạng thái": "Đã giao", "Ngày giao": "2026-09-30"})
        self.assertEqual(page["tables"][0]["rows"], [{"Mã": "SP1", "TT": "DB (Đang bán)", "_url": "http://a/x/1"}])
        form = page["forms"][0]
        self.assertEqual((form["method"], form["action"], form["fields"]["m"]["value"], form["fields"]["r"]["value"], form["fields"]["r"]["label"]), ("POST", "http://a/luu", "h", "b", "Lý do"))

    def test_struck_text(self):
        """Chữ gạch ngang trên web phải được đánh dấu: thẻ s/del, kiểu viết trong thẻ, lớp CSS, cả dòng bảng; thẻ không đóng thì không lan sang dòng sau. Ô gạch cả giữ nguyên giá trị, để code lọc theo trạng thái hay so mã vẫn đúng."""
        def page(html: str) -> dict: parser = helpers.PageParser("http://a/x"); parser.feed(html); return parser.result()
        self.assertEqual(page("<p>Giá: <s>100 <b>đ</b></s> 90 đ</p><p><del>Mã: A1</del></p>")["fields"], {"Giá": "[GẠCH: 100 đ] 90 đ"})
        rows = page("<style>/* hủy */ tr.huy, .x .y{text-decoration:line-through}</style><table><tr><th>Mã</th><th>TT</th></tr><tr class='a huy'><td>D1<td>Mới<tr><td>D2<td>Mới<tr style='text-decoration: line-through'><td><a href='/d/3'>D3</a></td><td class=y></td></tr><tr><td class=y>D4</td><td>Mới</td></tr></table>")["tables"][0]["rows"]
        self.assertEqual([(r["Mã"], r.get("GẠCH")) for r in rows], [("D1", "cả dòng"), ("D2", None), ("D3", "cả dòng"), ("D4", None)]); self.assertEqual((rows[0]["TT"], rows[2]["_url"]), ("Mới", "http://a/d/3"))
        self.assertEqual(page("<table><tr><th>Mã</th><th>Giá</th></tr><tr><td>D1</td><td><s>100</s> 90</td></tr><tr><td><s>D2</s></td><td>80</td></tr></table></button>")["tables"][0]["rows"], [{"Mã": "D1", "Giá": "[GẠCH: 100] 90"}, {"Mã": "D2", "Giá": "80", "GẠCH": "Mã"}])
        with mock.patch.object(helpers, "fetch_page", lambda url: {"url": url, "status": 200, **page("<table><tr><th>Mã</th></tr><tr><td>D1</td></tr><tr><td><s>D2</s></td></tr></table>")}), mock.patch.object(helpers, "WORK", Path(tempfile.mkdtemp())), contextlib.redirect_stdout(io.StringIO()) as out: helpers.collect_table("http://a/x")
        self.assertIn("1 dòng có chữ bị gạch ngang", out.getvalue())

    def test_button_target(self):
        """Nút có formaction gửi tới địa chỉ khác với form thì phải nêu địa chỉ đó."""
        parser = helpers.PageParser("http://a/x"); parser.feed("<form method=post action=/duyet><button>Duyệt</button><button name=k value=1 formaction='/tu-choi'>Từ chối</button><input type=submit value='Trả lại' formaction='/tra'></form>")
        self.assertEqual(parser.result()["forms"][0]["buttons"], ["Duyệt", "Từ chối [k=1] [gửi tới http://a/tu-choi]", "Trả lại [gửi tới http://a/tra]"])

    def test_collect_table(self):
        """Lỗi thật đã gặp: trang có hai bảng khác cột bị trộn dòng; trang kho có mỗi kho một bảng chỉ lấy được một."""
        table = lambda title, column, items: f"<h2>{title}</h2><table><tr><th>{column}</th></tr>" + "".join(f"<tr><td>{i}</td></tr>" for i in items) + "</table>"
        pages = {"http://a/km": "<p>5 dòng</p>" + table("Khuyến mãi", "Mã", ["K1", "K2", "K3"]) + "<a href='/km?trang=2'>2</a>" + table("Mã riêng", "Khách", ["A", "B"]), "http://a/km?trang=2": table("Khuyến mãi", "Mã", ["K4", "K5"]) + "<a href='/km?trang=1'>1</a>" + table("Mã riêng", "Khách", ["A", "B", "C", "D"][:2]), "http://a/kho": table("Kho A", "SKU", ["S1"]) + table("Kho B", "SKU", ["S1", "S2"]) + table("Kho C", "SKU", ["S1"]),
                 "http://a/erp": "<form method='post'><p>1 dòng</p><table><tr><th>Số CT</th><th>Mã KH</th></tr><tr><td><a href='/erp?id=DH-1'>DH-1</a></td><td>KH-1</td></tr><tr><td><i>dòng mới</i></td><td><input name='MOI[MA_KH]' value=''></td></tr></table></form>"}

        def fetch(url):
            parser = helpers.PageParser(url); parser.feed(pages[url])
            return {"url": url, "status": 200, **parser.result()}
        with tempfile.TemporaryDirectory() as work, mock.patch.object(helpers, "WORK", Path(work)), mock.patch.object(helpers, "fetch_page", fetch), mock.patch("builtins.print") as out:
            self.assertEqual([r["Mã"] for r in helpers.collect_table("http://a/km")], ["K1", "K2", "K3", "K4", "K5"])
            said = " ".join(str(c.args) for c in out.call_args_list); self.assertIn("Mã riêng", said); self.assertNotIn("CẢNH BÁO", said)
            self.assertEqual([r["Khách"] for r in helpers.collect_table("http://a/km", caption="mã riêng")], ["A", "B"])
            self.assertEqual([(r["SKU"], r["_bảng"]) for r in helpers.collect_table("http://a/kho")], [("S1", "Kho A"), ("S1", "Kho B"), ("S2", "Kho B"), ("S1", "Kho C")])
            out.reset_mock(); self.assertEqual([r["Số CT"] for r in helpers.collect_table("http://a/erp")], ["DH-1"])
            self.assertNotIn("CẢNH BÁO", str(out.call_args_list)); self.assertIn("MOI[MA_KH]", fetch("http://a/erp")["forms"][0]["fields"])

    def test_detail_tables(self):
        """Nhiều bảng chung một tiêu đề không đè lên nhau, bảng dữ liệu giữ tên gốc; trang chi tiết hỏng thì báo chứ không thành bản ghi rỗng."""
        pages = {"http://a/don": "<table><tr><th>Mã</th></tr><tr><td><a href='/don/1'>D-1</a></td></tr><tr><td><a href='/don/2'>D-2</a></td></tr></table>",
                 "http://a/don/1": "<h1>Đơn</h1><table><tr><td>Khách</td><td>An</td></tr></table><table><tr><th>Hàng</th></tr><tr><td>Gạo</td></tr></table>", "http://a/don/2": "<p>lỗi</p>"}

        def fetch(url):
            parser = helpers.PageParser(url); parser.feed(pages[url]); return {"url": url, "status": 500 if url.endswith("2") else 200, **parser.result()}
        with tempfile.TemporaryDirectory() as work, mock.patch.object(helpers, "WORK", Path(work)), mock.patch.object(helpers, "fetch_page", fetch), mock.patch("builtins.print") as out: rows = helpers.collect_table("http://a/don", detail=True)
        found = rows[0]["_detail"]["tables"]; self.assertEqual(len(found), 2, found); self.assertEqual(found["Đơn"], [{"Hàng": "Gạo"}])
        self.assertIn("1 trang chi tiết không mở được", str(out.call_args_list)); self.assertIn("http://a/don/2", str(out.call_args_list))

    def test_broken_json_detail(self):
        """API JSON: trang chi tiết trả 500 thì phải báo; bản ghi tự có khóa status, text thì không bị báo nhầm."""
        pages = {"http://a/api": {"items": [{"id": "A"}, {"id": "B"}]}, "http://a/api/A": {"status": "Mới", "text": "xin đổi"}, "http://a/api/B": {"error": "lỗi"}}
        with tempfile.TemporaryDirectory() as work, mock.patch.object(helpers, "WORK", Path(work)), mock.patch.object(helpers, "fetch_page", lambda url: {"url": url, "status": 500 if url.endswith("B") else 200, "json": pages[url]}), mock.patch("builtins.print") as out: rows = helpers.collect_table("http://a/api", detail=True)
        self.assertEqual(rows[0]["_detail"], pages["http://a/api/A"]); self.assertIn("1 trang chi tiết không mở được", str(out.call_args_list)); self.assertIn("http://a/api/B", str(out.call_args_list))

    def test_every_write_form(self):
        """Giao diện /erp: mọi phân hệ gửi về cùng một địa chỉ, chỉ khác ô ẩn m. Bản đồ phải có đủ form và đủ tên cột; trang hủy không tự mở nhưng phải nêu ra."""
        columns = ["MA_KH", "MA_SP", "SO_LUONG", "DON_GIA", "LY_DO", "KHO", "GHI_CHU"]
        form = lambda m, names: f"<h1>{m}</h1><form method='post' action='/erp'><input type='hidden' name='m' value='{m}'>" + "".join(f"<input name='MOI[{n}]'>" for n in names) + "<button>Lưu</button></form>"
        rows = "<form method='post' action='/erp'><input type='hidden' name='m' value='gia'>" + "".join(f"<input name='GB[SP-{i}]' value='1'>" for i in range(20)) + "</form>"
        pages = {"http://a/erp": "".join(f"<a href='/erp?m={m}'>{m}</a>" for m in ("ban", "tra", "gia")) + "<a href='/erp/huy?ma=1'>Hủy</a><a href='/logout'>Thoát</a>", "http://a/erp?m=ban": form("ban", columns[:3]), "http://a/erp?m=tra": form("tra", columns), "http://a/erp?m=gia": rows}
        text, _, opened, _ = self.map_of(pages, "http://a/erp")
        self.assertEqual(text.count("form POST"), 3, text)
        for name in columns: self.assertIn(f"MOI[{name}]", text)
        self.assertIn("GB[…]", text); self.assertNotIn("GB[SP-7]", text)
        self.assertIn("CHƯA MỞ", text); self.assertIn("/erp/huy", text); self.assertNotIn("logout", text); self.assertNotIn("http://a/erp/huy?ma=1", opened)

    def test_row_forms(self):
        """Danh sách có form riêng từng dòng với mã không chữ số thì bản đồ in một form; các nút khác nhau của cùng một phiếu thì in đủ."""
        form = lambda act, ma, button: f"<form method='post' action='/erp'><input type='hidden' name='act' value='{act}'><input type='hidden' name='ma' value='{ma}'><button>{button}</button></form>"
        text, *_ = self.map_of({"http://a/ton": "".join(form("sua", ma, "Sửa") for ma in ("BOT-MI", "DAU-DEN", "SP-1")) + form("duyet", "SP-1", "Duyệt") + form("tu-choi", "SP-1", "Từ chối")}, "http://a/ton")
        self.assertEqual(text.count("form POST"), 3, text)

    def test_show_prints_links(self):
        """Nút 'Áp mã' của chính bản ghi có địa chỉ, và đứng trước form; trang nhiều liên kết không đẩy mất dòng form."""
        parser = helpers.PageParser("http://a/don/D-1"); parser.feed("".join(f"<p><a href='/bai/{i}'>Bài số {i}</a></p>" for i in range(60)) + "<p><a href='/don/D-1/ap-ma'>Áp mã</a></p><form method='post' action='/luu'><input name='x'></form>")
        with mock.patch("builtins.print") as out: helpers.show({"url": "http://a/don/D-1", "status": 200, **parser.result()})
        said = [" ".join(map(str, c.args)) for c in out.call_args_list]; links = next(line for line in said if line.startswith("LIÊN KẾT"))
        self.assertIn("Áp mã -> http://a/don/D-1/ap-ma", links); self.assertLess(len(links), 950); self.assertTrue(said[-1].startswith("FORM"))

    def test_attachments(self):
        """Hóa đơn XML và bảng CSV đính kèm: có trong danh sách tệp, fetch_page vừa cho đọc chữ vừa lưu ra tệp; trang báo lỗi HTML thì không lưu."""
        text, files, _, _ = self.map_of({"http://a/mail": "<h1>Thư</h1><p><a href='/files/HD_1.xml'>HD_1.xml</a> <a href='/files/PL.csv'>PL.csv</a> <a href='/files/goi.tar.gz'>gói</a></p>"}, "http://a/mail")
        self.assertEqual(sorted(files.values()), ["HD_1.xml", "PL.csv", "goi.tar.gz"]); self.assertIn("HD_1.xml", text)
        for name, kind, body in (("HD_1.xml", "text/xml", b"<a>1</a>"), ("HD_1.xml", "application/xml", b"<a>1</a>"), ("PL.csv", "text/csv", b"a,b\n1,2\n"), ("PL.csv", "text/html", b"<p>404</p>")):
            with tempfile.TemporaryDirectory() as work, mock.patch.object(helpers, "WORK", Path(work)), mock.patch.object(helpers, "request", lambda url, *_, kind=kind, body=body, **__: {"status": 200, "type": kind, "url": url, "body": body}):
                page = helpers.fetch_page(f"http://a/files/{name}"); self.assertEqual("file" in page, "html" not in kind, (name, kind))
                if "file" in page: self.assertEqual((Path(page["file"]).name, Path(page["file"]).read_bytes()), (name, body))

    def test_file_name(self):
        """Lỗi thật đã gặp: giao diện /erp để tên tệp trong tham số, mọi tệp đính kèm bị lưu đè lên nhau dưới một tên không có đuôi."""
        for url, want in {"http://a/erp/dinh-kem?ten=lam_ro_100.pdf#view=FitH": "lam_ro_100.pdf", "http://a/files/b%E1%BA%A3ng gi%C3%A1.xlsx": "bảng_giá.xlsx", "http://a/tai?id=5": "tai_5", "http://a/": "tep"}.items(): self.assertEqual(helpers._file_name(url), want, url)

    def map_of(self, pages: dict, start: str) -> tuple[str, dict, list, Path]:
        """Chạy site_map trên một trang web giả. Trả (bản đồ, tệp, các địa chỉ đã mở, thư mục làm việc)."""
        work, opened = Path(tempfile.mkdtemp()), []

        def fetch(url):
            opened.append(url); body = pages.get(url)
            if not isinstance(body, str): return {"url": url, "status": 200 if body else 404, "json": body}
            if url.endswith(".js"): return {"url": url, "status": 200, "text": body.splitlines()}
            parser = helpers.PageParser(url); parser.feed(body)
            return {"url": url, "status": 200, **parser.result()}
        with mock.patch.object(helpers, "WORK", work), mock.patch.object(helpers, "fetch_page", fetch): text = helpers.site_map(start); return text, helpers.load_json("site_files"), opened, work

    def test_short_list(self):
        """Lỗi thật đã gặp (d5): thư thứ ba có tệp đính kèm mà bản đồ chỉ mở hai thư mẫu. Danh sách dài, có phân trang thì vẫn chỉ mở mẫu, kể cả khi trang chủ hiện vài dòng của nó."""
        listing = lambda title, urls, more="": f"<h1>{title}</h1><table><tr><th>Mã</th></tr>" + "".join(f"<tr><td><a href='{u}'>{u[-3:]}</a></td></tr>" for u in urls) + f"</table>{more}"
        orders, mails = [f"/don/D-{i}" for i in range(100, 140)], [f"/mail/M-{i}" for i in range(301, 307)]
        pages = {"http://a/": listing("Trang chủ", orders[:5]) + "<a href='/mail'>Thư</a><a href='/don'>Đơn</a>", "http://a/mail": listing("Hộp thư", mails), "http://a/don": listing("Đơn", orders[:20], "<a href='/don?trang=2'>2</a>")}
        pages |= {f"http://a{u}": f"<p>Đơn {u}</p>" for u in orders} | {f"http://a{u}": f"<p>Nội dung thư {u[-3:]}</p>" + ("<a href='/tai?ten=lich_ban.pdf#x'>lich_ban.pdf</a>" if u.endswith("304") else "") for u in mails}
        text, files, opened, _ = self.map_of(pages, "http://a/")
        self.assertEqual(files, {"http://a/tai?ten=lich_ban.pdf": "lich_ban.pdf"}); self.assertIn("http://a/tai?ten=lich_ban.pdf", text)
        for i in range(301, 307): self.assertIn(f"Nội dung thư {i}", text)
        self.assertEqual(sum("/don/" in u for u in opened), 2); self.assertNotIn("trang a/don/{id}", text); self.assertEqual(len(opened), len(set(opened)))
        pages |= {f"http://a{u}": f"<p>Thư {u[-3:]} " + "dài " * 400 + "</p>" for u in mails}
        text, _, _, work = self.map_of(pages, "http://a/")
        self.assertNotIn("dài dài", text); self.assertIn("ĐÃ MỞ HẾT 6 trang a/mail/{id}", text); saved = next(work.glob("trang_*.txt")); self.assertIn(saved.name, text); self.assertIn("Thư 306", saved.read_text(encoding="utf-8"))

    def test_brief_fields(self):
        """Trường nằm trong bảng <th>/<td> phải hiện đủ, kể cả giá trị ngắn trùng chữ số ở chỗ khác; dt/dd đã nằm trong chữ thì không lặp lại."""
        for body in ("<table><tr><th>Số ngày</th><td>2</td></tr></table>", "<dl><dt>Số ngày</dt><dd>2</dd></dl>"):
            parser = helpers.PageParser("http://a/"); parser.feed(f"<h1>Đơn NP-6102</h1>{body}"); self.assertRegex(text := helpers._brief(parser.result()), r"Số ngày(:| \|) 2"); self.assertEqual(text.count("Số ngày"), 1, text)

    def test_codes_without_digits(self):
        """Danh sách khuyến mãi có mã không chữ số: vẫn là trang chi tiết như các dòng khác; liên kết sang phân hệ khác thì không bị gộp vào. Trang nghìn dòng phải xong nhanh."""
        for link in ("/km/{}", "/erp?m=km&id={}"):
            codes, page = ["SALE01", "CHAOHE", "TET26", "TRIAN"], "http://a/km" if "km/" in link else "http://a/erp?m=km"
            pages = {page: "<table><tr><th>Mã</th></tr>" + "".join(f"<tr><td><a href='{link.format(c)}'>{c}</a></td></tr>" for c in codes) + "<tr><td><a href='/bao-cao'>Báo cáo</a></td></tr></table>", "http://a/bao-cao": "<p>báo cáo tháng</p>"} | {"http://a" + link.format(c): f"<p>Mã {c}</p>" for c in codes}
            text, _, _, _ = self.map_of(pages, page)
            self.assertIn("NỘI DUNG 4 trang", text); self.assertIn("Mã CHAOHE", text); self.assertNotIn("báo cáo tháng", text)
        start = time.monotonic(); self.map_of({"http://a/don": "<table>" + "".join(f"<tr><td><a href='/don/D-{i}'>x</a></td></tr>" for i in range(3000)) + "</table>"} | {f"http://a/don/D-{i}": "<p>x</p>" for i in range(3000)}, "http://a/don"); self.assertLess(time.monotonic() - start, 3)

    def test_short_list_json(self):
        """Giao diện JavaScript: tên tệp đính kèm nằm trong JSON, địa chỉ phải ghép theo mã nguồn; danh sách dài thì không mở."""
        mails = [{"id": f"M-{i}", "subject": f"thư {i}", "attachment": "lam_ro.pdf" if i == 4 else None} for i in range(1, 5)]
        script = 'api("/api/v1/mails"); api("/api/v1/orders");\nconst file = (n) => `/api/v1/attachments/${encodeURIComponent(n)}`;\nsend(() => api("/api/v1/mails", v));'
        pages = {"http://a/": "<script src='/app.js'></script>", "http://a/app.js": script, "http://a/api/v1/mails": {"items": mails, "total": 4}, "http://a/api/v1/orders": {"items": [{"id": "D-1"}], "total": 500, "nextOffset": 1}} | {f"http://a/api/v1/mails/{m['id']}": {**m, "body": f"nội dung {m['id']}"} for m in mails}
        text, files, opened, _ = self.map_of(pages, "http://a/")
        self.assertEqual(files, {"http://a/api/v1/attachments/lam_ro.pdf": "lam_ro.pdf"}); self.assertIn("nội dung M-3", text); self.assertIn("tổng 500, dòng đầu", text); self.assertNotIn("http://a/api/v1/orders/D-1", opened)

    def test_confirm_step(self):
        """Lỗi thật đã gặp: giao diện quan-ly trả 200 kèm trang hỏi xác nhận, chưa ghi gì. Form sửa hiện lại (có ô nhập) thì không được coi là bước xác nhận."""
        ask = lambda extra: f"<h1>Xác nhận thao tác</h1><form method='post' action='/lap'><input type='hidden' name='ma' value='A'><input type='hidden' name='tien' value='5'>{extra}<button>Xác nhận</button></form>"
        replies, sent = {}, []

        def request(url, data=None, json_body=None, method=None, timeout=30):
            sent.append(data); return {"status": 200, "type": "text/html", "url": url, "body": (replies["done"] if "ok" in (data or {}) else replies["first"]).encode()}
        with mock.patch.object(helpers, "request", request):
            replies |= {"first": ask("<input type='hidden' name='ok' value='1'>"), "done": "<h1>Danh sách</h1><form method='post'><input name='ma'></form>"}
            done = helpers.send_requests([{"url": "http://a/lap", "data": {"ma": "A", "tien": 5}}]); self.assertEqual((sent[-1], len(sent), done[0]["pending"]), ({"ma": "A", "tien": 5, "ok": "1"}, 2, False)); self.assertIn("đã qua bước xác nhận", done[0]["message"])
            replies["first"] = ask("<input type='text' name='mat_khau' value=''>"); done = helpers.send_requests([{"url": "http://a/lap", "data": {"ma": "A", "tien": 5}}] * 2); self.assertEqual((len(sent), len(done), done[0]["pending"]), (3, 1, True))  # không hiểu thì báo chưa ghi và dừng
            sent.clear(); replies["first"] = "<h1>Phiếu</h1><p>Đã đóng</p><form method='post' action='/mo-lai'><input type='hidden' name='trang_thai' value='Mới'><button>Mở lại</button></form>"
            done = helpers.send_requests([{"url": "http://a/dong", "data": {}}]); self.assertEqual((len(sent), done[0]["pending"]), (1, False))  # form khác trên trang kết quả, không phải bước xác nhận
            for data, state, extra in (({"ma": "A"}, "Đã đóng", "<input type='hidden' name='ma' value='A'>"), ({}, "Trạng thái: Đã xác nhận", "")):
                sent.clear(); replies["first"] = f"<h1>Phiếu</h1><p>{state}</p><form method='post' action='/huy'>{extra}<input type='hidden' name='trang_thai' value='Mới'><button>Hủy</button></form>"
                done = helpers.send_requests([{"url": "http://a/dong", "data": data}]); self.assertEqual((len(sent), done[0]["pending"]), (1, False), state)
            for title, action, times in (("Kiểm tra lại thông tin trước khi lưu", "/lap/luu", 2), ("Kết quả", "/lap/huy", 1), ("Đã lập phiếu", "/lap/duyet", 1), ("Đã lập phiếu", "/lap/gui-khach", 1), ("Kết quả", "/mo-lai", 1), ("Bạn có chắc muốn lập phiếu này?", "/ghi", 2),
                                         ("Kiểm tra lại", "/lap/hoan-tat", 2), ("Kiểm tra lại", "/lap/57/confirm", 2), ("Kiểm tra lại", "/lap/xac-nhan-gui", 2), ("Kiểm tra lại", "/lap/buoc-2", 2)):
                sent.clear(); replies["first"] = f"<h1>{title}</h1><form method='post' action='{action}'><input type='hidden' name='ma' value='A'><input type='hidden' name='ok' value='1'><button>Tiếp</button></form>"
                helpers.send_requests([{"url": "http://a/lap", "data": {"ma": "A"}}]); self.assertEqual(len(sent), times, (title, action))
            for action, times in (("/confirm", 2), ("/khac/han", 2), ("/lap/huy", 1)):  # địa chỉ lạ mà chép lại đủ hai ô vừa gửi thì vẫn là đang hỏi lại
                sent.clear(); replies["first"] = f"<h1>Kiểm tra lại</h1><form method='post' action='{action}'><input type='hidden' name='ma' value='A'><input type='hidden' name='tien' value='5'><input type='hidden' name='ok' value='1'><button>Tiếp</button></form>"
                helpers.send_requests([{"url": "http://a/lap", "data": {"ma": "A", "tien": 5}}]); self.assertEqual(len(sent), times, action)

    def test_show_detail_of_a_row(self):
        """row["_detail"] của collect_table không có url, links: in được chữ, không văng lỗi giữa vòng lặp."""
        with mock.patch("builtins.print") as out: helpers.show({"fields": {}, "tables": {}, "text": ["Thư M-1"]}); helpers.show({"Mã": "M-1"})
        self.assertIn("Thư M-1", str(out.call_args_list))


class Checks(unittest.TestCase):
    TASK = 'Đọc `/app/files/quy_che.pdf`. Ghi `/app/output/answer.json`:\n```json\n{"status": "DONE" | "REFUSED", "tong": <tổng tiền, số nguyên>, "ds": [{"ma": "<mã>", "ly_do": null | "..."}, ...]}\n```\nSao chép vào `/app/output/config/`.'

    def test_contract(self):
        c = checks.build_contract(self.TASK)
        self.assertEqual((c.files, c.folders, c.mentioned, c.keys), (["/app/output/answer.json"], ["/app/output/config"], ["/app/files/quy_che.pdf"], {"/app/output/answer.json": ["status", "tong", "ds"]}))
        good = {"status": "DONE", "tong": 5, "ds": [{"ma": "A", "ly_do": None}]}
        check = lambda value: checks.check_file(c.files[0], json.dumps(value).encode(), c)
        self.assertEqual(check(good), [])
        for wrong in ({**good, "status": "XONG"}, {**good, "tong": "5"}, {"status": "DONE", "tong": 5}, {**good, "ds": [{"ma": "A"}]}, {**good, "thua": 1}, {**good, "ds": {}}): self.assertTrue(check(wrong), wrong)
        self.assertTrue(checks.check_file(c.files[0], b"{hong", c)); self.assertTrue(checks.check_file("/app/output/a.csv", b"a,b\n1,2,3\n", c)); self.assertTrue(checks.check_file("/app/output/a.xlsx", b"PK", c))

    def test_no_output(self):
        self.assertEqual(checks.build_contract("Mở http://erp-moi.noi-bo:9443/xem?a=1, ghi `/app/output/a.csv`.").hosts, {"erp-moi.noi-bo:9443"})  # vòng 2 có thể đổi tên máy chủ
        self.assertTrue(checks.build_contract("không cần ghi file nào vào `/app/output/`.").no_output); self.assertTrue(checks.build_contract("Bấm Lưu đáp án.").no_output); self.assertFalse(checks.build_contract(self.TASK).no_output)
        named = checks.build_contract("Ghi câu trả lời vào `/app/output/tra_loi.txt`. Không cần ghi gì khác."); self.assertEqual((named.no_output, named.files), (False, ["/app/output/tra_loi.txt"]))

    def test_in_place(self):
        for text in ("Cập nhật trực tiếp vào `/app/config/a.yaml`.", "Sửa tệp `/app/files/a.csv` tại chỗ", "Không thêm tệp mới mà cập nhật trực tiếp vào `/app/files/a.csv`", "Đừng lưu thành bản khác mà ghi đè lên chính tệp đó", "Không thêm sheet mới và sửa trực tiếp trên tệp gốc.", "Không lưu ra tệp khác (sửa trực tiếp trên tệp gốc).", "Không thêm cột hay dòng mới khi cập nhật trực tiếp vào `/app/files/a.xlsx`", "Không sửa công thức có sẵn nhưng cập nhật trực tiếp vào cột Thu", "Không ghi ra tệp khác: cập nhật trực tiếp vào `/app/files/a.xlsx`"): self.assertTrue(checks.build_contract(text).in_place, text)
        for text in ("Không sửa trực tiếp trên `/app/files/a.csv`", "không được ghi đè lên tệp gốc", "thông báo mới nhất ghi đè dữ liệu cũ trong bảng tính", "Ghi vào `/app/output/a.xlsx`, không ghi đè lên tệp gốc", "Không chỉnh sửa trực tiếp vào tệp gốc", "Tuyệt đối không được phép ghi đè lên tệp gốc", "Đừng sửa, xóa trực tiếp trên `/app/files/a.csv`", "Không sửa dữ liệu nguồn và ghi đè lên tệp gốc", "Không sửa (hay ghi đè lên) tệp gốc", "Không cập nhật và ghi trực tiếp vào tệp gốc", "Không sửa chỉ tiêu hay ghi đè lên tệp gốc", "Không xóa dòng và ghi đè lên dữ liệu cũ"): self.assertFalse(checks.build_contract(text).in_place, text)

    def test_sample_dates(self):
        """Ngày giờ phải theo đúng dạng trong mẫu JSON của đề; mẫu ngày thì không nhận null, mẫu giờ thì có thể trống. Ghi bằng chữ rằng không đọc được thì được."""
        c = checks.build_contract('Ghi `/app/output/a.json`:\n```json\n{"ngay": "YYYY-MM-DD", "gio": "2026-01-02 03:04"}\n```')
        for ngay, gio, good in (("2026-04-13", "2026-04-13 08:00", True), ("2026-04-13", None, True), (None, "2026-04-13 08:00", False), ("13/04/2026", "2026-04-13 08:00", False), ("2026-04-13", "2026-04-13T08:00:00", False), ("không đọc được", "không đọc được", True), ("2026-04-13", "", True), ("13 tháng 4", None, False)):
            self.assertEqual(checks.check_file(c.files[0], json.dumps({"ngay": ngay, "gio": gio}).encode(), c) == [], good, (ngay, gio))

    def test_new_workbook(self):
        """Bảng tính mới mà đề vẽ sẵn dòng tiêu đề: sai cột, hoặc công thức chưa có giá trị, thì phải báo."""
        c = checks.build_contract("Tạo `/app/output/luong.xlsx`:\n\n| Mã | Lương |\n|---|---|\n\nGhi giá trị.")
        for rows, good in (([["Mã", "Lương"], ["A", 5]], True), ([["Bảng lương"], ["Mã", "Lương"], ["A", 5]], True), ([["Mã NV", "Lương"], ["A", 5]], False), ([["Mã", "Lương"], ["A", "=2+3"]], False)):
            book, raw = openpyxl.Workbook(), io.BytesIO()
            for row in rows: book.worksheets[0].append(row)
            book.save(raw); self.assertEqual(checks.check_file(c.files[0], raw.getvalue(), c) == [], good, rows)

    def test_table_of_other_file(self):
        """Bảng cột vẽ sau tên một tệp kết quả khác thì không phải tiêu đề của bảng tính nhắc trước đó."""
        self.assertEqual(checks.build_contract("Lưu vào `/app/output/kho.xlsx`. Phiếu bị loại ghi vào `/app/output/loai.csv`:\n\n| so_phieu | ly_do |\n|---|---|\n").headers, {})

    def test_csv_header(self):
        """Dòng đầu tệp CSV phải đúng tiêu đề đề ghi sẵn; đề không cần tiêu đề, khối mẫu là dữ liệu, hay bảng chỉ giải nghĩa thì không bắt."""
        for shown, header in (("```\nMã,Số tiền\n```\n- Mã: a, b", ["Mã", "Số tiền"]), ("gồm các cột:\n\n| ma | tien |\n|---|---|\n| mã phiếu | số tiền |\n\nHết.", ["ma", "tien"]), ("có dòng tiêu đề `ma,tien`:\n\n| ma | tien |\n|---|---|\n| a | 1 |\n| b | 2 |", ["ma", "tien"]),
                              ("theo khuôn `ma,tien`. Không cần dòng tiêu đề.", None), ("```\nHD01,1250000\n```", None), ("đặt tên như sau:\n```\na.csv\n```\n\nGhi mã, tiền.", None), ("| Cột | Nghĩa |\n|---|---|\n| ma | mã |\n| tien | tiền |", None), ('```json\n{"a": 1, "b": 2}\n```', None),
                              ('```\n"Mã","Tên, họ"\n```', ["Mã", "Tên, họ"]), ("```\nMã,Tên\n```\nChỉ ghi dữ liệu, đừng ghi tiêu đề.", None), ("ví dụ:\n\n```\nAn,Huế\nBình,Vinh\n```", None), ("chạy:\n```bash\npython a.py --cols a,b\n```", None),
                              ("mỗi mã một dòng.\n\nBảng quy đổi:\n\n| Mã cũ | Mã mới |\n|---|---|\n| A | B |", None), ("mỗi mã một dòng. Tệp `/app/files/b.csv` có dòng tiêu đề `x,y`.", None)):
            c = checks.build_contract(f"Ghi `/app/output/a.csv`, {shown}"); self.assertEqual(c.headers.get(c.files[0]), header, shown)
            for first in (["Mã", "Số tiền"], ["ma", "tien"]): self.assertEqual(checks.check_file(c.files[0], f"\ufeff{','.join(first)}\nA,5\n".encode(), c) == [], header in (None, first), (shown, first))
        # tiêu đề có dấu phẩy trong ngoặc kép vẫn khớp với tệp ghi đúng chuẩn CSV
        c = checks.build_contract('Ghi `/app/output/a.csv`:\n```\n"Mã","Tên, họ"\n```'); self.assertEqual(checks.check_file(c.files[0], 'Mã,"Tên, họ"\nA,B\n'.encode(), c), [])

    def test_book_diff(self):
        """So bảng tính kết quả với bản gốc: điền ô trống và sửa cột đề bảo sửa thì im; mất sheet, đổi ô khác, mất công thức, ô gộp, định dạng, thêm cột, thêm sheet thì báo."""
        def edit(change=lambda book: None) -> bytes:
            book, raw = openpyxl.Workbook(), io.BytesIO(); sheet = book.worksheets[0]; sheet.title = "Bảng"
            for row in (["Mã", "Điểm", "Tổng"], ["A", 3, "=B2*2"], ["B", None, None], ["Hết"]): sheet.append(row)
            sheet["A1"].font = Font(bold=True); sheet["C3"] = ArrayFormula("C3", "=SUM(B2:B3)"); sheet.merge_cells("A4:B4"); book.create_sheet("Ghi chú")
            change(book); book.save(raw); return raw.getvalue()

        def rebuild(book):
            old = book["Bảng"]; new = book.create_sheet("tam"); [new.append(list(r)) for r in old.iter_rows(max_row=3, values_only=True)]; new["A4"] = "Hết"; new.merge_cells("A4:B4"); book.remove(old); new.title = "Bảng"
        put = lambda cell, value: lambda book: book["Bảng"].__setitem__(cell, value)
        fill, fix = "Điền ô trống. Không đổi ô nào khác.", "Cập nhật `Điểm` của A thành 9. Không đổi ô nào khác."
        for change, task, want in ((lambda b: None, fill, checks.UNCHANGED), (put("B3", 7), fill, ""), (put("B2", 9), fix, ""), (put("D1", "Xếp loại"), fill + " Thêm cột `Xếp loại`.", ""),
                                   (put("B2", 9), fill, "B2 3 -> 9"), (put("A2", "a"), fix, "A2 'A' -> 'a'"), (put("C2", 6), fix, "công thức bị thay bằng giá trị: C2"), (put("D1", "phụ"), fill, "thêm dữ liệu ở cột D"),
                                   (lambda b: b.remove(b["Ghi chú"]), fill, "mất sheet 'Ghi chú'"), (lambda b: b.create_sheet("tam"), fill, "thêm sheet 'tam'"), (lambda b: b.create_sheet("Kết quả"), fill + " Kết quả ghi dạng số.", "thêm sheet 'Kết quả'"), (lambda b: b.create_sheet("Tổng hợp"), fill + " Thêm sheet tổng hợp.", ""),
                                   (put("B2", 9), "Update `Điểm` of A to 9. Do not change any other cell.", ""), (put("A2", "a"), "Fill in the blanks. Do not change any other cell.", "A2 'A' -> 'a'"), (lambda b: b["Bảng"].unmerge_cells("A4:B4"), fill, "ô gộp"), (rebuild, fill, "mất định dạng")):
            found = checks.book_diff(edit(), edit(change), task); self.assertEqual(len(found), bool(want), (want, found)); self.assertIn(want, "".join(found))

    def test_sheet_name_and_labels(self):
        """Tên sheet và các nhãn `tên=` mà đề đặt sẵn cho tệp kết quả: thiếu thì báo, đúng thì im; sheet hay nhãn của tệp khác không tính."""
        book, text = "/app/output/bang.xlsx", "/app/output/tra_loi.txt"
        def named(title: str) -> bytes: raw = io.BytesIO(); made = openpyxl.Workbook(); made.worksheets[0].title = title; made.worksheets[0].append(["A", 1]); made.save(raw); return raw.getvalue()
        c = checks.build_contract(f"Ghi vào `{book}`, gồm đúng một sheet tên `Tong hop`:\n- cột `A`"); self.assertEqual(checks.check_file(book, named("Tong hop"), c), []); self.assertIn("Tong hop", checks.check_file(book, named("Sheet"), c)[0])
        self.assertEqual(checks.build_contract(f"Đọc sheet tên `Chi` của /app/files/a.xlsx, ghi `{book}`.\nTệp /app/files/b.xlsx có sheet tên `Thu`.").sheets, {})
        self.assertEqual(checks.build_contract(f"Ghi vào `{book}`, lấy số từ sheet tên `Dữ liệu` của `/app/files/a.xlsx`.").sheets, {})
        two = checks.build_contract(f"Ghi `{text}` gồm:\n- `so_cv=`\nvà `/app/output/nhan.txt` gồm:\n- `noi_nhan=`"); self.assertEqual((two.keys[text], two.keys["/app/output/nhan.txt"]), (["so_cv="], ["noi_nhan="]))
        c = checks.build_contract(f"Ghi vào `{text}` theo khuôn `tên=giá trị`:\n- `so_cv=` số hiệu;\n- `nguoi_ky=` người ký."); self.assertNotIn("so_cv", c.text())
        self.assertEqual(checks.check_file(text, "\ufeffso_cv=12/CV\nnguoi_ky=Lê A\n".encode(), c), []); self.assertIn("['nguoi_ky=']", checks.check_file(text, "so_cv=12\nngười ký: Lê A\n".encode(), c)[0])

    def test_folder_output(self):
        """Thư mục kết quả được kiểm từng tệp, và so với thư mục cùng tên của đầu vào."""
        made = {"app.json": "{hỏng", "b.json": "{}"}

        async def download(source, target):
            Path(target).mkdir(parents=True, exist_ok=True)
            for name, text in made.items(): (Path(target) / name).write_text(text, encoding="utf-8")
        listing = lambda command, **_: mock.Mock(stdout="\n".join(f"/app/{'output/' * ('output' in command)}config/{n}" for n in ([*made] if "output" in command else ["app.json", "b.json", "cron.jobs"])))
        env = mock.Mock(exec=mock.AsyncMock(side_effect=listing), download_dir=mock.AsyncMock(side_effect=download))
        contract = checks.build_contract("Xuất vào thư mục `/app/output/config/`."); errors = " ".join(asyncio.run(checks.check_outputs(env, contract)))
        self.assertIn("app.json", errors); self.assertIn("cron.jobs", errors)
        self.assertNotIn("cron.jobs", " ".join(asyncio.run(checks.check_outputs(env, contract))))  # tệp thiếu chỉ hỏi một lần, vì đề có thể bảo bỏ
        self.assertEqual(asyncio.run(checks.check_outputs(env, contract, {"/app/config/app.json": hashlib.sha256("{hỏng".encode()).hexdigest()})), [])  # chép y nguyên từ đầu vào
        made |= {"app.json": "{}", "cron.jobs": "* * * * * x"}; self.assertEqual(asyncio.run(checks.check_outputs(env, contract)), [])

    def test_every_task(self):
        """Chạy trên mọi đề có trong máy (bỏ qua khi kiểm trong image): đề nào cần tệp thì phải rút được đường dẫn, và chưa đề nào cho sửa tại chỗ."""
        found = list((Path(__file__).parent.parent / "tasks").glob("*/*/instruction.md"))
        if not found: self.skipTest("không có thư mục tasks")
        for path in found:
            c = checks.build_contract(path.read_text(encoding="utf-8"))
            self.assertFalse(re.search(r"/app/output/[\w/.-]*\w\.\w{1,5}\b", path.read_text(encoding="utf-8")) and c.no_output, path.parent.name)
            self.assertTrue(c.no_output or c.files or c.folders, path); self.assertFalse(c.in_place, path)


class Clock(unittest.IsolatedAsyncioTestCase):
    """Đồng hồ: dưới 90 giây chỉ còn công cụ ghi kết quả, dưới 45 giây thì dừng, không gọi model nữa."""
    def loop(self, seconds: float, mode: str = "file") -> Loop:
        box = tools.Tools(None, mode, checks.build_contract("Ghi `/app/output/a.json`."), "", gateway("http://x"), lambda: seconds, Path(tempfile.mkdtemp()))
        return Loop(box, box.gateway, "đề", lambda: seconds, "auto")

    async def test_marks(self):
        names = lambda loop: [s["function"]["name"] for s in loop.offered()]
        self.assertIn("read_document", names(self.loop(300))); self.assertTrue(self.loop(300).thinks())
        self.assertEqual(names(self.loop(80)), ["run_code", "finish"]); self.assertEqual(names(self.loop(80, "web")), ["run_code", "post_requests", "finish"]); self.assertEqual(names(self.loop(80, "gui_x")), ["gui_action", "write_output", "finish"]); self.assertFalse(self.loop(80).thinks())
        loop = self.loop(40)
        with mock.patch.object(Loop, "prepare", mock.AsyncMock()), mock.patch.object(loop.gateway, "chat", mock.AsyncMock()) as chat: await loop.run()
        chat.assert_not_called()

    async def test_last_steps(self):
        """Sắp chạm trần số lượt cũng phải báo và chỉ còn công cụ ghi kết quả, dù thời gian còn nhiều."""
        loop = self.loop(400, "gui_x"); loop.tools.step = config.MAX_STEPS - config.CLOSING_STEPS - 1
        self.assertFalse(loop.closing)
        loop.tools.step += 1; self.assertTrue(loop.closing); self.assertEqual([s["function"]["name"] for s in loop.offered()], ["gui_action", "calculate", "write_output", "finish"])
        with FakeGateway([{"calls": [("gui_action", NOTE | {"actions": []})]}]) as fake:
            loop = LoopCase.loop(LoopCase(), fake, mode="gui_x"); loop.tools.step = config.MAX_STEPS - 4; await loop.step()
        self.assertIn("còn 3 lượt", loop.turns[-1].replies[0]["content"])

    def test_mode(self):
        """Không có dấu hiệu trong máy thì suy từ chữ trong đề."""
        agent = HarnessAgent(logs_dir=Path(tempfile.mkdtemp()), model_name=f"openai/{MODELS[1]}")
        pick = lambda text: agent.pick_mode(text, checks.build_contract(text))
        self.assertEqual([pick("Mở http://a.local:1/x"), pick("Dùng DISPLAY=:99"), pick("Gọi /v1/screenshot tại http://gui.local"), pick("Đọc tệp")], ["web", "gui_x", "gui_api", "file"])


class Model(unittest.IsolatedAsyncioTestCase):
    def test_arguments(self):
        self.assertEqual(parse_arguments('```json\n{"a": [1, 2,],}\n```'), {"a": [1, 2]}); self.assertEqual(parse_arguments('"{\\"a\\": 1}"'), {"a": 1}); self.assertIsNone(parse_arguments('{"a": ')); self.assertEqual(parse_arguments(""), {})

    def test_rescue(self):
        names = {"run_code", "finish"}
        for text in ('<tool_call>\n{"name": "run_code", "arguments": {"code": "print({1: 2})"}}\n</tool_call>', '<function=run_code><parameter=code>\nprint({1: 2})\n</parameter></function>', 'Tôi sẽ gọi {"name": "run_code", "parameters": {"code": "print({1: 2})"}}'): self.assertEqual([(c.name, c.args) for c in rescue_calls(text, names)], [("run_code", {"code": "print({1: 2})"})], text)
        self.assertEqual(rescue_calls('Kết quả {"name": "An", "arguments": {}} và {"a": 1}', names), [])

    async def test_limiter(self):
        limiter = Limiter({"swift": 1000, "flash": 1000}, rpm=3, concurrent=2)
        first = await limiter.acquire("swift", 800, 1)
        self.assertFalse(limiter.ready("swift", 300)); self.assertTrue(limiter.ready("flash", 300))  # token tính riêng từng model
        await limiter.acquire("flash", 100, 1)
        self.assertFalse(limiter.ready("flash", 10))  # đủ 2 lệnh đồng thời
        limiter.release(first, 100)
        self.assertTrue(limiter.ready("swift", 300))  # số thật thay số ước lượng
        await limiter.acquire("swift", 10, 1); limiter.active = 0
        self.assertFalse(limiter.ready("swift", 10))  # đủ 3 request trong phút
        with self.assertRaises(TimeoutError): await limiter.acquire("swift", 10, 0.3)

    async def test_switch_to_pro(self):
        """Lỗi thật đã gặp (b0001): nhiều đề hết giờ vì ngồi chờ hạn mức V Swift. Phải chờ lâu thì lượt đó sang V Pro; lệnh bị bỏ giữa chừng vẫn giữ chỗ."""
        limiter = Limiter({"swift": 1000, "pro": 1000}, rpm=99, concurrent=1)
        entry = await limiter.acquire("swift", 800, 1)
        self.assertGreater(limiter.delay("swift", 300), 55); self.assertEqual(limiter.delay("pro", 300), 0)
        limiter.release(entry, None, hold=True); self.assertFalse(limiter.ready("pro", 10))
        limiter.held = [0.0]; self.assertTrue(limiter.ready("pro", 10))
        for used, want in ((91_000, "pro"), (1_000, "swift")):
            with FakeGateway([{"calls": [("finish", NOTE | {"summary": ""})]}]) as fake:
                gate = gateway(fake.url); gate.limiter.spent["swift"].append([time.monotonic(), used])
                reply, _ = await gate.chat("swift", [{"role": "user", "content": "a"}], tools=SPECS)
            self.assertEqual(reply.kind, want)

    async def test_swift_covers_pro(self):
        """V Pro làm chính mà hết hạn mức thì V Swift làm thay lượt đó; còn hạn mức, hoặc cả hai cùng hết, thì vẫn là V Pro."""
        for pro, swift, want in ((73_000, 0, "swift"), (1_000, 0, "pro")):
            with FakeGateway([{"calls": [("finish", NOTE | {"summary": ""})]}]) as fake:
                gate = gateway(fake.url)
                for kind, used in (("pro", pro), ("swift", swift)): gate.limiter.spent[kind].append([time.monotonic(), used])
                reply, _ = await gate.chat("pro", [{"role": "user", "content": "a"}], tools=SPECS)
            self.assertEqual(reply.kind, want)

    async def test_shared_limit(self):
        """Vòng 1 mọi đề chung một bộ đếm; vòng 2 mỗi đề một bộ. Thứ tự VNPTAI_MODELS không ảnh hưởng việc chọn model."""
        self.assertIs(make_limiter(1), make_limiter(1)); self.assertIsNot(make_limiter(2), make_limiter(2))
        shared, order, clock, real = Limiter({"swift": 1000}, rpm=99, concurrent=9), [], [0.0], asyncio.sleep

        async def tick(seconds): clock[0] += seconds; await real(0)

        async def job(name):
            for _ in range(4): entry = await shared.acquire("swift", 400, 600); order.append((name, clock[0])); shared.release(entry, 400)
        with mock.patch("harness.model.asyncio.sleep", tick), mock.patch("harness.model.time.monotonic", lambda: clock[0]): await asyncio.gather(job("a"), job("b"))
        for _, t in order: self.assertLessEqual(sum(400 for _, u in order if t - 60 < u <= t), 1000)  # không phút nào vượt hạn mức
        gate = gateway("http://x"); gate.models.reverse(); names = dict(gate.names); gate.__post_init__(); gate.models.reverse(); self.assertEqual(gate.names, names)

    async def chat(self, script, text="chào", **kwargs):
        with FakeGateway(script) as fake:
            gate = gateway(fake.url, **kwargs)
            with mock.patch("asyncio.sleep", side_effect=lambda s, real=asyncio.sleep: real(min(s, 0.01))): reply, step = await gate.chat("swift", [{"role": "user", "content": text}], tools=SPECS, think=True)
            return reply, step, fake.requests, gate

    async def test_errors(self):
        done, err = {"calls": [("finish", NOTE | {"summary": ""})]}, lambda status, code, message: {"status": status, "error": {"code": code, "message": message}}
        reply, _, sent, _ = await self.chat([err(500, "internal_error", "invalid value for tool_choice"), done])
        self.assertIn("tool_choice", sent[0]); self.assertNotIn("tool_choice", sent[1])  # 500 vì tham số: bỏ tham số được nêu
        reply, _, sent, _ = await self.chat([err(503, "", "busy")] * 3 + [done])
        self.assertEqual([m["model"][-5:] for m in sent], ["swift", "swift", "swift", "flash"])  # đổi model sau 2 lần thử lại
        reply, _, sent, _ = await self.chat([err(403, "IDG-00000403", "no access"), done]); self.assertEqual(reply.kind, "flash")
        with self.assertRaises(ContextOverflow): await self.chat([err(400, "bad_request", "context length exceeded")])
        with self.assertRaises(GatewayDown) as down: await self.chat([err(400, "IDG-00000418", "Virtual key not found")])
        self.assertIsInstance(down.exception.original, openai.BadRequestError)
        reply, _, sent, _ = await self.chat([err(503, "", "busy")] * 14 + [done]); self.assertEqual((reply.calls[0].name, len(sent)), ("finish", 15))  # cả ba model cùng lỗi: chờ rồi thử lại, không bỏ đề
        with self.assertRaises(GatewayDown) as down: await self.chat([err(500, "internal_error", "oops")] * 40, seconds=60)  # gần hết giờ thì mới thôi
        self.assertIsInstance(down.exception.original, openai.InternalServerError)
        reply, _, sent, gate = await self.chat([{"calls": [("run_code", '{"code": "pri')], "finish": "length"}, done])
        self.assertEqual(gate.trajectory.data["steps"][0]["extra"]["cut_tool_calls"][0]["arguments"], {"_raw": '{"code": "pri'})  # phần đã nhận vẫn nằm trong trajectory
        self.assertEqual((reply.calls[0].name, len(sent)), ("finish", 2)); self.assertGreater(sent[1]["max_tokens"], sent[0]["max_tokens"])  # lệnh bị cắt thì không chạy

    async def test_slow_reasoning(self):
        """Suy luận quá giờ thì gọi lại không suy luận: gửi lại y hệt nhiều khả năng lại quá giờ, và mất cả đề."""
        sent = []
        with FakeGateway([{"calls": [("finish", NOTE | {"summary": ""})]}]) as fake:
            gate = gateway(fake.url, 140); real = gate.client.chat.completions.create

            async def create(**body):
                sent.append(body)
                if len(sent) == 1: raise openai.APITimeoutError(httpx.Request("POST", fake.url))
                return await real(**body)
            with mock.patch.object(gate.client.chat.completions, "create", create): await gate.chat("swift", [{"role": "user", "content": "chào"}], tools=SPECS, think=True)
        self.assertEqual(["extra_body" in b for b in sent], [True, False]); self.assertLess(sent[0]["timeout"], 140 - config.WRITE_ONLY_SECONDS + 1)  # chừa đủ giờ để ghi kết quả

    async def test_one_bad_request_is_not_an_outage(self):
        """Một nhóm trang lỗi mãi mà lệnh chạy song song vẫn được trả lời: báo lỗi luôn, không ngồi chờ như khi gateway sập."""
        def answer(body): return {"status": 500} if body["messages"][0]["content"] == "hỏng" else {"text": "ok", "delay": 0.2}
        async def nap(seconds, real=asyncio.sleep): await real(min(seconds, 0.1))
        with FakeGateway([answer] * 60) as fake, mock.patch("asyncio.sleep", nap):
            gate = gateway(fake.url)
            bad, good = await asyncio.gather(*(gate.chat("flash", [{"role": "user", "content": text}], purpose="read") for text in ("hỏng", "tốt")), return_exceptions=True)
        self.assertIsInstance(bad, GatewayDown); self.assertEqual(good[0].text, "ok"); self.assertLess(len(fake.requests), 12)  # type: ignore[index]
        left = [12]  # lượt chính thì vẫn chờ: gateway chập chờn mà bỏ cuộc là hỏng cả đề
        def flaky(body): bad = body["messages"][0]["content"] == "chính" and left[0] > 0; left[0] -= bad; return {"status": 500} if bad else {"text": "ok", "delay": 0.2}
        with FakeGateway([flaky] * 60) as fake, mock.patch("asyncio.sleep", nap):
            gate = gateway(fake.url)
            main, _ = await asyncio.gather(gate.chat("swift", [{"role": "user", "content": "chính"}]), gate.chat("flash", [{"role": "user", "content": "tốt"}], purpose="read"))
        self.assertEqual(main[0].text, "ok")

    async def test_rate_limit(self):
        with mock.patch.object(config, "LIMIT_MARGIN", 1):
            with FakeGateway([{"status": 429, "error": {"message": "limit"}}, {"calls": [("finish", NOTE | {"summary": ""})]}]) as fake:
                gate = gateway(fake.url); start = time.monotonic()
                await gate.chat("swift", [{"role": "user", "content": "a"}], tools=SPECS)
                self.assertGreater(time.monotonic() - start, 4.5)

    async def test_refused_request_costs_nothing(self):
        """Gateway từ chối bằng mã lỗi thì chưa tốn token; 429 là hạn mức cạn thật, 504 có thể đã chạy dở, nên vẫn giữ số ước lượng."""
        for status, low, high in ((503, 0, 0), (429, 9_000, 20_000), (504, 9_000, 20_000)):
            _, _, sent, gate = await self.chat([{"status": status, "error": {"message": "busy"}}, {"calls": [("finish", NOTE | {"summary": ""})]}], "a" * 28_000)
            self.assertEqual([m["model"][-5:] for m in sent], ["swift"] * 2); self.assertTrue(low <= gate.limiter.spent["swift"][0][1] <= high, status)

    async def test_secret_and_payload(self):
        with tempfile.TemporaryDirectory() as logs:
            with FakeGateway([{"text": "khóa là sk-bi-mat", "calls": [("finish", NOTE | {"summary": ""})], "reasoning": "nghĩ"}, {"status": 503, "error": {"message": "sk-bi-mat"}}, {"text": "ok"}]) as fake:
                gate = gateway(fake.url, logs=logs)
                reply, _ = await gate.chat("swift", [{"role": "user", "content": "a"}], tools=SPECS, think=True, parallel=False)
                with mock.patch("asyncio.sleep", side_effect=lambda s, real=asyncio.sleep: real(0)): await gate.chat("pro", [{"role": "user", "content": "a"}], think=True)
            self.assertEqual((fake.requests[0]["chat_template_kwargs"], fake.requests[0]["parallel_tool_calls"], fake.requests[-1]["reasoning_effort"]), ({"enable_thinking": True}, False, "medium"))
            self.assertEqual(reply.message()["reasoning_content"], "nghĩ")
            for f in Path(logs).iterdir(): self.assertNotIn("sk-bi-mat", f.read_text(encoding="utf-8"), f.name)
            self.assertEqual(gate.spent(), sum(sum(u) * (2 if n.endswith("swift") else 4) for n, u in gate.trajectory.usage.items()))

    async def test_trial_log(self):
        """Hai lượt chung tiến trình: nhật ký vào đúng thư mục từng lượt, kể cả từ luồng phụ, và không còn key."""
        async def trial(folder: Path) -> str:
            TRIAL.set((folder, "khoa-rieng"))
            await asyncio.sleep(0); await asyncio.to_thread(logging.getLogger("harness").warning, "lượt %s khoa-rieng", folder.name)
            return (folder / "harness.log").read_text(encoding="utf-8")
        logging.disable(logging.NOTSET)
        try: texts = await asyncio.gather(*(asyncio.create_task(trial(Path(tempfile.mkdtemp(suffix=name)))) for name in ("_a", "_b")))
        finally: logging.disable(logging.CRITICAL)
        for text, name in zip(texts, ("_a", "_b")): self.assertRegex(text, rf"^\S+ \S+ WARNING lượt \S+{name} \*\*\*\n$")

    def test_classify(self):
        self.assertEqual(classify(openai.APITimeoutError(request=httpx.Request('POST', 'http://a'))), "timeout"); self.assertEqual(classify(openai.APIConnectionError(request=httpx.Request('POST', 'http://a'))), "server")


class ToolRules(unittest.TestCase):
    def test_validate(self):
        args = {"code": "print(1)", "la": 1, "language": None}
        self.assertEqual(tools.validate(args, tools.RUN_CODE), ""); self.assertEqual(args, {"code": "print(1)", "note": ""})
        args = {"note": "", "actions": '[{"type": "click"}]'}
        self.assertEqual(tools.validate(args, tools.GUI), ""); self.assertIsInstance(args["actions"], list)
        self.assertIn("thiếu", tools.validate({"note": ""}, tools.RUN_CODE)); self.assertIn("số nguyên", tools.validate({"requests_file": "a", "expected_count": "hai"}, tools.POST) + "số nguyên")

    def test_write_guard(self):
        """Lỗi thật đã gặp (d5): bộ lọc chữ chặn nhầm 24 lần vì tên tệp `send_requests.json`. Giờ chỉ chặn khi lệnh ghi sắp được gửi, và nói rõ chặn cái gì."""
        for bad in (["-X", "POST", "http://a"], ["-XPUT", "http://a"], ["--request=DELETE", "http://a"], ["-s", "-d", "a=1", "http://a"], ["-sd", "a=1", "http://a"], ["--data-raw", "{}", "http://a"], ["-F", "a=@b", "http://a"]): self.assertTrue(guard.curl_writes(bad), bad)
        for good in (["-s", "http://a"], ["-X", "GET", "http://a"], ["-sG", "-d", "q=1", "http://a"], ["-H", "Accept: x", "-o", "send_requests.json", "http://a"], ["-fsSL", "-b", "sid=dT", "http://a"]): self.assertFalse(guard.curl_writes(good), good)
        with self.assertRaisesRegex(RuntimeError, "harness chặn POST http://127.0.0.1:9/mail"): guard.putrequest(http.client.HTTPConnection("127.0.0.1", 9), "POST", "/mail")

    def test_calculate_guard(self):
        self.assertEqual(tools.calc_error("import math\nprint(sum([1, 2]))"), "")
        for bad in ("import os", "open('/etc/passwd')", "().__class__", "from subprocess import run", "eval('1')", "x ="): self.assertTrue(tools.calc_error(bad), bad)

    def test_write_target(self):
        mail = lambda to, body, **more: tools.write_target({"url": "http://a/mail/send", "data": {"to": to, "subject": "Lịch", "body": body, **more}})
        self.assertEqual(mail("a@x.vn", "8h"), mail("A@x.vn ", "9h", in_reply_to="M-1")); self.assertNotEqual(mail("a@x.vn", "8h"), mail("b@x.vn", "8h"))
        refund = lambda sku, amount: tools.write_target({"url": "http://a/refunds", "data": {"order_id": "DH-1", "sku": sku, "amount": amount, "note": f"hoàn {amount}"}})
        self.assertEqual(refund("NC-1", "500"), refund("NC-1", "600")); self.assertNotEqual(refund("NC-1", "500"), refund("NC-2", "500"))
        price = lambda sku, value: tools.write_target({"url": "http://a/erp", "data": {"m": "hang-hoa", f"GB[{sku}]": value}})
        self.assertEqual(price("SP1", "5"), price("SP1", "6")); self.assertNotEqual(price("SP1", "5"), price("SP2", "5"))
        self.assertEqual(tools.write_target({"url": "u", "json": {"to": "a@x.vn", "n": 5}}), tools.write_target({"url": "u", "json": {"to": "a@x.vn"}}))

    def test_clip(self): self.assertLess(len(tools.clip("a" * 9000, 3000)), 3100)


class WebWrites(unittest.IsolatedAsyncioTestCase):
    """post_requests và finish trên môi trường giả: tệp chưa mở, gửi lần hai, soát trước và sau khi ghi."""
    def setUp(self):
        self.items, self.opened, self.sent = [], "", []

        async def execute(command, **_): return mock.Mock(stdout=self.opened if command.startswith("ls ") else json.dumps(self.items))

        async def helper(function, seconds=60, **payload): self.sent += payload["items"]; return [{"index": i, "status": 200, "url": "u", "message": "đã gửi", "pending": False} for i, _ in enumerate(payload["items"])]
        self.box = tools.Tools(mock.Mock(exec=execute), "web", checks.build_contract("Mở http://a:1/, ghi `/app/output/a.json`."), "", gateway("http://x"), lambda: 500, Path(tempfile.mkdtemp()))
        self.box.helper = helper

    async def post(self, *letters: tuple[str, str]):
        self.items = [{"url": "http://a:1/mail/send", "data": {"to": to, "body": body}} for to, body in letters]
        self.box.step += 1
        return await self.box.post_requests("p.json", len(letters))

    async def test_unopened_file(self):
        """Còn tệp trên web chưa mở thì báo ngay ở lần xem trước, một lần; tên tệp đã hiện trong danh sách không được tính là đã đọc."""
        self.box.web_files = {"http://a:1/tep/lich_ban.pdf": "lich_ban.pdf", "http://a:1/tep/b.pdf": "b.pdf"}; self.opened = "b.pdf\n"; self.box.seen_text = "Đính kèm: lich_ban.pdf"
        first = await self.post(("a@x.vn", "8h")); self.assertIn("lich_ban.pdf", first.body); self.assertNotIn("tep/b.pdf", first.body); self.assertIn("đọc các tệp chưa mở", first.next); self.assertEqual(self.sent, [])
        self.assertEqual((await self.post(("a@x.vn", "8h"))).status, "ok"); self.assertEqual(len(self.sent), 1)

    async def test_unopened_file_at_finish(self):
        self.box.web_files = {"http://a:1/tep/lich_ban.pdf": "lich_ban.pdf"}
        with mock.patch.object(checks, "check_outputs", mock.AsyncMock(side_effect=lambda *_: [])), mock.patch.object(tools.Tools, "outputs_text", mock.AsyncMock(return_value="{}")):
            texts = [(await self.box.finish("")).text() for _ in range(2)]
            self.box.review = "self"; asked = await self.box.finish("")
        self.assertIn("lich_ban.pdf", texts[0]); self.assertIn("hoàn thành", texts[1]); self.assertIn("soát lần cuối", asked.text())  # bước tự soát chỉ còn khi bật bằng --ak review=self

    async def test_unread_outside_files(self):
        """Đầu vào ngoài /app/files cũng phải được đọc: tài liệu tính theo tên tệp; nhật ký, cấu hình tính theo thư mục vì code thường mở cả thư mục."""
        self.box.app_files = [(1, p) for p in ("/app/ho_so/a.pdf", "/app/ho_so/b.pdf", "/app/logs/x.log.gz", "/app/logs/y.log", "/app/config/app.env", "/app/output/cu.pdf")]
        self.box.seen_text = "/app/ho_so/a.pdf glob('/app/logs/*')"; self.assertEqual(await self.box.unread(), ["/app/ho_so/b.pdf", "mọi tệp trong /app/config/"])

    async def test_finish_without_writing(self):
        """Lỗi thật đã gặp (d6): tính đúng mọi số rồi kết thúc mà chưa ghi gì lên phần mềm. Hỏi lại đúng một lần; đã ghi rồi thì không hỏi."""
        with mock.patch.object(checks, "check_outputs", mock.AsyncMock(side_effect=lambda *_: [])):
            first, second = await self.box.finish(""), await self.box.finish("")
            self.box.asked_write = False; await self.post(("a@x.vn", "8h")); await self.post(("a@x.vn", "8h")); sent = await self.box.finish("")
        self.assertIn("chưa có yêu cầu ghi nào", first.body); self.assertTrue(second.done); self.assertTrue(sent.done)

    async def test_second_letter(self):
        """Lỗi thật đã gặp (d5): đổi ý sau khi gửi, gửi thư thứ hai cho cùng người. Chặn lần đầu, kể cả khi đã dùng hết hai lần xem trước; người khác thì không chặn."""
        letters = [("a@x.vn", "8h"), ("b@x.vn", "9h")]
        await self.post(*letters); self.assertEqual((await self.post(*letters)).status, "ok")
        await self.post(("c@x.vn", "8h")); self.assertEqual((await self.post(("c@x.vn", "8h"))).status, "ok")
        self.assertEqual((await self.post(("d@x.vn", "8h"))).status, "ok"); self.assertEqual(len(self.sent), 4)
        held = await self.post(("a@x.vn", "10h"), ("e@x.vn", "8h")); self.assertEqual((held.status, len(self.sent)), ("warning", 4)); self.assertIn("mục 1", held.body); self.assertNotIn("mục 2", held.body); self.assertIn("8h", held.body); self.assertIn("lần HAI", held.next)
        self.assertEqual((await self.post(("a@x.vn", "10h"), ("e@x.vn", "8h"))).status, "ok"); self.assertEqual(len(self.sent), 6)  # model vẫn quyết gửi thì gửi

    async def test_revised_draft(self):
        """Đã dùng hết hai lần xem trước mà còn sửa tiếp thì bản sửa vẫn phải được xem; gửi lần lượt từng người thì không bị chặn thêm."""
        for body in ("8h", "9h", "10h"): self.assertEqual((await self.post(("a@x.vn", body))).status, "warning", body)
        self.assertEqual((await self.post(("b@x.vn", "10h"))).status, "warning"); self.assertEqual(self.sent, [])  # đổi cả người nhận
        self.assertEqual((await self.post(("b@x.vn", "10h"))).status, "ok"); self.assertEqual(len(self.sent), 1)
        for to in ("c@x.vn", "d@x.vn"): self.assertEqual((await self.post((to, "8h"))).status, "ok")
        self.assertEqual((await self.post(("e@x.vn", "8h"), ("f@x.vn", "8h"))).status, "warning"); self.box.seconds_left = lambda: 60
        self.assertEqual((await self.post(("e@x.vn", "9h"), ("f@x.vn", "8h"))).status, "ok")  # sắp hết giờ thì bản sửa được gửi luôn, không tốn thêm lượt

    async def test_preview_shows_everything(self):
        """Bản xem trước phải đủ mọi dòng 'nhãn: giá trị' của mọi thư, mọi dòng hàng của đơn; null gửi đi thành ô trống; hai thư cùng người thì nhắc."""
        body = lambda i: "Kính gửi quý khách, " + "chúng tôi đã nhận được yêu cầu và xin trả lời như sau. " * 12 + f"\nMã phiếu: BH-{i}\nHạn bảo hành: 2026-09-{i:02}\nTrân trọng"
        seen = (await self.post(*((f"k{i}@x.vn", body(i)) for i in range(1, 26)))).body
        for i in range(1, 26): self.assertIn(f"Hạn bảo hành: 2026-09-{i:02}", seen)
        self.assertIn("rút gọn", seen); self.assertNotIn("cùng một người", seen)
        self.assertIn("cùng một người", (await self.post(("a@x.vn", "1"), ("b@x.vn", "2"), ("a@x.vn", "3"))).body)
        self.items = [{"url": "http://a:1/don", "json": {"dong": [{"sku": f"SP-{i}", "sl": i} for i in range(10)]}}, {"url": "http://a:1/duyet", "data": {"ma": "DN-1", "ly_do": None}}]; self.box.step += 1
        seen = await self.box.post_requests("p.json", 2); self.assertIn("SP-9", seen.body); self.assertNotIn("null", seen.body)
        await self.box.post_requests("p.json", 2); self.assertEqual(self.sent[-1]["data"], {"ma": "DN-1", "ly_do": ""})

    async def test_third_batch_is_previewed(self):
        """Đã xem trước hai lần rồi thì cả lô mới vẫn phải được xem, trừ khi sắp hết giờ."""
        for batch in ("ab", "cd"):
            for _ in range(2): await self.post(*((f"{c}@x.vn", "8h") for c in batch))
        self.assertEqual(len(self.sent), 4)
        self.assertEqual((await self.post(("e@x.vn", "8h"), ("f@x.vn", "8h"))).status, "warning"); self.assertEqual(len(self.sent), 4)
        await self.post(("e@x.vn", "8h"), ("f@x.vn", "8h")); self.assertEqual(len(self.sent), 6)
        self.box.seconds_left = lambda: 60; self.assertEqual((await self.post(("g@x.vn", "8h"), ("h@x.vn", "8h"))).status, "ok")
        self.box.seconds_left = lambda: 400; self.box.step = config.MAX_STEPS - 1; self.assertEqual((await self.post(("i@x.vn", "8h"), ("k@x.vn", "8h"))).status, "ok")  # xem trước ở lượt cuối là không bao giờ gửi

    async def test_record_by_record_batches(self):
        """Model gửi từng bản ghi, mỗi bản ghi hai yêu cầu: chỉ các lô đầu phải xem trước, không tốn gấp đôi số lượt cho cả đề."""
        states = []
        for i in range(8):
            pair = ((f"a{i}@x.vn", "8h"), (f"b{i}@x.vn", "8h")); states.append((await self.post(*pair)).status)
            if states[-1] == "warning": await self.post(*pair)
        self.assertEqual((states, len(self.sent)), (["warning"] * config.BATCH_PREVIEWS + ["ok"] * (8 - config.BATCH_PREVIEWS), 16))

    async def test_draft_is_shown_with_the_code(self):
        """Đã ghi được một lô thì lô sau được xem trước ngay trong kết quả của run_code tạo ra tệp, rồi gửi luôn; lô đầu và tệp không phải yêu cầu ghi thì như cũ."""
        async def execute(command, **_): return mock.Mock(stdout=f"{tools.WORK}/p.json\n" if command.startswith("find ") else "@hx 0\nxong" if "base64" in command else json.dumps(self.items))
        self.box.env.exec = execute

        async def draft(*letters): self.items = [{"url": "http://a:1/mail/send", "data": {"to": to, "body": "8h"}} for to in letters]; self.box.step += 1; return await self.box.run_code("save_json(p, 'p')")
        self.assertEqual((await draft("a@x.vn", "b@x.vn")).status, "ok"); self.assertEqual([(await self.box.post_requests("p.json", 2)).status for _ in range(2)], ["warning", "ok"])
        seen = await draft("c@x.vn", "d@x.vn"); self.assertEqual((seen.status, len(self.sent)), ("warning", 2)); self.assertIn("xong", seen.body); self.assertIn("d@x.vn", seen.body); self.assertIn("post_requests", seen.next)
        for other in "ge": self.assertEqual((await draft("c@x.vn", f"{other}@x.vn")).status, "warning")  # sửa bản vừa xem thì bản sửa cũng được xem
        self.assertEqual((await self.box.post_requests("p.json", 2)).status, "ok"); self.assertEqual([i["data"]["to"] for i in self.sent[2:]], ["c@x.vn", "e@x.vn"])
        self.assertEqual((await draft("h@x.vn", "i@x.vn")).status, "warning"); self.assertEqual((await self.box.post_requests("p.json", 2)).status, "ok")  # các bản sửa của lô trước không ăn vào số lô được xem trước
        self.items = [{"url": "http://a:1/don/1", "text": "Đơn 1"}, {"url": "http://a:1/don/2", "text": "Đơn 2"}]; self.box.step += 1; self.assertEqual((await self.box.run_code("save_json(links, 'p')")).status, "ok")  # danh sách liên kết
        self.items = [{"url": "http://a:1/api/1", "status": 200, "json": {"ma": "1"}}]; self.assertIsNone(await self.box.next_draft("s"))  # kết quả fetch_page của một API
        self.items = [{"url": "http://a:1/x", "data": ["a"], "json": {}}]; self.assertIsNone(await self.box.next_draft("s"))  # tệp lạ không được làm hỏng kết quả của code đã chạy xong

    async def test_draft_never_unlocks_unseen_or_second_write(self):
        """Xem trước kèm run_code không được mở đường cho lô chưa ai xem, cũng không thay lần cảnh báo ghi lần hai của post_requests."""
        async def execute(command, **_): return mock.Mock(stdout=f"{tools.WORK}/p.json\n" if command.startswith("find ") else "@hx 0\nxong" if "base64" in command else json.dumps(self.items))
        self.box.env.exec = execute

        async def draft(to, body): self.items = [{"url": "http://a:1/mail/send", "data": {"to": x, "body": body}} for x in to]; self.box.step += 1; return (await self.box.run_code("save_json(p, 'p')")).status
        await draft(["a@x.vn"], "8h"); self.assertEqual([(await self.box.post_requests("p.json", 1)).status for _ in range(2)], ["warning", "ok"])
        self.assertEqual(await draft(["a@x.vn"], "9h"), "ok"); seen = await self.box.post_requests("p.json", 1); self.assertEqual(seen.status, "warning"); self.assertIn("lần HAI", seen.next); self.assertEqual(len(self.sent), 1)
        self.setUp(); self.box.env.exec = execute
        await draft(["a@x.vn"], "8h"); self.assertEqual([(await self.box.post_requests("p.json", 1)).status for _ in range(2)], ["warning", "ok"])
        for i in range(config.MAX_PREVIEWS + 1): await draft(["b@x.vn", "c@x.vn"], f"bản {i}")
        self.assertEqual((await self.box.post_requests("p.json", 2)).status, "warning"); self.assertEqual(len(self.sent), 1)

    async def test_endless_revision_is_sent(self):
        """Lần nào gọi cũng viết khác đi thì sau MAX_PREVIEWS lần xem trước phải gửi, vì không gửi gì là hỏng cả đề; sắp hết giờ thì gửi sớm hơn."""
        seen = [(await self.post(("a@x.vn", f"bản {i}"))).status for i in range(config.MAX_PREVIEWS + 1)]
        self.assertEqual((seen, len(self.sent)), (["warning"] * config.MAX_PREVIEWS + ["ok"], 1))
        await self.post(("b@x.vn", "1"), ("c@x.vn", "1")); self.box.seconds_left = lambda: 60
        self.assertEqual((await self.post(("b@x.vn", "2"), ("c@x.vn", "2"))).status, "ok")

    async def test_rejected_then_corrected(self):
        """Bản bị từ chối, bản sửa cho đúng đối tượng đó đã ghi được: không còn báo là việc chưa xong."""
        entry = lambda ma, state, tien, step=1: {"url": "u", "state": state, "status": 400, "message": "", "sent": "", "step": step, "target": tools.write_target({"url": "http://a:1/x", "data": {"ma": ma, "tien": tien}})}
        self.box.ledger = {"1": entry("DN-1", "failed", 5), "2": entry("DN-1", "ok", 6, 2), "3": entry("DN-2", "failed", 5)}
        self.assertIn("1 mục chưa xong", self.box.ledger_text())
        self.box.ledger = {"1": entry("DN-1", "ok", 5), "2": entry("DN-1", "failed", 6)}; self.assertIn("1 mục chưa xong", self.box.ledger_text())  # việc khác trên cùng mã đã ghi TRƯỚC đó không che được bản hỏng

    async def test_review_after_sending(self):
        """Đã ghi web thì lần soát cuối chỉ nói về tệp kết quả, kèm danh sách đã ghi; chưa ghi gì thì soát như cũ."""
        self.box.review = "self"
        with mock.patch.object(tools.Tools, "outputs_text", mock.AsyncMock(return_value="{}")):
            before = await self.box.last_look("")
            await self.post(("a@x.vn", "8h")); await self.post(("a@x.vn", "8h")); after = await self.box.last_look("")
        assert before and after
        self.assertIn("Nghi chỗ nào thì kiểm", before.next); self.assertIn("KHÔNG rút lại được", after.next); self.assertIn("a@x.vn", after.body)


class LoopCase(unittest.IsolatedAsyncioTestCase):
    """Khung chung: vòng lặp thật, gateway giả, công cụ trả kết quả dựng sẵn."""
    def loop(self, fake: FakeGateway, results=(), mode: str = "file", **options) -> Loop:
        box, left = tools.Tools(None, mode, checks.build_contract("Ghi `/app/output/a.json`."), "", gateway(fake.url), lambda: 500, Path(tempfile.mkdtemp())), list(results)

        async def call(name, args, raw=""): box.step += 1; return left.pop(0) if left else tools.Result("ok", "đã chạy", script=f"{tools.WORK}/step_{box.step}.py" if name == "run_code" else "")
        box.call = call  # type: ignore[method-assign]
        return Loop(box, box.gateway, "đề", lambda: 500, options.pop("think", "auto"), **options)


class Planner(LoopCase):
    RULES = "QUY ƯỚC BÁO CÁO\nÁp dụng từ 01/01/2026\nĐiều 1. Đơn được tính.\nĐiều 2. Kỳ báo cáo.\nĐiều 3. Phiếu lập sau ngày khóa sổ trừ vào tháng lập phiếu."

    def test_is_rules(self):
        """Nhận quy chế ghi "Điều 1." lẫn "1."; bảng dữ liệu, thư ngắn, quy chế chỉ được nhắc tên thì không."""
        for text in (self.RULES, "CHÍNH SÁCH HOÀN TIỀN\n1. Hạn đổi trả\n2) Mức hoàn\n3. Ngoại lệ"): self.assertTrue(tools.is_rules(text), text)
        for text in ("ma;ten;gia\n1. a\n2. b\n3. c", "Quy chế mới gửi kèm thư này.", "HÓA ĐƠN\n" + "x" * 400 + "\nquy chế\n1. a\n2. b\n3. c"): self.assertFalse(tools.is_rules(text), text)

    async def test_plan_stays_in_first_message(self):
        """Phiếu lập một lần bằng V Pro, bảng tính không gửi kèm, và còn nguyên sau khi rút lịch sử."""
        with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"})]}] * 6, planner={"text": "- phiếu của đơn tháng 8 lập trong tháng 9: TRỪ vào tháng 9"}) as fake:
            loop = self.loop(fake); loop.tools.pin("/app/files/quy_uoc.pdf", self.RULES); loop.tools.pin("/app/files/gia.xlsx", "SHEET giá")
            await loop.make_plan()
            for _ in range(5): await loop.step()
            loop.compact(); await loop.step()
        asked = fake.plans[0]["messages"][1]["content"]
        self.assertEqual(len(fake.plans), 1); self.assertTrue(fake.plans[0]["model"].endswith("pro"))
        self.assertIn("Điều 3", asked); self.assertNotIn("SHEET", asked)
        for body in fake.requests:
            first = body["messages"][1]["content"]
            self.assertIn("TRỪ vào tháng 9", first); self.assertIn("Điều 3", first)

    async def test_plan_when_rules_come_late(self):
        """Quy chế là bản scan, đọc xong mới có chữ: lập phiếu ở lượt kế. Tối đa MAX_PLANS lần; không có quy chế hoặc tắt thì không gọi."""
        with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"})]}] * 9) as fake:
            loop = self.loop(fake); await loop.step(); self.assertEqual(fake.plans, [])
            for i in range(4): loop.tools.pin(f"/app/files/quy_che_{i}.pdf", self.RULES); await loop.step()
            self.assertEqual(len(fake.plans), config.MAX_PLANS)
            again = self.loop(fake)
            for _ in range(3): again.tools.pin("/app/files/quy_che.pdf", self.RULES); await again.step()
            self.assertEqual(len(fake.plans), config.MAX_PLANS + 1)  # mở lại đúng quy chế đã ghim thì không lập phiếu lần nữa
            off = self.loop(fake, planner="off"); off.tools.pin("/app/files/quy_che.pdf", self.RULES); await off.step()
            self.assertEqual(len(fake.plans), config.MAX_PLANS + 1)

    async def test_slow_or_broken_planner(self):
        """V Pro chậm hoặc hỏng thì bỏ qua, vòng lặp vẫn chạy và không có mục phiếu rỗng."""
        for bad in ({"text": "x", "delay": 3}, {"text": ""}, {"status": 401, "error": {"code": "x", "message": "y"}}):
            with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"})]}], planner=bad) as fake, mock.patch.object(config, "PLAN_SECONDS", 0.5):
                loop, start = self.loop(fake), time.monotonic()
                loop.tools.pin("/app/files/quy_che.pdf", self.RULES); await loop.step(); seconds = time.monotonic() - start
            self.assertLess(seconds, 2.5, bad); self.assertEqual(len(fake.requests), 1)
            self.assertNotIn("# Phiếu nhắc", fake.requests[0]["messages"][1]["content"])


class History(LoopCase):
    CODE = "\n".join(f"dong_{i} = tinh({i})" for i in range(200))

    async def test_old_turns_shrink(self):
        """Lỗi thật đã gặp (d1): rút lịch sử làm mất số đã tính. Giờ lượt cũ còn đầu code, đường dẫn tệp đã lưu, đầu và đuôi kết quả; ba lượt gần nhất nguyên vẹn; cặp lệnh/kết quả khớp."""
        body = "dữ liệu " * 400 + "q4: 513658000"
        results = [tools.Result("ok", "đã chạy", body, script=f"{tools.WORK}/step_{i}.py") for i in range(1, 6)]
        with FakeGateway([{"calls": [("run_code", {"note": f"số {i}", "code": self.CODE})]} for i in range(6)]) as fake, mock.patch.object(config, "COMPACT_AT", 10**6):
            loop = self.loop(fake, results)
            for _ in range(6): await loop.step()
        last = fake.requests[5]["messages"]
        asked, answers = [c for m in last for c in m.get("tool_calls", [])], [m for m in last if m["role"] == "tool"]
        self.assertEqual([c["id"] for c in asked], [m["tool_call_id"] for m in answers])
        for i, (call, answer) in enumerate(zip(asked, answers)):
            args, text = json.loads(call["function"]["arguments"]), answer["content"]
            self.assertEqual(args["note"], f"số {i}"); self.assertIn("q4: 513658000", text)
            if i >= 2: self.assertEqual(args["code"], self.CODE); self.assertIn(body, text); continue
            self.assertLess(len(args["code"]), 500); self.assertLess(len(text), 1_500)
            for part in ("dong_0", tools.CUT, f"step_{i + 1}.py"): self.assertIn(part, args["code"])
            self.assertIn(f"step_{i + 1}.out", text)

    async def test_unpinned_document_is_kept(self):
        """Tài liệu dài không ghim được chỉ có ở kết quả đọc, nên không cắt; rút hẳn thì dòng lịch sử còn đường dẫn."""
        text = "điều khoản " * 500
        with FakeGateway([{"calls": [("read_document", NOTE | {"path": "a.pdf"})]}] + [{"calls": [("run_code", NOTE | {"code": "print(1)"})]}] * 5) as fake:
            loop = self.loop(fake, [tools.Result("ok", "đọc 1 tệp", text, ["/tmp/work/doc_1.md"], keep=True)])
            for _ in range(6): await loop.step()
            self.assertIn(text.strip(), [m for m in fake.requests[5]["messages"] if m["role"] == "tool"][0]["content"])
            loop.compact(); self.assertIn("/tmp/work/doc_1.md", "\n".join(loop.history))

    async def test_same_reply_after_failure(self):
        """Trong cùng một câu trả lời, lệnh trước hỏng hoặc mới chỉ xem trước thì finish và post_requests phía sau chưa được chạy."""
        for first, second, runs in (("error", "finish", 1), ("warning", "post_requests", 1), ("ok", "finish", 2)):
            with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"}), (second, NOTE | ({"summary": ""} if second == "finish" else {"requests_file": "p.json", "expected_count": 1}))]}]) as fake:
                loop = self.loop(fake, [tools.Result(first, "x")]); await loop.step()
            self.assertEqual(loop.tools.step, runs, (first, second)); self.assertEqual("chưa chạy" in loop.turns[0].replies[1]["content"], runs == 1)
        for first, second, runs, ask in (("warning", "post_requests", 2, ""), ("warning", "post_requests", 1, prompts.SECOND_WRITE), ("warning", "finish", 1, ""), ("error", "post_requests", 1, "")):  # sắp hết giờ: lô vừa xem trước thì gửi luôn, trừ khi nó ghi lần hai cho cùng đối tượng; finish thì vẫn phải chờ
            with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"}), (second, NOTE | ({"summary": ""} if second == "finish" else {"requests_file": "p.json", "expected_count": 1}))]}]) as fake:
                loop = self.loop(fake, [tools.Result(first, "x", next=ask)]); loop.left = lambda: 80; await loop.step()
            self.assertEqual(loop.tools.step, runs, (first, second))

    async def test_first_decision_is_reasoned(self):
        """Cú bấm Duyệt đầu tiên rơi vào lượt tắt suy luận thì bị giữ lại một lần; 'Chờ duyệt' là trạng thái nên không tính. Ghi nhớ của đề màn hình giữ được cả quy chế dài."""
        click = lambda label: {"calls": [("gui_action", {"note": "quy chế " * 200 + "HẾT", "actions": [{"type": "click", "mark": 1, "label": label}]})]}
        with FakeGateway([click("Chờ duyệt"), click("Chờ duyệt"), click("Duyệt"), click("Duyệt")]) as fake:
            loop = self.loop(fake, mode="gui_x"); ran = []
            for _ in range(4): await loop.step(); ran.append(loop.tools.step)
            self.assertEqual(["chat_template_kwargs" in r for r in fake.requests][1:], [False, False, True])
        self.assertEqual(ran, [1, 2, 2, 3]); self.assertIn("CHƯA bấm", loop.turns[2].replies[0]["content"]); self.assertIn("HẾT", loop.turns[0].log[0])

    async def test_compacted_line_keeps_result(self):
        with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"})]}] * 5) as fake:
            loop = self.loop(fake, [tools.Result("ok", "đã chạy", "x" * 900 + "\nq4: 513658000", script="/tmp/work/step_1.py")])
            for _ in range(5): await loop.step()
            loop.compact()
        for part in ("/tmp/work/step_1.py", "q4: 513658000"): self.assertIn(part, loop.history[0])
        self.assertLess(len(loop.history[0]), 600)

    async def test_gui_compacts_sooner(self):
        """Lỗi thật đã gặp (g2): đề màn hình không bao giờ chạm mức rút 20.000 token nên tốn gấp đôi token. Đề khác vẫn theo mức cũ."""
        for mode, want in (("gui_x", True), ("file", False)):
            with FakeGateway([{"calls": [("calculate" if mode == "gui_x" else "run_code", {"note": f"ghi nhớ {i}", "code": "print(1)"})]} for i in range(5)]) as fake, mock.patch.object(config, "GUI_COMPACT_AT", 10):
                loop = self.loop(fake, mode=mode)
                for _ in range(5): await loop.step()
            self.assertEqual("ghi nhớ 0" in "\n".join(loop.history), want, mode)

    async def test_repeated_notes_do_not_pile_up(self):
        """Ghi nhớ nào cũng chép lại cả quy chế và bảng thì lịch sử chỉ giữ một bản; câu ngắn trùng nhau giữa hai bản ghi thì không mất."""
        rules, row = "Quy chế: " + "; ".join(f"Điều {i}: phiếu trên {i}5.000.000 đồng phải có dấu đỏ" for i in range(8)), lambda i: f"PC-{i} số tiền {i}.000.000. Không có chữ ký giám đốc."
        with FakeGateway([{"calls": [("gui_action", {"note": note, "actions": []})]} for i in range(6) for note in (f"{rules}\n{row(i)}",)]) as fake:
            loop = self.loop(fake, mode="gui_x")
            for _ in range(6): await loop.step()
            loop.compact(1)
        text = "\n".join(loop.history); self.assertEqual(text.count("Điều 7:"), 1)
        for i in range(5): self.assertIn(row(i), text)

    async def test_odd_actions_do_not_crash(self):
        """actions sai kiểu là lỗi tham số để model gọi lại, không được làm sập cả đề ở chỗ chặn cú bấm đầu tiên."""
        with FakeGateway([{"calls": [("gui_action", NOTE | {"actions": bad})]} for bad in ([], True, 1)]) as fake:
            loop = self.loop(fake, mode="gui_x")
            for _ in range(3): await loop.step()
        self.assertEqual(loop.tools.step, 3)

    async def test_reasoning_that_times_out(self):
        """Lượt xin suy luận mà quá giờ, phải gọi lại không suy luận: cú bấm Duyệt vẫn bị giữ lại; quá giờ ba lần thì thôi xin suy luận."""
        with FakeGateway([{"calls": [("gui_action", NOTE | {"actions": [{"type": "click", "mark": 1, "label": "Duyệt"}]})]}]) as fake:
            loop = self.loop(fake, mode="gui_x"); real = loop.gateway.client.chat.completions.create

            async def create(**body):
                if "extra_body" in body: raise openai.APITimeoutError(httpx.Request("POST", fake.url))
                return await real(**body)
            with mock.patch.object(loop.gateway.client.chat.completions, "create", create): await loop.step()
        self.assertEqual((loop.gateway.slow, loop.tools.step), (1, 0)); self.assertIn("CHƯA bấm", loop.turns[0].replies[0]["content"])
        self.assertTrue(loop.thinks()); loop.gateway.slow = 3; self.assertFalse(loop.thinks())

    async def test_image_leaves_what_was_read(self):
        """Lỗi thật đã gặp (d5): ảnh thông báo ngày nghỉ bị bỏ sau một lượt, model đọc lại ba lần rồi vẫn đoán. Giờ phần đã đọc được ở lại; chưa có suy luận nào thì giữ ảnh thêm."""
        picture = documents.data_url(Image.new("RGB", (64, 64), "white"))
        images = lambda body: sum(p["type"] == "image_url" for m in body["messages"] if isinstance(m["content"], list) for p in m["content"])
        run = lambda reasoning: {"calls": [("run_code", NOTE | {"code": "print(1)"})], "reasoning": reasoning}
        for reasoning, want in (("Ngày 07/06/2026 nghỉ lễ", [1, 0, 0, 0]), ("", [1, 1, 1, 0])):
            look = {"calls": [("read_document", NOTE | {"path": "a.png"})], "reasoning": "mở ảnh"}
            with FakeGateway([look, run(reasoning), *[run("tính")] * 3]) as fake:
                loop = self.loop(fake, [tools.Result("ok", "đọc 1 tệp", "(xem ảnh)", images=[picture])])
                for _ in range(5): await loop.step()
                loop.compact()
            self.assertEqual([images(b) for b in fake.requests[1:]], want, reasoning)
            for text in (json.dumps(fake.requests[3]["messages"], ensure_ascii=False), "\n".join(loop.history)): self.assertEqual("07/06/2026" in text, bool(reasoning))

    async def test_same_decision_is_still_visible(self):
        """Kết luận dài giống hệt nhau ở nhiều bản ghi: dòng cũ vẫn phải cho thấy bản ghi đó có kết luận, và bản đầy đủ còn ở dòng cuối."""
        same = "Đủ chứng từ, có dấu đỏ và chữ ký; không quá hạn tại ngày lập; tổng nợ sau đơn không vượt hạn mức; " * 2 + "Quyết định: DUYỆT, đã bấm và màn hình báo xong."
        with FakeGateway([{"calls": [("gui_action", {"note": f"Đơn DH-{i}. {same}", "actions": []})]} for i in range(5)]) as fake:
            loop = self.loop(fake, mode="gui_x")
            for _ in range(5): await loop.step()
            loop.compact(1)
        self.assertEqual("\n".join(loop.history).count("Quyết định: DUYỆT"), 1)
        for i in range(3): self.assertRegex(loop.history[i], rf"Đơn DH-{i}\. \[Đủ chứng từ.* trùng nguyên văn")


class SmallFixes(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def box(env, mode: str) -> tools.Tools: return tools.Tools(env, mode, checks.build_contract(""), "", gateway("http://x"), lambda: 500, Path(tempfile.mkdtemp()))

    def test_review_is_off(self):
        agent = HarnessAgent(logs_dir=Path(tempfile.mkdtemp()), model_name=f"openai/{MODELS[1]}")
        self.assertEqual((agent.review, self.box(None, "file").review), ("off", "off"))

    async def test_cut_code_is_refused(self):
        """Model chép lại đoạn code đã cắt trong lịch sử, hoặc chỉ gửi chú thích: báo ngay, không chạy dở."""
        box = self.box(mock.Mock(exec=mock.AsyncMock(side_effect=AssertionError("không được chạy"))), "file")
        for code, language in ((f"a = 1\n{tools.CUT}, đủ ở /tmp/work/step_3.py", "python"), ("# chạy lại step_3", "python"), ("\n", "python"), (f"ls\n{tools.CUT}", "bash")):
            result = await box.run_code(code, language)
            self.assertEqual(result.status, "error", code); self.assertIn("/tmp/work/step_", result.next)

    async def test_reread_changed_file(self):
        """Đọc lại tệp vừa sửa phải thấy nội dung mới; tệp kết quả không được ghim; quy chế trong /app/files chỉ tải một lần."""
        now = {"text": "", "path": ""}
        env = mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: Path(target).write_text(now["text"], encoding="utf-8")), exec=mock.AsyncMock(side_effect=lambda command, **_: mock.Mock(stdout=now["path"] + "\n")))
        box = self.box(env, "file")
        for path, fresh in (("/app/output/a.txt", True), ("/app/config/a.txt", True), ("/app/files/a.txt", False)):
            now |= {"path": path, "text": "bản cũ"}; await box.read_document(path); now["text"] = "bản mới"
            self.assertIn("bản mới" if fresh else "bản cũ", (await box.read_document(path)).body, path)
        self.assertNotIn("/app/output/a.txt", box.pinned); self.assertEqual(box.pinned["/app/config/a.txt"].strip(), "bản mới")

    async def test_changed_book_is_asked_once(self):
        """Bảng tính kết quả khác bản gốc cùng tên: finish nêu chỗ khác, hoặc nêu là chưa đổi gì, một lần rồi thôi; bản gốc lấy từ bản sao lúc đầu; không so được thì vẫn kết thúc."""
        def book(*names) -> bytes:
            made, raw = openpyxl.Workbook(), io.BytesIO(); made.worksheets[0].title = names[0]; [made.create_sheet(n) for n in names[1:]]; made.save(raw); return raw.getvalue()
        saved, in_place = "Sửa `/app/files/a.xlsx`, lưu `/app/output/a.xlsx`.", "Sửa trực tiếp vào `/app/files/a.xlsx`."
        for task, original, asked in ((saved, book("A", "B"), "mất sheet 'B'"), (saved, book("A"), checks.UNCHANGED), (saved, b"", ""), (in_place, book("A", "B"), "mất sheet 'B'"), (in_place, book("A"), "")):
            env = mock.Mock(exec=mock.AsyncMock(return_value=mock.Mock(stdout="")), download_file=mock.AsyncMock(side_effect=lambda source, target, original=original: Path(target).write_bytes(original if source.startswith("/tmp/") else book("A"))))
            box = tools.Tools(env, "file", checks.build_contract(task), task, gateway("http://x"), lambda: 500, Path(tempfile.mkdtemp())); box.before, box.seen_text = {"/app/files/a.xlsx": "x"}, "a.xlsx"
            with mock.patch.object(checks, "check_outputs", mock.AsyncMock(side_effect=lambda *_: [])), mock.patch.object(checks, "restore", mock.AsyncMock(return_value=[])): first, second = await box.finish(""), await box.finish("")
            self.assertEqual(first.done, not asked); self.assertIn(asked, first.body); self.assertTrue(second.done)
            self.assertIn(f"tar -xzOf {checks.BACKUP} app/files/a.xlsx", env.exec.await_args_list[0].args[0])

    async def test_book_is_compared_again_after_unchanged(self):
        """Lần đầu báo chưa đổi ô nào; model ghi lại mà làm mất sheet thì lần sau vẫn phải báo, rồi mới thôi."""
        def book(*names) -> bytes:
            made, raw = openpyxl.Workbook(), io.BytesIO(); made.worksheets[0].title = names[0]; [made.create_sheet(n) for n in names[1:]]; made.save(raw); return raw.getvalue()
        task, now = "Sửa `/app/files/a.xlsx`, lưu `/app/output/a.xlsx`.", [book("A", "B")]
        env = mock.Mock(exec=mock.AsyncMock(return_value=mock.Mock(stdout="")), download_file=mock.AsyncMock(side_effect=lambda source, target: Path(target).write_bytes(book("A", "B") if source.startswith("/tmp/") else now[0])))
        box = tools.Tools(env, "file", checks.build_contract(task), task, gateway("http://x"), lambda: 500, Path(tempfile.mkdtemp())); box.before, box.seen_text = {"/app/files/a.xlsx": "x"}, "a.xlsx"
        with mock.patch.object(checks, "check_outputs", mock.AsyncMock(side_effect=lambda *_: [])), mock.patch.object(checks, "restore", mock.AsyncMock(return_value=[])):
            self.assertIn(checks.UNCHANGED, (await box.finish("")).body); now[0] = book("A"); self.assertIn("mất sheet 'B'", (await box.finish("")).body); self.assertTrue((await box.finish("")).done)

    async def test_missing_book_is_not_compared(self):
        """Tệp kết quả chưa có thì finish chỉ báo thiếu, không tải về để so; có rồi thì lần sau vẫn so."""
        def book(*names) -> bytes:
            made, raw = openpyxl.Workbook(), io.BytesIO(); made.worksheets[0].title = names[0]; [made.create_sheet(n) for n in names[1:]]; made.save(raw); return raw.getvalue()
        task, found = "Sửa `/app/files/a.xlsx`, lưu `/app/output/a.xlsx`.", [""]
        env = mock.Mock(exec=mock.AsyncMock(side_effect=lambda command, **_: mock.Mock(stdout=found[0] if command.startswith("find ") else "")), download_file=mock.AsyncMock(side_effect=lambda source, target: Path(target).write_bytes(book("A", "B") if source.startswith("/tmp/") else book("A"))))
        box = tools.Tools(env, "file", checks.build_contract(task), task, gateway("http://x"), lambda: 500, Path(tempfile.mkdtemp())); box.before, box.seen_text = {"/app/files/a.xlsx": "x"}, "a.xlsx"
        with mock.patch.object(checks, "restore", mock.AsyncMock(return_value=[])):
            self.assertIn("chưa có /app/output/a.xlsx", (await box.finish("")).body); env.download_file.assert_not_awaited()
            found[0] = "/app/output/a.xlsx\n"; self.assertIn("mất sheet 'B'", (await box.finish("")).body)

    async def test_named_scan_is_copied(self):
        """Bảng chỉ có ở dạng ảnh mà đề nêu đích danh: model vừa xem ảnh, vừa có bản chép ghim lại, có ghi rõ là bản chép."""
        env = mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: Documents.page("BANG 1").image.save(target)), exec=mock.AsyncMock(side_effect=lambda command, **_: mock.Mock(stdout="/app/files/tham_quyen.png\n")))
        reader = lambda body: {"text": json.dumps({"pages": [{"index": 1, "printed_page": "", "text": "An ✓ Bình ✗"}]})}
        for text, pinned in (("Theo bảng `/app/files/tham_quyen.png`.", True), ("Đọc thư mục.", False)):
            with FakeGateway(reader=reader) as fake, mock.patch("shutil.which", return_value=None):
                box = tools.Tools(env, "file", checks.build_contract(text), text, gateway(fake.url), lambda: 500, Path(tempfile.mkdtemp())); seen = await box.read_document("/app/files/tham_quyen.png")
            self.assertTrue(seen.images); self.assertEqual("An ✓ Bình ✗" in box.pinned.get("/app/files/tham_quyen.png", ""), pinned)
            if pinned: self.assertIn("bản chép từ ảnh", box.pinned["/app/files/tham_quyen.png"])

    async def test_text_page_seen_as_image(self):
        """Xem lại dưới dạng ảnh một quy chế có lớp chữ: bản ghim không đổi, không lập phiếu nhắc lại."""
        env = mock.Mock(exec=mock.AsyncMock(side_effect=lambda command, **_: mock.Mock(stdout="/app/files/quy_che.pdf\n"))); box, text = self.box(env, "file"), Planner.RULES
        box.pin("/app/files/quy_che.pdf", text); box.new_rules = False
        with mock.patch.object(box, "load", mock.AsyncMock(return_value=[documents.Page("quy_che.pdf", 1, 1, text, Documents.page("A").image)])): seen = await box.read_document("/app/files/quy_che.pdf", as_image=True)
        self.assertTrue(seen.images); self.assertEqual((box.pinned["/app/files/quy_che.pdf"], box.new_rules), (text, False))

    async def test_long_folder_names_what_is_hidden(self):
        """Đọc cả thư mục quá dài: tệp đã ghim không lặp lại, tệp chưa hiện đủ phải được nêu tên."""
        sizes = {"/app/files/a.txt": 3_000, "/app/files/b.txt": 12_000, "/app/files/c.txt": 12_000}
        env = mock.Mock(upload_file=mock.AsyncMock(), download_file=mock.AsyncMock(side_effect=lambda source, target: Path(target).write_text("chữ " * (sizes[source] // 4), encoding="utf-8")), exec=mock.AsyncMock(side_effect=lambda command, **_: mock.Mock(stdout="\n".join(sizes))))
        box = self.box(env, "file"); seen = await box.read_document("/app/files")
        self.assertEqual(list(box.pinned), ["/app/files/a.txt"]); self.assertNotIn("## /app/files/a.txt", seen.body); self.assertIn("1 tệp đã ghim", seen.body)
        self.assertIn("CHƯA hiện đủ 2 tệp", seen.next); self.assertIn("c.txt", seen.next)

    async def test_rules_are_pinned_first(self):
        """Chỗ ghim không đủ cho cả thư mục: quy chế, rồi tệp đề nêu tên, rồi phụ lục được giữ; chứng từ đứng trước theo bảng chữ cái không được chiếm chỗ. Danh sách trong gói nén không chiếm chỗ ghim."""
        names = [f"/app/files/{n}" for n in ("a_phieu_1.txt", "a_phieu_2.txt", "a_phieu_3.txt", "bang.txt", "phu_luc.txt", "quy_che_kho.txt", "z.zip")]

        def fetch(source, target):
            if source.endswith(".zip"): zipfile.ZipFile(target, "w").close()
            else: Path(target).write_text(source + " chữ" * 1200, encoding="utf-8")
        env = mock.Mock(upload_file=mock.AsyncMock(), download_file=mock.AsyncMock(side_effect=fetch), exec=mock.AsyncMock(side_effect=lambda command, **_: mock.Mock(stdout="\n".join(names))))
        box = tools.Tools(env, "file", checks.build_contract(""), "Xem `bang.txt`.", gateway("http://x"), lambda: 500, Path(tempfile.mkdtemp()))
        one = tools.estimate_tokens([{"content": names[0] + " chữ" * 1200}])
        with mock.patch.object(config, "PIN_DOCUMENT", one * 2), mock.patch.object(config, "PIN_TOTAL", int(one * 3.5)): await box.read_document("/app/files")
        self.assertEqual([Path(p).name for p in box.pinned], ["quy_che_kho.txt", "bang.txt", "phu_luc.txt"])

    async def test_zoom(self):
        """Phóng to vùng màn hình: ảnh trả về là vùng đó, lớn hơn; vùng sai thì báo trước khi thao tác."""
        screen = Image.new("RGB", (1280, 800), "white"); ImageDraw.Draw(screen).rectangle((640, 0, 1279, 399), fill="red")
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: screen.save(target))), "gui_x")
        box.helper = mock.AsyncMock(return_value={"done": 0, "total": 0, "error": ""})  # type: ignore[method-assign]
        whole, part = await box.gui_action([]), await box.gui_action([], region=[0.5, 0, 1, 0.5])
        opened = Image.open(io.BytesIO(base64.b64decode(part.images[0].partition(",")[2])))
        red, green, _ = opened.getpixel((800, 500))  # type: ignore[misc]
        self.assertEqual(opened.size, (1600, 1000)); self.assertGreater(red, 240); self.assertLess(green, 20)
        self.assertIn("toàn màn hình", part.summary); self.assertNotIn("vùng", whole.summary)
        for bad in ([0.5, 0, 1], [0.8, 0, 0.2, 1], [640, 0, 1280, 360]): self.assertEqual((await box.gui_action([], region=bad)).status, "error", bad)
        self.assertEqual(box.helper.await_count, 2)  # vùng sai thì chưa thao tác gì
        box.helper.return_value = {"error": "bấm trượt", "done": 0, "total": 1}
        failed = await box.gui_action([], region=[0, 0, 0.5, 0.5])
        self.assertEqual(failed.images, whole.images)  # thao tác lỗi thì trả cả màn hình để tìm lại chỗ bấm
        box.helper.return_value = {"done": 0, "total": 0, "error": ""}
        self.assertEqual((await box.gui_action([], region=[500, 0, 1000, 500])).images, part.images)

    async def test_screen_coordinates(self):
        """Lỗi thật đã gặp (b_off): model trả tọa độ phần nghìn mà harness bấm như điểm ảnh, nên trượt 59 lần liền mà không bị chặn."""
        shots = [Image.new("RGB", (1280, 720), color) for color in ("white", "gray", "gray", "gray", "gray")]
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: shots.pop(0).save(target))), "gui_api")
        box.helper = mock.AsyncMock(return_value={"done": 1, "total": 1, "error": ""})  # type: ignore[method-assign]
        click = {"type": "click", "x": 276, "y": 308}  # liên kết quy chế nằm ở điểm ảnh x 244-457, y 212-228
        self.assertIn("chưa xem màn hình", (await box.gui_action([click])).summary); await box.gui_action([])
        self.assertEqual((await box.gui_action([click])).status, "ok")
        self.assertEqual(box.helper.await_args.kwargs["actions"], [{"type": "click", "x": 353, "y": 222}])  # type: ignore[union-attr]
        again = await box.gui_action([click]); self.assertEqual(again.status, "error"); self.assertIn("KHÔNG đổi", again.summary); self.assertTrue(again.images)
        for calm in ([], [{"type": "wait", "seconds": 1}]): self.assertEqual((await box.gui_action(calm)).status, "ok")
        calls = box.helper.await_count
        self.assertIn("ngoài 0..1000", (await box.gui_action([{"type": "click", "x": 1100, "y": 300}])).summary); self.assertEqual(box.helper.await_count, calls)


    async def test_marks_and_loops(self):
        """Lỗi thật đã gặp (b0001): bấm lệch một dòng rồi lặp A, B, A, B bằng đúng các cú bấm cũ. Bấm theo số thì trúng giữa chữ; làm lại y hệt trên màn hình cũ thì không chạy."""
        shots = [Image.new("RGB", (1280, 720), color) for color in ("white", "gray", "white", "gray", "white")]
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: shots.pop(0).save(target))), "gui_api")
        box.helper = mock.AsyncMock(return_value={"done": 1, "total": 1, "error": ""})  # type: ignore[method-assign]
        sent = lambda: box.helper.await_args.kwargs["actions"]  # type: ignore[union-attr]
        with mock.patch.object(documents, "find_labels", return_value=[("PC-4442", (100, 200, 160, 212))]):
            await box.gui_action([]); opened = await box.gui_action([{"type": "click", "mark": 1}])
            self.assertEqual(sent(), [{"type": "click", "x": 130, "y": 206}]); self.assertIn("bấm chữ 'PC-4442'", opened.summary)
            await box.gui_action([{"type": "click", "mark": 1, "x": 500}]); self.assertEqual(sent(), [{"type": "click", "x": 640, "y": 206}])  # ô trống cùng hàng với nhãn
            self.assertEqual((await box.gui_action([{"type": "click", "mark": 1}])).status, "ok"); await box.gui_action([{"type": "click", "mark": 1, "x": 700}])  # quay lại xem một lần nữa thì được
            calls = box.helper.await_count; again = await box.gui_action([{"type": "click", "mark": 1}])
            self.assertEqual((again.status, box.helper.await_count), ("error", calls)); self.assertIn("CHƯA làm", again.summary); self.assertIn("màn hình có đổi", again.summary); self.assertTrue(again.images)
            self.assertIn("không có số 9", (await box.gui_action([{"type": "click", "mark": 9}])).summary); self.assertIn("không nhận mark", (await box.gui_action([{"type": "type", "mark": 1, "text": "a"}])).summary)

    async def test_label_must_match(self):
        """Lỗi thật đã gặp (g1, g2): model bấm nhầm số của chữ khác. Chữ định bấm không khớp thì chưa bấm và báo số đúng."""
        words = {"1": (10, 10, "Mã lý do khi từ chối"), "2": (20, 20, "Duyệt phiếu"), "3": (30, 30, "Không duyệt"), "4": (40, 40, "PC-4441"), "5": (50, 50, "PC-4442 Hoàng Hồng Hạnh"), "6": (60, 60, "Châm sóc k")}
        for label, want in (("Duyệt phiếu", ["2"]), ("duyet phieu", ["2"]), ("Không duyệt", ["3"]), ("Duyệt", ["2"]), ("PC-4442", ["5"]), ("PC-4443", []), ("Chăm sóc khách", ["6"]), ("Xác nhận", [])): self.assertEqual(documents.find_marks(label, words), want, label)
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: Image.new("RGB", (1280, 720), "white").save(target))), "gui_api")
        box.helper = mock.AsyncMock(return_value={"done": 1, "total": 1, "error": ""})  # type: ignore[method-assign]
        with mock.patch.object(documents, "find_labels", return_value=[("Duyệt phiếu", (100, 200, 160, 212)), ("Không duyệt", (300, 200, 360, 212))]):
            await box.gui_action([]); calls = box.helper.await_count
            wrong = await box.gui_action([{"type": "click", "mark": 2, "label": "Duyệt phiếu"}])
            self.assertEqual((wrong.status, box.helper.await_count), ("error", calls)); self.assertIn("mang số 1", wrong.next)
            await box.gui_action([{"type": "click", "mark": 1, "label": "Duyệt phiếu"}]); self.assertEqual(box.helper.await_args.kwargs["actions"], [{"type": "click", "x": 130, "y": 206}])  # type: ignore[union-attr]
            await box.gui_action([{"type": "click", "mark": 1, "x": 500, "label": "ô ghi chú"}]); self.assertEqual(box.helper.await_args.kwargs["actions"], [{"type": "click", "x": 640, "y": 206}])  # type: ignore[union-attr]

    async def test_decision_is_not_repeated(self):
        """Nút không hoàn tác được thì không bấm lại y hệt trên cùng màn hình, dù chỉ mới bấm một lần."""
        shots = [Image.new("RGB", (1280, 720), color) for color in ("white", "gray", "white")]
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: shots.pop(0).save(target))), "gui_api"); box.helper = mock.AsyncMock(return_value={"done": 1, "total": 1, "error": ""})  # type: ignore[method-assign]
        with mock.patch.object(documents, "find_labels", return_value=[("Duyệt", (100, 200, 160, 212))]):
            await box.gui_action([]); await box.gui_action([{"type": "click", "mark": 1}]); await box.gui_action([{"type": "key", "keys": ["Escape"]}])
            self.assertIn("CHƯA làm", (await box.gui_action([{"type": "click", "mark": 1}])).summary)
        shots += [Image.new("RGB", (1280, 720), color) for color in ("gray", "white")]; press = [{"type": "click", "x": 500, "y": 900, "label": "Lưu"}]  # nút không có số thì chỉ có label để biết
        await box.gui_action(press); await box.gui_action([{"type": "key", "keys": ["Tab"]}]); self.assertIn("CHƯA làm", (await box.gui_action(press)).summary)

    async def test_finish_on_screen(self):
        """Đề màn hình: trước khi kết thúc phải nhìn lại một lần xem đã lưu, đã gửi hết chưa."""
        box = self.box(mock.Mock(), "gui_api"); first, second = await box.finish(""), await box.finish("")
        self.assertIn("Trước khi kết thúc hãy soát", first.body); self.assertTrue(second.done)

    async def test_last_look_comes_with_the_picture(self):
        """Ảnh để soát lần cuối đi kèm kết quả write_output, nên gọi finish ngay là xong; sau đó còn bấm thêm thì finish kèm ảnh mới, và chỉ hỏi một lần. Sắp hết giờ thì khỏi chụp."""
        colors = iter(range(0, 250, 10)); shoot = lambda source, target: Image.new("L", (1280, 720), next(colors)).save(target)
        for left, clicks, asked in ((500, False, True), (500, True, True), (60, False, False)):
            box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=shoot), upload_file=mock.AsyncMock(), exec=mock.AsyncMock(return_value=mock.Mock(stdout=""))), "gui_api")
            box.seconds_left = lambda left=left: left; box.helper = mock.AsyncMock(return_value={"done": 1, "total": 1, "error": ""})  # type: ignore[method-assign]
            await box.gui_action([]); wrote = await box.write_output("a.txt", "x")
            self.assertEqual((wrote.status, bool(wrote.images), prompts.LAST_LOOK in wrote.next), ("ok", asked, asked))
            if clicks:
                await box.gui_action([{"type": "click", "x": 500, "y": 500}]); again = await box.finish("")
                self.assertFalse(again.done); self.assertTrue(again.images); self.assertIn(prompts.LAST_LOOK, again.body)
            self.assertTrue((await box.finish("")).done)
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=OSError), upload_file=mock.AsyncMock(), exec=mock.AsyncMock()), "gui_api"); box.helper = mock.AsyncMock(return_value={"done": 0, "total": 0, "error": ""})  # type: ignore[method-assign]
        self.assertEqual((await box.write_output("a.txt", "x")).status, "ok")  # chụp hỏng thì tệp vẫn đã ghi xong

    def test_same_screen(self):
        """Con trỏ nhấp nháy không tính là màn hình đã đổi; một dòng chữ mới thì có."""
        plain = Image.new("RGB", (400, 300), "white"); caret, typed = plain.copy(), plain.copy()
        ImageDraw.Draw(caret).line((50, 50, 50, 66), fill="black"); ImageDraw.Draw(typed).text((50, 50), "abc", fill="black")
        self.assertTrue(documents.same_screen(plain, caret)); self.assertFalse(documents.same_screen(plain, typed)); self.assertFalse(documents.same_screen(plain, plain.resize((200, 150))))

    async def test_overview_survives_a_full_read(self):
        """Bảng lớn được ghim bản tóm tắt lúc đầu: đọc cả tệp thì thấy đủ dòng, và bản tóm tắt vẫn còn để sau khi rút lịch sử còn biết tên cột."""
        text, path = "ma_don;so_tien\n" + "\n".join(f"D{i:03};{i}000" for i in range(1500)), "/app/files/don.csv"
        env = mock.Mock(upload_file=mock.AsyncMock(), download_file=mock.AsyncMock(side_effect=lambda source, target: Path(target).write_text(text, encoding="utf-8")), exec=mock.AsyncMock(side_effect=lambda command, **_: mock.Mock(stdout=path)))
        box = self.box(env, "file"); box.pin(path, "ma_don;so_tien\n… còn 1499 dòng")
        for _ in range(2):
            seen = await box.read_document(path)
            self.assertIn("D250;", seen.body); self.assertTrue(seen.keep); self.assertIn("còn 1499 dòng", box.pinned[path])
        box.contract.in_place = True; await box.read_document(path); self.assertNotIn(path, box.pinned)  # đề cho sửa tệp thì bản cũ có thể đã sai


class Overhead(unittest.IsolatedAsyncioTestCase):
    """Giây tốn ngoài lúc model trả lời: mỗi lệnh vào container đề tốn 0,1-0,5 giây nên phải ít và chạy cùng lúc, kết quả giữ y nguyên."""
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()); self.commands: list[str] = []; self.uploads: list[str] = []
        (self.root / "timeout").write_text('#!/bin/bash\n[ "$1" = -k ] && shift 2\nshift\nexec "$@"\n'); (self.root / "timeout").chmod(0o755)  # macOS không có lệnh này
        shutil.copy(tools.HERE / "helpers.py", self.root)
        for name in ("WORK", "GUARD"): patch = mock.patch.object(tools, name, str(self.root)); patch.start(); self.addCleanup(patch.stop)

        async def execute(command, **_):
            self.commands.append(command)
            proc = await asyncio.create_subprocess_exec("/bin/bash", "-c", command, env={**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}"}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            return mock.Mock(stdout=(await proc.communicate())[0].decode("utf-8", "replace"))

        async def upload(source, target): self.uploads.append(target); shutil.copy(source, target)
        self.box = SmallFixes.box(mock.Mock(exec=execute, upload_file=upload), "file")

    async def test_code_runs_in_one_command(self):
        """Chạy code và lấy kết quả bằng một lệnh: mã thoát, chữ in ra, chỗ cắt giữa của kết quả dài đều như cũ."""
        self.assertEqual((await self.box.execute("print('@hx 9')\nprint('chào')\nraise SystemExit(3)", "py", "python3"))[:2], (3, "@hx 9\nchào"))
        rc, shown, path = await self.box.execute("print('đầu' + 'ơ' * 50_000 + 'cuối')", "py", "python3", 1_000)
        self.assertEqual((rc, shown[:3], shown[-4:], len(self.commands)), (0, "đầu", "cuối", 2)); self.assertLess(len(shown), 1_100); self.assertGreater(Path(path).stat().st_size, 100_000)
        self.box.env.exec = mock.AsyncMock(return_value=mock.Mock(stdout="container is not running")); self.assertEqual((await self.box.execute("print(1)", "py", "python3"))[:2], (1, "container is not running"))

    async def test_helper_payload_goes_inline(self):
        """Tham số đi thẳng trong lệnh; dài quá mức một tham số dòng lệnh thì mới tải tệp lên."""
        page = self.root / "p.html"; page.write_text("<p>Đơn 'DH-1' $HOME</p>", encoding="utf-8")
        want = await self.box.helper("parse_html", path=str(page), base="http://a"); self.assertIn("Đơn 'DH-1' $HOME", want["text"]); self.assertEqual((len(self.commands), self.uploads), (1, []))
        with mock.patch.object(config, "INLINE_CHARS", 50): self.assertEqual(await self.box.helper("parse_html", path=str(page), base="http://a"), want)
        self.assertEqual(len(self.uploads), 1)

    async def test_files_download_together_open_one_by_one(self):
        """Nhiều tệp ngoài /app/files: tải cùng lúc, mở từng tệp một (pdfium không chạy được trên hai luồng), thứ tự và tệp lỗi vẫn đúng."""
        busy, peak = {"tải": 0, "mở": 0}, {"tải": 0, "mở": 0}

        @contextlib.contextmanager
        def during(kind):
            busy[kind] += 1; peak[kind] = max(peak[kind], busy[kind])
            try: yield
            finally: busy[kind] -= 1

        async def download(source, target):
            with during("tải"): await asyncio.sleep(0.05)
            if "b.txt" in source: raise RuntimeError("hỏng")
            Path(target).write_text(source, encoding="utf-8")

        def pages(path, name, *_):
            with during("mở"): time.sleep(0.02); return [documents.Page(name, 1, 1, path.read_text(encoding="utf-8"), None)]
        self.box.env.download_file = download
        names = [f"/app/ho_so/{c}.txt" for c in "abcd"]
        with mock.patch.object(self.box, "expand", mock.AsyncMock(return_value=names)), mock.patch.object(documents, "load_pages", pages): seen = await self.box.read_document("/app/ho_so/*")
        self.assertEqual(re.findall(r"^## (\S+)", seen.body, re.M), [n for n in names if "b.txt" not in n]); self.assertIn("không mở được /app/ho_so/b.txt: RuntimeError hỏng", seen.body)
        self.assertGreater(peak["tải"], 1); self.assertEqual(peak["mở"], 1)

    async def test_expand_keeps_order(self):
        """Nhiều mục một lần, cả địa chỉ web lẫn tệp: đúng thứ tự đã nêu, một lệnh tải mọi địa chỉ và một lệnh liệt kê."""
        for name in ("b 1.txt", "a.txt", "c.pdf"): (self.root / name).write_text("x")
        self.box.contract.urls = ["http://a:1/"]; self.box.helper = mock.AsyncMock(return_value=[{"status": 200, "file": f"{self.root}/c.pdf"}])  # type: ignore[method-assign]
        self.assertEqual(await self.box.expand(f"{self.root}/b 1.txt, http://a:1/c.pdf, {self.root}/*.txt"), [f"{self.root}/{n}" for n in ("b 1.txt", "c.pdf", "a.txt")]); self.assertEqual(len(self.commands), 1)
        self.box.helper.return_value = [{"status": 404}]
        with self.assertRaisesRegex(ValueError, "HTTP 404"): await self.box.expand("http://a:1/c.pdf")
        with self.assertRaisesRegex(ValueError, "ngoài ứng dụng"): await self.box.expand("http://b:1/c.pdf")

    async def test_prepare_runs_together(self):
        """Sao lưu, dò trang web và đọc sẵn tài liệu chạy cùng lúc: việc này phải thấy việc kia đã bắt đầu thì mới xong."""
        box = SmallFixes.box(self.box.env, "web"); site, read = asyncio.Event(), asyncio.Event()

        async def snapshot(_): await site.wait(); return {"/app/a": "1"}
        async def site_map(*_, **__): site.set(); await read.wait(); return {"text": "sơ đồ", "files": {"u": "t.pdf"}}
        async def survey(): read.set(); await site.wait(); return "/app/ (1 tệp)"
        box.survey, box.preread, box.helper = survey, mock.AsyncMock(return_value=["1 tệp"]), site_map  # type: ignore[method-assign]
        loop = Loop(box, box.gateway, "đề", lambda: 500, "auto")
        with mock.patch.object(checks, "snapshot", snapshot): await asyncio.wait_for(loop.prepare(), 5)
        self.assertEqual((box.before, loop.files, loop.scans, loop.site, box.web_files), ({"/app/a": "1"}, "/app/ (1 tệp)", ["1 tệp"], "sơ đồ", {"u": "t.pdf"}))

    async def test_setup_installs_tools(self):
        """Tải công cụ xong ở setup(), trước khi đồng hồ chạy; setup() lỗi thì run() phải tải lại."""
        env = mock.Mock(exec=mock.AsyncMock(return_value=mock.Mock(stdout="web\nfile\n")), upload_file=mock.AsyncMock(), upload_dir=mock.AsyncMock(side_effect=RuntimeError("đứt")))
        agent = HarnessAgent(logs_dir=Path(tempfile.mkdtemp()), model_name="openai/x")
        await agent.setup(env); self.assertEqual((agent.mode, agent.installed), ("web", False))
        env.upload_dir.side_effect = None; await agent.setup(env); self.assertTrue(agent.installed)
        self.assertEqual({Path(c.args[1]).name for c in env.upload_dir.await_args_list}, {"openpyxl", "et_xmlfile"})


class Nudge(unittest.IsolatedAsyncioTestCase):
    async def test_missing_reasoning(self):
        """Lượt trước bật suy luận mà model không trả suy luận thì nhắc đúng một câu ở lượt sau; có suy luận hoặc đang tắt suy luận thì thôi."""
        for reasoning, policy, want in (("", "auto", True), ("nghĩ", "auto", False), ("", "never", False)):
            script = [{"calls": [("run_code", NOTE | {"code": "print(1)"})], "reasoning": reasoning}, {"calls": [("finish", NOTE | {"summary": ""})], "reasoning": "nghĩ"}, {"calls": [("finish", NOTE | {"summary": ""})]}]
            with FakeGateway(script) as fake:
                box = tools.Tools(None, "file", checks.build_contract("Ghi `/app/output/a.json`."), "", gateway(fake.url), lambda: 500, Path(tempfile.mkdtemp()))
                box.call = mock.AsyncMock(return_value=tools.Result("ok", "đã chạy")); loop = Loop(box, box.gateway, "đề", lambda: 500, policy)
                for _ in range(3): await loop.step()
            asked = [m["messages"][-1] == {"role": "user", "content": prompts.THINK} for m in fake.requests]
            self.assertEqual(asked, [False, want, False], (reasoning, policy))


class Documents(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def page(text: str) -> documents.Page:
        image = Image.new("RGB", (1240, 1754), "white"); ImageDraw.Draw(image).text((200, 300), text, fill="black", font_size=40)
        small, blank = documents.trim(image)
        return documents.Page("a.pdf", 1, 9, image=small, blank=blank)

    def test_trim(self):
        page = self.page("PHIẾU 123456"); self.assertLess(page.picture.height, 200); self.assertFalse(page.blank)
        self.assertTrue(documents.trim(Image.new("RGB", (1240, 1754), "#f5f0e6"))[1])

    @unittest.skipUnless(shutil.which("tesseract"), "máy không có tesseract, phép thử này chạy trong image")
    def test_ocr(self):
        image = Image.new("RGB", (1240, 300), "white"); ImageDraw.Draw(image).text((60, 100), "PHIEU 583214 KHO B", fill="black", font_size=60)
        self.assertIn("583214", documents.ocr(image))
        numbered, marks = documents.number_labels(image)
        self.assertTrue(any("PHIEU" in word for *_, word in marks.values())); self.assertNotEqual(numbered.tobytes(), image.tobytes())

    @unittest.skipUnless(shutil.which("tesseract"), "máy không có tesseract, phép thử này chạy trong image")
    def test_white_text_on_button(self):
        """Lỗi thật đã gặp (g1, g2): chữ trắng trên nút xanh không có số nên model bấm nhầm số bên cạnh."""
        screen = Image.new("RGB", (1280, 720), "white"); pen = ImageDraw.Draw(screen)
        pen.text((60, 60), "PHIEU CHI PC-4442", fill="black", font_size=18)
        pen.rectangle((300, 400, 420, 430), fill="#2563eb"); pen.text((318, 407), "DUYET PHIEU", fill="white", font_size=14)
        x, y, _ = next(mark for mark in documents.number_labels(screen)[1].values() if "DUYET" in mark[2])
        self.assertTrue(300 < x < 420 and 400 < y < 430, (x, y))

    def test_dense_table_has_row_numbers(self):
        """Bảng dày: cột mã sát cột ngày và có đường kẻ nhạt thì mã vẫn có số, số không đè lên chữ nào."""
        screen = Image.new("RGB", (1280, 800), "white"); pen, labels = ImageDraw.Draw(screen), []
        for i in range(35):
            y = 60 + 20 * i; pen.line((4, y - 4, 400, y - 4), fill="#c0c0c0")
            for x, text in ((8, f"PC-{4400 + i}"), (82, f"{i + 1:02}/05/2026")):
                pen.text((x, y), text, fill="black", font_size=12); x0, y0, x1, y1 = pen.textbbox((x, y), text, font_size=12); labels.append((text, (int(x0), int(y0), int(x1), int(y1))))
        for x in (4, 78, 160): pen.line((x, 56, x, 760), fill="#c0c0c0")
        with mock.patch.object(documents, "find_labels", return_value=labels[::2]): numbered, marks = documents.number_labels(screen)
        self.assertEqual(sorted(word for *_, word in marks.values()), [text for text, _ in labels[::2]])
        for _, box in labels: self.assertEqual(numbered.crop(box).tobytes(), screen.crop(box).tobytes())

    def test_photo_of_receipt(self):
        """Ảnh chụp tờ giấy sáng trên nền tối: cắt lấy tờ giấy rồi phóng to. Ảnh không rõ tờ giấy, như bảng vẽ sẵn, thì giữ nguyên."""
        photo = Image.new("RGB", (520, 760), "#303030"); photo.paste(Image.new("RGB", (240, 480), "#f4f1ea"), (140, 130))
        ImageDraw.Draw(photo).text((160, 160), "TONG 125.000", fill="black", font_size=14); big = documents.enlarge_photo(photo)
        self.assertEqual(max(big.size), 1300); self.assertGreater(big.width / big.height, 0.45); self.assertLess(big.width / big.height, 0.6)
        plain = Image.new("RGB", (520, 760), "white"); self.assertIs(documents.enlarge_photo(plain), plain)
        shade = photo.copy(); shade.paste(photo.crop((0, 380, 520, 760)).point(lambda v: int(v * 0.55)), (0, 380)); big = documents.enlarge_photo(shade); self.assertLess(big.width / big.height, 0.6)  # nửa dưới tờ giấy nằm trong bóng tay
        header = Image.new("RGB", (800, 800), "white"); pen = ImageDraw.Draw(header); pen.rectangle((0, 0, 800, 180), fill="#2563eb"); pen.text((40, 60), "HOA DON 0123", fill="white", font_size=24); self.assertIs(documents.enlarge_photo(header), header)

    def test_old_encoding(self):
        """Tệp dùng bảng mã cũ: byte lạ hiện thành \\x.., không bị mất."""
        path = Path(tempfile.mkdtemp()) / "cu.csv"; path.write_bytes(b"H\xe5 Th\xde"); self.assertEqual(documents.load_pages(path, "cu.csv")[0].text, r"H\xe5 Th\xde")

    def test_archives(self):
        """Gói .zip, .tar.gz hiện thành danh sách tệp bên trong, gói hỏng thì nói rõ hỏng ở đâu; .gz chứa một tệp chữ vẫn đọc như chữ."""
        work = Path(tempfile.mkdtemp()); read = lambda name: documents.load_pages(work / name, name)[0].text
        with zipfile.ZipFile(work / "a.zip", "w") as pack: pack.writestr("hd/1.pdf", b"x" * 1500)
        with tarfile.open(work / "b.gz", "w:gz") as pack:  # tệp tải về chỉ còn đuôi .gz
            for i in range(400): (info := tarfile.TarInfo(f"kho/{i}.csv")).size = 9; pack.addfile(info, io.BytesIO(b"123456789"))
        (work / "hong.tgz").write_bytes((whole := (work / "b.gz").read_bytes())[:len(whole) // 2]); (work / "c.log.gz").write_bytes(gzip.compress("dòng 1".encode()))
        self.assertIn("hd/1.pdf (1,500B)", read("a.zip")); self.assertIn("400 mục", read("b.gz")); self.assertIn("kho/0.csv (9B)", read("b.gz")); self.assertIn("còn 100 mục", read("b.gz"))
        self.assertIn("gói hỏng sau", read("hong.tgz")); self.assertEqual(read("c.log.gz"), "dòng 1")
        with mock.patch.object(documents, "MAX_UNPACKED", 20): self.assertIn("3 mục", read("b.gz"))

    def test_notes_of_second_table(self):
        """Cột ghi chú của bảng thứ hai, nằm dưới dòng 6, cũng được liệt kê; ô dữ liệu có chữ 'ghi chú' thì không bị coi là tiêu đề."""
        book, path = openpyxl.Workbook(), Path(tempfile.mkdtemp()) / "a.xlsx"; sheet = book.worksheets[0]
        for row in [["Mã", "Tên"], ["A", "Bút"], ["B", "Vở"], ["C", "Mực"], ["D", "Tẩy"], ["E", "Kẹp"], ["G", "Sổ ghi chú A5"], ["H", "Ghim"], [], ["Số", "Ghi chú"], [1, "Đã hủy"], [2, "Chi hộ khách"], [3, "Không phải chi hộ"], [4, "Đã quyết toán xong"]]: sheet.append(row)
        book.save(path); text = documents.xlsx_text(path)
        self.assertIn("cột 'Ghi chú' có 4 giá trị khác nhau", text); self.assertNotIn("cột 'Sổ ghi chú A5'", text)

    def test_rows_below_the_preview(self):
        """Dòng nằm dưới phần xem trước: tiêu đề bảng thứ hai, dòng tổng, dòng cuối và số dòng ẩn vẫn được nêu; dòng dữ liệu thường thì không."""
        book, path = openpyxl.Workbook(), Path(tempfile.mkdtemp()) / "a.xlsx"; sheet = book.worksheets[0]
        for row in [["Mã", "Tiền"], *([f"M{i}", i] for i in range(40)), ["Tổng cộng", 780], [], ["Kho", "Thủ kho"], ["K1", "An"], ["K2", "Bình"]]: sheet.append(row)
        for i in range(5, 35): sheet.row_dimensions[i].hidden = True
        sheet.column_dimensions.group("D", "F", hidden=True)
        book.save(path); text = documents.xlsx_text(path)
        for shown in ("A42='Tổng cộng'", "A44='Kho'", "A46='K2'", "30 dòng ẩn", "D:F"): self.assertIn(shown, text)
        for normal in ("A41=", "A45="): self.assertNotIn(normal, text)

    async def test_not_blocking(self):
        """Đọc PDF nặng chạy ở luồng khác: đề đang chạy song song không bị đứng."""
        path = Path(tempfile.mkdtemp()) / "nang.pdf"
        Image.new("RGB", (1240, 1754), "white").save(path, save_all=True, append_images=[Image.effect_noise((1240, 1754), 60).convert("RGB") for _ in range(12)])
        job, gaps, last = asyncio.create_task(asyncio.to_thread(documents.load_pages, path, path.name)), [], time.monotonic()
        while not job.done(): await asyncio.sleep(0.01); gaps.append(time.monotonic() - last); last = time.monotonic()
        self.assertEqual(len(await job), 13); self.assertGreater(len(gaps), 5); self.assertLess(max(gaps), 1)

    async def test_read_scans(self):
        """Trang bị bỏ sót được đọc riêng; JSON hỏng thì đọc lại từng trang."""
        calls = []

        def reader(body):
            count = sum(p["type"] == "image_url" for p in body["messages"][1]["content"]); calls.append(count)
            return {"text": json.dumps({"pages": [{"index": i, "printed_page": f"{i}/9", "text": f"chữ {i}"} for i in range(1, count + 1) if count == 1 or i != 2]})}
        with FakeGateway(reader=reader) as fake, mock.patch("shutil.which", return_value=None):
            pages = [self.page(f"trang {i}") for i in range(10)]
            warnings = await documents.read_scans(gateway(fake.url), pages, 60)
        self.assertEqual(warnings, []); self.assertTrue(all("chữ" in p.text for p in pages)); self.assertEqual(sorted(calls), [1, 1, 2, 8])


class Evaluate(unittest.TestCase):
    """evaluate.py trên một thư mục job dựng theo đúng bố cục của Harbor."""
    def trial(self, job: Path, task: str, no: int, answer, reward=None, price: int = 5) -> None:
        folder = job / f"{task}__{no}"; (folder / "artifacts/app/output").mkdir(parents=True); (folder / "artifacts/out").mkdir(); (folder / "agent").mkdir()
        (folder / "artifacts/app/output/answer.json").write_text(json.dumps(answer), encoding="utf-8")
        (folder / "artifacts/out/db_diff.jsonl").write_text("\n".join(json.dumps(c) for c in ({"table": "refunds", "op": "insert", "row": {"id": no, "amount": price, "created_at": f"{no}h"}}, {"table": "audit_log", "op": "insert", "row": {"id": no}}, {"_end": True, "n": 2})), encoding="utf-8")
        (folder / "agent/gateway_errors.jsonl").write_text('{"what": "rate"}\n', encoding="utf-8")
        (folder / "result.json").write_text(json.dumps({"task_name": f"kit/{task}", "agent_info": {"version": "9"}, "agent_result": {"model_usage": {MODELS[1]: {"n_input_tokens": 90, "n_output_tokens": 10}}, "metadata": {"steps": 3, "finished": True}}, "verifier_result": reward and {"rewards": reward}, "exception_info": None, "started_at": "2026-12-28T10:00:00Z", "agent_execution": {"started_at": "2026-12-28T10:00:00Z", "finished_at": "2026-12-28T10:01:00Z"}}), encoding="utf-8")

    def test_report(self):
        with tempfile.TemporaryDirectory() as temp:
            job, hand = Path(temp) / "job", Path(temp) / "hand/t.b/app/output"; hand.mkdir(parents=True); (hand / "answer.json").write_text('{"b": 1, "a": [2, 1]}', encoding="utf-8")
            for no in range(3): self.trial(job, "t.a", no, {"x": 1}, {"reward": 1.0}); self.trial(job, "t.b", no, {"a": [1, 2], "b": 1 if no else 2}); self.trial(job, "t.c", no, {}, price=5 + (no == 2))
            with mock.patch.object(evaluate, "ANSWERS", Path(temp) / "hand"): trials = [t for f in sorted(job.iterdir()) if (t := evaluate.read_trial(f))]
        total = evaluate.summarize(trials); by = {k: [t for t in trials if t["task"] == k] for k in ("t.a", "t.b", "t.c")}
        self.assertEqual(total["tasks"], {"t.a": [True] * 3, "t.b": [False, True, True], "t.c": [None] * 3}); self.assertEqual((total["lượt đúng"], total["đúng cả 3 lượt"], total["đúng lượt đầu"], total["token quy đổi mỗi lượt đúng"]), (5, 1, 1, 240))
        self.assertTrue(evaluate.same(by["t.c"][0]["made"], by["t.c"][1]["made"])); self.assertFalse(evaluate.same(by["t.c"][0]["made"], by["t.c"][2]["made"]))  # ghi khác số tiền thì phải thấy
        self.assertEqual((trials[0]["seconds"], trials[0]["errors"], trials[0]["weighted"]), (60, {"rate": 1}, 200))

    @unittest.skipUnless((evaluate.ROOT / "evals/sets.json").is_file(), "không có thư mục evals")
    def test_answers(self):
        """Đáp án tay phải qua được chính bộ kiểm khuôn của harness, nếu không thì đáp án hoặc bộ kiểm sai."""
        sets = json.loads((evaluate.ROOT / "evals/sets.json").read_text(encoding="utf-8"))
        self.assertFalse(set(sets["B"]) & set(sets["H"]))
        for task in evaluate.ANSWERS.iterdir():
            contract = checks.build_contract((evaluate.ROOT / "tasks/public" / task.name / "instruction.md").read_text(encoding="utf-8"))
            for path in contract.files: self.assertEqual(checks.check_file(path, (task / path.lstrip("/")).read_bytes(), contract), [], task.name)


if __name__ == "__main__": unittest.main()
