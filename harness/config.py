"""Mọi thông số chỉnh được của harness. Đổi khi chạy: --ak main=v-pro --ak thinking=false ..."""
from dataclasses import dataclass, fields


@dataclass
class Config:
    main: str = "v-swift"          # model chạy vòng lặp chính
    hard: str = "v-pro"            # model gọi vào khi bị kẹt
    long: str = "v-flash"          # model tóm tắt lịch sử (ngữ cảnh 128K)
    code: str = "v-flash"          # model viết lại script python vừa bị lỗi
    plan: bool = True              # V Pro lập kế hoạch trước khi làm (mục 4.1)
    plan_timeout: float = 75       # giây; quá thì bỏ qua kế hoạch và làm luôn
    thinking: bool = True          # bật suy luận cho Flash/Swift
    effort: str = "medium"         # reasoning_effort của V Pro: low | medium | xhigh
    max_tokens: int = 8192         # tài liệu khuyên từ 8192 khi bật suy luận
    time_limit: float = 570        # giây; task tối đa 600
    call_timeout: float = 90       # giây cho mỗi request
    max_steps: int = 60
    context_soft: int = 40000      # quá mức này thì rút gọn lịch sử
    tool_chars: int = 14000        # độ dài tối đa của một kết quả công cụ
    scan_batch: int = 5            # số trang quét gửi trong một request
    max_scans: int = 40            # số trang quét tối đa mỗi lần read_docs
    keep_images: int = 2           # số ảnh mới nhất giữ trong lịch sử
    review: bool = True            # tự soát một lần trước khi kết thúc
    rpm: int = 20
    tpm: int = 200000

    @classmethod
    def build(cls, kwargs):
        c = cls()
        for f in fields(cls):
            if kwargs.get(f.name) is None:
                continue
            v = kwargs[f.name]
            if isinstance(getattr(c, f.name), bool):
                v = str(v).lower() in ("1", "true", "yes")
            else:
                v = type(getattr(c, f.name))(v)
            setattr(c, f.name, v)
        return c
