"""Kiểm từng phần, không cần Docker, không gọi model. Chạy: python -m unittest discover -s tests"""
import asyncio, base64, http.client, io, json, logging, shutil, tempfile, time, unittest
from pathlib import Path
from unittest import mock

import httpx, openai
from fake_gateway import MODELS, FakeGateway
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
            replies["done"] = "<h1>Đơn DH-9</h1><table><tr><th>SKU</th></tr></table><form method='post' action='/don/DH-9/items'><input name='sku'><button>Thêm</button></form>"; self.assertIn("/don/DH-9/items", helpers.send_requests([{"url": "http://a/lap", "data": {"ma": "A", "tien": 5}}])[0]["hollow"]); sent.pop(); sent.pop()
            replies["first"] = ask("<input type='text' name='mat_khau' value=''>"); done = helpers.send_requests([{"url": "http://a/lap", "data": {"ma": "A", "tien": 5}}] * 2); self.assertEqual((len(sent), len(done), done[0]["pending"]), (3, 1, True))  # không hiểu thì báo chưa ghi và dừng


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

    def test_in_place(self):
        for text in ("Cập nhật trực tiếp vào `/app/config/a.yaml`.", "Sửa tệp `/app/files/a.csv` tại chỗ"): self.assertTrue(checks.build_contract(text).in_place, text)
        for text in ("Không sửa trực tiếp trên `/app/files/a.csv`", "không được ghi đè lên tệp gốc", "thông báo mới nhất ghi đè dữ liệu cũ trong bảng tính"): self.assertFalse(checks.build_contract(text).in_place, text)

    def test_every_task(self):
        """Chạy trên mọi đề có trong máy (bỏ qua khi kiểm trong image): đề nào cần tệp thì phải rút được đường dẫn, và chưa đề nào cho sửa tại chỗ."""
        found = list((Path(__file__).parent.parent / "tasks").glob("*/*/instruction.md"))
        if not found: self.skipTest("không có thư mục tasks")
        for path in found:
            c = checks.build_contract(path.read_text(encoding="utf-8"))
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

    async def chat(self, script, **kwargs):
        with FakeGateway(script) as fake:
            gate = gateway(fake.url, **kwargs)
            with mock.patch("asyncio.sleep", side_effect=lambda s, real=asyncio.sleep: real(min(s, 0.01))): reply, step = await gate.chat("swift", [{"role": "user", "content": "chào"}], tools=SPECS, think=True)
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
        with self.assertRaises(GatewayDown) as down: await self.chat([err(500, "internal_error", "oops")] * 12)
        self.assertIsInstance(down.exception.original, openai.InternalServerError)
        reply, _, sent, gate = await self.chat([{"calls": [("run_code", '{"code": "pri')], "finish": "length"}, done])
        self.assertEqual(gate.trajectory.data["steps"][0]["extra"]["cut_tool_calls"][0]["arguments"], {"_raw": '{"code": "pri'})  # phần đã nhận vẫn nằm trong trajectory
        self.assertEqual((reply.calls[0].name, len(sent)), ("finish", 2)); self.assertGreater(sent[1]["max_tokens"], sent[0]["max_tokens"])  # lệnh bị cắt thì không chạy

    async def test_rate_limit(self):
        with mock.patch.object(config, "LIMIT_MARGIN", 1):
            with FakeGateway([{"status": 429, "error": {"message": "limit"}}, {"calls": [("finish", NOTE | {"summary": ""})]}]) as fake:
                gate = gateway(fake.url); start = time.monotonic()
                await gate.chat("swift", [{"role": "user", "content": "a"}], tools=SPECS)
                self.assertGreater(time.monotonic() - start, 4.5)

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

    async def test_hollow_record(self):
        """Lỗi thật đã gặp (r226): form tạo đơn chỉ có mã khách, model gửi xong kết thúc luôn nên ba đơn không có mặt hàng nào. Đơn vừa tạo còn trống thì báo kèm form cần điền, và finish nhắc một lần; điền rồi, hoặc trang không phải của bản ghi vừa tạo, thì thôi."""
        order, what = "http://a:1/don/DH-9", "bảng 'Đơn' 0 dòng; form POST http://a:1/don/DH-9/items | sku"

        async def send(url: str, page: str, hollow: str) -> tools.Result:
            async def helper(function, seconds=60, **payload): return [{"index": 0, "status": 200, "url": page, "message": "", "pending": False, "hollow": hollow}]
            self.box.helper, self.items, self.box.previews = helper, [{"url": url, "data": {"x": str(self.box.step)}}], {1, 2}; self.box.step += 1
            return await self.box.post_requests("p.json", 1)
        for url, page in (("http://a:1/thu/gui", "http://a:1/thu"), (f"{order}/huy", order)): self.assertNotIn("còn trống", (await send(url, page, what)).body, page)
        made = await send("http://a:1/don/moi", order, what); self.assertIn(what, made.body); self.assertEqual((made.status, made.next), ("ok", prompts.HOLLOW))
        with mock.patch.object(checks, "check_outputs", mock.AsyncMock(side_effect=lambda *_: [])):
            ended = await self.box.finish("xong"); self.assertFalse(ended.done); self.assertIn(what, ended.body); again = await self.box.finish("xong"); self.assertTrue(again.done, again.body)
        filled = await send(f"{order}/items", order, ""); self.assertNotIn("còn trống", filled.body); self.assertEqual(self.box.hollow, {})
        self.box.hollow, self.box.previews, self.box.seconds_left = {order: what}, {1}, lambda: 120; self.items = [{"url": f"{order}/lines", "data": {"sku": "S1"}}]; self.assertEqual((await self.box.post_requests("p.json", 1)).status, "ok")  # sắp hết giờ thì không xem trước lần hai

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

    async def test_unsent_requests(self):
        """Lỗi thật đã gặp (b0002): năm đề soạn xong yêu cầu, xem trước rồi hết giờ mà chưa gửi. Hết giờ thì gửi đúng bộ đã xem; tệp đã đổi, hoặc là lần ghi thứ hai cho cùng đối tượng, thì không tự gửi."""
        await self.post(("a@x.vn", "8h")); self.assertTrue(self.box.pending and self.box.look); self.assertEqual(self.sent, [])
        self.items[0]["data"]["body"] = "9h"; held = await self.box.send_pending(); assert held; self.assertIn("không tự gửi", held.summary); self.assertEqual((self.sent, self.box.pending), ([], {}))
        await self.post(("b@x.vn", "8h")); done = await self.box.send_pending(); assert done; self.assertEqual((done.status, len(self.sent)), ("ok", 1)); self.assertIsNone(await self.box.send_pending())
        self.items = [{"url": "http://a:1/mail/send", "data": {"to": "b@x.vn", "body": "khác"}}]; self.box.step += 1; self.assertIn("lần HAI", (await self.box.post_requests("p.json", 1)).next); self.assertEqual(self.box.pending, {})

    async def test_unsent_requests_at_finish(self):
        with mock.patch.object(checks, "check_outputs", mock.AsyncMock(side_effect=lambda *_: [])):
            await self.post(("a@x.vn", "8h")); asked = await self.box.finish(""); self.assertIn("CHƯA GỬI", asked.body); self.assertEqual(self.sent, [])
            self.box.seconds_left = lambda: 60; self.assertTrue((await self.box.finish("")).done); self.assertEqual(len(self.sent), 1)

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


