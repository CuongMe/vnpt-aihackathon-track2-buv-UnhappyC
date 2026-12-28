"""Tổng hợp job theo ba tiêu chí vòng 2: độ chính xác, độ ổn định qua nhiều lượt, token.

    python -m harness.summary jobs/b0001                      # một batch
    python -m harness.summary jobs/lan1 jobs/lan2 jobs/lan3   # so ba lượt chạy cùng bộ task
"""
import collections
import hashlib
import json
import sys
import zipfile
from pathlib import Path


def read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def digest(trial):
    """Mã băm kết quả trong /app/output; None khi không có tệp nào (ví dụ task chỉ thao tác trên phần mềm)."""
    root = trial / "artifacts" / "app" / "output"
    files = sorted(p for p in root.rglob("*") if p.is_file()) if root.is_dir() else []
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(root).as_posix().encode() + b"\0")
        if zipfile.is_zipfile(p):       # xlsx, docx: bỏ phần thông tin tệp vì có giờ lưu
            with zipfile.ZipFile(p) as z:
                for n in sorted(n for n in z.namelist() if not n.startswith("docProps/")):
                    h.update(n.encode() + b"\0" + z.read(n))
        else:
            h.update(p.read_bytes())
    return h.hexdigest() if files else None


def load(job):
    rows = {}
    for f in sorted(Path(job).glob("*/result.json")):
        r, t = read(f), read(f.parent / "agent" / "trajectory.json")
        steps = [s for s in t.get("steps", []) if s["source"] == "agent"]
        use = collections.Counter()
        for s in steps:
            m = s.get("metrics") or {}
            use[(s.get("model_name") or "?").split("/")[-1]] += (m.get("prompt_tokens") or 0) + (m.get("completion_tokens") or 0)
        rewards = (r.get("verifier_result") or {}).get("rewards") or {}
        log = f.parent / "agent" / "gateway_errors.jsonl"
        rows[str(r.get("task_name", f.parent.name)).split("/")[-1]] = {
            "calls": len(steps), "tokens": sum(use.values()), "use": use, "reward": rewards.get("reward"), "digest": digest(f.parent),
            "error": (r.get("exception_info") or {}).get("exception_type"),
            "gateway": len(log.read_text(encoding="utf-8").splitlines()) if log.is_file() else 0,
            "early": any("hết thời gian" in str(s.get("message")) for s in t.get("steps", []) if s["source"] == "system")}
    return rows


def main(paths):
    jobs = [load(p) for p in paths]
    for p, rows in zip(paths, jobs):
        if not rows:
            print("%s: không có lượt nào" % p)
            continue
        n, use = len(rows), sum((r["use"] for r in rows.values()), collections.Counter())
        scored = [r["reward"] for r in rows.values() if r["reward"] is not None]
        print("== %s: %d task" % (p, n))
        print("   điểm trung bình : %s" % ("%.3f (%d task có điểm)" % (sum(scored) / len(scored), len(scored)) if scored else "không có (task public không kèm bộ chấm)"))
        print("   lỗi / hết giờ   : %d / %d;  lỗi gateway đã gặp: %d" % (
            sum(bool(r["error"]) for r in rows.values()), sum(r["early"] for r in rows.values()), sum(r["gateway"] for r in rows.values())))
        print("   token mỗi task  : %d;  lượt gọi mỗi task: %.1f" % (sum(use.values()) / n, sum(r["calls"] for r in rows.values()) / n))
        print("   token theo model: " + ", ".join("%s %d" % x for x in use.most_common()))
        print("   tốn nhất        : " + ", ".join("%s %d" % (k, r["tokens"]) for k, r in sorted(rows.items(), key=lambda x: -x[1]["tokens"])[:5]))
    if len(jobs) > 1:
        common = sorted(set.intersection(*(set(j) for j in jobs)))
        full = [t for t in common if all(j[t]["reward"] == 1 for j in jobs)]
        unstable = [t for t in common if len({(j[t]["reward"], j[t]["digest"]) for j in jobs}) > 1]
        print("== so %d lượt trên %d task chung" % (len(jobs), len(common)))
        if any(j[t]["reward"] is not None for j in jobs for t in common):
            print("   đúng cả %d lượt : %d/%d" % (len(jobs), len(full), len(common)))
        print("   kết quả khác nhau giữa các lượt: %d %s" % (len(unstable), unstable))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
