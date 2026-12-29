"""Khám vì sao harness không chạy. Không tốn token ở bước đầu; key không bao giờ được in ra.

    python -m harness                 # khám máy, thư mục, .env.team, rồi gọi thử ba model
    python -m harness jobs/<tên>      # thêm: đọc lỗi trong một job đã chạy (mặc định lấy job mới nhất)
"""
import collections
import importlib.metadata
import importlib.util
import json
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
bad = []


def say(ok, name, note="", fix=""):
    print("%-4s %-18s %s" % ("OK" if ok else "LỖI", name, note))
    if not ok:
        bad.append(name)
        if fix:
            print("     -> " + fix)
    return ok


def run(*cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def env_team():
    out = {}
    for line in Path(".env.team").read_text(encoding="utf-8-sig").splitlines():
        k, eq, v = line.partition("=")
        if eq and not k.strip().startswith("#"):
            out[k.strip()] = v.strip().strip("'\"")
    return out


def hide(text, secret):
    """Che key của đội, và mọi chuỗi trông giống key phòng khi không đọc được .env.team."""
    text = text.replace(secret, "***") if secret else text
    return re.sub(r"\b(?:sk-|Bearer\s+)[\w.\-]{6,}|\b(?=\w*\d)(?=\w*[A-Za-z])\w{32,}\b", "***", text)


def last_job():
    jobs = [p for p in Path("jobs").glob("*") if p.is_dir()] if Path("jobs").is_dir() else []
    return max(jobs, key=lambda p: p.stat().st_mtime, default=None)


def read_job(job, secret):
    """Gom lỗi của các lượt trong một job: loại lỗi, câu báo lỗi, lỗi gateway."""
    kinds, gate, n = collections.Counter(), collections.Counter(), 0
    for f in sorted(Path(job).glob("*/result.json")):
        n += 1
        try:
            e = json.loads(f.read_text(encoding="utf-8")).get("exception_info") or {}
        except ValueError:
            e = {"exception_type": "result.json hỏng"}
        if e:
            kinds["%s: %s" % (e.get("exception_type"), " ".join(str(e.get("exception_message") or "").split())[-300:])] += 1
        log = f.parent / "agent" / "gateway_errors.jsonl"
        for line in log.read_text(encoding="utf-8").splitlines() if log.is_file() else []:
            try:
                g = json.loads(line)
                gate["%s HTTP %s %s" % (g["model"], g["http"], re.sub(r"\s+", " ", str(g["error"]))[:200])] += 1
            except (ValueError, KeyError):
                pass
    print("\nJob %s: %d lượt, %d lượt lỗi" % (job, n, sum(kinds.values())))
    for title, c in (("lỗi của lượt", kinds), ("lỗi gateway", gate)):
        for text, k in c.most_common(6):
            print("  %s x%d: %s" % (title, k, hide(text, secret)))


def main():
    from .agent import VERSION
    print("Harness %s, Python %s, %s %s\n" % (VERSION, platform.python_version(), platform.system(), platform.machine()))
    say(sys.version_info >= (3, 12), "Python", platform.python_version(), "Kit cần Python 3.12 trở lên. Tạo lại .venv bằng python3.12.")
    say(platform.system() == "Linux" and platform.machine() in ("x86_64", "AMD64"), "Máy", "%s %s" % (platform.system(), platform.machine()),
        "Kit chỉ hỗ trợ Linux x86_64 hoặc WSL. Máy khác có thể rất chậm hoặc không dựng được container.")
    kit = say(Path("track2.json").is_file() and Path("tasks").is_dir(), "Thư mục kit", str(Path.cwd()),
              "Đang không đứng trong kit của BTC. Repo này CHỈ chứa harness: chạy  bash harness/chay.sh <đường dẫn tới kit>")
    if kit:
        say(HERE == (Path.cwd() / "harness").resolve(), "Thư mục harness", str(HERE), "Thư mục harness phải nằm ngay cạnh track2.json, không lồng trong thư mục khác.")
    say(shutil.which("track2") is not None, "Lệnh track2", shutil.which("track2") or "", "Trong thư mục kit: python3 -m venv .venv && . .venv/bin/activate && pip install .")
    try:
        have = importlib.metadata.version("harbor")
    except importlib.metadata.PackageNotFoundError:
        have = "chưa cài"
    say(have == "0.27.0", "harbor", have, "Trong .venv của kit: pip install .")
    ok, note = run("docker", "info", "--format", "{{.ServerVersion}} {{.OSType}}/{{.Architecture}}")
    say(ok, "Docker", note.splitlines()[-1][:150] if note else "", "Bật Docker (WSL: mở Docker Desktop và bật WSL integration), hoặc thêm user vào nhóm docker.")
    ok, note = run("docker", "buildx", "version")
    say(ok, "docker buildx", note[:60], "Kit cần buildx để chặn mạng theo danh sách cho phép.")
    ready = False
    secret = env_team().get("VNPTAI_API_KEY", "") if Path(".env.team").is_file() else ""      # chỉ để che key trong phần in ra
    if kit and say(Path(".env.team").is_file(), ".env.team", "", "Tạo .env.team với VNPTAI_API_KEY, VNPTAI_BASE_URL, VNPTAI_MODELS."):
        env = env_team()
        miss = [k for k in ("VNPTAI_API_KEY", "VNPTAI_BASE_URL", "VNPTAI_MODELS") if not env.get(k)]
        ready = say(not miss, "Ba biến của BTC", "thiếu " + ", ".join(miss) if miss else "đủ")
        if ready:
            names = [n.strip().split("/")[-1] for n in env["VNPTAI_MODELS"].split(",")]
            say({"v-swift", "v-flash", "v-pro"} <= set(names), "Tên model", ", ".join(names), "Ghi đúng tên trong tài liệu, cách nhau dấu phẩy.")
    if ready and have == "0.27.0":
        print("\nGọi thử ba model:", flush=True)
        r = subprocess.run([sys.executable, "-m", "harness.check_models"])
        if r.returncode:
            bad.append("model")
    job = sys.argv[1] if len(sys.argv) > 1 else last_job()
    if job:
        read_job(job, secret)
    print("\n%s" % ("Mọi thứ sẵn sàng. Chạy: THU=1 bash harness/chay.sh" if not bad else "Cần sửa: %s. Dán toàn bộ phần trên cho người hỗ trợ nếu chưa rõ (không có key trong đó)." % ", ".join(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        code = main()
    except ModuleNotFoundError as e:
        print("LỖI  thiếu thư viện %s. Trong thư mục kit: python3 -m venv .venv && . .venv/bin/activate && pip install ." % e.name)
        code = 1
    sys.exit(code)
