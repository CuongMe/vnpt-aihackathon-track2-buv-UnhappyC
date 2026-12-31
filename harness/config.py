"""Mọi con số chỉnh được của harness nằm ở đây, để đo và đổi ở một chỗ."""

VERSION = "2.2.7"

# Thời gian (giây). Harbor cắt ở 600; chừa vài giây cho việc đóng gói kết quả.
RUN_SECONDS, WARN_SECONDS, WRITE_ONLY_SECONDS, STOP_SECONDS = 592, 150, 90, 45
REQUEST_TIMEOUT, CODE_TIMEOUT = 90, 120
SHOW_TIME_BELOW = 240  # chỉ báo giờ khi sắp hết, để ba lượt chạy có ngữ cảnh giống nhau
WRITE_BELOW = 300  # còn từng này giây mà chưa ghi gì lên ứng dụng web thì nhắc: từ lúc xem trước tới lúc gửi xong mất 20 đến 90 giây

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
SCROLL_STEPS = 4  # nấc cuộn tối đa mỗi thao tác: quá mức này trang nhảy hơn một màn hình, model không thấy đoạn giữa
SCREEN_RULE_LINES = 120  # số dòng quy chế chép từ màn hình được giữ
COPY_CHARS = 9_000  # ký tự của phần Đã xem; đề màn hình dài nhất đã gặp cần chừng 8.000
TOKEN_BUDGET = 4_000_000  # token quy đổi mỗi đề, chỉ để chặn vòng lặp vô ích; đề màn hình 60 bước đã tốn 1,3 đến 1,5 triệu

# Phiếu nhắc: V Pro đọc đề và quy chế một lần trước khi làm
PLAN_SECONDS, PLAN_CHARS, MAX_PLANS = 75, 3_000, 2

# Đọc tài liệu
RENDER_DPI, ZOOM_DPI = 150, 220
DIRECT_PAGES, DIRECT_IMAGE_TOKENS = 6, 5_000  # trong mức này model chính tự xem ảnh, vượt thì giao cho model đọc
PAGES_PER_REQUEST, GROUP_IMAGE_TOKENS = 8, 4_000  # trang scan đã cắt lề trung bình 340 token
READ_SECONDS = 165

# Phanh
MAX_STEPS, MAX_CHECK_ROUNDS, MAX_POSTS = 120, 2, 400  # số bước chỉ là chốt cuối, đồng hồ mới quyết định lúc dừng
