"""Điều kiện hoàn thành: rút từ đề bằng code trước lượt gọi model đầu tiên, kiểm lại bằng code khi model gọi finish."""
import csv, io, json, re, shlex, tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import openpyxl

OUTPUT, BACKUP = "/app/output", "/tmp/.hx_app.tgz"
PLACEHOLDER = re.compile(r"[<{*…]|\.\.\.|YYYY|HH:MM")
ENUM = "\0enum:"
IN_PLACE = re.compile(r"(?<!không )(?<!không được )\b(chỉnh sửa|sửa|cập nhật|ghi|điền|lưu|thay)\b(?:[^.\n]|\.(?=\w)){0,60}\b(tại chỗ|ghi đè|đè lên|(trực tiếp|ngay) (vào|trên|trong|lên))\b", re.I)  # đề bảo sửa thẳng tệp đầu vào


@dataclass
class Contract:
    files: list[str] = field(default_factory=list)  # tệp phải có
    folders: list[str] = field(default_factory=list)  # thư mục phải có tệp
    keys: dict[str, list[str]] = field(default_factory=dict)  # tệp JSON -> khóa cấp đầu
    samples: dict[str, Any] = field(default_factory=dict)  # tệp JSON -> mẫu đã đọc được
    urls: list[str] = field(default_factory=list)  # địa chỉ ứng dụng nêu trong đề
    mentioned: list[str] = field(default_factory=list)  # tệp đầu vào đề nêu đích danh
    no_output: bool = False  # đề chỉ yêu cầu thao tác trên phần mềm
    in_place: bool = False  # đề bảo sửa thẳng tệp đầu vào, khi đó không khôi phục

    @property
    def hosts(self) -> set[str]: return {urlsplit(u).netloc for u in self.urls}

    def text(self) -> str:
        lines = ["- Đầu ra: " + (", ".join(self.files + [f"{f}/ (thư mục)" for f in self.folders]) or ("không cần tệp, kết quả nằm trong phần mềm" if self.no_output else "xem đề"))]
        lines += [f"- {path} có đúng các khóa cấp đầu: {', '.join(keys)}" for path, keys in self.keys.items() if keys]
        if self.mentioned: lines.append("- Tệp đề nêu tên, phải đọc: " + ", ".join(self.mentioned))
        return "\n".join(lines + [("- Đề cho sửa tệp đầu vào tại chỗ, chỉ sửa đúng tệp đề nêu" if self.in_place else "- Tệp đầu vào trong /app giữ nguyên") + "; tệp tạm chỉ đặt ở /tmp/work"])


# ---------------------------------------------------------------- rút từ đề

def _clean_sample(block: str) -> str:
    """Đổi mẫu JSON viết cho người đọc (có <...>, ..., "A" | "B") thành JSON đọc được bằng máy."""
    atom = r'(?:"[^"\n]*"|null|true|false|<[^>\n]*>|-?\d+)'

    def union(m: re.Match) -> str:
        items = [i.strip() for i in re.findall(atom, m.group(0))]
        fixed = all(i == "null" or i.startswith('"') and not PLACEHOLDER.search(i) for i in items)
        return json.dumps(ENUM + json.dumps([json.loads(i) for i in items], ensure_ascii=False), ensure_ascii=False) if fixed else "null"

    def token(m: re.Match) -> str:
        t = m.group(0)
        return t if t.startswith('"') else "" if t in ("...", "…") else "0" if re.search(r"\bsố\b|tổng|đồng", t) and "null" not in t and "danh sách" not in t else "null"
    text = re.sub(rf"{atom}(?:\s*\|\s*{atom})+", union, re.sub(r"//[^\n\"]*$", "", block, flags=re.M))
    text = re.sub(r'"(?:[^"\\]|\\.)*"|<[^>]*>|\.\.\.|…', token, text)
    return re.sub(r"([\[{])\s*,", r"\1", re.sub(r",(\s*,)+", ",", re.sub(r",\s*([}\]])", r"\1", text)))


def top_keys(block: str) -> list[str]:
    """Khóa ở độ sâu 1 của một khối JSON, kể cả khi khối đó không đọc được bằng json.loads."""
    depth, keys = 0, []
    for m in re.finditer(r'"((?:[^"\\]|\\.)*)"\s*(:)?|[{\[]|[}\]]', block):
        if m.group(0) in "{[": depth += 1
        elif m.group(0) in "}]": depth -= 1
        elif m.group(2) and depth == 1 and not PLACEHOLDER.search(m.group(1)): keys.append(m.group(1))
    return list(dict.fromkeys(keys))


