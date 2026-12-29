#!/bin/bash
# Chạy trọn quy trình trên Linux x86_64 hoặc WSL. Đứng ở đâu cũng được, chỉ cần chỉ ra thư mục kit của BTC:
#     bash harness/chay.sh <đường dẫn tới kit>        (đang đứng trong kit thì bỏ trống)
# Chép harness vào kit -> kiểm máy và key -> 6 task ví dụ (có điểm) -> đủ 100 task -> soát -> đóng gói. KHÔNG tự nộp.
# Chỉ thử 6 task ví dụ:  THU=1 bash harness/chay.sh <kit>      Đặt số task song song:  N=2 bash harness/chay.sh <kit>
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT="${1:-$PWD}"
[ -f "$KIT/track2.json" ] && [ -d "$KIT/tasks/public" ] || { echo "Không thấy kit của BTC ở: $KIT"; echo "Repo này chỉ chứa harness. Chạy lại:  bash \"$SRC/chay.sh\" <thư mục có track2.json>"; exit 1; }
cd "$KIT" && KIT="$PWD"
if [ "$SRC" != "$KIT/harness" ]; then
    if [ -e harness ]; then
        grep -q "class VAgent" harness/agent.py 2>/dev/null || { echo "Trong kit đã có thư mục harness khác. Đổi tên thư mục đó rồi chạy lại, để không đè code."; exit 1; }
        mv harness "harness_cu_$(date +%m%d%H%M%S)"
    fi
    cp -r "$SRC" harness && echo "Đã chép harness vào $KIT/harness"
fi
if [ -f .venv/bin/activate ]; then . .venv/bin/activate; fi
if ! command -v track2 >/dev/null; then
    PY=$(for p in python3.13 python3.12 python3; do command -v $p >/dev/null && $p -c 'import sys; sys.exit(sys.version_info < (3, 12))' && echo $p && break; done)
    [ -n "$PY" ] || { echo "Cần Python 3.12 trở lên."; exit 1; }
    echo "Cài lệnh track2 vào .venv ..."; $PY -m venv .venv && . .venv/bin/activate && pip install -q . || { echo "Cài kit không được, xem lỗi ở trên."; exit 1; }
fi
[ -f .env.team ] || { echo "Chưa có $KIT/.env.team chứa key của đội."; exit 1; }
AGENT=harness.agent:VAgent; TIME=$(date +%m%d%H%M); LOG="ket_qua_$TIME.txt"
say() { echo; echo "=== $*"; }
{
say "1/5 Kiểm máy"; track2 doctor || { echo "track2 doctor báo lỗi, dừng."; exit 1; }
say "2/5 Kiểm ba model"; OUT=$(python -m harness 2>&1); echo "$OUT"
echo "$OUT" | grep -q "^OK *v-swift" || { echo "Model chính (V Swift) chưa dùng được, dừng."; exit 1; }
say "3/5 Sáu task ví dụ"; track2 run -p tasks/examples --agent-import-path $AGENT -n 3 --job-name "vd$TIME" || echo "(lệnh chạy ví dụ trả về lỗi, xem bảng dưới)"
python -m harness.summary "jobs/vd$TIME"; python -m harness.quality "jobs/vd$TIME"
if [ -n "${THU:-}" ]; then echo "Chỉ chạy thử, dừng ở đây. Gửi tệp $LOG để phân tích."; exit 0; fi
# Mỗi task chờ hạn mức quá 60 giây thì chạy thêm song song chỉ làm các task giành nhau token
WAIT=$(python -m harness.summary "jobs/vd$TIME" | sed -n 's/.*chờ hạn mức \([0-9]*\) giây.*/\1/p')
N="${N:-$([ "${WAIT:-0}" -gt 60 ] && echo 2 || echo 4)}"
say "4/5 Đủ 100 task, $N task song song, mã batch b$TIME (xấu nhất khoảng $((1000 / N / 60 + 1)) giờ; đứt thì chạy: track2 batch resume b$TIME)"
track2 batch run --batch-id "b$TIME" --agent-import-path $AGENT -n "$N" || echo "(batch trả về lỗi; nếu bị đứt thì chạy: track2 batch resume b$TIME)"
say "5/5 Soát và đóng gói"
python -m harness.summary "jobs/b$TIME"; python -m harness.quality "jobs/b$TIME"; track2 submit pack "b$TIME"
echo; echo "Xong. Tự nộp gói batch_b$TIME.zip trên cổng của BTC. Gửi tệp $LOG để phân tích lỗi (tệp này không chứa key)."
} 2>&1 | tee "$LOG"
