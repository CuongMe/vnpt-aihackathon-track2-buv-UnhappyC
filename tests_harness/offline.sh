#!/bin/bash
# Test offline, không cần API key. Chạy ở gốc kit trên Linux x86_64 có Docker: bash tests_harness/offline.sh
# Dùng container thật của BTC, còn model là kịch bản giả: chỉ kiểm phần khung, điểm của bộ chấm không có ý nghĩa.
set -uo pipefail
[ -f track2.json ] || { echo "Hãy chạy ở thư mục gốc của kit (nơi có track2.json)."; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker chưa chạy."; exit 1; }
PY=$(for p in python3.14 python3.13 python3.12 python3; do command -v $p >/dev/null && $p -c 'import sys; sys.exit(sys.version_info < (3, 12))' && echo $p && break; done)
[ -n "$PY" ] || { echo "Cần Python 3.12 trở lên."; exit 1; }
[ -d .venv ] || $PY -m venv .venv
. .venv/bin/activate
command -v track2 >/dev/null || pip install -q . || exit 1

PORT=${PORT:-8977}
TMP=$(mktemp -d)
python tests_harness/mock_gateway.py $PORT & MOCK=$!
trap 'kill $MOCK 2>/dev/null; rm -rf "$TMP"' EXIT
sleep 1
printf 'VNPTAI_API_KEY=offline-khong-phai-key\nVNPTAI_BASE_URL=http://127.0.0.1:%s/v1\nVNPTAI_MODELS=gia-lap/v-swift,gia-lap/v-flash,gia-lap/v-pro\n' $PORT > "$TMP/env"

RUN=offline_$(date +%m%d_%H%M%S)
for t in examples/d4.tong-tien-hoa-don.s0008 examples/d2.tra-nhieu-ma.s0004 examples/d1.tra-cuu-doanh-so.s0001 \
         public/d2.duyet-chi-quy.s0100 public/d1.duyet-phieu-chi-gui.s0104; do
    [ -d "tasks/$t" ] || continue
    echo "... $t"
    track2 run -p "tasks/$t" --agent-import-path harness.agent:VAgent --env-file "$TMP/env" \
        --job-name "${RUN}_$(basename "$t")" > "$TMP/log" 2>&1 || tail -5 "$TMP/log"
done
python - "$RUN" <<'P'
import glob, json, os, re, sys
bad = 0
for job in sorted(glob.glob("jobs/%s_*" % sys.argv[1])):
    name = job.split(sys.argv[1] + "_", 1)[1]
    trials = [d for d in glob.glob(job + "/*/") if os.path.isfile(d + "result.json")]
    why = [] if trials else ["không có lượt chạy"]
    for d in trials:
        e = json.load(open(d + "result.json", encoding="utf-8")).get("exception_info")
        if e:
            why.append("%s: %s" % (e.get("exception_type"), str(e.get("exception_message"))[:300]))
        try:
            steps = json.load(open(d + "agent/trajectory.json", encoding="utf-8"))["steps"]
        except (OSError, ValueError):
            why.append("thiếu trajectory.json")
            continue
        for s in steps:
            for r in (s.get("observation") or {}).get("results", []):
                m = re.search(r"(LỖI[^\n]*|[^\n]*bị từ chối: HTTP[^\n]*|\w+ lỗi: [^\n]*)", str(r["content"]).split("ĐỀ BÀI")[0])
                if m:
                    why.append(m.group(1)[:300])
    bad += bool(why)
    print("%-4s %s%s" % ("LỖI" if why else "OK", name, "".join("\n       - " + w for w in why)))
print("\nXong: %s" % ("mọi phần khung chạy được" if not bad else "%d task có lỗi, gửi lại phần trên" % bad))
sys.exit(bool(bad))
P
