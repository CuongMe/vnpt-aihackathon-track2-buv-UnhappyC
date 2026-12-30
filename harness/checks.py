"""Điều kiện hoàn thành: rút từ đề bằng code trước lượt gọi model đầu tiên, kiểm lại bằng code khi model gọi finish."""
import asyncio, csv, hashlib, io, json, logging, re, shlex, tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import openpyxl

log = logging.getLogger("harness")
OUTPUT, BACKUP = "/app/output", "/tmp/.hx_app.tgz"
PLACEHOLDER = re.compile(r"[<{*…]|\.\.\.|YYYY|HH:MM")
ENUM = "\0enum:"
IN_PLACE = re.compile(r"(?<!không )(?<!không được )\b(chỉnh sửa|sửa|cập nhật|ghi|điền|lưu|thay)\b(?:[^.\n]|\.(?=\w)){0,60}\b(tại chỗ|ghi đè|đè lên|(trực tiếp|ngay) (vào|trên|trong|lên))\b", re.I)  # đề bảo sửa thẳng tệp đầu vào


FORBID = re.compile(r"\b(?:không|đừng|cấm|tránh|chớ)(?: được(?: phép)?| nên| phải)?(?:(?:,| và| hay| hoặc)? (?:chỉnh sửa|sửa|cập nhật|ghi|điền|lưu|thay|xóa|thêm|di chuyển|đổi)(?: đổi)?)+\b(?:(?!\b(?:mà|nhưng|khi)\b|(?:\b(?:và|rồi) |\()(?=(?:chỉnh sửa|sửa|cập nhật|ghi|điền|lưu|thay) (?:trực tiếp|ngay)\b))[^,.;:\n])*", re.I)  # "không sửa, ghi đè ...": lệnh cấm, không phải cho phép; dừng ở "mà", "và sửa trực tiếp" vì "không A mà B" là bảo làm B


EDIT = re.compile(r"\b(cập nhật|sửa|thay|xóa|chuẩn hóa|cộng thêm|ghi đè|(?<!quy )đổi|(?<!not )(?:update|change|replace|edit|delete))\b", re.I)  # đề bảo sửa giá trị đang có, không chỉ điền ô trống


def edits_in_place(instruction: str) -> bool: return bool(IN_PLACE.search(FORBID.sub(" ", instruction)))


