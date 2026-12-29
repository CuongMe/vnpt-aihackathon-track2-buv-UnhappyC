"""Mọi thông số chỉnh được của harness. Đổi khi chạy: --ak main=v-pro --ak thinking=false ..."""
from dataclasses import dataclass, fields


@dataclass
class Config:
    main: str = "v-swift"          # model chạy vòng lặp chính
    hard: str = "v-pro"            # model gọi vào khi bị kẹt
    long: str = "v-flash"          # model tóm tắt lịch sử (ngữ cảnh 128K)
    code: str = "v-flash"          # model viết lại script python vừa bị lỗi
    plan: str = "auto"             # V Pro lập kế hoạch (mục 4.1): auto = task web/màn hình khi gate=false; true; false
    plan_timeout: float = 45       # giây; quá thì bỏ qua kế hoạch và làm luôn
    thinking: bool = True          # bật suy luận cho Flash/Swift
    effort: str = "medium"         # reasoning_effort của V Pro: low | medium | xhigh
    max_tokens: int = 8192         # tài liệu khuyên từ 8192 khi bật suy luận
    time_limit: float = 570        # giây; task tối đa 600
    call_timeout: float = 90       # giây cho mỗi request
    max_steps: int = 40
    prefetch: bool = True          # harness đọc sẵn tệp, trang web đầu, màn hình đầu
    prefetch_chars: int = 16000    # độ dài tối đa phần tệp đọc sẵn
    prefetch_scans: int = 16       # số trang quét tối đa chép sẵn; nhiều hơn thì để model quyết
    context_soft: int = 28000      # quá mức này thì rút gọn lịch sử
    tool_chars: int = 10000        # độ dài tối đa của một kết quả công cụ
    scan_batch: int = 5            # số trang quét gửi trong một request
    second: str = "v-flash"        # model đọc lại chỗ đáng ngờ trên trang quét (khác model đọc lần đầu); rỗng = tắt
    max_scans: int = 40            # số trang quét tối đa mỗi lần read_docs
    keep_images: int = 2           # số ảnh mới nhất giữ trong lịch sử
    keep_screens: int = 6          # như trên, cho task màn hình
    screen_steps: int = 60         # số lượt tối đa cho task màn hình (mỗi lượt ngắn hơn)
    calibrate: bool = True         # hỏi model một ảnh mẫu để biết nó trả tọa độ theo pixel hay theo thang 0-1000
    gate: bool = True              # V Pro soát bảng quyết định trước thao tác không hoàn tác được (web: chặn bằng code; màn hình: yêu cầu trong lời nhắc)
    review: str = "critic"         # critic = model khác soát độc lập; self = tự soát; false = không soát
    critic_model: str = "v-pro"
    critic_steps: int = 4          # số lượt gọi tối đa của người soát
    critic_shots: int = 8          # số ảnh màn hình gần nhất đưa cho người soát
    critic_time: float = 110       # giây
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
