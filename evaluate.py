"""Bảng điểm từ thư mục job của kit. Chỉ đọc tệp, không gọi model.

    python evaluate.py jobs/<job> [jobs/<job khác> ...] [--save] [--only evals/sets.json:B]

Biết đúng sai bằng bộ chấm (đề ví dụ) hoặc đáp án tay evals/answers/<đề>/ (đề public). Không có cả hai thì chỉ so các lượt với nhau.
"""
import argparse, collections, csv, datetime, hashlib, io, json, re, sys
from pathlib import Path

ROOT = Path(__file__).parent
ANSWERS, BASELINE = ROOT / "evals/answers", ROOT / "evals/baseline.json"
WEIGHT = {"flash": 1, "swift": 2, "pro": 4}
DAILY = {"flash": 60_000_000, "swift": 50_000_000, "pro": 40_000_000}


def kind_of(model: str) -> str: return next((k for k in WEIGHT if model.endswith(k)), "pro")


def normalize(path: Path):
    """Nội dung một tệp kết quả ở dạng so sánh được: JSON không kể thứ tự khóa, bảng thành các dòng, còn lại là mã băm."""
    data, kind = path.read_bytes(), path.suffix.lower()
    try:
        if kind == ".json": return json.loads(data)
        if kind == ".csv": return [[c.strip() for c in row] for row in csv.reader(io.StringIO(data.decode("utf-8-sig"))) if any(row)]
        if kind == ".xlsx":
            import openpyxl
            values, raw = openpyxl.load_workbook(path, data_only=True), openpyxl.load_workbook(path)
            if any(c.data_type == "f" and values[s.title][c.coordinate].value is None for s in raw for row in s.iter_rows() for c in row): return "có công thức chưa tính, mở bằng LibreOffice để xem"
            return {n: [{i: int(c) if isinstance(c, float) and c.is_integer() else c for i, c in enumerate(row) if c is not None} for row in s.iter_rows(values_only=True) if any(c is not None for c in row)] for n, s in enumerate(values)}
        if kind == ".txt": return [line.strip() for line in data.decode("utf-8").splitlines() if line.strip()]
    except Exception as err: return f"hỏng: {type(err).__name__}"
    return hashlib.sha256(data).hexdigest()


def writes(path: Path) -> list[str]:
    """Thay đổi trong cơ sở dữ liệu của phần mềm. Bỏ nhật ký, mã tự tăng, giờ ghi và chữ tự do (ghi chú, lý do đóng) vì mỗi lượt một khác; chữ đó là một mã (YC-900) thì giữ."""
    def wanted(op: str, key: str, value) -> bool:
        if key in ("note", "close_reason"): return bool(re.fullmatch(r"[A-ZĐ]+-\d+", str(value or "").strip()))
        return not key.endswith("_at") and not (op == "insert" and key in ("id", "slip_id"))
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        change = json.loads(line)
        if change.get("_end") or change.get("table") in ("audit_log", "sessions"): continue
        found.append(json.dumps([change["table"], change["op"], {k: v for k, v in (change.get("row") or change.get("old") or {}).items() if wanted(change["op"], k, v)}], sort_keys=True, ensure_ascii=False))
    return sorted(found)


def outputs(folder: Path) -> dict:
    """Kết quả của một lượt: các tệp dưới app/output và phần ghi vào phần mềm. Thư mục đáp án tay cùng bố cục với artifacts của Harbor."""
    root, diff = folder / "app/output", folder / "out/db_diff.jsonl"
    made = {p.relative_to(root).as_posix(): normalize(p) for p in sorted(root.rglob("*")) if p.is_file()}
    return {**made, **({"(phần mềm)": writes(diff)} if diff.is_file() else {})}


def same(a, b) -> bool:
    """So hai kết quả; danh sách trong JSON không kể thứ tự vì đa số đề không yêu cầu thứ tự."""
    if isinstance(a, dict) and isinstance(b, dict): return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list): return len(a) == len(b) and sorted(json.dumps(x, sort_keys=True, ensure_ascii=False, default=str) for x in a) == sorted(json.dumps(x, sort_keys=True, ensure_ascii=False, default=str) for x in b)
    return a == b