@dataclass
class Contract:
    files: list[str] = field(default_factory=list)  # tệp phải có
    folders: list[str] = field(default_factory=list)  # thư mục phải có tệp
    keys: dict[str, list[str]] = field(default_factory=dict)  # tệp JSON -> khóa cấp đầu; tệp chữ -> các nhãn `tên=`
    samples: dict[str, Any] = field(default_factory=dict)  # tệp JSON -> mẫu đã đọc được
    headers: dict[str, list[str]] = field(default_factory=dict)  # bảng tính mới -> dòng tiêu đề đề vẽ sẵn
    sheets: dict[str, str] = field(default_factory=dict)  # bảng tính mới -> tên sheet đề đặt sẵn
    recalculated: bool = False
    urls: list[str] = field(default_factory=list)  # địa chỉ ứng dụng nêu trong đề
    mentioned: list[str] = field(default_factory=list)  # tệp đầu vào đề nêu đích danh
    no_output: bool = False  # đề chỉ yêu cầu thao tác trên phần mềm
    in_place: bool = False  # đề bảo sửa thẳng tệp đầu vào, khi đó không khôi phục
    asked_lost: bool = False  # đã hỏi một lần về tệp có ở đầu vào mà thiếu trong thư mục kết quả

    @property
    def hosts(self) -> set[str]: return {urlsplit(u).netloc for u in self.urls}

    def text(self) -> str:
        lines = ["- Đầu ra: " + (", ".join(self.files + [f"{f}/ (thư mục)" for f in self.folders]) or ("không cần tệp, kết quả nằm trong phần mềm" if self.no_output else "xem đề"))]
        lines += [f"- {path} có đúng các khóa cấp đầu: {', '.join(keys)}" for path, keys in self.keys.items() if keys and path.endswith(".json")]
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
    c = Contract(in_place=edits_in_place(instruction))
    for raw in re.findall(rf"{OUTPUT}/[^\s`'\"),;:*]*", instruction):
        path = raw.rstrip(".")
        if hole := PLACEHOLDER.search(path): path = path[:hole.start()].rsplit("/", 1)[0] + "/"
        if path.rstrip("/") == OUTPUT: continue
        bucket = c.files if re.search(r"\.\w{1,5}$", path) else c.folders
        if path.rstrip("/") not in bucket: bucket.append(path.rstrip("/"))
    c.folders = [f for f in c.folders if not any(o != f and o.startswith(f + "/") for o in c.folders)]
    c.no_output = not c.files and not c.folders and (OUTPUT not in instruction or bool(re.search(r"không cần (ghi|tạo|lưu)[^.\n]{0,20}(file|tệp|gì)", instruction, re.I)))
    c.urls = list(dict.fromkeys(u.rstrip(".,;:") for u in re.findall(r"https?://[^\s`'\"<>)*]+", instruction)))
    c.mentioned = list(dict.fromkeys(p.rstrip(".") for p in re.findall(r"/app/(?!output)[^\s`'\"),;:<>*{]+\.\w{1,5}\b(?![*\w])", instruction)))
    blocks = [(m.start(), m.group(1) or m.group(2)) for m in re.finditer(r"```(?:json)?\s*\n(\s*[\[{].*?)```|`([\[{][^`]*[}\]])`", instruction, re.S)]
    for path in (p for p in c.files if p.endswith(".json")):  # mẫu của một tệp là khối JSON gần nhất sau chỗ nhắc tên tệp
        spot = instruction.find(path)  # mẫu viết trong dòng phải nằm sát tên tệp, nếu không chỉ là ví dụ cho một giá trị
        block = next((text for start, text in blocks if start > spot and (instruction.startswith("```", start) or start - spot < len(path) + 40)), "")
        c.keys[path] = top_keys(block)
        try: c.samples[path] = json.loads(_clean_sample(block), strict=False)
        except ValueError: pass
    c.recalculated = "LibreOffice" in instruction
    for path in (p for p in c.files if p.endswith((".xlsx", ".xlsm"))):
        near = re.split(rf"(?!{re.escape(path)}){OUTPUT}/\w", instruction[instruction.find(path):])[0]  # bảng vẽ sau tên một tệp kết quả khác là của tệp đó
        if named := re.search(r"\bsheet (?:duy nhất )?tên(?: là)? `([^`\n]+)`(?! (?:của|trong|ở) (?:tệp |file )?`?/app/files)", near.split("\n")[0], re.I): c.sheets[path] = named.group(1)  # chỉ xét dòng nêu tên tệp: dưới đó có thể là sheet của tệp khác
        if drawn := re.search(r"^\|(.+)\|[ \t]*\n\|[\s:|-]+\|[ \t]*$(?!\n\|)", near, re.M): c.headers[path] = [h.strip(" `*") for h in drawn.group(1).split("|")]
    for path in (p for p in c.files if p.endswith(".txt")): c.keys[path] = re.findall(r"`([^\W\d]\w*=)`", re.split(rf"(?!{re.escape(path)}){OUTPUT}/\w", instruction[instruction.find(path):])[0])
    if len(tables := [p for p in c.files if p.endswith(".csv")]) == 1 and (header := csv_header(instruction[instruction.find(tables[0]):])): c.headers[tables[0]] = header
    return c


