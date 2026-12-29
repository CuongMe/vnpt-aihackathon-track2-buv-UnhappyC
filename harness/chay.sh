#!/bin/bash
# Chạy trọn quy trình trong thư mục gốc của kit (Linux x86_64 hoặc WSL):   bash harness/chay.sh
# Kiểm máy và key -> 6 task ví dụ (có điểm) -> đủ 100 task -> soát kết quả -> đóng gói. KHÔNG tự nộp.
# Chỉ thử 6 task ví dụ:  THU=1 bash harness/chay.sh        Đặt số task song song:  N=2 bash harness/chay.sh
set -uo pipefail
[ -f track2.json ] && [ -d tasks/public ] || { echo "Hãy đứng ở thư mục gốc của kit (chỗ có track2.json)."; exit 1; }
[ -f .env.team ] || { echo "Chưa có .env.team chứa key của đội."; exit 1; }
AGENT=harness.agent:VAgent; TIME=$(date +%m%d%H%M); LOG="ket_qua_$TIME.txt"
say() { echo; echo "=== $*"; }
{
say "1/5 Kiểm máy"; track2 doctor || { echo "track2 doctor báo lỗi, dừng."; exit 1; }
say "2/5 Kiểm ba model"; OUT=$(python -m harness.check_models 2>&1); echo "$OUT"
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