def build_contract(instruction: str) -> Contract:
    c = Contract(in_place=bool(IN_PLACE.search(instruction)), no_output=OUTPUT not in instruction or bool(re.search(r"không cần (ghi|tạo|lưu)[^.\n]{0,20}(file|tệp|gì)", instruction, re.I)))
    if not c.no_output:
        for raw in re.findall(rf"{OUTPUT}/[^\s`'\"),;:*]*", instruction):
            path = raw.rstrip(".")
            if hole := PLACEHOLDER.search(path): path = path[:hole.start()].rsplit("/", 1)[0] + "/"
            if path.rstrip("/") == OUTPUT: continue
            bucket = c.files if re.search(r"\.\w{1,5}$", path) else c.folders
            if path.rstrip("/") not in bucket: bucket.append(path.rstrip("/"))
        c.folders = [f for f in c.folders if not any(o != f and o.startswith(f + "/") for o in c.folders)]
    c.urls = list(dict.fromkeys(u.rstrip(".,;:") for u in re.findall(r"https?://[^\s`'\"<>)*]+", instruction)))
    c.mentioned = list(dict.fromkeys(p.rstrip(".") for p in re.findall(r"/app/(?!output)[^\s`'\"),;:<>*{]+\.\w{1,5}\b(?![*\w])", instruction)))
    blocks = [(m.start(), m.group(1) or m.group(2)) for m in re.finditer(r"```(?:json)?\s*\n(\s*[\[{].*?)```|`([\[{][^`]*[}\]])`", instruction, re.S)]
    for path in (p for p in c.files if p.endswith(".json")):  # mẫu của một tệp là khối JSON gần nhất sau chỗ nhắc tên tệp
        spot = instruction.find(path)  # mẫu viết trong dòng phải nằm sát tên tệp, nếu không chỉ là ví dụ cho một giá trị
        block = next((text for start, text in blocks if start > spot and (instruction.startswith("```", start) or start - spot < len(path) + 40)), "")
        c.keys[path] = top_keys(block)
        try: c.samples[path] = json.loads(_clean_sample(block), strict=False)
        except ValueError: pass
    return c


async def detect_mode(env) -> str:
    """gui_api | gui_x | web | file, dựa vào dấu hiệu trong môi trường (DISPLAY có ở mọi container nên không dùng được)."""
    res = await env.exec("test -f /app/.gui_token && echo gui_api; (ls /tmp/.X*-lock || pgrep -x Xvfb) >/dev/null 2>&1 && echo gui_x; test -f /app/.session && echo web; echo file", timeout_sec=20)
    return (res.stdout or "file").split()[0]


# ---------------------------------------------------------------- giữ nguyên tệp đầu vào

LIST_FILES = f"find /app -path {OUTPUT} -prune -o -type f -print0 | sort -z | xargs -0 -r sha256sum"


async def snapshot(env) -> dict[str, str]:
    """Mã băm mọi tệp trong /app ngoài output, kèm một bản sao để khôi phục."""
    res = await env.exec(f"tar -C / -czf {BACKUP} --exclude=app/output app 2>/dev/null; {LIST_FILES}", timeout_sec=60)
    return _hashes(res.stdout)


def _hashes(text: str | None) -> dict[str, str]: return {line[66:]: line[:64] for line in (text or "").splitlines() if re.match(r"[0-9a-f]{64}  /", line)}


async def restore(env, before: dict[str, str], instruction: str) -> list[str]:
    """Trả /app (ngoài output) về như ban đầu. Bỏ qua tệp mới mà đề có nêu tên, và bỏ qua hẳn khi đề bảo sửa tại chỗ. Trả danh sách tệp đã khôi phục."""
    if IN_PLACE.search(instruction): return []
    now = _hashes((await env.exec(LIST_FILES, timeout_sec=60)).stdout)
    if not before or now == before: return []
    added = [p for p in now if p not in before and p not in instruction]
    changed = [p for p, digest in before.items() if now.get(p) != digest]
    script = ("rm -f -- " + " ".join(map(shlex.quote, added)) + "; " if added else "") + (f"tar -C / -xzf {BACKUP} " + " ".join(shlex.quote(p[1:]) for p in changed) if changed else "true")
    await env.exec(script, timeout_sec=60)
    return changed + added


# ---------------------------------------------------------------- kiểm đầu ra

