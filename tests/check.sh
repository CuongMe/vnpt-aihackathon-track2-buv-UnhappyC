#!/usr/bin/env bash
# Vòng kiểm không tốn token: lint, kiểu, kiểm từng phần, quét khóa bí mật. Thêm "full" để chạy cả bài trên container đề thật.
set -u
cd "$(dirname "$0")/.."; PY="${PYTHON:-python}"; BAD=0
run() { echo "== $1"; shift; "$@" || BAD=1; }
run "lint" "$PY" -m ruff check --quiet --select E,F,B,UP,ASYNC --ignore E501,E701,E702,E401,E731,B008,B905,ASYNC109,ASYNC240 --target-version py312 harness tests evaluate.py
run "kiểu" "$PY" -m pyright --pythonpath "$(command -v "$PY")" harness
run "kiểm từng phần" env PYTHONPATH=.:tests "$PY" -W ignore -m unittest discover -q -s tests -p "test_units.py"
[ "${1:-}" = full ] && run "kiểm cả bài" env PYTHONPATH=.:tests "$PY" -W ignore -m unittest discover -q -s tests -p "test_e2e.py"
[ "${1:-}" = full ] && run "qua Harbor thật, gateway giả" env PYTHONPATH=.:tests "$PY" -W ignore -m unittest discover -q -s tests -p "test_harbor.py"
echo "== khóa bí mật"; if grep -rnE "sk-[A-Za-z0-9]{16,}|vk-[A-Za-z0-9-]{16,}|https?://[a-z0-9.-]*vnpt[a-z0-9.-]*" $(ls -d harness tests/*.sh evals packaging evaluate.py 2>/dev/null); then BAD=1; fi
[ $BAD = 0 ] && echo "ĐẠT" || { echo "CHƯA ĐẠT"; exit 1; }
