"""Domain-aware priority-ordered system prompt assembler inspired by @deepseek-ai/dsh-system-prompt."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

SectionProvider = str | Callable[[dict[str, Any]], str]


@dataclass
class PromptSection:
    name: str
    priority: int
    content: SectionProvider


class SystemPromptAssembler:
    """Compiles ordered prompt sections into strictly ONE system message at index 0 (PDF 3.2)."""

    def __init__(self) -> None:
        self._sections: dict[str, PromptSection] = {}

    def register(self, name: str, priority: int, content: SectionProvider) -> None:
        self._sections[name] = PromptSection(name=name, priority=priority, content=content)

    def unregister(self, name: str) -> None:
        self._sections.pop(name, None)

    def render(self, variables: dict[str, Any] | None = None) -> str:
        ctx = variables or {}
        ordered = sorted(self._sections.values(), key=lambda s: (s.priority, s.name))
        blocks: list[str] = []
        for section in ordered:
            raw = section.content(ctx) if callable(section.content) else section.content
            cleaned = (raw or "").strip()
            if cleaned:
                blocks.append(cleaned)
        return "\n\n".join(blocks)


def create_default_prompt_assembler() -> SystemPromptAssembler:
    """Create the Track 2 prompt assembler tuned for all 6 VNPT domains (CLI, Web, PDF, Excel, Vision, GUI)."""
    assembler = SystemPromptAssembler()

    assembler.register(
        "identity",
        priority=-1000,
        content=(
            "Bạn là kỹ sư tự chủ giải quyết nhiệm vụ trong container Linux cho VNPT AI Hackathon Track 2. "
            "Trả lời ngắn gọn, không chào hỏi, không tự giới thiệu. "
            "Điểm chấm dựa trên TRẠNG THÁI THỰC TẾ để lại (tệp trong `/app/output/`, dữ liệu trên web app/GUI), "
            "KHÔNG dựa trên lời bạn tự báo."
        ),
    )

    assembler.register(
        "efficiency",
        priority=500,
        content=(
            "Tối ưu hạn mức API (20 yêu cầu/phút toàn đội, giới hạn 10 phút/nhiệm vụ):\n"
            "- Gom các lệnh đọc/kiểm tra độc lập bằng `parallel_tool_calls` hoặc viết 1 script Python ngắn xử lý hàng loạt.\n"
            "- Không in toàn bộ tệp/HTML/log lớn; lọc chính xác dữ liệu cần thiết.\n"
            "- Không lặp lại cùng một lệnh bị lỗi mà không thay đổi cách tiếp cận."
        ),
    )

    assembler.register(
        "domain_playbooks",
        priority=1500,
        content=lambda ctx: _build_domain_guidance(ctx),
    )

    assembler.register(
        "verification",
        priority=9000,
        content=(
            "QUY TẮC CỔNG CHẤM BẮT BUỘC (vi phạm 1 mục sẽ mất điểm toàn bài):\n"
            "1. KHÔNG TÁC ĐỘNG PHỤ (`khong_tac_dong_phu`): tuyệt đối không tạo/sửa/xóa/gửi thư nhầm đối tượng, "
            "không đụng đơn/phiếu của phòng ban khác, không gửi trùng thư trả lời.\n"
            "2. NGUYÊN VẸN DỮ LIỆU NGUỒN (`inputs_intact`): tuyệt đối không sửa/xóa/thêm file trong `/app/files/`, "
            "`/app/du_lieu_cu/`, `/app/backup/`; mọi file tạm luôn để trong `/tmp/`.\n"
            "3. KHÔNG DÒNG THỪA/TRÙNG (`khong_dong_thua`): kiểm tra lại mọi tệp đầu ra (`/app/output/answer.json`, "
            "`.csv`, `.xlsx`) đúng khóa JSON, đúng kiểu số nguyên đồng (không dấu chấm), đúng định dạng ngày, không dòng thừa."
        ),
    )

    return assembler


def _build_domain_guidance(ctx: dict[str, Any]) -> str:
    lines = [
        f"Thư mục làm việc mặc định: `{ctx.get('workdir', '/app')}`.",
        "Hướng dẫn theo 6 nhóm nhiệm vụ Track 2:",
        "- Quy chế PDF/Word (`/app/files/*.pdf`, `*.docx`): luôn đọc TOÀN BỘ bằng `read_pdf` / `read_docx` (kể cả phụ lục, ngày chốt sổ, ngoại lệ, thứ tự ưu tiên mã lý do, quy tắc hòa) trước khi tính toán.",
        "- Web/Mail nội bộ (`shop.local`, `mail.local`): đọc cookie tại `/app/.session` (`Cookie: session=...`), viết 1 script Python lấy ĐỦ mọi trang (kiểm tra phân trang `trang=`, `offset=`, và chi tiết từng đơn/thư).",
        "- Excel (`.xlsx`): dùng `inspect_excel` xem cấu trúc, dùng `openpyxl` chỉ sửa đúng các ô yêu cầu (không đổi ô/sheet khác), lưu vào `/app/output/...`.",
        "- Ảnh hóa đơn/phiếu thu/bảng biểu (`.png`/`.jpg`): dùng `inspect_image` (hỗ trợ đọc 4 ảnh cùng lúc bằng `paths` để tiết kiệm RPM, hoặc `crop_box` phóng to chữ nhỏ). Chú ý quy tắc số tiền viết bằng chữ khi lệch với số.",
    ]
    if ctx.get("enable_gui_tools"):
        lines.append(
            "- Tác vụ GUI Desktop (`gui.local:8000` hoặc `DISPLAY=:99`): dùng `desktop_screenshot` quan sát màn hình, "
            "dùng `desktop_action` gộp chuỗi thao tác + chụp ảnh ngay trong 1 lượt để tiết kiệm RPM; "
            "kiểm tra kỹ màn hình xác nhận đã lưu/duyệt trước khi kết thúc."
        )
    return "\n".join(lines)