def compare(sample: Any, value: Any, where: str = "") -> list[str]:
    """So giá trị với mẫu của đề: khóa, kiểu, tập giá trị cho phép. Mẫu None là không rõ nên bỏ qua."""
    spot = where or "gốc"
    if sample is None: return []
    if isinstance(sample, str) and sample.startswith(ENUM):
        allowed = json.loads(sample[len(ENUM):])
        return [] if value in allowed else [f"{spot}: {value!r} không nằm trong {allowed}"]
    if isinstance(sample, bool): return [] if isinstance(value, bool) else [f"{spot}: phải là true/false"]
    if isinstance(sample, (int, float)): return [] if isinstance(value, (int, float)) and not isinstance(value, bool) or isinstance(value, str) and re.search(r"[^\W\d_]", value) else [f"{spot}: phải là số, đang là {value!r}"]
    if isinstance(sample, str) and sample == "YYYY-MM-DD" and not re.fullmatch(r"\d{4}-\d\d-\d\d", str(value)): return [f"{spot}: ngày phải dạng YYYY-MM-DD, đang là {value!r}"]
    if isinstance(sample, str): return [] if value is None or isinstance(value, str) else [f"{spot}: phải là chuỗi, đang là {type(value).__name__}"]
    if isinstance(sample, list):
        if not isinstance(value, list): return [f"{spot}: phải là danh sách"]
        return [e for i, v in enumerate(value) for e in compare(sample[0], v, f"{where}[{i}]")][:6] if sample else []
    if not isinstance(value, dict): return [f"{spot}: phải là đối tượng JSON"]
    names = [k for k in sample if not PLACEHOLDER.search(k)]
    if not names:  # khóa trong mẫu chỉ là ví dụ: so giá trị theo mẫu đầu tiên
        shape = next(iter(sample.values()), None)
        return [e for k, v in value.items() for e in compare(shape, v, f"{where}.{k}")][:6]
    errors = [f"{spot}: thiếu khóa {k!r}" for k in names if k not in value]
    if len(names) == len(sample): errors += [f"{spot}: thừa khóa {k!r}" for k in value if k not in sample]
    return errors + [e for k in names if k in value for e in compare(sample[k], value[k], f"{where}.{k}")]


def check_file(path: str, data: bytes, contract: Contract) -> list[str]:
    """Mở được và đúng khuôn. Không kiểm nội dung đúng sai."""
    name, kind = PurePosixPath(path).name, PurePosixPath(path).suffix.lower()
    if not data.strip(): return [f"{name}: tệp rỗng"]
    try:
        if kind == ".json":
            value = json.loads(data.decode("utf-8"))
            if path in contract.samples: return [f"{name} {e}" for e in compare(contract.samples[path], value)]
            missing = [k for k in contract.keys.get(path, []) if not isinstance(value, dict) or k not in value]
            return [f"{name}: thiếu khóa {missing}"] if missing else []
        if kind == ".csv":
            rows = [r for r in csv.reader(io.StringIO(data.decode("utf-8-sig"))) if r]
            widths = {len(r) for r in rows}
            return [f"{name}: các dòng có số cột khác nhau {sorted(widths)}"] if len(widths) > 1 else []
        if kind in (".xlsx", ".xlsm"):
            book = openpyxl.load_workbook(io.BytesIO(data))
            return [f"{name}: ô {s.title}!{c.coordinate} lỗi {c.value}" for s in book for row in s.iter_rows() for c in row if isinstance(c.value, str) and re.match(r"#(REF|N/A|VALUE|NAME|DIV)", c.value)][:5]
        if kind in (".txt", ".md"): data.decode("utf-8")
    except (ValueError, KeyError, OSError, csv.Error, EOFError) as err: return [f"{name}: không đọc được ({type(err).__name__}: {err})"[:300]]
    except Exception as err: return [f"{name}: không mở được ({type(err).__name__})"]  # zip/xlsx hỏng ném nhiều loại lỗi khác nhau
    return []


async def check_outputs(env, contract: Contract) -> list[str]:
    """Mọi đầu ra đề yêu cầu có đủ, mở được, đúng khuôn; không có tệp lạ trong thư mục đầu ra."""
    if contract.no_output or not (contract.files or contract.folders): return []
    found = ((await env.exec(f"find {OUTPUT} -type f", timeout_sec=30)).stdout or "").splitlines()
    errors = [f"chưa có {p}" for p in contract.files if p not in found]
    errors += [f"thư mục {f}/ chưa có tệp nào" for f in contract.folders if not any(p.startswith(f + "/") for p in found)]
    stray = [p for p in found if p not in contract.files and not any(p.startswith(f + "/") for f in contract.folders)]
    if stray and contract.files: errors.append(f"tệp đề không yêu cầu trong {OUTPUT}: {stray[:5]}, xóa đi nếu là tệp tạm")
    with tempfile.TemporaryDirectory() as temp:
        for i, path in enumerate(p for p in contract.files if p in found):
            local = Path(temp) / f"{i}{PurePosixPath(path).suffix}"
            await env.download_file(path, local)
            errors += check_file(path, local.read_bytes(), contract)
    return errors
