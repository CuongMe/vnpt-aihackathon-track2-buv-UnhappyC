"""Soát chất lượng kết quả của một batch đã chạy, không gọi model. Dùng được cho job của mọi phiên bản harness.

    python -m harness.quality jobs/b0001        # in bảng và ghi chat_luong_b0001.md ở thư mục đang đứng, không đụng vào thư mục job

SAI    = chắc chắn hỏng: thiếu tệp, JSON lỗi, lệch mẫu trong đề, lượt chạy lỗi, hoặc bộ chấm cho dưới 1 điểm.
NGHI   = nên mở ra xem: hết giờ, không gọi finish, người soát từng nêu lỗi, quá nhiều lượt.
CHƯA RÕ = không thấy dấu hiệu xấu. Đây KHÔNG phải là "đúng": task public không có đáp án để so.
"""
import collections
import json
import re
import sys
from pathlib import Path

from . import box
from .summary import load, read


def look(trial, row):
    t = read(trial / "agent" / "trajectory.json")
    steps = t.get("steps", [])
    task = next((str(s.get("message")) for s in steps if s.get("source") == "user"), "")
    log = json.dumps(steps, ensure_ascii=False)
    bad, odd, shown = [], [], []
    if row["error"]:
        bad.append("lượt chạy lỗi: %s" % row["error"])
    if row["reward"] is not None and row["reward"] < 1:
        bad.append("bộ chấm: %s điểm" % row["reward"])
    want = sorted({p.rstrip(".,;:") for p in re.findall(r"/app/output/[\w./\-]*\w", task)})
    root = trial / "artifacts"
    forms = box.shape(task, want)
    for p in want:
        real = root / p.lstrip("/")
        if not real.exists():
            bad.append("thiếu %s" % p)
        elif real.is_dir():
            shown.append("%s: %d tệp" % (p, sum(f.is_file() for f in real.rglob("*"))))
        else:
            try:
                if p.endswith(".json"):
                    value = json.loads(real.read_text(encoding="utf-8"))
                    try:
                        bad += ["%s: %s" % (Path(p).name, d) for d in (box._match(box._template(forms[p]), value) if p in forms else [])[:5]]
                    except ValueError:
                        pass
                    shown.append("%s\n%s" % (p, json.dumps(value, ensure_ascii=False, indent=1)[:3000]))
                elif p.endswith((".csv", ".txt")):
                    text = real.read_text(encoding="utf-8-sig")
                    head = forms.get(p, "").split("\n")[0].strip()
                    if head and "<" not in head and text.split("\n")[0].strip() != head:
                        bad.append("%s: dòng đầu khác mẫu" % Path(p).name)
                    shown.append("%s (%d dòng)\n%s" % (p, text.count("\n"), text[:2000]))
                else:
                    shown.append("%s: %d byte" % (p, real.stat().st_size))
            except (OSError, ValueError) as e:
                bad.append("%s không đọc được: %s" % (p, e))
    if row["early"]:
        odd.append("hết thời gian")
    elif not re.search(r'"function_name": "finish"', log):
        odd.append("không gọi finish")
    if "Harness lỗi" in log:
        odd.append("harness gặp lỗi")
    if re.search(r"(?i)người soát độc lập nêu", log):
        odd.append("người soát từng nêu lỗi")
    if row["calls"] > 30:
        odd.append("%d lượt gọi" % row["calls"])
    return "SAI" if bad else "NGHI" if odd else "CHƯA RÕ", bad + odd, shown


def main(job):
    job, rows = Path(job), load(job)
    if not rows:
        sys.exit("%s: không có lượt nào" % job)
    table, body = [], []
    for f in sorted(job.glob("*/result.json")):
        name = str(read(f).get("task_name", f.parent.name)).split("/")[-1]
        level, why, shown = look(f.parent, rows[name])
        table.append((level, name, why))
        body.append((level, "## %s: %s\n\n%s\n%s" % (name, level, "\n".join("- " + w for w in why), "\n".join("\n```\n%s\n```" % s for s in shown))))
    order = {"SAI": 0, "NGHI": 1, "CHƯA RÕ": 2}
    count = collections.Counter(x[0] for x in table)
    head = "%s: %d task. SAI %d, NGHI %d, CHƯA RÕ %d" % (job, len(table), count["SAI"], count["NGHI"], count["CHƯA RÕ"])
    print(head)
    for level, name, why in sorted(table, key=lambda x: (order[x[0]], x[1])):
        if why:
            print("  %-8s %-38s %s" % (level, name, "; ".join(why)[:200]))
    out = Path("chat_luong_%s.md" % job.resolve().name)     # thể lệ cấm sửa thư mục job sau khi chạy
    out.write_text("# %s\n\n%s\n\n" % (head, __doc__.split("\n\n")[2]) + "\n\n".join(b for _, b in sorted(body, key=lambda x: order[x[0]])), encoding="utf-8")
    print("Nội dung từng kết quả: %s" % out)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