def csv_header(text: str) -> list[str]:
    """Dòng tiêu đề đề ghi sẵn cho tệp CSV: sau chữ "tiêu đề", hoặc khối mẫu, bảng vẽ nằm ngay dưới đoạn nêu tên tệp. Không chắc thì trả rỗng, vì báo nhầm sẽ khiến model sửa hỏng một tiêu đề đúng."""
    if re.search(r"\b(không|bỏ|khỏi|đừng|no|without)\b[^.\n]{0,25}(tiêu đề|header)", text, re.I): return []
    text = text[5:].split("/app/")[0]  # sau chỗ nêu một tệp khác thì tiêu đề là của tệp kia
    if named := re.search(r"(?:tiêu đề|header)[^.\n`]{0,40}`([^`\n]+,[^`\n]+)`", text, re.I): cells = next(csv.reader([named.group(1)], skipinitialspace=True))
    else:
        shape = re.search(r"```(?:csv|text|txt)?\n(?P<line>[^\n`]*,[^\n`]*)\n(?P<rest>[^`]*)```|^\|(?P<drawn>.+)\|[ \t]*\n\|[\s:|-]+\|[ \t]*$(?:\n\|.*\|[ \t]*$)?(?!\n\|)", text, re.M)
        lead = text[:shape.start()].rstrip() if shape else ""
        if not shape or "\n\n" in lead or re.search(r"ví dụ|example", lead, re.I) or (shape["drawn"] or shape["rest"]) and not re.search(r"cột|tiêu đề|column|header", lead, re.I): return []
        cells = shape["drawn"].split("|") if shape["drawn"] else next(csv.reader([shape["line"]], skipinitialspace=True))
        if re.search(r"[\d({\[]", "".join(cells)): return []  # dòng dữ liệu mẫu, JSON hay lời giải nghĩa
    return [] if PLACEHOLDER.search("".join(cells)) else [h.strip(" `*") for h in cells]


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
    if edits_in_place(instruction): return []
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
    if isinstance(sample, str) and re.fullmatch(r"[\dYMDHS:/ -]+", sample) and re.search(r"\d{4}-\d\d-\d\d|YYYY|HH:", sample) and not (value in (None, "") and sample != "YYYY-MM-DD") and not (isinstance(value, str) and re.fullmatch(r"[^\W\d_]\D*", value)) and not re.fullmatch(re.sub(r"[\dYMDHS]", lambda _: r"\d", sample), str(value)): return [f"{spot}: ngày giờ phải dạng {sample}, đang là {value!r}"]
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
            if rows and path in contract.headers and [v.strip() for v in rows[0]] != contract.headers[path]: return [f"{name}: dòng đầu là {rows[0]}, đề ghi dòng tiêu đề {contract.headers[path]}"]
            return [f"{name}: các dòng có số cột khác nhau {sorted(widths)}"] if len(widths) > 1 else []
        if kind in (".xlsx", ".xlsm"):
            book = openpyxl.load_workbook(io.BytesIO(data))
            if (name_asked := contract.sheets.get(path)) and name_asked not in book.sheetnames: return [f"{name}: chưa có sheet tên {name_asked!r}, đang là {book.sheetnames}"]
            if path in contract.headers and not any([str(v).strip() for v in row if v is not None] == contract.headers[path] for row in book.worksheets[0].iter_rows(max_row=5, values_only=True)): return [f"{name}: sheet đầu chưa có dòng tiêu đề đúng các cột {contract.headers[path]}"]
            if path in contract.headers and not contract.recalculated:
                values = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
                if bare := [f"{s.title}!{c.coordinate}" for s in book for row in s.iter_rows() for c in row if c.data_type == "f" and values[s.title][c.coordinate].value is None]: return [f"{name}: ô {bare[:5]} là công thức chưa có giá trị, ghi thẳng số đã tính"]
            return [f"{name}: ô {s.title}!{c.coordinate} lỗi {c.value}" for s in book for row in s.iter_rows() for c in row if isinstance(c.value, str) and re.match(r"#(REF|N/A|VALUE|NAME|DIV)", c.value)][:5]
        if kind in (".txt", ".md") and (text := data.decode("utf-8-sig")) and (missing := [k for k in contract.keys.get(path, []) if not re.search(rf"^{re.escape(k)}", text, re.M)]): return [f"{name}: chưa có dòng bắt đầu bằng {missing}"]
    except (ValueError, KeyError, OSError, csv.Error, EOFError) as err: return [f"{name}: không đọc được ({type(err).__name__}: {err})"[:300]]
    except Exception as err: return [f"{name}: không mở được ({type(err).__name__})"]  # zip/xlsx hỏng ném nhiều loại lỗi khác nhau
    return []


UNCHANGED = "chưa ô nào khác bản gốc, có thể kết quả chưa được ghi vào tệp"