class Reminders(LoopCase):
    async def test_pro_checks_before_sending(self):
        """Ngay sau bản xem trước, đúng một lượt giao V Pro soát; chưa gửi sau hai bước thì nhắc."""
        with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"})]}] * 4) as fake:
            loop = self.loop(fake, mode="web"); await loop.step()
            loop.tools.look, loop.tools.pending = True, {"file": "/tmp/work/p.json", "count": 3, "seen": "x", "step": 1}
            for _ in range(3): await loop.step()
        self.assertEqual([b["model"].rpartition("-")[2] for b in fake.requests], ["swift", "pro", "swift", "swift"])
        texts = [[m["content"] for m in b["messages"] if m["role"] == "tool"][-1] for b in fake.requests[1:]]
        self.assertEqual(["CHƯA GỬI" in t for t in texts], [False, False, True])

    async def test_draft_is_sent(self):
        """Lỗi thật đã gặp (r224, r225): tệp yêu cầu dựng xong từ giây 85 mà tới hết giờ vẫn chưa gọi post_requests. Sắp hết giờ mà chưa ghi gì cũng nhắc."""
        for code, want in (('save_json(ds, "requests")', True), ("with open('/tmp/work/requests.json', 'w') as f: json.dump(ds, f)", True), ("ds = json.load(open('/tmp/work/requests.json'))", False), ('save_json(thu, "mail_details")', False)): self.assertEqual(bool(tools.DRAFT.search(code)), want, code)
        with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"})]}] * 3) as fake:
            loop = self.loop(fake, mode="web"); self.assertEqual(loop.reminder(), ""); loop.tools.drafted = 1; await loop.step(); self.assertIn("CHƯA được gửi", loop.turns[-1].replies[0]["content"])
            loop.tools.drafted, loop.left = 0, lambda: 280; self.assertEqual(loop.reminder(), prompts.WRITE_SOON); loop.tools.ledger = {"a": {"state": "ok"}}; self.assertEqual(loop.reminder(), "")

    async def test_written_result(self):
        """Kết quả đã ghi mà cứ kiểm lại thì nhắc kết thúc; vừa ghi xong thì chưa nhắc."""
        with FakeGateway([{"calls": [("run_code", NOTE | {"code": "print(1)"})]}] * 4) as fake:
            loop = self.loop(fake); loop.tools.written = 1
            for _ in range(4): await loop.step()
        last = [m["content"] for m in fake.requests[3]["messages"] if m["role"] == "tool"]
        self.assertEqual(["đã ghi từ bước 1" in t for t in last], [False, False, True])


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
        early = await box.gui_action([click]); self.assertIn("CHƯA làm", early.summary); self.assertTrue(early.images); self.assertEqual(box.helper.await_args.kwargs["actions"], [])  # chưa có ảnh thì chụp luôn  # type: ignore[union-attr]
        self.assertEqual((await box.gui_action([click])).status, "ok")
        self.assertEqual(box.helper.await_args.kwargs["actions"], [{"type": "click", "x": 353, "y": 222}])  # type: ignore[union-attr]
        again = await box.gui_action([click]); self.assertEqual(again.status, "error"); self.assertIn("KHÔNG đổi", again.summary); self.assertTrue(again.images)
        for calm in ([], [{"type": "wait", "seconds": 1}]): self.assertEqual((await box.gui_action(calm)).status, "ok")
        calls = box.helper.await_count
        self.assertIn("ngoài 0..1000", (await box.gui_action([{"type": "click", "x": 1300, "y": 300}])).summary); self.assertEqual(box.helper.await_count, calls)

    async def test_marks_and_loops(self):
        """Lỗi thật đã gặp (b0001): bấm lệch một dòng rồi lặp A, B, A, B bằng đúng các cú bấm cũ. Bấm theo số thì trúng giữa chữ. Lỗi ngược lại (b0002, r225): chặn cả cú bấm có tác dụng làm hỏng hàng chục lần chuyển thẻ hợp lệ, nên chỉ nhắc; cú bấm không ăn thì mới chặn."""
        shots = [Image.new("RGB", (1280, 720), color) for color in ("white", "gray", "white", "gray", "white", "gray", "gray")]
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: shots.pop(0).save(target))), "gui_api")
        box.helper = mock.AsyncMock(return_value={"done": 1, "total": 1, "error": "", "title": "Phiếu PC-4442"})  # type: ignore[method-assign]
        sent = lambda: box.helper.await_args.kwargs["actions"]  # type: ignore[union-attr]
        with mock.patch.object(documents, "find_labels", return_value=[("PC-4442", (100, 200, 160, 212))]):
            await box.gui_action([]); opened = await box.gui_action([{"type": "click", "mark": 1}])
            self.assertEqual(sent(), [{"type": "click", "x": 130, "y": 206}]); self.assertIn("bấm chữ 'PC-4442'", opened.summary); self.assertIn("cửa sổ: Phiếu PC-4442", opened.summary)
            await box.gui_action([{"type": "click", "mark": 1, "x": 500}]); self.assertEqual(sent(), [{"type": "click", "x": 640, "y": 206}])  # ô trống cùng hàng với nhãn
            await box.gui_action([{"type": "click", "mark": 1}]); await box.gui_action([{"type": "click", "mark": 1, "x": 500}]); third = await box.gui_action([{"type": "click", "mark": 1}]); self.assertEqual((third.status, third.next), ("ok", prompts.OPENED_AGAIN))
            await box.gui_action([{"type": "click", "mark": 1}]); calls = box.helper.await_count; again = await box.gui_action([{"type": "click", "mark": 1}])
            self.assertEqual((again.status, box.helper.await_count), ("error", calls)); self.assertIn("CHƯA làm", again.summary); self.assertIn("màn hình không đổi", again.summary); self.assertTrue(again.images)
            self.assertIn("không có số 9", (await box.gui_action([{"type": "click", "mark": 9}])).summary); self.assertIn("không nhận mark", (await box.gui_action([{"type": "key", "mark": 1, "keys": ["Tab"]}])).summary)

    async def test_label_must_match(self):
        """Lỗi thật đã gặp (g1, g2): model bấm nhầm số của chữ khác. Số và chữ lệch nhau thì bấm theo chữ; màn hình không có chữ đó thì chưa bấm."""
        words = {"1": (10, 10, "Mã lý do khi từ chối"), "2": (20, 20, "Duyệt phiếu"), "3": (30, 30, "Không duyệt"), "4": (40, 40, "PC-4441"), "5": (50, 50, "PC-4442 Hoàng Hồng Hạnh"), "6": (60, 60, "Châm sóc k")}
        for label, want in (("Duyệt phiếu", ["2"]), ("duyet phieu", ["2"]), ("Không duyệt", ["3"]), ("Duyệt", ["2"]), ("PC-4442", ["5"]), ("PC-4443", []), ("Chăm sóc khách", ["6"]), ("Xác nhận", [])): self.assertEqual(documents.find_marks(label, words), want, label)
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: Image.new("RGB", (1280, 720), "white").save(target))), "gui_api")
        box.helper = mock.AsyncMock(return_value={"done": 1, "total": 1, "error": ""})  # type: ignore[method-assign]
        with mock.patch.object(documents, "find_labels", return_value=[("Duyệt phiếu", (100, 200, 160, 212)), ("Không duyệt", (300, 200, 360, 212))]):
            await box.gui_action([]); calls = box.helper.await_count
            wrong = await box.gui_action([{"type": "click", "mark": 2, "label": "Xác nhận"}])
            self.assertEqual((wrong.status, box.helper.await_count), ("error", calls)); self.assertIn("không có chữ", wrong.summary)
            await box.gui_action([{"type": "click", "mark": 2, "label": "Duyệt phiếu"}]); self.assertEqual(box.helper.await_args.kwargs["actions"], [{"type": "click", "x": 130, "y": 206}])  # type: ignore[union-attr]
            await box.gui_action([{"type": "click", "mark": 1, "x": 500, "label": "ô ghi chú"}]); self.assertEqual(box.helper.await_args.kwargs["actions"], [{"type": "click", "x": 640, "y": 206}])  # type: ignore[union-attr]

    def aimed(self, action: dict, *labels: tuple[str, tuple]) -> tuple | str:
        """Điểm ảnh sẽ bấm, hoặc câu báo lại."""
        box = self.box(None, "gui_x"); box.screen = Image.new("RGB", (1000, 1000), "white")
        with mock.patch.object(documents, "find_labels", return_value=list(labels)): box.marks = documents.number_labels(box.screen)[1]
        got = box.aim({"type": "click", **action})
        return got.summary if isinstance(got, tools.Result) else (round(got[0].get("x", -1)), round(got[0].get("y", -1)))

    def test_click_by_text(self):
        """Lỗi thật đã gặp (b0002): 174 trong 904 thao tác bị từ chối vì số và chữ lệch nhau. Giờ chỉ cần chữ."""
        row, amount, title, button = ("PC-4442 Hoàng Hồng Hạnh", (100, 200, 330, 212)), ("5.790.000", (500, 200, 570, 212)), ("Duyệt phiếu chi nội bộ", (100, 20, 300, 32)), ("Duyệt phiếu", (100, 400, 180, 412))
        page = (row, amount, title, button)
        self.assertEqual(self.aimed({"label": "Duyệt phiếu"}, *page), (140, 406)); self.assertEqual(self.aimed({"label": "nút Duyệt phiếu"}, *page), (140, 406))
        self.assertEqual(self.aimed({"label": "5.790.000"}, *page), (535, 206))  # số liệu không vẽ số nhưng vẫn bấm được
        x, y = self.aimed({"label": "PC-4442"}, *page); self.assertTrue(100 < x < 175 and y == 206, x)  # đúng đoạn chữ mã, không phải giữa dòng
        self.assertEqual(self.aimed({"label": "PC-4442", "x": 800}, *page), (800, 206)); self.assertEqual(self.aimed({"x": 10, "y": 20}, *page), (10, 20))
        for point in ({"x": 700, "y": 410}, {"x": 90, "y": 250}): self.assertEqual(self.aimed({"label": "Duyệt phiếu"} | point, *page), (700, 406) if point["x"] == 700 else (140, 406))  # cùng hàng nhãn là ô bên cạnh; lệch hàng là model ước lượng sai
        for label, text in (("PC-4443", "không có chữ"), ("Duyệt", "chưa rõ"), ("ô Duyệt phiếu", "là nhãn")): self.assertIn(text, self.aimed({"label": label}, *page), label)
        twice = (("Từ chối", (100, 100, 150, 112)), ("Từ chối", (100, 300, 150, 312)))
        self.assertIn("chưa rõ", self.aimed({"label": "Từ chối"}, *twice)); self.assertEqual(self.aimed({"label": "Từ chối", "mark": 2}, *twice), (125, 306))
        self.assertEqual(self.aimed({"label": "ô nhập tỷ suất", "mark": 1}, ("L_]", (700, 500, 900, 512))), (800, 506))  # khung ô trống OCR đọc ra ký tự rác thì tin số

    @unittest.skipUnless(shutil.which("tesseract"), "máy không có tesseract, phép thử này chạy trong image")
    def test_menu_is_split(self):
        """Lỗi thật đã gặp (b0002): OCR gộp cả thanh menu thành một cụm nên bấm "Hop thu" lại rơi vào mục ở giữa."""
        screen = Image.new("RGB", (900, 200), "white"); ImageDraw.Draw(screen).text((40, 80), "Ho tro khach  |  Don hang  |  Hop thu", fill="black", font_size=20)
        marks = documents.number_labels(screen)[1]; found = documents.find_marks("Hop thu", marks)
        self.assertEqual(len(found), 1); self.assertGreater(marks[found[0]][0], 300); self.assertEqual(documents.plain(marks[found[0]][-1]), "hopthu")

    async def test_typed_text_must_show(self):
        """Lỗi thật đã gặp (b0002): bấm vào nhãn "Nội dung" rồi gõ cả bức thư, chữ mất hết mà không ai báo, lặp năm lần."""
        shots = [Image.new("RGB", (1280, 720), color) for color in ("white", "gray", "white", "gray")]
        box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: shots.pop(0).save(target))), "gui_x")
        box.helper = mock.AsyncMock(return_value={"done": 2, "total": 2, "error": ""})  # type: ignore[method-assign]
        for seen, extra, want in (("Nội dung", [], "warning"), ("Kết quả cập nhât: CHAP_NHAN", [], "ok"), ("Nội dung", [{"type": "key", "keys": ["Return"]}], "ok")):
            with mock.patch.object(documents, "find_labels", return_value=[(seen, (100, 200, 160, 212))]):
                if not box.screen: await box.gui_action([])
                result = await box.gui_action([{"type": "click", "x": 100, "y": 100}, {"type": "type", "text": "Kết quả cập nhật: CHAP_NHAN"}, *extra])
            self.assertEqual(result.status, want, (seen, extra))

    @staticmethod
    def form(value: str = "") -> Image.Image:
        """Màn hình của lỗi thật (r224): tiêu đề trùng chữ với nút, ô nhập trống nằm cạnh nhãn."""
        screen = Image.new("RGB", (1280, 720), "white"); pen = ImageDraw.Draw(screen)
        for at, text, size in (((8, 190), "DUYET PHIEU", 26), ((8, 330), "MA LY DO", 16), ((400, 600), "HOP PHEP", 16)): pen.text(at, text, fill="black", font_size=size)
        for box, text in (((8, 240, 130, 264), "DUYET PHIEU"), ((100, 326, 300, 350), value)): pen.rectangle(box, outline="#555", fill="#efefef" if box[0] == 8 else "white"); pen.text((box[0] + 10, box[1] + 5), text, fill="black", font_size=14)
        return screen

    def test_boxes(self):
        """Nút và ô nhập đứng riêng, ô bảng thì dính nhau; ô trống mang tên nhãn bên trái."""
        screen = self.form(); pen = ImageDraw.Draw(screen)
        for x in (500, 600, 700): pen.rectangle((x, 400, x + 100, 424), outline="#999")
        found = documents.find_boxes(screen); self.assertEqual([b[1] for b, alone in found.items() if alone], [241, 327], found); self.assertEqual(sum(b[1] == 401 for b in found), 3, found)
        with mock.patch.object(documents, "find_labels", return_value=[("MA LY DO", (8, 330, 82, 346))]): marks = documents.number_labels(screen)[1]
        self.assertEqual([m.names for m in marks.values() if m.box and not m.text and m.names], [("MA LY DO",)])

    def test_stacked_fields(self):
        """Lỗi thật đã gặp (r226): hai ô nhập xếp chồng cách nhau vài điểm ảnh, khe hở ghép với một ô thành khung giả nên cả hai bị coi là ô của bảng, mất số và mất nhãn. Ô bảng thật thì vẫn dính nhau."""
        for gap, alone in ((3, True), (6, True), (8, True), (10, True), (20, True), (0, False)):
            screen = Image.new("RGB", (1280, 720), "white"); pen = ImageDraw.Draw(screen)
            for i in range(4): pen.rectangle((444, 394 + i * (30 + gap), 804, 424 + i * (30 + gap)), outline="#767676")
            found = documents.find_boxes(screen); self.assertEqual((len(found), set(found.values())), (4, {alone}), (gap, found))

    @unittest.skipUnless(shutil.which("tesseract"), "máy không có tesseract, phép thử này chạy trong image")
    def test_button_over_heading(self):
        """Lỗi thật đã gặp (r224): bấm "Duyệt phiếu" luôn rơi vào tiêu đề nên phiếu không bao giờ được duyệt; ô trống thì không có cách nào gọi tên."""
        box = self.box(None, "gui_x"); box.screen = self.form(); box.marks = documents.number_labels(box.screen)[1]
        def spot(action: dict, typing: bool = False) -> tuple:
            got = box.aim(action, typing); assert isinstance(got, tuple), got
            return round(got[0]["x"] * 1.28), round(got[0]["y"] * 0.72)
        x, y = spot({"type": "click", "label": "Duyệt phiếu"}); self.assertTrue(8 < x < 130 and 240 < y < 264, (x, y))
        for action in ({"label": "Mã lý do"}, {"label": "Mã lý do", "x": 150}, {"label": "ô Mã lý do"}):
            x, y = spot({"type": "click", **action}, True); self.assertTrue(100 < x < 300 and 326 < y < 350, (action, x, y))

    async def screens(self, *shots: Image.Image, mode: str = "gui_x"):
        """Bộ công cụ với các ảnh chụp cho trước, đã xem ảnh đầu tiên."""
        left = list(shots); box = self.box(mock.Mock(download_file=mock.AsyncMock(side_effect=lambda source, target: left.pop(0).save(target))), mode)
        box.helper = mock.AsyncMock(return_value={"done": 1, "total": 1, "error": "", "title": ""})  # type: ignore[method-assign]
        await box.gui_action([])
        return box

    @unittest.skipUnless(shutil.which("tesseract"), "máy không có tesseract, phép thử này chạy trong image")
    async def test_type_into_field(self):
        """Lỗi thật đã gặp (r224): HET_PHEP gõ trượt ô mà harness vẫn báo ổn, vì chữ "phép" có ở chỗ khác. Giờ gõ kèm nhãn và đọc lại đúng ô đó."""
        for value, want in (("HETPHEP", "ok"), ("", "warning")):
            shot = self.form(value); ImageDraw.Draw(shot).rectangle((900, 60, 960, 90), fill="red"); box = await self.screens(self.form(), shot); result = await box.gui_action([{"type": "type", "label": "Mã lý do", "text": "HET_PHEP"}])
            sent = box.helper.await_args.kwargs["actions"]; self.assertEqual([a["type"] for a in sent], ["click", "key", "type"]); self.assertTrue(100 < sent[0]["x"] < 300 and 326 < sent[0]["y"] < 350, sent)  # type: ignore[union-attr]
            self.assertEqual(result.status, want, result.text())
        box = await self.screens(self.form()); self.assertIn("không thấy ô nhập", (await box.gui_action([{"type": "type", "label": "HOP PHEP", "text": "abc"}])).summary)

    async def test_pixels_or_thousandths(self):
        """Lỗi thật đã gặp (r224): model đưa điểm ảnh, harness hiểu là phần nghìn nên bấm vào hàng khác năm phút liền."""
        with mock.patch.object(documents, "find_labels", return_value=[]):
            box = await self.screens(*[self.form()] * 5)
            for point, want in (((200, 338), (200, 338)), ((60, 350), (77, 252)), ((900, 900), (1152, 648)), ((1100, 300), (1100, 300))):  # trúng ô nếu là điểm ảnh; trúng nút nếu là phần nghìn; không trúng gì; vượt 1000
                box.tried.clear(); await box.gui_action([{"type": "click", "x": point[0], "y": point[1]}]); sent = box.helper.await_args.kwargs["actions"][0]  # type: ignore[union-attr]
                self.assertTrue(abs(sent["x"] - want[0]) <= 1 and abs(sent["y"] - want[1]) <= 1, (point, sent))

    async def test_loose_actions(self):
        """Lệch khuôn thì sửa chứ không bỏ lượt: region trong thao tác, triple_click, key thay cho type; cuộn không quá một màn hình."""
        with mock.patch.object(documents, "find_labels", return_value=[]):
            box = await self.screens(*[self.form()] * 4)
            zoom = await box.gui_action([{"type": "wait", "seconds": 0.1}, {"region": [0, 0, 500, 500], "actions": []}]); self.assertIn("phóng to", zoom.summary)
            await box.gui_action([{"type": "triple_click", "x": 500, "y": 900}, {"key": ["ctrl", "c"]}, {"type": "scroll", "dy": 10}])
        self.assertEqual([(a["type"], a.get("dy")) for a in box.helper.await_args.kwargs["actions"]], [("double_click", None), ("click", None), ("key", None), ("scroll", config.SCROLL_STEPS)])  # type: ignore[union-attr]

    async def test_click_without_effect(self):
        """Chỉ con trỏ chuột di chuyển thì không được báo là đã làm xong."""
        def at(x: int, y: int) -> Image.Image: screen = self.form(); ImageDraw.Draw(screen).polygon(((x, y), (x, y + 16), (x + 11, y + 11)), fill="black"); return screen
        with mock.patch.object(documents, "find_labels", return_value=[]):
            box = await self.screens(self.form(), at(640, 360), at(128, 648)); await box.gui_action([{"type": "click", "x": 500, "y": 500}])
            result = await box.gui_action([{"type": "click", "x": 100, "y": 900}]); self.assertEqual(result.status, "warning"); self.assertIn("KHÔNG có tác dụng", result.summary)

    def reasons(self, code: str): return mock.patch.object(documents, "find_labels", return_value=[("Mã lý do", (8, 330, 82, 346)), (code, (110, 332, 200, 344)), ("Từ chối", (18, 245, 100, 259)), ("Vũ Mỹ Nga", (400, 600, 480, 616))])

    async def test_reason_before_reject(self):
        """Lỗi thật đã gặp (r224, r225): từ chối bằng mã lý do phần mềm chọn sẵn. Soát ở mọi bản ghi, mọi vị trí trong lần gọi; ô và note khớp nhau thì không tốn lượt nào."""
        async def press(box, note: str, *labels: str): box.note = note; box.step += 1; before = box.helper.await_count; result = await box.gui_action([{"type": "click", "label": name} for name in labels]); return result.summary, box.helper.await_count - before
        for note, held in (("Bấm Từ chối", True), ("cần chọn TRUNG_CA_TRUC trước", True), ("ô là HET_NGAY_PHEP, đúng ra TRUNG_CA_TRUC", True), ("mã HET_NGAY_PHEP đã đúng", False)):
            with self.reasons("HET NGAY PHEP"):
                box = await self.screens(*[self.form()] * 9); summary, sent = await press(box, note, "Từ chối"); self.assertEqual(("CHƯA bấm Từ chối" in summary, sent), (held, 0 if held else 1), note)
                if held: self.assertIn("HET NGAY PHEP", summary); self.assertEqual((await press(box, note, "Từ chối"))[1], 1, "đã nhắc rồi thì cho qua"); box.tried.clear(); self.assertEqual((await press(box, note, "Từ chối"))[1], 0, "bản ghi sau lại phải soát")
        with self.reasons("HET_NGAY_PHEP"):
            box = await self.screens(*[self.form()] * 9); summary, _ = await press(box, "mã HET_NGAY_PHEP", "Vũ Mỹ Nga", "Từ chối")
            self.assertIn("CHƯA bấm Từ chối", summary); self.assertEqual([a["x"] for a in box.helper.await_args.kwargs["actions"]], [440])  # chọn đơn rồi dừng để xem ô lý do của đơn đó  # type: ignore[union-attr]
            box = await self.screens(*[self.form()] * 9); box.note = "mã HET_NGAY_PHEP"; await box.gui_action([{"type": "type", "label": "ô ghi chú", "x": 700, "y": 700, "text": "a"}, {"type": "click", "label": "Từ chối"}]); self.assertEqual(len(box.helper.await_args.kwargs["actions"]), 3)  # gõ ghi chú không làm đổi ô lý do  # type: ignore[union-attr]
            box.step += 2; self.assertIn("CHƯA bấm", (await press(box, "", "Từ chối"))[0])  # sang đơn khác rồi thì không còn được miễn
            box = await self.screens(*[self.form()] * 9); await press(box, "", "HET_NGAY_PHEP", "Từ chối"); self.assertEqual(len(box.helper.await_args.kwargs["actions"]), 2)  # vừa tự chọn mã  # type: ignore[union-attr]

    def test_reason_read_with_its_label(self):
        """Lỗi thật đã gặp (r225): máy đọc gộp nhãn và ô lý do thành một cụm, còn nút Từ chối đứng cạnh nhãn thì bị coi là ô lý do."""
        box = self.box(None, "gui_x"); button = documents.Mark(520, 412, 78, (483, 400, 561, 427), ("Mã lý do khi từ chối: HET_NGAY_PHEP",), "Từ chối")
        for text, want in (("Mã lý do khi từ chối: HET_NGAY_PHEP", "HET_NGAY_PHEP"), ("Mã lý do khi từ chối:", None), ("Lý do: Về quê có việc", None)): box.marks = {"1": button, "2": documents.Mark(200, 412, 300, None, (), text)}; self.assertEqual((box.reason_value() or "").strip() or None, want, text)

    async def test_screen_copies(self):
        """Lỗi thật đã gặp (r225): mở đi mở lại sáu phiếu, bốn báo giá vì ảnh chỉ còn hai lượt. Mỗi màn hình được chép một lần, giữ trọn khúc có dòng mới kể cả dòng trùng ở giữa."""
        def page(code: str, money: str) -> list: return [(text, (x, y, x + 80, y + 14)) for y, line in ((100, ("Danh sách phiếu",)), (200, ("Số phiếu:", code)), (230, ("Ngày:", "26/10/2026")), (260, ("Số tiền:", money))) for x, text in zip((100, 300), line)]
        pages = [page("PC-1", "5.000.000 đ"), page("PC-2", "7.000.000 đ"), page("PC-1", "5.000.000 đ")]
        shots = [Image.new("RGB", (1280, 720), color) for color in ("white", "gray", "silver")]
        with mock.patch.object(documents, "find_labels", side_effect=pages): box = await self.screens(*shots); await box.gui_action([{"type": "wait"}]); await box.gui_action([{"type": "wait"}])
        self.assertEqual([copy.splitlines()[1:] for copy in box.copies], [["Danh sách phiếu", "Số phiếu: | PC-1", "Ngày: | 26/10/2026", "Số tiền: | 5.000.000 đ"], ["Số phiếu: | PC-2", "Ngày: | 26/10/2026", "Số tiền: | 7.000.000 đ"]])
        self.assertIn("# Đã xem", prompts.first_message("đề", "", "", {}, "", [], "", [], "", (), box.copies)); self.assertNotIn("# Đã xem", prompts.first_message("đề", "", "", {}, "", [], "", [], ""))
        box.marks = {str(n): documents.Mark(100, 100 + 20 * n, 80, None, (), f"dòng {n} " + "x" * 90) for n in range(25)}
        with mock.patch.object(config, "COPY_CHARS", 2_000): box.copy_screen("Bảng dài"); self.assertEqual(len(box.copies), 1); self.assertIn("Bảng dài", box.copies[0])  # quá trần thì bỏ bản cũ nhất, luôn giữ bản mới

    async def test_mail_must_be_saved(self):
        """Lỗi thật đã gặp (r225): kết thúc mà chưa trả lời thư. Nhắc đúng một lần; thư đã lưu, hoặc đề không cần ghi gì, thì không nhắc."""
        for instruction, saved, want in (("Trả lời đúng **1 thư** vào thư yêu cầu. Ghi `/app/output/a.json`.", {"lưu"}, "error"), ("Trả lời đúng **1 thư** vào thư yêu cầu.", {"lưu", "thư"}, "ok"), ("Duyệt các phiếu.", set(), "error"), ("Duyệt các phiếu.", {"lưu"}, "ok"), ("Đọc báo cáo rồi ghi `/app/output/a.json`; `POST /v1/action`: gửi 1 thao tác JSON.", set(), "ok")):
            box = tools.Tools(None, "gui_x", checks.build_contract(instruction), instruction, gateway("http://x"), lambda: 500, Path(tempfile.mkdtemp())); box.saved = saved
            with mock.patch.object(checks, "check_outputs", mock.AsyncMock(side_effect=lambda *_: [])): first, second = await box.finish(""), await box.finish("")
            self.assertEqual((first.status, second.status), (want, "ok"), instruction); self.assertEqual(prompts.NOT_SAVED in first.body, want == "error")
        with mock.patch.object(documents, "find_labels", return_value=[("Người nhận", (8, 330, 90, 346)), ("Lưu", (18, 245, 60, 259)), ("a@x.vn", (110, 332, 160, 344))]):
            box = await self.screens(*[self.form("abc" * n) for n in range(3)]); await box.gui_action([{"type": "type", "label": "Người nhận", "text": "a@x.vn"}]); self.assertEqual(box.saved, set())
            await box.gui_action([{"type": "click", "label": "Lưu"}]); self.assertEqual(box.saved, {"lưu", "thư"})

    def test_rules_from_screen(self):
        """Quy chế mở trên màn hình được chép lại một lần: màn hình cuộn chồng nhau không tạo dòng lặp, bản dài hơn được giữ."""
        first = ["Điều 1. Phạm vi xét duyệt", "Điều 2. Dư nợ của khách là số tiền", "Điều 4. Hạn mức ghi ở trang khách"]
        self.assertEqual(documents.merge_lines(first, ["Điều 2. Dư nợ của khách là số tiền còn phải thu", "Điều 3. Nợ quá hạn thì từ chối"]), [first[0], "Điều 2. Dư nợ của khách là số tiền còn phải thu", "Điều 3. Nợ quá hạn thì từ chối", first[2]])
        self.assertIn("# Quy chế (harness chép", prompts.first_message("đề", "", "", {}, "", [], "", [], "", first)); self.assertNotIn("# Quy chế (harness chép", prompts.first_message("đề", "", "", {}, "", [], "", [], ""))
        box = self.box(None, "gui_x")
        with mock.patch.object(documents, "text_lines", return_value=[*first, "Điều 5. Thứ tự ưu tiên"]):
            self.assertEqual(box.copy_screen_rules(self.form(), "Danh sách phiếu"), ""); self.assertIn("đã chép 4 dòng", box.copy_screen_rules(self.form(), "Quy chế bán chịu - Chromium"))
        with mock.patch.object(documents, "text_lines", return_value=[]): self.assertIn("cuộn quá", box.copy_screen_rules(self.form(), "Quy chế bán chịu - Chromium"))
        self.assertEqual(len(box.screen_rules), 4)

    async def test_silent_errors_and_missing_pages(self):
        """Lỗi thật đã gặp (b0002): code nuốt lỗi làm rơi 25 trong 84 dòng nhật ký; đoán địa chỉ web 404 hơn 50 lần."""
        for code, want in (("try: f()\nexcept ValueError: pass", True), ("for a in b:\n  try: f()\n  except Exception: continue", True), ("def g():\n  try: return 1\n  except KeyError: return None", True), ("try: f()\nexcept ValueError as e: print(e)", False)): self.assertEqual(tools.swallows_errors(code), want, code)
        box = self.box(None, "web"); box.execute = mock.AsyncMock(return_value=(0, "status 404", "/tmp/work/a.out"))  # type: ignore[method-assign]
        hints = [(await box.run_code("print(1)")).next for _ in range(3)]
        self.assertEqual([prompts.NOT_FOUND in h for h in hints], [False, False, True])

    async def test_lost_sheets(self):
        """Lỗi thật đã gặp (d2): ghi tệp mới làm mất sheet của tệp gốc. Tệp không liên quan tới tệp gốc thì không xét."""
        books = {"/app/files/a.xlsx": ["Doanh thu", "Sáp nhập"], "/app/output/a.xlsx": ["Doanh thu"], "/app/output/b.xlsx": ["Tong hop"], "/app/output/c.xlsx": ["Doanh thu", "Sáp nhập", "Nháp"]}
        box = self.box(None, "file"); box.app_files, box.instruction = [(1, "/app/files/a.xlsx")], "Không thêm sheet."
        box.sheet_names = mock.AsyncMock(side_effect=lambda path: books[path])  # type: ignore[method-assign]
        for path, want in (("a", "mất sheet ['Sáp nhập']"), ("b", ""), ("c", "thừa sheet ['Nháp']")): box.contract.files = [f"/app/output/{path}.xlsx"]; self.assertIn(want, "".join(await box.lost_sheets())); self.assertEqual(bool(want), bool(await box.lost_sheets()))

    def test_same_screen(self):
        """Con trỏ nhấp nháy không tính là màn hình đã đổi; một dòng chữ mới thì có."""
        plain = Image.new("RGB", (400, 300), "white"); caret, typed = plain.copy(), plain.copy()
        ImageDraw.Draw(caret).line((50, 50, 50, 66), fill="black"); ImageDraw.Draw(typed).text((50, 50), "abc", fill="black")
        self.assertTrue(documents.same_screen(plain, caret)); self.assertFalse(documents.same_screen(plain, typed)); self.assertFalse(documents.same_screen(plain, plain.resize((200, 150))))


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
        x, y, *_ = next(mark for mark in documents.number_labels(screen)[1].values() if "DUYET" in mark[-1])
        self.assertTrue(300 < x < 420 and 400 < y < 430, (x, y))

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
