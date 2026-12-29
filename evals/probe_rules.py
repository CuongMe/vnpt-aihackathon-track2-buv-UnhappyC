"""Thử riêng phiếu nhắc chỗ dễ sót, không chạy cả đề: V Pro đọc đề và quy chế của 8 dạng đề khác nhau rồi viết phiếu.

    python evals/probe_rules.py [--tasks hoan-tien,d5] [--times 1] [--models pro] [--env-file .env.team]

Phiếu và số token ghi ở probe-rules/. Mỗi phiếu khoảng 10 nghìn token quy đổi. Không in key.
"""
import argparse, asyncio, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harness import config, documents, prompts
from harness.model import Gateway, Trajectory, estimate_tokens, make_limiter
from track2.cli import team_env

LOOK_FOR = {  # điều phiếu phải nhắc và điều nó hay tự thêm, để người đọc đối chiếu; không gửi cho model
    "d1.tra-cuu-doanh-so.s0001": "đủ HAI CHIỀU: hoàn lập sau ngày 05 tháng sau thì ra khỏi tháng giao, và hoàn như vậy của đơn tháng trước thì vào tháng đang hỏi | không tự ghi khoảng ngày",
    "d1.dieu-chinh-ton-kho.s0100": "tồn lúc chốt chỉ tính lại phiếu có ngày SAU ngày kiểm kê; bằng mức hao hụt vẫn trong định mức; hàng thừa hoặc nhóm không có định mức là CHO_XU_LY",
    "d2.duyet-thanh-toan-ncc.s0100": "thư thu hồi, giải tỏa gửi sau; trễ trên 3 ngày thì phạt từ ngày trễ đầu tiên; Phó Giám đốc miễn phạt phải trong thời gian ủy quyền và không quá 75 triệu",
    "d3.sua-cau-hinh.s0100": "✓ ở mọi tệp bị đổi, kể cả tệp đồng bộ liên đới; hiệu lực đúng ngày duyệt; phiếu bổ sung thay giá trị | không tự đặt thứ tự giữa hai mã lý do",
    "d5.xep-lich-phong-van.s0001": "CẢ NHÓM: duyệt hết các tổ hợp, so số ứng viên, rồi tổng hạng, rồi mã ứng viên",
    "d6.ap-dung-ma-giam-gia.s0103": "hạn xét theo ngày ĐẶT; tối thiểu không tính nhóm loại trừ; đơn đã hủy không tính lượt; điều kiện từng mã ở trang Khuyến mãi",
    "d6.cong-tac-phi.s0100": "chức danh theo hồ sơ nhân sự; hạn 10 ngày tính cả ngày nghỉ; khoản thiếu hóa đơn chỉ bị cắt, không từ chối cả đề nghị | không tự đặt số đêm = số ngày - 1",
    "d6.hoan-tien.s0101": "ngày LÀM VIỆC, đồ điện cầm tay chỉ 2 ngày; phí vận chuyển chỉ cộng khi hoàn hết sản phẩm có tính tiền; phiếu 0 đồng không tính là đã hoàn | không tự đặt thứ tự mã từ chối",
}


def request(task: str) -> list[dict]:
    """Đúng yêu cầu mà harness gửi: đề và các tài liệu ngắn có lớp chữ."""
    folder = next(ROOT.glob(f"tasks/*/{task}")); files = folder / "environment/files"
    texts = {f"/app/files/{f.relative_to(files).as_posix()}": "\n".join(p.text for p in documents.load_pages(f, f.name)) for f in sorted(files.rglob("*")) if f.suffix in (".pdf", ".docx", ".txt", ".md")}
    pinned = {path: text for path, text in texts.items() if text.strip() and estimate_tokens([{"content": text}]) <= config.PIN_DOCUMENT}
    return prompts.plan_messages((folder / "instruction.md").read_text(encoding="utf-8"), pinned)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", default=""); parser.add_argument("--models", default="pro")
    parser.add_argument("--times", type=int, default=1); parser.add_argument("--env-file", type=Path, default=ROOT / ".env.team")
    args = parser.parse_args()
    asked = {task: request(task) for task in LOOK_FOR if any(part in task for part in args.tasks.split(","))}
    if not asked: parser.error(f"--tasks không khớp đề nào trong: {', '.join(LOOK_FOR)}")
    key, base_url, models = team_env(args.env_file)
    out = ROOT / "probe-rules" / time.strftime("%H%M%S"); out.mkdir(parents=True)
    gateway = Gateway(base_url, key, models, make_limiter(1), Trajectory(out, "probe", config.VERSION, models[0], key), lambda: 600, out)

    async def ask(task: str, kind: str, turn: int) -> None:
        start = time.monotonic()
        try: reply, _ = await gateway.chat(kind, asked[task], think=True, purpose="main")  # "main": hết hạn mức thì chờ, không đổi sang model khác
        except Exception as err: print(f"\n===== {task} | {kind} | lần {turn}: LỖI {type(err).__name__} {str(err).replace(key, '***')[:200]}"); return
        seconds, kind = time.monotonic() - start, reply.kind  # model thật sự trả lời, có thể khác model được gọi khi hết hạn mức
        (out / f"{task}.{kind}.{turn}.md").write_text(reply.text, encoding="utf-8")
        late = f" (quá {config.PLAN_SECONDS} giây: khi chạy thật sẽ bị bỏ)" if seconds > config.PLAN_SECONDS else ""
        print(f"\n===== {task} | {kind} | lần {turn} | {seconds:.0f} giây{late} | {reply.prompt_tokens} + {reply.completion_tokens} token | {len(reply.text.splitlines())} dòng, {len(reply.text)}/{config.PLAN_CHARS} ký tự\nCần thấy: {LOOK_FOR[task]}\n{reply.text}")

    await asyncio.gather(*(ask(task, kind, turn) for task in asked for kind in args.models.split(",") for turn in range(1, args.times + 1)))
    print(f"\nĐã ghi vào {out}; tổng {gateway.spent():,} token quy đổi")


if __name__ == "__main__": asyncio.run(main())