def book_diff(old: bytes, new: bytes, instruction: str) -> list[str]:
    """Chỗ khác bản gốc mà đề nhiều khả năng không cho đổi. Điền ô trống, hay sửa cột đề nêu tên khi đề bảo sửa, là việc phải làm nên không kể."""
    def raw(value: Any) -> Any: return "" if value is None else vars(value) if hasattr(value, "ref") else value  # công thức mảng là đối tượng, không so bằng == được
    def asked(kind: str, name: str) -> bool: return bool(re.search(rf"\b{kind}\s+[`*\"“']*{re.escape(name)}(?!\w)|`{re.escape(name)}`", instruction, re.I))  # chữ có sẵn đâu đó trong đề, như "Kết quả ghi dạng số", không phải là bảo thêm sheet tên ấy
    a, b = (openpyxl.load_workbook(io.BytesIO(data)) for data in (old, new))
    out = [f"mất sheet {n!r}" for n in a.sheetnames if n not in b.sheetnames] + [f"thêm sheet {n!r}" for n in b.sheetnames if n not in a.sheetnames and not asked("sheet", n)]
    edits = bool(EDIT.search(FORBID.sub(" ", instruction)))
    for p, q in ((s, b[s.title]) for s in a.worksheets if s.title in b.sheetnames):
        given = [c for row in p.iter_rows() for c in row if str(raw(c.value)).strip()]  # ô chỉ có dấu cách cũng là ô trống
        if not given: continue
        named = {c.column for c in given if edits and f"`{str(c.value).strip()}`" in instruction}
        pairs = [(c, q[c.coordinate]) for c in given]
        lost = [c.coordinate for c, d in pairs if c.data_type == "f" and d.data_type != "f"]
        changed = [f"{c.coordinate} {c.value!r} -> {d.value!r}"[:120] for c, d in pairs if raw(c.value) != raw(d.value) and c.coordinate not in lost and c.column not in named]
        styled = [d.has_style for c, d in pairs if c.has_style and raw(c.value) == raw(d.value)]
        extra: dict[str, str] = {}
        for row in q.iter_rows(min_col=p.max_column + 1): extra |= {c.column_letter: str(c.value) for c in row if c.value is not None and c.column_letter not in extra}
        out += [f"{p.title}: {text}" for bad, text in (
            (lost, f"{len(lost)} ô công thức bị thay bằng giá trị: {', '.join(lost[:8])}"),
            (changed, f"{len(changed)} ô đang có giá trị bị đổi: {'; '.join(changed[:5])}"),
            ([v for v in extra.values() if not asked("cột", v.strip())], f"thêm dữ liệu ở cột {', '.join(extra)}, ngoài vùng bảng gốc"),
            ({str(r) for r in p.merged_cells.ranges} != {str(r) for r in q.merged_cells.ranges}, "ô gộp khác bản gốc"),
            (styled.count(False) * 2 > len(styled), "mất định dạng ô")) if bad]
    def filled(book) -> dict: return {(s.title, c.coordinate): raw(c.value) for s in book.worksheets for row in s.iter_rows() for c in row if str(raw(c.value)).strip()}
    return out[:8] or [UNCHANGED] * (a.sheetnames == b.sheetnames and filled(a) == filled(b))


async def changed_books(env, contract: Contract, before: dict[str, str], instruction: str) -> list[str]:
    """So mỗi bảng tính kết quả với tệp cùng tên trong bản sao lấy lúc đầu. Không so được thì bỏ qua."""
    out = []
    with tempfile.TemporaryDirectory() as temp:
        for i, path in enumerate(p for p in contract.files + contract.mentioned * contract.in_place if p.endswith((".xlsx", ".xlsm"))):
            same, local, first = [p for p in before if PurePosixPath(p).name == PurePosixPath(path).name], Path(temp) / "a.xlsx", f"/tmp/.hx_goc{i}.xlsx"
            if len(same) != 1: continue
            try:
                await env.exec(f"tar -xzOf {BACKUP} {shlex.quote(same[0][1:])} > {first}", timeout_sec=60)
                await env.download_file(first, local); old = local.read_bytes()
                await env.download_file(path, local)
                diff = await asyncio.to_thread(book_diff, old, local.read_bytes(), instruction)
            except Exception as err: log.warning("không so được %s với bản gốc: %s %s", path, type(err).__name__, err); continue
            if diff == [UNCHANGED]: out += [f"{PurePosixPath(path).name}: {UNCHANGED}; đề đúng là không cần đổi ô nào thì gọi finish lại"] * (path in contract.files); continue  # tệp đầu vào đề nêu tên mà không đổi là bình thường
            if diff: out.append(f"{PurePosixPath(path).name} khác bản gốc (còn ở {first}): {'; '.join(diff)}. Đề yêu cầu các chỗ này thì gọi finish lại, không thì trả chúng về như bản gốc")
    return out


async def check_outputs(env, contract: Contract, before: dict[str, str] | None = None) -> list[str]:
    """Mọi đầu ra đề yêu cầu có đủ, mở được, đúng khuôn; không có tệp lạ trong thư mục đầu ra. Tệp chép y nguyên từ đầu vào (`before`) thì không xét khuôn."""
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
        for i, folder in enumerate(f for f in contract.folders if any(p.startswith(f + "/") for p in found)):
            local = Path(temp) / f"d{i}"
            await env.download_dir(folder, local)
            errors += [e for p in sorted(local.rglob("*")) if p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() not in (before or {}).values() for e in check_file(f"{folder}/{p.relative_to(local)}", p.read_bytes(), contract)][:8]
            twin = "/app/" + folder.removeprefix(OUTPUT + "/")  # /app/output/config đi với /app/config
            given = ((await env.exec(f"find {shlex.quote(twin)} -type f 2>/dev/null", timeout_sec=30)).stdout or "").splitlines()
            if (lost := [p for p in given if p.replace(twin, folder, 1) not in found]) and not contract.asked_lost: contract.asked_lost = True; errors.append(f"{folder}/ thiếu tệp có trong {twin}/: {lost[:8]}; đề bảo bỏ thì thôi")
    return errors
