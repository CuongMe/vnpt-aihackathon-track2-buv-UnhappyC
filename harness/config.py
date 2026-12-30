"""Mọi con số chỉnh được của harness nằm ở đây, để đo và đổi ở một chỗ."""

VERSION = "2.3.3"

# Thời gian (giây). Harbor cắt ở 600; chừa vài giây cho việc đóng gói kết quả.
RUN_SECONDS, WARN_SECONDS, WRITE_ONLY_SECONDS, STOP_SECONDS = 592, 150, 90, 45
REQUEST_TIMEOUT, CODE_TIMEOUT = 90, 120
SHOW_TIME_BELOW = 240  # chỉ báo giờ khi sắp hết, để ba lượt chạy có ngữ cảnh giống nhau

# Vai trò của từng model; đổi được bằng --ak main=flash, --ak reader=swift, --ak planner=swift ...
ROLES = {"main": "swift", "reader": "flash", "rescue": "pro", "planner": "pro"}
FALLBACK = {"swift": ("flash", "pro"), "flash": ("swift", "pro"), "pro": ("swift", "flash")}
CONTEXT = {"flash": 128_000, "swift": 64_000, "pro": 64_000}
TOKEN_WEIGHT = {"flash": 1, "swift": 2, "pro": 4}

# Hạn mức (FAQ câu 14). Vòng 1 dùng chung một key cho mọi đề, vòng 2 tính riêng từng đề.
LIMITS = {
    1: {"tpm": {"flash": 80_000, "swift": 66_700, "pro": 53_300}, "rpm": 20, "concurrent": 5},
    2: {"tpm": {"flash": 120_000, "swift": 100_000, "pro": 80_000}, "rpm": 30, "concurrent": 5},
}
LIMIT_MARGIN = 0.92  # chừa sai số ước lượng token
SWITCH_WAIT = 10  # V Swift và V Pro làm thay nhau: model chính phải chờ hạn mức lâu hơn model kia từng này giây thì giao lượt đó cho model kia
HOLD_SECONDS = 30  # lệnh bị bỏ giữa chừng: gateway có thể còn đang xử lý, giữ chỗ thêm từng này giây

# Tham số sinh, khóa là có suy luận hay không. Thấp hơn mức BTC gợi ý (1.0 / 0.7) để ba lượt giống nhau hơn; cần đo lại.
SAMPLING = {True: {"temperature": 0.6, "top_p": 0.95}, False: {"temperature": 0.2, "top_p": 0.8}}
MAX_TOKENS = {True: 10_000, False: 4_096}
PRO_EFFORT = "medium"

# Ngữ cảnh
COMPACT_AT, GUI_COMPACT_AT, KEEP_TURNS = 20_000, 10_000, 3  # đề màn hình nhiều lượt ngắn nên rút sớm hơn
FULL_TURNS = 3  # số lượt gần nhất giữ nguyên vẹn; đặt 99 là tắt việc cắt dần
OLD_CODE, OLD_RESULT, OLD_IMAGE = 300, 1_200, 1_500  # ký tự còn lại của code, kết quả, phần đã đọc từ ảnh ở lượt cũ
PIN_DOCUMENT, PIN_TOTAL = 2_000, 8_000  # token: tài liệu ngắn được giữ nguyên văn
RESULT_CHARS, DOCUMENT_CHARS, SITE_CHARS = 3_500, 9_000, 11_000
GUI_IMAGES = 2  # số ảnh màn hình gần nhất còn trong lịch sử
TOKEN_BUDGET = 2_600_000  # token quy đổi mỗi đề, chặn vòng lặp vô ích; đủ cho đề dài nhất đã gặp (504K token thô) khi V Pro làm chính

# Phiếu nhắc: V Pro đọc đề và quy chế một lần trước khi làm
PLAN_SECONDS, PLAN_CHARS, MAX_PLANS = 75, 3_000, 2

INLINE_CHARS = 100_000  # tham số cho helpers.py đi thẳng trong lệnh tới mức này; Linux chỉ nhận 128 KiB một tham số dòng lệnh

# Đọc tài liệu
RENDER_DPI, ZOOM_DPI = 150, 220
DIRECT_PAGES, DIRECT_IMAGE_TOKENS = 6, 5_000  # trong mức này model chính tự xem ảnh, vượt thì giao cho model đọc
PAGES_PER_REQUEST, GROUP_IMAGE_TOKENS = 8, 4_000  # trang scan đã cắt lề trung bình 340 token
READ_SECONDS = 165
COPY_SECONDS = 45  # chép thêm bản scan mà model đã xem được ảnh: có thì tốt, không đáng chờ lâu

# Phanh
MAX_STEPS, MAX_CHECK_ROUNDS, MAX_POSTS = 60, 2, 400
MAX_PREVIEWS = 4  # model sửa bản nháp mãi thì tới lần này cho gửi, vì không gửi gì là hỏng cả đề
BATCH_PREVIEWS = 5  # model gửi từng bản ghi một: xem trước đủ từng này lô khác nhau rồi thì lô mới được gửi luôn, để không tốn gấp đôi số lượt
CLOSING_STEPS = 6  # còn từng này lượt công cụ thì báo model ghi kết quả, như khi sắp hết giờ
