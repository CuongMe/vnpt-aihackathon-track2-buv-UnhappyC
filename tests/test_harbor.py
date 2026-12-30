"""Chạy qua chính Harbor với đúng tham số kit sinh ra, nhưng gateway giả và key giả: không đọc .env.team, không tốn token. Cần Docker."""
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

import evaluate
from docker_env import KIT, find_task
from fake_gateway import MODELS, FakeGateway
from harness import config
from track2.cli import KEY_NAME, harbor_args, harbor_env

KEY = "khoa-gia-de-kiem"
BROKEN = [{"status": 503, "error": {"code": "503", "message": "Service Unavailable"}}]
LOOKUP = """
import openpyxl
book = openpyxl.load_workbook('/app/files/data.xlsx'); sheet = book['Sheet1']
groups = {str(sheet.cell(r, 7).value).strip(): str(sheet.cell(r, 8).value).strip() for r in range(5, sheet.max_row + 1) if sheet.cell(r, 7).value}
for r in range(5, 12):
    found = {groups[c.strip()] for c in str(sheet.cell(r, 3).value or '').split(';') if c.strip() in groups}
    sheet.cell(r, 4).value = ', '.join(sorted(found, key=lambda g: int(g.split()[-1]))) or None
book.save('/app/output/data.xlsx')
"""


def say(tool: str, **args) -> dict: return {"calls": [(tool, {"note": "ghi nhớ", **args})]}


def play(*steps: dict):
    """Trả lời theo số lượt đã đi trong chính cuộc trò chuyện đó, nên nhiều lượt chạy song song không lẫn nhau."""
    def reply(body: dict) -> dict: return [*steps, *[say("finish", summary="xong")] * 9][sum(m["role"] == "assistant" for m in body["messages"])]
    return [reply] * 200


