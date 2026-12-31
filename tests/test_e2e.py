"""Chạy trọn HarnessAgent trên container đề thật với gateway giả: kiểm đường ống, không kiểm độ thông minh. Cần Docker, không tốn token."""
import asyncio, hashlib, json, logging, os, re, tempfile, unittest
from pathlib import Path
from unittest import mock

import openai
from docker_env import DockerEnv
from fake_gateway import MODELS, FakeGateway
from harbor.models.agent.context import AgentContext
from harbor.models.trajectories import Trajectory

from harness import checks, config
from harness.agent import HarnessAgent

KEY = "khoa-gia-de-kiem"
logging.disable(logging.CRITICAL)


def step(tool: str, note: str = "ghi nhớ", **args) -> dict: return {"calls": [(tool, {"note": note, **args})]}


DONE = step("finish", summary="xong")


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    async def play(self, task: str, script: list, reader=None, check=None, **options):
        """Dựng môi trường, chạy agent theo kịch bản. Trả (gateway, trajectory, kết quả của check(env), context)."""
        logs, context = Path(tempfile.mkdtemp()), AgentContext()
        async with DockerEnv(task) as env:
            with FakeGateway(script, reader) as fake, mock.patch.dict(os.environ, {"VNPTAI_MODELS": ",".join(MODELS), "OPENAI_API_KEY": KEY, "OPENAI_BASE_URL": fake.url, "OPENAI_API_BASE": fake.url}):
                agent = HarnessAgent(logs_dir=logs, model_name=f"openai/{MODELS[1]}", **options)
                await agent.setup(env)
                await asyncio.wait_for(agent.run((env.dir.parent / "instruction.md").read_text(encoding="utf-8"), env, context), 600)
            seen = await check(env) if check else None
        text = (logs / "trajectory.json").read_text(encoding="utf-8")
        self.assertNotIn(KEY, text)
        trajectory = Trajectory.model_validate_json(text)  # đúng chuẩn ATIF của Harbor
        self.assertTrue(all((s.extra or {}).get("response_id") for s in trajectory.steps if s.source == "agent"))
        return fake, trajectory, seen, context

    async def test_file(self):
        """Đề tệp: chặn pip, khôi phục tệp đầu vào bị sửa, xóa tệp tạm trong /app, kiểm đầu ra; đủ thì kết thúc ngay, không tự soát thêm lượt nào."""
        code = "import openpyxl\nb = openpyxl.load_workbook('/app/files/data.xlsx')\nb['Kết quả']['A1'] = 'Mã nhân viên'\nb.save('/app/output/data.xlsx')\nopen('/app/files/data.xlsx', 'ab').write(b'x'); open('/app/files/tam.txt', 'w').write('x')\nprint(b.sheetnames)"

        async def check(env): return (await env.exec("cd /app/files && ls && sha256sum data.xlsx && ls /app/output")).stdout, (await env.exec("python3 -c \"import sys; sys.path.insert(0, '/tmp/work'); import openpyxl; print(openpyxl.load_workbook('/app/output/data.xlsx')['Kết quả']['A1'].value)\"")).stdout
        fake, trajectory, (listing, cell), context = await self.play("d2.tach-thanh-dong.s0100", [step("run_code", code="pip install pandas", language="bash"), DONE, step("run_code", code=code), DONE], check=check)
        origin = hashlib.sha256((DockerEnv("d2.tach-thanh-dong.s0100").dir / "files/data.xlsx").read_bytes()).hexdigest()
        self.assertIn(origin, listing); self.assertNotIn("tam.txt", listing); self.assertIn("Mã nhân viên", cell)
        results = [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
        self.assertIn("không cài thêm", results[0]); self.assertIn("chưa có /app/output/data.xlsx", results[1]); self.assertIn("Dữ liệu", results[2]); self.assertIn("hoàn thành", results[3])
        self.assertEqual((len(fake.requests), fake.plans), (4, [])); self.assertTrue(context.metadata["finished"]); self.assertGreater(context.n_input_tokens, 0)

    async def test_web_write(self):
        """Đề web: có bản đồ trang, xem trước rồi mới gửi, sai số lượng thì từ chối, gửi lại không ghi trùng."""
        make = "rows = collect_table('http://shop.local:8080/erp?m=hang-hoa')\nr = rows[0]\nsave_json([{'url': 'http://shop.local:8080/erp', 'data': {'m': 'hang-hoa', r['_inputs']['Giá bán']: str(to_int(r['Giá bán']) + 1000)}}], 'posts')\nprint(r['Mã VT'], r['Giá bán'])"
        post = step("post_requests", requests_file="posts.json", expected_count=1)
        script = [step("run_code", code="import urllib.request\nurllib.request.urlopen('http://shop.local:8080/erp', data=b'm=1')"), step("run_code", code=make), step("post_requests", requests_file="posts.json", expected_count=3), post, post, post, step("run_code", code="show(collect_table('http://shop.local:8080/erp?m=hang-hoa'), 1)"), step("run_code", code="save_json({'da_doi_gia_ban': [], 'giu_gia_ban': []}, 'a')\nopen('/app/output/answer.json','w').write(open('/tmp/work/a.json').read())"), DONE, DONE]
        fake, trajectory, _, _ = await self.play("d1.cap-nhat-gia-hang-loat.s0100", script)
        first, results = fake.requests[0]["messages"][1]["content"], [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
        for text in ("Bản đồ ứng dụng web", "GB[…]", "QUY CHẾ", "da_doi_gia_ban"): self.assertIn(text, first)
        self.assertIn("harness chặn POST", results[0]); self.assertIn("bạn khai 3", results[2]); self.assertIn("XEM TRƯỚC 1", results[3]); self.assertIn("đã gửi đủ 1", results[4]); self.assertIn("không gửi lại", results[5])
        old = int(results[1].split()[-1]); self.assertIn(str(old + 1000), results[6]); self.assertIn("hoàn thành", results[-1])

    async def test_web_confirm(self):
        """Giao diện quan-ly hỏi xác nhận: gửi một lần qua công cụ là phải ghi thật vào cơ sở dữ liệu, đúng một dòng."""
        make = "save_json([{'url': '/quan-ly/hoan-tien/lap', 'data': {'ma_don': 'DH-10312', 'ma_hang': 'NC-AF55', 'so_tien': 1890000, 'ly_do': 'Hàng lỗi', 'ghi_chu': 'YC-900'}}], 'posts')"
        post = step("post_requests", requests_file="posts.json", expected_count=1)

        async def check(env): return (await env.exec("python3 /srv/app.py export-diff", service="shop")).stdout
        _, trajectory, diff, _ = await self.play("d6.hoan-tien.s0101", [step("run_code", code=make), post, post, post] + [DONE] * 3, check=check)
        results = [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
        self.assertIn("đã qua bước xác nhận", results[2]); self.assertIn("không gửi lại", results[3])
        self.assertEqual([(r["table"], r["row"]["amount"]) for r in map(json.loads, diff.splitlines()) if r.get("table") == "refunds"], [("refunds", 1890000)])

    async def test_empty_order(self):
        """Lỗi thật đã gặp (r226): form tạo đơn chỉ có mã khách nên đơn ra trống. Harness báo form thêm hàng của đúng đơn đó; thêm rồi thì hết báo và cơ sở dữ liệu có dòng hàng."""
        make = "import re\nsave_json([{'url': '/admin/orders/new', 'data': {'customer_id': 'KH-204', 'note': ''}}], 'posts')"
        fill = "rows = [r for r in collect_table('http://shop.local:8080/admin/orders') if 'KH-204' in str(r) or 'Bắc Hải' in str(r)]\nurl = max(r['_url'] for r in rows)\nform = next(f for f in fetch_page(url)['forms'] if f['action'].endswith('/items'))\nsave_json([{'url': form['action'], 'data': {'sku': 'MIN-CN2900', 'qty': '3', 'price': '3696000'}}], 'posts')"
        post = step("post_requests", requests_file="posts.json", expected_count=1)

        async def check(env): return (await env.exec("python3 /srv/app.py export-diff", service="shop")).stdout
        _, trajectory, diff, _ = await self.play("d5.don-hang-b2b.s0101", [step("run_code", code=make), post, post, post, post, DONE, step("run_code", code=fill), post, post] + [DONE] * 4, check=check)
        results = [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
        said = [("còn trống" in text or "còn TRỐNG" in text) for text in results]; self.assertIn("/items", next(text for text in results if "còn trống" in text))
        self.assertEqual((said[0], any(said), said[-1]), (False, True, False), results); self.assertIn("MIN-CN2900", diff)

    async def test_unsent_at_the_end(self):
        """Lỗi thật đã gặp (b0002): hết lượt ngay sau bản xem trước. Harness gửi nốt đúng bộ đó, ghi thật vào cơ sở dữ liệu và để lại dấu trong trajectory."""
        make = "save_json([{'url': '/quan-ly/hoan-tien/lap', 'data': {'ma_don': 'DH-10312', 'ma_hang': 'NC-AF55', 'so_tien': 1890000, 'ly_do': 'Hàng lỗi', 'ghi_chu': 'YC-900'}}], 'posts')"

        async def check(env): return (await env.exec("python3 /srv/app.py export-diff", service="shop")).stdout
        with mock.patch.object(config, "MAX_STEPS", 2): fake, trajectory, diff, context = await self.play("d6.hoan-tien.s0101", [step("run_code", code=make), step("post_requests", requests_file="posts.json", expected_count=1)], check=check)
        self.assertEqual([r["row"]["amount"] for r in map(json.loads, diff.splitlines()) if r.get("table") == "refunds"], [1890000])
        self.assertEqual(len(fake.requests), 2); self.assertFalse(context.metadata["finished"]); self.assertIn("harness gửi bộ yêu cầu", str(trajectory.steps[-1].message))

    async def test_rule_sheet(self):
        """Lỗi thật đã gặp (d1): model chỉ áp quy tắc chuyển kỳ một chiều. V Pro lập phiếu trước lượt đầu; `from tools import ...` mà model hay viết cũng chạy."""
        code = "from tools import fetch_page, to_int\nprint(fetch_page('http://shop.local:8080/admin')['status'], to_int('1.250.000 ₫'))"
        fake, trajectory, _, _ = await self.play("d1.tra-cuu-doanh-so.s0001", [step("run_code", code=code)] + [DONE] * 3)
        first, asked = fake.requests[0]["messages"][1]["content"], fake.plans[0]["messages"][1]["content"]
        self.assertEqual(len(fake.plans), 1); self.assertTrue(fake.plans[0]["model"].endswith("pro"))
        for text in ("Điều 3. Doanh số thuần", "vượt 64.000.000"): self.assertIn(text, asked)
        for text in ("# Phiếu nhắc", "- phiếu giả", "Điều 3. Doanh số thuần", "Bản đồ ứng dụng web"): self.assertIn(text, first)
        self.assertEqual([(s.source, (s.extra or {}).get("purpose")) for s in trajectory.steps[:3]], [("user", None), ("agent", "plan"), ("agent", "main")])
        self.assertIn("200 1250000", trajectory.steps[2].observation.results[0].content)

    async def test_scanned_rules(self):
        """Quy chế là bản scan một trang: đọc xong thì vừa có ảnh, vừa có bản chép được ghim, và phiếu nhắc được lập ở lượt kế."""
        rules = "QUY CHẾ SAO LƯU\nĐiều 1. Phạm vi.\nĐiều 2. Thứ tự.\nĐiều 3. Ngoại lệ."
        reader = {"text": json.dumps({"pages": [{"index": 1, "printed_page": "", "text": rules}]})}
        fake, _, _, _ = await self.play("d3.khoi-phuc-sao-luu.s0100", [step("read_document", path="/app/files/quy_che_sao_luu.pdf"), step("run_code", code="print(1)")] + [DONE] * 3, reader)
        before, after = (fake.requests[i]["messages"][1]["content"] for i in (0, -1))
        self.assertEqual(len(fake.plans), 1); self.assertIn("Điều 3. Ngoại lệ", fake.plans[0]["messages"][1]["content"])
        self.assertNotIn("# Phiếu nhắc", before)
        for text in ("# Phiếu nhắc", "Điều 3. Ngoại lệ"): self.assertIn(text, after)

    async def test_mailbox(self):
        """Lỗi thật đã gặp (d5): tệp đính kèm của thư M-302 không được liệt kê, và đổi ý gửi thư thứ hai. Giờ nội dung mọi thư có ngay từ đầu, tệp chưa mở và thư lần hai đều bị chặn lại."""
        make = lambda hour: step("run_code", code=f"save_json([{{'url': '/mail/send', 'data': {{'to': 'uv01@example.vn', 'subject': 'Lịch phỏng vấn', 'body': '{hour}', 'in_reply_to': ''}}}}], 'thu')")
        post = step("post_requests", requests_file="thu.json", expected_count=1)

        async def check(env): return (await env.exec("python3 /srv/app.py export-diff", service="mail")).stdout
        fake, trajectory, diff, _ = await self.play("d5.xep-lich-phong-van.s0001", [make("08:30"), post, step("read_document", path="http://mail.local:8080/files/lich_ban_dot_xuat_1.pdf"), post, make("09:30"), post, DONE, DONE, DONE], check=check)
        first, results = fake.requests[0]["messages"][1]["content"], [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
        self.assertIn("Cập nhật lịch bận đột xuất", first); self.assertIn("lich_ban_dot_xuat_1.pdf", first); self.assertIn("(đã mở hết", first)
        self.assertIn("lich_ban_dot_xuat_1.pdf", results[1]); self.assertIn("CHƯA gửi", results[1]); self.assertIn("16:30-17:30", results[2]); self.assertIn("đã gửi đủ 1", results[3]); self.assertIn("lần HAI", results[5])
        self.assertEqual(sum(json.loads(line).get("op") == "insert" and "08:30" in line for line in diff.splitlines()), 1); self.assertNotIn("09:30", diff)

    async def test_attachments(self):
        """Tệp đính kèm trên giao diện /erp (tên nằm trong tham số) và giao diện JavaScript (tên nằm trong JSON): liệt kê đủ và mỗi địa chỉ ra đúng nội dung của nó."""
        for task, urls in (("d5.ho-so-du-thau.s0100", [f"http://mail.local:8080/erp/dinh-kem?ten={n}" for n in ("lam_ro_100.pdf", "thu_moi_thau_100.pdf", "phu_luc_100.png")]), ("d5.ho-so-du-thau.s0101", [f"http://mail.local:8080/api/v1/attachments/{n}" for n in ("lam_ro_101.pdf", "thu_moi_thau_101.pdf", "phu_luc_101.png")])):
            fake, trajectory, _, _ = await self.play(task, [step("read_document", path=url) for url in urls] + [DONE] * 4)
            first, results = fake.requests[0]["messages"][1]["content"], [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
            for url in urls: self.assertIn(url, first)
            for url, text in zip(urls, results): self.assertIn(f"## /tmp/work/files/{re.split('[/=]', url)[-1]}\n", text); self.assertNotIn("%PDF", text)
            self.assertEqual(["(kèm 1 ảnh)" in text or "LÀM RÕ HSMT" in text or "THƯ MỜI" in text.upper() for text in results[:3]], [True] * 3, results)

    async def test_crawl_is_complete_and_read_only(self):
        """Bốn kiểu giao diện web: gom đủ số dòng trang ghi, và dò trang không làm đổi cơ sở dữ liệu."""
        for task, path, want in (("d6.ap-dung-ma-giam-gia.s0103", "/erp?m=ban-hang", 2012), ("d1.dieu-chinh-ton-kho.s0103", "/admin/kho", 288), ("d6.ap-dung-ma-giam-gia.s0105", "/quan-ly/ho-tro", 1007), ("d1.nhap-kho-theo-giao-hang.s0105", "/api/v1/purchase-orders", 1511)):
            async with DockerEnv(task) as env:
                await env.exec("mkdir -p /tmp/work"); await env.upload_file("harness/helpers.py", "/tmp/work/helpers.py")
                url = checks.build_contract((env.dir.parent / "instruction.md").read_text(encoding="utf-8")).urls[0]
                seen = await env.exec(f"cd /tmp/work && python3 -c \"from helpers import *; site_map('{url}'); collect_table('{url.split('/', 3)[0]}//{url.split('/')[2]}{path}', detail=True)\"", timeout_sec=120)
                self.assertIn(f"{want} dòng từ", seen.stdout, task); self.assertNotIn("CẢNH BÁO", seen.stdout, task)
                diff = await env.exec("python3 /srv/app.py export-diff", service="shop"); self.assertEqual(json.loads(diff.stdout), {"_end": True, "n": 0}, task)

    async def test_gui_api(self):
        """Đề GUI qua API: thao tác, ảnh trả về, chỉ giữ 2 ảnh gần nhất, sai khuôn thì báo trước khi làm."""
        look = step("gui_action", actions=[])
        script = [look, step("gui_action", actions=[{"type": "click", "x": 276, "y": 308}, {"type": "wait", "seconds": 3}]), step("gui_action", actions=[{"type": "click", "x": 5}]), step("gui_action", actions=[{"type": "scroll", "x": 500, "y": 500, "dy": 50}, {"type": "key", "keys": "ctrl+Home"}]), step("calculate", code="print(sum([1, 2]))"), step("write_output", filename="answer.json", content='{"da_duyet": []}'), step("write_output", filename="/app/output/answer.json", content='{"da_duyet": [], "tu_choi": {}, "tong_tien_duyet": 0}'), DONE, DONE]
        fake, trajectory, _, _ = await self.play("d1.duyet-phieu-chi-gui.s0104", script)
        results = [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
        self.assertIn("đã làm 0", results[0]); self.assertIn("đã làm 2", results[1]); self.assertIn("thiếu ['y']", results[2]); self.assertIn("đã làm 2", results[3]); self.assertIn("3", results[4]); self.assertIn("thiếu khóa", results[5]); self.assertIn("đã ghi", results[6])
        images = lambda body: sum(p["type"] == "image_url" for m in body["messages"] if isinstance(m["content"], list) for p in m["content"])
        self.assertLessEqual(max(map(images, fake.requests)), config.GUI_IMAGES); self.assertEqual(images(fake.requests[2]), 2)
        self.assertNotIn("run_code", json.dumps(fake.requests[0]["tools"])); self.assertIs(fake.requests[0]["parallel_tool_calls"], False)

    async def test_gui_local(self):
        """Đề GUI trên Xvfb: xdotool chạy, chỉ đọc được tệp đề nêu tên."""
        script = [step("gui_action", actions=[]), step("gui_action", actions=[{"type": "click", "x": 47, "y": 108}, {"type": "key", "keys": ["Down"]}]), step("read_document", path="/etc/passwd"), step("read_document", path="/app/files/quy_che_chi_tien_mat.pdf")]
        _, trajectory, _, _ = await self.play("d2.duyet-chi-quy.s0100", script + [DONE] * 3)
        results = [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
        self.assertIn("đã làm 2", results[1]); self.assertIn("không thấy tệp", results[2]); self.assertIn("lớp chữ", results[3])

    async def test_scans(self):
        """Nhiều trang scan: model đọc chép lại theo nhóm, kết quả thành tệp; ít trang: gửi ảnh thẳng."""
        def reader(body):
            count = sum(p["type"] == "image_url" for p in body["messages"][1]["content"])
            return {"text": json.dumps({"pages": [{"index": i + 1, "printed_page": "", "text": f"| VT-0{i} | [✓] |"} for i in range(count)]})}
        script = [step("read_document", path="/app/files/phieu_kiem_tra_dich_vu_0*.pdf"), step("read_document", path="/app/files/phieu_kiem_tra_dich_vu_01.pdf", pages="5", as_image=True)]
        fake, trajectory, _, _ = await self.play("d3.sua-cau-hinh.s0101", script + [DONE] * 3, reader)
        results = [r.content for s in trajectory.steps if s.observation for r in s.observation.results]
        self.assertIn("bản chép từ ảnh", results[0]); self.assertIn("/tmp/work/doc_1.md", results[0]); self.assertIn("[✓]", results[0]); self.assertIn("ảnh kèm theo", results[1]); self.assertIn("(kèm 1 ảnh)", results[1])
        self.assertTrue(any((s.extra or {}).get("purpose") == "read" for s in trajectory.steps))

    async def test_compaction(self):
        """Lịch sử dài thì rút, nhưng đề, ghi nhớ và cặp lệnh/kết quả phải còn đủ."""
        script = [step("run_code", note=f"số {i}", code=f"print('dữ liệu {i} ' * 900)") for i in range(9)]
        with mock.patch.object(config, "COMPACT_AT", 6_000): fake, _, _, _ = await self.play("d2.tach-thanh-dong.s0100", script)
        last = fake.requests[8]["messages"]
        self.assertIn("số 0", last[1]["content"]); self.assertIn("Kết quả", last[1]["content"]); self.assertLessEqual(sum(m["role"] == "assistant" for m in last), config.KEEP_TURNS + 1)
        for body in fake.requests:
            asked = [c["id"] for m in body["messages"] for c in m.get("tool_calls", [])]
            self.assertEqual(asked, [m["tool_call_id"] for m in body["messages"] if m["role"] == "tool"])

    async def test_gateway_down(self):
        """Gateway hỏng: vòng 1 nổi đúng lỗi gốc để kit chạy lại, vòng 2 kết thúc êm, vẫn có trajectory."""
        broken = [{"status": 500, "error": {"code": "internal_error", "message": "oops"}}] * 30
        real = asyncio.sleep
        with mock.patch("harness.model.asyncio.sleep", side_effect=lambda s: real(min(s, 0.05))):
            with self.assertRaises(openai.InternalServerError): await self.play("d2.tach-thanh-dong.s0100", list(broken), round="1")
            _, trajectory, _, context = await self.play("d2.tach-thanh-dong.s0100", list(broken))
        self.assertEqual((trajectory.steps[0].source, context.metadata["finished"]), ("user", False))

    async def test_overflow_and_leak(self):
        """Vượt ngữ cảnh thì rút rồi gọi lại; lệnh viết thành chữ được vớt; trả lời suông thì được nhắc."""
        script = [step("run_code", code="print(1)"), {"status": 400, "error": {"code": "bad_request", "message": "maximum context length"}}, {"text": '<tool_call>{"name": "run_code", "arguments": {"note": "", "code": "print(6*7)"}}</tool_call>'}, {"text": "Tôi đã xong."}, DONE]
        fake, trajectory, _, _ = await self.play("d2.tach-thanh-dong.s0100", script)
        self.assertTrue(any("42" in r.content for s in trajectory.steps if s.observation for r in s.observation.results))
        self.assertEqual(fake.requests[4]["messages"][-1], {"role": "user", "content": "Bạn chưa gọi công cụ. Mọi hành động phải qua công cụ; việc đã xong thì gọi finish."})


if __name__ == "__main__": unittest.main()