def read_trial(folder: Path) -> dict | None:
    """Một lượt chạy: đúng sai, token, thời gian, lỗi."""
    try: res = json.loads((folder / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError): return None
    task, agent, timing = res["task_name"].split("/")[-1], res.get("agent_result") or {}, res.get("agent_execution") or {}
    usage: dict[str, int] = collections.Counter()
    for model, used in (agent.get("model_usage") or {}).items(): usage[kind_of(model)] += (used.get("n_input_tokens") or 0) + (used.get("n_output_tokens") or 0)
    try: seconds = (datetime.datetime.fromisoformat(timing["finished_at"]) - datetime.datetime.fromisoformat(timing["started_at"])).total_seconds()
    except (KeyError, TypeError, ValueError): seconds = 0
    rewards, made, right = (res.get("verifier_result") or {}).get("rewards"), outputs(folder / "artifacts"), None
    if rewards: right = min(float(v) for v in rewards.values()) >= 1
    elif (ANSWERS / task).is_dir(): right = all(same(v, made.get(k)) for k, v in outputs(ANSWERS / task).items())
    errors = folder / "agent/gateway_errors.jsonl"
    problems = collections.Counter(json.loads(line)["what"] for line in errors.read_text(encoding="utf-8").splitlines()) if errors.is_file() else {}
    log, meta = folder / "agent/harness.log", agent.get("metadata") or {}
    faults = [line.split(" ", 3)[-1] for line in log.read_text(encoding="utf-8").splitlines() if re.match(r"\S+ \S+ (WARNING|ERROR) (?!lỗi gateway)", line)] if log.is_file() else []
    return {"task": task, "right": right, "made": made, "usage": usage, "weighted": sum(WEIGHT[k] * n for k, n in usage.items()), "seconds": seconds, "steps": meta.get("steps", 0), "finished": meta.get("finished", False), "version": (res.get("agent_info") or {}).get("version"), "crash": (res.get("exception_info") or {}).get("exception_type", ""), "errors": dict(problems), "faults": faults, "day": str(res.get("started_at", ""))[:10]}


def summarize(trials: list[dict]) -> dict:
    """Điểm theo công thức vòng 2: 70 đúng, 20 ổn định, 10 token (phần token cần so với đội tốt nhất nên chỉ in mức tiêu thụ)."""
    by_task = collections.defaultdict(list)
    for t in trials: by_task[t["task"]].append(t)
    known = {k: v for k, v in by_task.items() if any(t["right"] is not None for t in v)}
    runs, hits = [t for v in known.values() for t in v], sum(bool(t["right"]) for v in known.values() for t in v)
    stable = sum(len(v) >= 3 and all(t["right"] for t in v) for v in known.values())
    return {"đề": len(by_task), "đề có đáp án": len(known), "lượt đúng": hits, "lượt có đáp án": len(runs), "đúng lượt đầu": sum(bool(v[0]["right"]) for v in known.values()), "đúng cả 3 lượt": stable,
            "token quy đổi mỗi lượt đúng": round(sum(t["weighted"] for t in runs) / hits) if hits else None, "tasks": {k: [t["right"] for t in v] for k, v in sorted(by_task.items())}}


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("jobs", nargs="+", type=Path); cli.add_argument("--save", action="store_true", help="ghi kết quả làm mốc so sánh"); cli.add_argument("--only", default="", help="tệp.json:TÊN_TẬP")
    args = cli.parse_args()
    trials = [t for job in args.jobs for folder in sorted(job.iterdir()) if folder.is_dir() and (t := read_trial(folder))]
    if args.only:
        path, _, name = args.only.partition(":")
        wanted = set(json.loads(Path(path).read_text(encoding="utf-8"))[name])
        trials = [t for t in trials if t["task"] in wanted]
    if not trials: sys.exit("không thấy lượt nào có result.json")
    print(f"{'đề':38} {'kết quả':12} {'quy đổi':>9} {'giây':>5} {'bước':>4}  ghi chú")
    by_task = collections.defaultdict(list)
    for t in trials: by_task[t["task"]].append(t)
    for task, group in sorted(by_task.items()):
        marks = "".join({True: "✓", False: "✗", None: "?"}[t["right"]] for t in group)
        notes = ["KHÁC NHAU giữa các lượt"] if any(not same(group[0]["made"], t["made"]) for t in group[1:]) else []
        notes += sorted({t["crash"] for t in group if t["crash"]}) + (["chưa finish"] if not all(t["finished"] for t in group) else [])
        faults = sum((collections.Counter(t["errors"]) for t in group), collections.Counter())
        notes += sorted({f[:90] for t in group for f in t["faults"]})[:3]
        n = len(group)
        print(f"{task:38} {marks:12} {sum(t['weighted'] for t in group) // n:>9,} {sum(t['seconds'] for t in group) / n:>5.0f} {sum(t['steps'] for t in group) / n:>4.0f}  {'; '.join(notes)}{' lỗi gateway ' + str(dict(faults)) if faults else ''}")
    total = summarize(trials)
    print("\n" + ", ".join(f"{k}: {v}" for k, v in total.items() if k != "tasks"))
    if total["đề có đáp án"]: print(f"điểm ước tính phần đúng và ổn định: {70 * total['lượt đúng'] / total['lượt có đáp án'] + 20 * total['đúng cả 3 lượt'] / total['đề có đáp án']:.1f} / 90")
    for day in sorted({t["day"] for t in trials}):
        used = sum((collections.Counter(t["usage"]) for t in trials if t["day"] == day), collections.Counter())
        print(f"token thô ngày {day}: " + ", ".join(f"{k} {used[k] / 1e6:.2f}/{DAILY[k] / 1e6:.0f} triệu" for k in DAILY))
    if BASELINE.is_file():
        old = json.loads(BASELINE.read_text(encoding="utf-8"))
        worse = [k for k, v in total["tasks"].items() if k in old["tasks"] and sum(map(bool, v)) / len(v) < sum(map(bool, old["tasks"][k])) / len(old["tasks"][k])]
        print(f"so với mốc {old.get('version')}: {'TỤT ' + ', '.join(worse) if worse else 'không đề nào tụt'}; token mỗi lượt đúng {old['token quy đổi mỗi lượt đúng']} -> {total['token quy đổi mỗi lượt đúng']}")
    if args.save: BASELINE.write_text(json.dumps({"version": trials[0]["version"], "jobs": [str(j) for j in args.jobs], **total}, ensure_ascii=False, indent=1), encoding="utf-8"); print(f"đã ghi mốc {BASELINE}")


if __name__ == "__main__": main()