class Harbor(unittest.TestCase):
    def job(self, task: str, script: list, reader=None, timeout: int = 900, **options) -> tuple[list[dict], list[Path], FakeGateway]:
        """Chạy một job, trả (các lượt đọc bằng evaluate.py, thư mục các lượt, gateway giả)."""
        temp = Path(tempfile.mkdtemp()); env_file = temp / "fake.env"
        with FakeGateway(script, reader) as fake:
            env_file.write_text(f"{KEY_NAME}={KEY}\n", encoding="utf-8")
            args = harbor_args({"api_format": "openai_chat_completions", "environment": "docker"}, **{"path": task and find_task(task), "env_file": env_file, "jobs_dir": temp / "jobs", "import_path": "harness.agent:HarnessAgent", "base_url": fake.url, "models": MODELS, "job_name": "thu", **options})
            done = subprocess.run([str(Path(sys.executable).parent / "harbor"), *args], cwd=KIT, env=harbor_env(VNPTAI_MODELS=",".join(MODELS)), capture_output=True, text=True, timeout=timeout)
        folders = [p for p in sorted((temp / "jobs/thu").glob("*")) if (p / "result.json").is_file()]
        self.assertTrue(folders, done.stdout[-2000:] + done.stderr[-2000:])
        for path in (temp / "jobs").rglob("*"):
            if path.is_file(): self.assertNotIn(KEY.encode(), path.read_bytes(), path)
        return [t for f in folders if (t := evaluate.read_trial(f))], folders, fake

    def test_graded_file_task(self):
        """Đề ví dụ có bộ chấm, hai lượt song song trong một tiến trình: bộ chấm cho điểm tối đa, evaluate.py đọc đủ chỉ số."""
        trials, folders, _ = self.job("d2.tra-nhieu-ma.s0004", play(say("run_code", code=LOOKUP)), attempts=2, concurrent=2, agent_kwargs=["round=1"])
        self.assertEqual([(t["right"], t["finished"], t["crash"], t["version"]) for t in trials], [(True, True, "", config.VERSION)] * 2, trials)
        self.assertTrue(all(t["weighted"] > 0 and t["seconds"] > 0 and t["steps"] == 2 for t in trials), trials)
        self.assertEqual(evaluate.summarize(trials)["lượt đúng"], 2)
        for folder in folders: self.assertTrue(json.loads((folder / "agent/trajectory.json").read_text(encoding="utf-8"))["steps"])

    def test_public_web_task(self):
        """Đề public tắt chấm: vẫn lấy về được tệp kết quả và phần ghi vào phần mềm để đối chiếu; lỗi gateway thoáng qua có trong nhật ký của lượt."""
        trials, folders, _ = self.job("d6.hoan-tien.s0115", BROKEN + play(say("write_output", filename="x", content=""), say("run_code", code="save_json({}, 'x')\nopen('/app/output/answer.json', 'w').write('{}')")))
        self.assertEqual((trials[0]["crash"], trials[0]["finished"]), ("", True))
        self.assertEqual((trials[0]["made"]["answer.json"], trials[0]["made"]["(phần mềm)"], trials[0]["right"]), ({}, [], False))
        self.assertIn("lỗi gateway", (folders[0] / "agent/harness.log").read_text(encoding="utf-8"))

    def test_screen_task(self):
        """Đề màn hình: chụp được ảnh qua môi trường thật của Harbor."""
        trials, folders, fake = self.job("d1.duyet-phieu-chi-gui.s0104", play(say("gui_action", actions=[]), say("gui_action", actions=[{"type": "wait", "seconds": 1}])))
        self.assertEqual(trials[0]["crash"], "")
        self.assertEqual(len(list((folders[0] / "agent/screens").glob("*.png"))), 3)  # ảnh thứ ba do finish tự chụp để soát lần cuối
        self.assertIn("data:image/png;base64", json.dumps(fake.requests[1]))

    def test_gateway_outage_is_waited_out(self):
        """Cả ba model lỗi một lúc rồi sống lại: harness tự chờ và làm xong trong cùng lượt, Harbor không phải chạy lại."""
        trials, folders, _ = self.job("d2.tra-nhieu-ma.s0004", BROKEN * 9 + play(say("run_code", code=LOOKUP)), agent_kwargs=["round=1"])
        self.assertEqual([(t["right"], t["crash"]) for t in trials], [(True, "")], trials)
        self.assertEqual(json.loads((folders[0].parent / "result.json").read_text(encoding="utf-8"))["stats"].get("n_retries", 0), 0)

    @unittest.skipUnless(os.environ.get("SWEEP"), "đặt SWEEP=1 để quét cả 100 đề public, khoảng 15 phút")
    def test_sweep(self):
        """Mọi đề public: chuẩn bị, đọc hết tài liệu, chụp màn hình rồi kết thúc. Không đề nào được sập, bỏ bước chuẩn bị hay chạy lâu."""
        def reply(body: dict) -> dict:
            turn, names = sum(m["role"] == "assistant" for m in body["messages"]), [t["function"]["name"] for t in body["tools"]]
            if turn == 0: return say("gui_action", actions=[]) if "gui_action" in names else say("read_document", path="/app/files/**")
            return say("finish", summary="xong")
        def reader(body: dict) -> dict:
            images = sum(p["type"] == "image_url" for p in body["messages"][1]["content"])
            return {"text": json.dumps({"pages": [{"index": i + 1, "printed_page": "", "text": f"trang {i + 1}"} for i in range(images)]})}
        trials, _, fake = self.job("", [reply] * 2_000, reader=reader, timeout=3_400, path=KIT / "tasks/public", concurrent=int(os.environ["SWEEP"]) if os.environ["SWEEP"] != "1" else 4)
        slow, notes = sorted(((round(t["seconds"]), t["task"]) for t in trials), reverse=True), [f"{t['task']}: {f[:220]}" for t in trials for f in t["faults"]]
        print(f"\n{len(trials)} đề, {len(fake.requests)} yêu cầu, chậm nhất {slow[:8]}", *notes, sep="\n")
        self.assertEqual([(t["task"], t["crash"]) for t in trials if t["crash"] or not t["finished"]], [])
        self.assertEqual((len(trials), notes), (100, []))


if __name__ == "__main__": unittest.main()
