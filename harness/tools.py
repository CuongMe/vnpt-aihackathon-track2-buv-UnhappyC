"""Công cụ của model: khai báo, chạy trong container đề, trả kết quả theo một khuôn, sổ ghi web."""
import ast, asyncio, base64, hashlib, json, logging, re, shlex, tempfile, time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urljoin, urlsplit

import openpyxl, et_xmlfile

from . import checks, config, documents, prompts
from .model import Gateway, estimate_tokens

log = logging.getLogger("harness")
WORK = "/tmp/work"
GUARD = f"{WORK}/.guard"  # chốt chặn lệnh ghi web, chỉ có tác dụng trong run_code
HERE = Path(__file__).parent
DOC_TYPES = {".pdf", ".docx", ".xlsx", ".xlsm", *documents.IMAGE_TYPES}


@dataclass
class Result:
    """Khuôn trả về chung: trạng thái, tóm tắt, tệp, nội dung, bước tiếp theo."""
    status: str  # ok | warning | error
    summary: str
    body: str = ""
    files: list[str] = field(default_factory=list)
    next: str = ""
    images: list[str] = field(default_factory=list)
    done: bool = False
    script: str = ""  # tệp đã lưu code của lượt này
    keep: bool = False  # nội dung không có ở chỗ nào khác trong ngữ cảnh, đừng cắt khi lượt đã cũ
    copied: asyncio.Task | None = None  # bản máy chép chữ trên ảnh, làm ngầm; dùng khi ảnh đã bỏ khỏi lịch sử

    def text(self) -> str:
        lines = [f"[{self.status}] {self.summary}"]
        if self.files: lines.append("tệp: " + ", ".join(self.files))
        if self.body: lines.append(self.body)
        if self.next: lines.append(f"tiếp: {self.next}")
        return "\n".join(lines)

    def content(self) -> str | list[dict]: return [{"type": "text", "text": self.text()}, *(documents.image_part(u) for u in self.images)] if self.images else self.text()


def clip(text: str, limit: int = config.RESULT_CHARS) -> str:
    """Giữ đầu và cuối; phần giữa đọc tiếp từ tệp."""
    text = text.strip()
    return text if len(text) <= limit else f"{text[:limit * 2 // 3]}\n… (bỏ {len(text) - limit} ký tự ở giữa) …\n{text[-limit // 3:]}"


RULE_TITLE = re.compile(r"quy (chế|định|ước|trình)|thể lệ|chính sách|nội quy", re.I)
RULE_FILE = re.compile(r"quy_(che|dinh|uoc|trinh)|the_le|chinh_sach|noi_quy", re.I)
CLAUSE = re.compile(r"^\s*(?:Điều\s*\d+\s*[.:]?|\d{1,2}[.)])\s", re.M)
CUT = "# … phần còn lại đã cắt khỏi lịch sử"  # dấu ở cuối code của lượt cũ
HTML_TAG = re.compile(r"</(?:t[rdh]|table|div|form|li|a|p|h\d|option|select|span|button)>", re.I)


def is_rules(text: str) -> bool:
    """Tài liệu quy chế: tên loại văn bản nằm ở phần đầu và có từ ba điều khoản đánh số."""
    return bool(RULE_TITLE.search(text[:250])) and len(CLAUSE.findall(text)) >= 3


# ---------------------------------------------------------------- khai báo

def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    note = {"note": {"type": "string", "description": "Ghi nhớ ngắn: điều vừa biết chắc (mã, số, quy tắc) và mục đích bước này. Được giữ lại khi lịch sử bị rút."}}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {"type": "object", "properties": note | properties, "required": ["note", *required], "additionalProperties": False}}}


STR, INT = {"type": "string"}, {"type": "integer"}
RUN_CODE = _tool("run_code", f"Chạy một đoạn Python 3.12 (hoặc bash) trong máy của đề, thư mục làm việc {WORK}. Đã nạp sẵn các hàm trợ giúp. In kết quả bằng print; dữ liệu dài thì lưu tệp ở {WORK} và chỉ in phần cần xem. Mỗi lần gọi là một tiến trình mới.", {"code": STR, "language": {"type": "string", "enum": ["python", "bash"]}}, ["code"])
READ = _tool("read_document", "Đọc tài liệu: PDF, bản scan, ảnh, docx, xlsx. Tự nhận dạng bản scan, dấu ✓/✗, chữ gạch ngang. Nên gộp nhiều tệp một lần bằng mẫu *.", {"path": {"type": "string", "description": "Đường dẫn, mẫu có *, thư mục, hoặc địa chỉ tệp trên ứng dụng web; nhiều mục thì cách nhau bằng dấu phẩy"}, "pages": {"type": "string", "description": "Ví dụ 2-4,7. Bỏ trống là mọi trang"}, "region": {"type": "array", "items": {"type": "number"}, "description": "Phóng to một vùng [trái, trên, phải, dưới] theo tỉ lệ 0..1"}, "as_image": {"type": "boolean", "description": "true để tự xem ảnh trang (chữ ký, con dấu, chỗ nghi đọc sai)"}}, ["path"])
POST = _tool("post_requests", "Cách DUY NHẤT để ghi vào ứng dụng web. Gửi lần lượt các yêu cầu trong một tệp JSON do run_code tạo, dừng ở lỗi đầu tiên. Lần gọi đầu chỉ cho xem trước để soát, CHƯA gửi; gọi lại y nguyên mới gửi thật.", {"requests_file": {"type": "string", "description": f"Tệp trong {WORK}: danh sách {{\"url\", \"data\": {{trường form}}}} hoặc {{\"url\", \"json\": {{...}}}}"}, "expected_count": {"type": "integer", "description": "Số yêu cầu bạn tính là phải gửi, tự đếm từ nghiệp vụ chứ không đọc từ tệp"}}, ["requests_file", "expected_count"])
ACTION = {"type": "object", "additionalProperties": False, "required": ["type"], "properties": {"type": {"type": "string", "enum": ["click", "double_click", "drag", "type", "key", "scroll", "wait"]}, "label": {"type": "string", "description": "Chữ định bấm, chép từ ảnh (ví dụ Duyệt phiếu, PC-4442): harness tự tìm chữ đó và bấm vào giữa, không cần x, y. Với type: nhãn của ô nhập (ví dụ Mã lý do), harness tự bấm vào ô, xóa chữ cũ rồi gõ text. Kèm riêng x: vẫn hàng của chữ đó nhưng ở cột x"}, "mark": {"type": "integer", "description": "Số nền vàng nằm sát chữ, chỉ cần khi chữ đó có ở nhiều chỗ trên màn hình; hoặc số nền xanh cạnh ô nhập trống"}, "x": INT, "y": INT, "to_x": INT, "to_y": INT, "text": STR, "keys": {"type": "array", "items": STR, "description": "[\"ctrl\", \"s\"], [\"Tab\"], [\"Return\"]"}, "dy": {"type": "integer", "description": "-4..4, dương là cuộn xuống; 4 là gần một màn hình"}, "seconds": {"type": "number"}}}
GUI = _tool("gui_action", "Thao tác lần lượt trên màn hình rồi nhận ảnh màn hình mới. Gộp được các bước chắc chắn (gõ vào nhiều ô). Nút không hoàn tác được (Lưu, Duyệt, Từ chối, Gửi, Đóng) phải là thao tác CUỐI của một lần gọi. Danh sách rỗng là chỉ chụp ảnh. x, y, to_x, to_y tính theo phần nghìn chiều rộng và chiều cao màn hình (0..1000), không phải điểm ảnh; bấm vào chữ thì dùng label, chính xác hơn x, y.", {"actions": {"type": "array", "items": ACTION}, "region": {"type": "array", "items": {"type": "number"}, "description": "Bỏ trống là cả màn hình. [trái, trên, phải, dưới] theo phần nghìn màn hình (0..1000): chụp xong chỉ trả vùng này, phóng to để đọc chữ nhỏ, con dấu, chữ ký"}}, ["actions"])
CALC = _tool("calculate", "Tính toán bằng Python thuần (math, datetime, decimal, re, json, collections, itertools), không đọc được tệp. In kết quả bằng print.", {"code": STR}, ["code"])
WRITE = _tool("write_output", "Ghi một tệp kết quả vào /app/output.", {"filename": {"type": "string", "description": "Tên tệp, ví dụ answer.json"}, "content": STR}, ["filename", "content"])
FINISH = _tool("finish", "Kết thúc khi mọi việc đã xong. Harness kiểm tệp ra, sổ ghi và tệp đầu vào; chưa đạt sẽ trả lại chỗ sai.", {"summary": STR}, ["summary"])
TOOLSETS = {"file": [RUN_CODE, READ, FINISH], "web": [RUN_CODE, READ, POST, FINISH], "gui_x": [GUI, CALC, READ, WRITE, FINISH], "gui_api": [GUI, CALC, WRITE, FINISH]}


def validate(args: dict, spec: dict) -> str:
    """So tham số với khai báo trước khi chạy; sửa các lệch kiểu nhẹ. Trả lỗi hoặc chuỗi rỗng."""
    schema = spec["function"]["parameters"]
    for key in list(args):
        if key not in schema["properties"]: args.pop(key); continue
        kind, value = schema["properties"][key].get("type"), args[key]
        if value is None and key not in schema["required"]: args.pop(key); continue
        if kind in ("array", "object", "boolean", "integer") and isinstance(value, str):
            try: args[key] = value = json.loads(value.lower() if kind == "boolean" else value)
            except ValueError: return f"tham số {key} phải là {kind}"
        if kind == "string" and not isinstance(value, str): args[key] = json.dumps(value, ensure_ascii=False)
        if kind == "array" and not isinstance(value, list): return f"tham số {key} phải là danh sách"
        if kind == "integer" and (isinstance(value, bool) or not isinstance(value, int)): return f"tham số {key} phải là số nguyên"
    args.setdefault("note", "")
    missing = [k for k in schema["required"] if k not in args]
    return f"thiếu tham số {missing}" if missing else ""


# ---------------------------------------------------------------- soát code

CODE_VALUE = re.compile(r"[A-Za-z]\S*\d\S*|\S+@\S+")  # mã đơn, mã hàng, email; số tiền, ngày, câu chữ thì không khớp
INSTALLS = re.compile(r"\b(pip3?|apt|apt-get|conda|npm)\s+install\b")
NEED = {"click": ("x", "y"), "double_click": ("x", "y"), "drag": ("x", "y", "to_x", "to_y"), "type": ("text",), "key": ("keys",), "scroll": ("x", "y", "dy"), "wait": ("seconds",)}  # mỗi loại thao tác màn hình cần gì
KIND_WORD = re.compile(r"^(?:ô nhập|ô chọn|ô|dropdown|combobox|nút|tab|menu|mục|dòng|hàng|liên kết|link)\s+|\s+(?:dropdown|button|link|tab)$", re.I)  # chữ model tự thêm để tả loại phần tử, không có trên màn hình
LIST_WORD = re.compile(r"\s(?:dropdown|combobox)$", re.I)  # "TT dropdown": TT là tên ô, hoặc là giá trị đang chọn
FIELD = re.compile(r"^(?:ô|dropdown|combobox)\s", re.I)  # "TT dropdown" thì TT là giá trị đang chọn, bấm vào chính chữ đó
BUTTON = re.compile(r"\W*(lưu|duyệt|không duyệt|từ chối|gửi|lọc|tìm$|áp dụng|xác nhận|hủy|đóng|hoàn tác|trang|xem|mở)\b", re.I)  # khung mang chữ này là nút, không gõ vào được
REJECT = re.compile(r"(nút hoặc ô|chữ) '\W*(từ chối|không duyệt)", re.I)  # tên chỗ bấm, xem Tools.name_of
COMMIT = re.compile(r"(nút hoặc ô|chữ) '\W*(lưu|gửi|duyệt|phê duyệt|từ chối|xác nhận|cập nhật|save|send)\b", re.I)
REASON_CODE = re.compile(r"\b[A-Z]{2,}(?:_[A-Z]+)+\b")  # mã lý do kiểu HET_PHEP
MAIL_TASK = re.compile(r"(trả lời|gửi|soạn)[^.\n]{0,30}\b(thư|e?mail)\b", re.I)
DRAFT = re.compile(r"save_json\([^\n]*(request|yeu_cau)|open\([^\n]*(request|yeu_cau)[^\n]*[\"']w|(request|yeu_cau)[^\n]*\.write_text", re.I)  # code ghi ra tệp yêu cầu cho post_requests
KNOWN_KEYS = {"type", "label", "mark", "x", "y", "to_x", "to_y", "text", "keys", "key", "dy", "seconds"}
CALC_MODULES = {"math", "datetime", "decimal", "itertools", "collections", "json", "re", "fractions", "statistics", "calendar"}


def tidy_actions(actions: list, region: list | None) -> tuple[list, list | None]:
    """Sửa các lệch khuôn hay gặp thay vì báo lỗi mất một lượt: region nằm trong thao tác, thiếu type, triple_click; gõ kèm tên ô thì tách thành bấm ô rồi gõ."""
    out: list = []
    for a in actions:
        if not isinstance(a, dict): out.append(a); continue
        a = {k: v for k, v in a.items() if v is not None}
        inner = a.pop("region", None); region = region or inner
        if inner and not (a.keys() & KNOWN_KEYS - {"type"} or a.get("type") in ("click", "double_click", "drag", "type", "key", "scroll")): continue  # chỉ là yêu cầu phóng to
        if "key" in a: a.setdefault("keys", a.pop("key"))
        if "type" not in a and a.keys() & KNOWN_KEYS: a["type"] = next((kind for name, kind in (("keys", "key"), ("text", "type"), ("seconds", "wait"), ("dy", "scroll")) if name in a), "click")
        if a.get("type") == "triple_click": out.append(a | {"type": "double_click"}); a["type"] = "click"
        if a.get("type") == "type" and (a.keys() & {"label", "mark"} or {"x", "y"} <= a.keys()): out.append({k: v for k, v in a.items() if k != "text"} | {"type": "click", "fill": True}); a = {"type": "type", "text": a.get("text", "")}
        out.append(a)
    return out, region


def write_target(item: dict) -> str:
    """Đối tượng mà một yêu cầu ghi vào: địa chỉ cộng người nhận, hoặc cộng các mã và tên ô có mã (GB[SP-1]). Số tiền, lý do, nội dung không tính."""
    data = item["json"] if isinstance(item.get("json"), dict) else item.get("data") or {}
    codes = {k: v for k, v in data.items() if isinstance(v, str) and CODE_VALUE.fullmatch(v.strip())}
    mails = sorted(v.strip().lower() for v in codes.values() if "@" in v)
    return json.dumps([item["url"], mails or sorted([*(f"{k}={v}" for k, v in codes.items()), *(k for k in data if "[" in k)])], ensure_ascii=False)


def calc_error(code: str) -> str:
    """Chỉ cho tính toán thuần: chặn import lạ, open, eval và thuộc tính nội bộ (đề GUI chỉ được làm qua màn hình)."""
    try: tree = ast.parse(code)
    except SyntaxError as err: return f"sai cú pháp: {err}"
    for node in ast.walk(tree):
        names = [a.name.split(".")[0] for a in node.names] if isinstance(node, ast.Import) else [(node.module or "").split(".")[0]] if isinstance(node, ast.ImportFrom) else []
        if bad := [n for n in names if n not in CALC_MODULES]: return f"không được import {bad}"
        if isinstance(node, ast.Name) and node.id in {"open", "exec", "eval", "compile", "__import__", "input", "globals", "getattr", "vars", "breakpoint"}: return f"không được dùng {node.id}"
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"): return f"không được dùng {node.attr}"
    return ""


def swallows_errors(code: str) -> bool:
    """Code có `except` chỉ để bỏ qua: bản ghi lỗi biến mất mà không ai biết."""
    def nothing(node: ast.stmt) -> bool: return isinstance(node, (ast.Pass, ast.Continue)) or isinstance(node, ast.Return) and (node.value is None or isinstance(node.value, ast.Constant) and node.value.value is None)
    return any(isinstance(n, ast.ExceptHandler) and all(map(nothing, n.body)) for n in ast.walk(ast.parse(code)))


def sent_text(item: dict) -> str: return json.dumps(item.get("json", item.get("data")), ensure_ascii=False)


# ---------------------------------------------------------------- bộ chạy

class Tools:
    """Trạng thái công cụ của một đề: môi trường, sổ ghi web, tài liệu đã ghim, các tệp đã mở."""

    def __init__(self, env, mode: str, contract: checks.Contract, instruction: str, gateway: Gateway, seconds_left, logs_dir: Path, review: str = "off"):
        self.env, self.mode, self.contract, self.instruction, self.gateway, self.seconds_left, self.logs_dir, self.review = env, mode, contract, instruction, gateway, seconds_left, Path(logs_dir), review
        self.specs = {t["function"]["name"]: t for t in TOOLSETS[mode]}
        self.local = Path(tempfile.mkdtemp(prefix="hx_"))
        self.ledger: dict[str, dict] = {}  # khóa yêu cầu -> {status, step, ...}
        self.pinned: dict[str, str] = {}
        self.new_rules = False  # vừa ghim một quy chế mà chưa có phiếu nhắc cho nó
        self.seen_text, self.step, self.previews, self.reviewed, self.finish_rounds, self.asked_unread = "", 0, set(), False, 0, False
        self.before: dict[str, str] = {}
        self.asked_write = False
        self.pending: dict = {}  # bộ yêu cầu đã xem trước mà chưa gửi: tệp, số mục, dấu nội dung, bước
        self.look = False  # vừa đưa bản xem trước: lượt tới giao V Pro soát
        self.written = 0  # bước gần nhất đã ghi tệp kết quả
        self.not_found = 0  # số lần ứng dụng báo 404
        self.screen: documents.Image.Image | None = None  # ảnh chụp gần nhất: để đổi tọa độ và biết màn hình có đổi không
        self.view = ""  # ảnh gần nhất đã đưa cho model, có số hoặc đã phóng to
        self.marks: documents.Marks = {}  # các cụm chữ trên ảnh gần nhất
        self.pointer: list[tuple[int, int]] = []  # chỗ con trỏ chuột dừng ở lần bấm trước
        self.chosen: dict[str, tuple[int, int]] = {}  # chữ có ở nhiều chỗ -> chỗ model đã chọn bằng số
        self.screen_rules: list[str] = []  # quy chế chép từ ảnh màn hình
        self.copies: list[str] = []  # phần Đã xem: chữ của từng màn hình đã mở
        self.note = ""  # note của lần gọi hiện tại
        self.asked_reason = -9  # bước đã giữ lại một cú bấm Từ chối để hỏi mã lý do
        self.composing, self.saved = False, set()  # đã bắt đầu soạn thư chưa; các việc đã bấm Lưu, Gửi, Duyệt có tác dụng: "lưu", "thư"
        self.drafted = 0  # bước đã dựng tệp yêu cầu ghi web mà chưa gọi post_requests
        self.hollow: dict[str, str] = {}  # trang của bản ghi vừa tạo mà còn trống -> bảng và form cần điền
        self.tried: list[tuple[documents.Image.Image, list, str, bool]] = []  # màn hình, thao tác đã làm trên nó, kết quả lần đó, màn hình có đứng yên không
        self.app_files: list[tuple[int, str]] = []
        self.web_files: dict[str, str] = {}  # địa chỉ tệp trên web -> tên khi đã tải về
        self.gui_base = next((u for u in contract.urls if "gui" in urlsplit(u).netloc), contract.urls[0] if contract.urls else "") if mode == "gui_api" else ""
        self.gui_base = "{0.scheme}://{0.netloc}".format(urlsplit(self.gui_base)) if self.gui_base else ""

    # ---- khởi tạo trong container đề

    async def prepare(self) -> None:
        """Tạo thư mục tạm, tải helpers.py và openpyxl (máy của đề không có) vào container đề. tools.py và helper.py để `from tools import ...`, `from helper import ...` mà model hay viết cũng chạy."""
        await self.env.exec(f"mkdir -p {WORK} && echo 'from helpers import *' | tee {WORK}/tools.py > {WORK}/helper.py", timeout_sec=30)
        await self.env.upload_file(HERE / "helpers.py", f"{WORK}/helpers.py")
        if self.mode in ("file", "web"):
            for module in (openpyxl, et_xmlfile): await self.env.upload_dir(Path(str(module.__file__)).parent, f"{WORK}/{module.__name__}")
        if self.mode == "web":
            await self.env.exec(f"mkdir -p {GUARD}", timeout_sec=30)
            await self.env.upload_file(HERE / "guard.py", f"{GUARD}/sitecustomize.py")
            await self.env.exec(f"cp {GUARD}/sitecustomize.py {GUARD}/curl && chmod +x {GUARD}/curl", timeout_sec=30)

    async def survey(self) -> str:
        """Danh mục tệp trong /app, để model khỏi mất một lượt đi tìm."""
        res = await self.env.exec("find /app -type f -printf '%s\\t%p\\n' | sort -k2", timeout_sec=30)
        self.app_files = [(int(size), path) for size, _, path in (line.partition("\t") for line in (res.stdout or "").splitlines()) if size.isdigit() and not PurePosixPath(path).name.startswith((".session", ".gui_token", ".gitkeep"))]
        if self.mode == "gui_api" or not self.app_files: return ""
        folders: dict[str, list] = {}
        for size, path in self.app_files: folders.setdefault(str(PurePosixPath(path).parent), []).append((PurePosixPath(path).name, size))
        return "\n".join(f"{folder}/ ({len(items)} tệp): " + ", ".join(f"{n} ({s:,}B)" for n, s in items[:30]) + (f", … còn {len(items) - 30} tệp" if len(items) > 30 else "") for folder, items in folders.items())

    async def preread(self) -> list[str]:
        """Đọc sẵn các tài liệu ngắn có lớp chữ trong /app/files và ghim nguyên văn. Trả danh sách tài liệu còn phải đọc."""
        if not any(p.startswith("/app/files/") for _, p in self.app_files) or sum(size for size, p in self.app_files if p.startswith("/app/files/")) > 60_000_000: return []
        await self.env.download_dir("/app/files", self.local / "files")
        waiting: dict[str, int] = {}
        for _, path in sorted(self.app_files, key=lambda item: item[1] not in self.contract.mentioned):  # tệp đề nêu tên được ghim trước
            kind = PurePosixPath(path).suffix.lower()
            if not path.startswith("/app/files/") or kind not in DOC_TYPES | {".txt", ".md", ".csv"}: continue
            if self.mode == "gui_x" and path not in self.contract.mentioned: continue
            try: pages = await self.load(path)
            except Exception as err: log.warning("không đọc sẵn được %s: %s", path, err); continue
            text = "\n".join(p.text for p in pages)
            if kind == ".csv" and text.count("\n") > 30: text = "\n".join(text.splitlines()[:6]) + f"\n… còn {text.count(chr(10)) - 5} dòng, đọc bằng code"
            if kind in (".xlsx", ".xlsm") and estimate_tokens([{"content": text}]) > config.PIN_DOCUMENT: text = documents.xlsx_text(self.local / path.removeprefix("/app/"), 6)  # bảng nhiều sheet: ít dòng mẫu hơn nhưng vẫn đủ tên cột và các giá trị ghi chú
            scan = any(p.image is not None for p in pages)
            if (scan or not self.pin(path, text)) and kind not in (".csv", ".xlsx", ".xlsm"): waiting[path] = len(pages)
        if not waiting: return []
        names = ", ".join(f"{p} ({n} trang)" for p, n in waiting.items()) if len(waiting) <= 10 else "mọi tệp trong /app/files chưa có nội dung ở trên"
        return [f"{len(waiting)} tệp, {sum(waiting.values())} trang, là bản scan, ảnh hoặc tài liệu dài: {names}", "Đọc hết bằng read_document, gộp một hai lần gọi với mẫu *."]

    def pin(self, path: str, text: str) -> bool:
        if self.pinned.get(path) == text: return True
        size = estimate_tokens([{"content": text}])
        room = config.PIN_TOTAL - sum(estimate_tokens([{"content": t}]) for t in self.pinned.values())
        if not text.strip() or size > config.PIN_DOCUMENT or size > room: return False
        self.pinned[path] = text
        self.new_rules |= is_rules(text)
        self.seen_text += f" {path}"
        return True

    async def load(self, path: str, only: set[int] | None = None, as_image: bool = False, dpi: int = config.RENDER_DPI) -> list[documents.Page]:
        local = self.local / path.removeprefix("/app/") if path.startswith("/app/files/") else self.local / (hashlib.md5(path.encode()).hexdigest()[:10] + PurePosixPath(path).suffix.lower())
        if not local.exists(): local.parent.mkdir(parents=True, exist_ok=True); await self.env.download_file(path, local)
        return await asyncio.to_thread(documents.load_pages, local, PurePosixPath(path).name, only, as_image, dpi)

    # ---- điều phối

    async def call(self, name: str, args: dict | None, raw: str = "") -> Result:
        """Kiểm tham số rồi chạy công cụ. Lỗi của harness hay của môi trường đều thành kết quả, không làm sập vòng lặp."""
        self.step += 1
        if name not in self.specs: return Result("error", f"không có công cụ {name}", next=f"dùng một trong {list(self.specs)}")
        if args is None: return Result("error", "tham số không phải JSON hợp lệ", raw[:300], next="gọi lại với JSON đúng; code dài thì chia nhỏ")
        if problem := validate(args, self.specs[name]): return Result("error", problem, next=f"mẫu tham số: {json.dumps(self.specs[name]['function']['parameters']['properties'], ensure_ascii=False)[:600]}")
        if name != "finish": self.seen_text += " " + json.dumps(args, ensure_ascii=False)
        self.note, args = str(args.get("note") or ""), {k: v for k, v in args.items() if k != "note"}
        try: return await getattr(self, name)(**args)
        except (asyncio.CancelledError, documents.GatewayDown): raise
        except Exception as err:
            log.exception("công cụ %s lỗi", name)
            return Result("error", f"{type(err).__name__}: {err}"[:500], next="thử cách khác, đừng gọi lại y nguyên")

    async def execute(self, code: str, suffix: str, command: str, limit: int = config.RESULT_CHARS) -> tuple[int, str, str]:
        """Lưu code vào tệp, chạy có giới hạn giờ, trả (mã thoát, kết quả đã rút gọn, tệp kết quả)."""
        script, out = f"{WORK}/step_{self.step}.{suffix}", f"{WORK}/step_{self.step}.out"
        seconds = int(max(5, min(config.CODE_TIMEOUT, self.seconds_left() - config.STOP_SECONDS)))
        packed = base64.b64encode(code.encode()).decode()
        run = f"mkdir -p {WORK} && cd {WORK} && echo {packed} | base64 -d > {script} && timeout -k 3 {seconds} {command} {script} > {out} 2>&1; echo $? $(wc -c < {out})"
        res = await self.env.exec(run, timeout_sec=seconds + 15)
        rc, size = (res.stdout or "1 0").split()[-2:]
        half = limit * 3  # byte, chữ tiếng Việt tốn tới 3 byte
        shown = (await self.env.exec(f"cat {out}" if int(size) <= 2 * half else f"head -c {half} {out}; echo; echo '…'; tail -c {half} {out}", timeout_sec=30)).stdout or ""
        return int(rc), clip(shown, limit), out

    async def helper(self, function: str, seconds: int = 60, **payload) -> Any:
        """Gọi một hàm của helpers.py trong container đề, trả JSON ở dòng in cuối. Không có JSON thì báo ValueError."""
        local, target = self.local / "payload.json", f"{WORK}/.payload_{self.step}.json"
        local.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        await self.env.upload_file(local, target)
        out = ((await self.env.exec(f"cd {WORK} && timeout {seconds} python3 helpers.py {function} {target}", timeout_sec=seconds + 15)).stdout or "").strip()
        try: return json.loads(out.splitlines()[-1])
        except (ValueError, IndexError): raise ValueError(out[-400:] or "không có phản hồi") from None

    # ---- công cụ tệp và web

    async def run_code(self, code: str, language: str = "python") -> Result:
        if INSTALLS.search(code): return Result("error", "không cài thêm gói được", next="dùng thư viện chuẩn, openpyxl, hoặc lệnh có sẵn: pdftotext, libreoffice, jq")
        python, rewrite = language != "bash", f"viết đủ code, hoặc chạy lại tệp đã lưu bằng bash: python3 {WORK}/step_N.py"
        script = f"{WORK}/step_{self.step}.{'py' if python else 'sh'}"
        if CUT in code: return Result("error", "chưa chạy: đây là code đã cắt bớt trong lịch sử", next=rewrite)
        try:
            if python and not ast.parse(code).body: return Result("error", "chưa chạy: code không có lệnh nào", next=rewrite)
        except SyntaxError as err: return Result("error", f"sai cú pháp dòng {err.lineno}: {err.msg}", (err.text or "").strip(), next="sửa rồi chạy lại")
        guard = f"env PYTHONPATH={GUARD} PATH={GUARD}:$PATH " if self.mode == "web" else ""
        rc, out, path = await self.execute(("from helpers import *; import csv, collections, datetime, math\n" if python and "from __future__" not in code else "") + code, "py" if python else "sh", guard + ("python3" if python else "bash"))
        self.seen_text += " " + out
        if rc in (124, 137): return Result("error", "quá giờ, đã dừng", out, [path], "chia nhỏ việc, hoặc dùng collect_table thay vì mở từng trang", script=script)
        if rc: return Result("error", f"code lỗi (mã {rc})", out, [path], "đọc dòng lỗi cuối, sửa đúng chỗ đó", script=script)
        if self.mode == "web" and len(HTML_TAG.findall(out)) >= 5 and (page := await self.read_html(path)): return Result("ok", "đã chạy; code in HTML thô nên harness tách sẵn thành chữ, bảng, form dưới đây", clip(page), [path], "dùng ngay phần đã tách. Trang khác thì gọi fetch_page hoặc collect_table, không viết regex trên HTML", script=script)
        if checks.OUTPUT in code: self.written = self.step
        if self.mode == "web" and DRAFT.search(code): self.drafted = self.step
        if self.mode == "web": self.not_found += len(re.findall(r"\b404\b", out))
        hints = [prompts.SILENT] * (python and swallows_errors(code)) + [prompts.NOT_FOUND] * (self.not_found >= 3 and "404" in out)
        return Result("ok", "đã chạy" if out else "đã chạy, không in gì", out, [path] if "ký tự ở giữa" in out else [], "; ".join(hints), script=script)

    async def read_html(self, path: str) -> str:
        """Tách HTML thô mà code vừa in ra; hỏng hoặc gần như không có gì thì trả rỗng để giữ nguyên bản thô."""
        try: page = (await self.helper("parse_html", path=path, base=self.contract.urls[0] if self.contract.urls else ""))["text"]
        except (RuntimeError, ValueError, KeyError) as err: log.warning("không tách được HTML: %s", err); return ""
        return page if len(page) > 200 else ""

    async def expand(self, path: str) -> list[str]:
        """Đường dẫn, mẫu *, thư mục hoặc địa chỉ web -> danh sách tệp trong container đề."""
        found = []
        for item in (p.strip() for p in re.split(r"[,\n]", path) if p.strip()):
            if item.startswith("http"):
                if urlsplit(item).netloc not in self.contract.hosts: raise ValueError(f"địa chỉ ngoài ứng dụng của đề: {item}")
                got = await self.helper("fetch_file", url=item)
                if "file" not in got: raise ValueError(f"{item} không phải tệp (HTTP {got['status']}); trang web thì dùng fetch_page trong run_code")
                found.append(got["file"])
                continue
            item = item if item.startswith("/") else f"/app/files/{item}"
            pattern = shlex.quote(item).replace("*", "'*'").replace("?", "'?'") if re.search(r"[*?]", item) else shlex.quote(item)
            res = await self.env.exec(f"shopt -s globstar nullglob 2>/dev/null; for p in {pattern}; do find \"$p\" -type f; done | sort", timeout_sec=30)
            found += [p for p in (res.stdout or "").splitlines() if p.startswith("/")]
        return list(dict.fromkeys(found))

    async def read_document(self, path: str, pages: str = "", region: list | None = None, as_image: bool = False) -> Result:
        files = await self.expand(path)
        if self.mode == "gui_x": files = [f for f in files if f in self.contract.mentioned]  # đề GUI: chỉ tệp đề nêu tên
        if not files: return Result("error", f"không thấy tệp {path}", next={"web": "xem lại danh mục tệp ở đầu; tài liệu nằm trên ứng dụng web thì lấy địa chỉ ở links của fetch_page rồi truyền vào path", "gui_x": "chỉ đọc được tệp đề nêu tên"}.get(self.mode, "xem lại danh mục tệp ở đầu"))
        only = {n for a, b in re.findall(r"(\d+)(?:\s*-\s*(\d+))?", pages or "") for n in range(int(a), int(b or a) + 1)} or None
        dpi = config.ZOOM_DPI if region or (as_image and only) else config.RENDER_DPI
        loaded, failed = [], []
        for name in files:
            try: loaded += [(name, p) for p in await self.load(name, only, as_image or bool(region), dpi)]
            except Exception as err: failed.append(f"{name}: {type(err).__name__} {err}"[:160])
        self.seen_text += " " + " ".join(files)
        everything = [p for _, p in loaded]
        if region and everything:
            if len(region) != 4: return Result("error", "region cần 4 số [trái, trên, phải, dưới]", next="ví dụ [0, 0.5, 1, 1] là nửa dưới")
            for p in everything:
                if p.image is not None: p.image = documents.crop(p.image, region)
        scans, warnings = [p for p in everything if p.image is not None and not p.blank], [f"không mở được {f}" for f in failed]
        direct = as_image or bool(region) or len(scans) <= config.DIRECT_PAGES
        sizes = await asyncio.to_thread(documents.total_image_tokens, scans)
        if direct and sizes > config.DIRECT_IMAGE_TOKENS * (2 if as_image or region else 1): direct = False; warnings += ["ảnh quá lớn để xem trực tiếp, đã chuyển sang bản chép"] * bool(as_image or region)
        images, how = [], "lớp chữ"
        if scans and direct:
            images, how = [await asyncio.to_thread(documents.data_url, p.image) for p in scans], "ảnh kèm theo"
            if not only and not region: await self.copy_rules(loaded)
        elif scans: how = "bản chép từ ảnh"; warnings += await documents.read_scans(self.gateway, [p for p in scans if not p.text], min(config.READ_SECONDS, self.seconds_left() - config.WARN_SECONDS / 2))
        parts, last = [], ""
        for name, p in loaded:
            head = f"## {name}" if name != last else ""
            last, shown = name, p.text or ("(trang trắng)" if p.blank else "(xem ảnh)" if direct else "(chưa đọc được)")
            parts.append((head + "\n" if head else "") + (f"-- trang {p.number}/{p.total}\n" if p.total > 1 else "") + shown + ("\n(trang có hình, dấu hoặc chữ ký: xem ảnh)" if p.drawn and direct else ""))
        for name in files if not only and not region else []:
            own = [p for n, p in loaded if n == name]
            if not direct or all(p.image is None or p.blank or (p.text and RULE_FILE.search(name)) for p in own): self.pin(name, "\n".join(p.text for p in own))
        body, saved, keep = "\n".join(parts), [], any(name not in self.pinned for name in files)
        if len(body) > (config.OLD_RESULT if keep else config.DOCUMENT_CHARS) or (scans and not direct):
            target, local = f"{WORK}/doc_{self.step}.md", self.local / f"doc_{self.step}.md"
            local.write_text(body, encoding="utf-8")
            await self.env.upload_file(local, target)
            saved.append(target)
        labels = "; ".join(f"ảnh {i}: {p.label}" for i, p in enumerate(scans, 1)) if direct and scans else ""
        copied = asyncio.create_task(asyncio.to_thread(lambda: "\n".join(f"-- {p.label}\n" + "\n".join(documents.text_lines(p.picture, 1)) for p in scans if p.image is not None))) if images else None
        hint = "ảnh sẽ bị bỏ sau lượt này: ghi vào note mọi số, mã, dấu ✓/✗, chỗ gạch ngang đọc được" if images else "phần còn lại đọc tiếp bằng run_code từ tệp trên" if len(body) > config.DOCUMENT_CHARS else ""
        return Result("warning" if warnings else "ok", f"đọc {len(files)} tệp, {len(everything)} trang, cách đọc: {how}", "\n".join(filter(None, [clip(body, config.DOCUMENT_CHARS), labels, *(f"! {w}" for w in warnings[:12])])), saved, hint or ("kiểm các chỗ được cảnh báo" if warnings else ""), images, keep=keep, copied=copied)

    async def copy_rules(self, loaded: list[tuple[str, documents.Page]]) -> None:
        """Quy chế là bản scan ngắn: model chính vẫn xem ảnh, đồng thời chép thành chữ để ghim lâu dài và lập phiếu nhắc."""
        pages = [p for name, p in loaded if RULE_FILE.search(name) and name not in self.pinned and p.image is not None and not p.blank and not p.text]
        try: await documents.read_scans(self.gateway, pages, min(config.READ_SECONDS, self.seconds_left() - config.WARN_SECONDS / 2))
        except documents.GatewayDown as err: log.warning("không chép được quy chế scan: %s", err)

    async def post_requests(self, requests_file: str, expected_count: int, seen: str = "") -> Result:
        """Xem trước ở lần đầu, gửi ở lần sau. `seen`: harness tự gửi lúc hết giờ, chỉ khi nội dung đúng như bản model đã xem trước."""
        path, self.drafted = requests_file if requests_file.startswith("/") else f"{WORK}/{requests_file}", 0
        res = await self.env.exec(f"cat {shlex.quote(path)}", timeout_sec=30)
        fix = "sửa tệp bằng run_code rồi gọi lại"
        try: items = json.loads(res.stdout or "")
        except ValueError: return Result("error", f"{path} không phải JSON", (res.stdout or "")[:200], next=fix)
        if not isinstance(items, list) or not items: return Result("error", "tệp phải là danh sách không rỗng", next=fix)
        keys: list[str] = []
        for i, item in enumerate(items):
            if not isinstance(item, dict) or not item.get("url") or not (isinstance(item.get("data"), dict) or "json" in item or item.get("data") is None): return Result("error", f"mục {i} sai khuôn: {str(item)[:200]}", next='mỗi mục là {"url": ..., "data": {...}} hoặc {"url": ..., "json": {...}}')
            item["url"] = urljoin(self.contract.urls[0] if self.contract.urls else "", item["url"])
            if urlsplit(item["url"]).netloc not in self.contract.hosts: return Result("error", f"mục {i}: máy chủ ngoài đề {item['url']}", next=fix)
            if item.get("data") is None and "json" not in item: item["data"] = {}
            keys.append(json.dumps([item.get("method", "POST"), item["url"], item.get("data"), item.get("json")], ensure_ascii=False, sort_keys=True))
        if len(items) != expected_count: return Result("error", f"tệp có {len(items)} yêu cầu, bạn khai {expected_count}; chưa gửi gì", next="tìm nguyên nhân lệch: lọc sai, trùng, hay thiếu trang")
        if len(items) > config.MAX_POSTS: return Result("error", f"quá {config.MAX_POSTS} yêu cầu một lần", next="soát lại phạm vi việc")
        if repeated := [i for i, k in enumerate(keys) if k in keys[:i]]: return Result("error", f"các mục {repeated[:10]} trùng y hệt mục trước; chưa gửi gì", next=fix)
        unknown = [i for i, k in enumerate(keys) if self.ledger.get(k, {}).get("state") == "unknown" and self.ledger[k]["step"] >= self.step - 1]
        if unknown: return Result("error", f"các mục {unknown[:10]} đã gửi nhưng không rõ kết quả", next="mở lại trang bằng fetch_page xem đã ghi chưa, rồi mới quyết định gửi lại")
        todo = [(k, item) for k, item in zip(keys, items) if self.ledger.get(k, {}).get("state") != "ok"]
        skipped = len(items) - len(todo)
        if not todo: return Result("ok", f"cả {skipped} yêu cầu này đã gửi thành công trước đó, không gửi lại")
        digest = hashlib.md5("".join(keys).encode()).hexdigest()
        if seen and digest != seen: return Result("warning", "tệp đã đổi sau lần xem trước, harness không tự gửi")
        if digest not in self.previews:
            written = {e["target"]: e for e in self.ledger.values() if e["state"] == "ok"}
            again = [f"! mục {i}: đối tượng này ĐÃ được ghi ở bước {old['step']} với nội dung khác: {old['sent'][:300]} -> {old['message'][:120]}" for i, (_, item) in enumerate(todo, 1) if (old := written.get(write_target(item)))]
            unread = [] if self.asked_unread else await self.unread()
            if len(self.previews) < (1 if self.hollow and self.seconds_left() < config.WARN_SECONDS else 2) or again or unread:  # sắp hết giờ mà bản ghi còn trống: gửi luôn các dòng của nó
                self.previews.add(digest); self.asked_unread |= bool(unread); self.look = True
                self.pending = {} if again else {"file": path, "count": len(items), "seen": digest, "step": self.step}  # ghi lần hai cho cùng đối tượng thì chỉ model được quyết
                lines = [f"{i}. {item['url']} {sent_text(item)[:260]}" for i, (_, item) in enumerate(todo[:40], 1)]
                warned = [f"! {len(unread)} tệp chưa mở lần nào: {', '.join(unread[:12])}"] * bool(unread) + again[:10]
                return Result("warning", f"XEM TRƯỚC {len(todo)} yêu cầu, CHƯA gửi (ghi rồi không hoàn tác được)", "\n".join([clip("\n".join(lines), 6_000), *warned]), next=(prompts.OPEN_FILES if unread else "") + (prompts.SECOND_WRITE if again else "") + prompts.BEFORE_SEND)
        self.pending = {}
        for k, item in todo: self.ledger.setdefault(k, {"state": "unsent", "step": self.step, "url": item["url"], "status": None, "message": "", "target": write_target(item), "sent": sent_text(item)})
        try: done = await self.helper("send_requests", int(max(10, min(config.CODE_TIMEOUT, self.seconds_left() - 10))), items=[item for _, item in todo])
        except (RuntimeError, ValueError) as err:  # RuntimeError là quá giờ của môi trường
            for k, _ in todo: self.ledger[k] |= {"state": "unknown", "step": self.step}
            return Result("error", f"không rõ đã gửi tới đâu ({type(err).__name__})", next="mở lại trang bằng fetch_page để biết mục nào đã ghi, chỉ gửi phần còn thiếu")
        for entry in done:
            entry["ok"] = 200 <= entry["status"] < 400 and not entry["pending"]
            self.ledger[todo[entry["index"]][0]] |= {"state": "ok" if entry["ok"] else "failed" if entry["pending"] or 400 <= entry["status"] < 500 else "unknown", "status": entry["status"], "message": entry["message"], "step": self.step}
            key, page = todo[entry["index"]][0], entry["url"]
            created = (re.findall(r"[\w-]*\d[\w-]*", page) or [key])[-1] not in key  # trang trả về mang một mã không có trong yêu cầu: bản ghi vừa được tạo
            if entry["ok"] and (left := entry.get("hollow")) and created: self.hollow[page] = left
            elif not entry.get("hollow"): self.hollow.pop(page, None)
        good = sum(e["ok"] for e in done)
        body = "\n".join(f"{e['index'] + 1}. HTTP {e['status']} {e['message'][:160]}" for e in (done if len(done) <= 25 else done[:12] + done[-12:]))
        note = f", bỏ qua {skipped} yêu cầu đã gửi trước đó" if skipped else ""
        if self.hollow: body += "".join(f"\n! {url} còn trống: {what}" for url, what in list(self.hollow.items())[:5])
        if good == len(todo): return Result("ok", f"đã gửi đủ {good} yêu cầu{note}", body, next=prompts.HOLLOW if self.hollow else "đọc lại ứng dụng để xác nhận đúng trạng thái; trang trả về báo lỗi thì xử lý")
        return Result("error", f"gửi được {good}/{len(todo)} yêu cầu{note}, dừng ở mục {len(done)}", body, next=("phần mềm mới hỏi xác nhận, CHƯA ghi: mở form xác nhận, thêm ô xác nhận vào data rồi gửi lại" if done[-1]["pending"] else "đọc thông báo lỗi, sửa tệp rồi gọi lại") + "; mục đã thành công sẽ tự được bỏ qua")

    async def send_pending(self) -> Result | None:
        """Hết giờ mà bộ yêu cầu model đã soạn và xem trước vẫn chưa gửi: gửi đúng bộ đó, vì không ghi gì thì chắc chắn hỏng."""
        if not self.pending: return None
        waiting, self.pending = self.pending, {}
        return await self.post_requests(waiting["file"], waiting["count"], waiting["seen"])

    # ---- công cụ màn hình

    def hit(self, x: float, y: float) -> str:
        """Số của nút, ô nhập hoặc chữ nằm ngay tại một điểm ảnh; chỗ trống thì trả rỗng."""
        return next((n for n, m in self.marks.items() if m.box and documents.inside((x, y), m.box, 3)), "") or next((n for n, m in self.marks.items() if abs(x - m.x) <= m.wide / 2 + 4 and abs(y - m.y) <= 10), "")

    def into(self, action: dict, spot: str) -> tuple[dict, str]:
        """Bấm vào giữa một nút hoặc ô nhập."""
        assert self.screen
        (x, y), name = documents.middle(self.marks[spot].box or (0, 0, 0, 0)), self.name_of(spot)
        return action | {"x": x * 1000 / self.screen.width, "y": y * 1000 / self.screen.height}, name

    def name_of(self, spot: str) -> str:
        mark = self.marks[spot]
        if not mark.text: return f"ô {mark.names[0]!r}" if mark.names else "ô trống không có nhãn"
        return f"nút hoặc ô {mark.text!r}" + (f" (nhãn {mark.names[0]!r})" if mark.names and not BUTTON.match(mark.text) else "") if mark.box else f"chữ {mark.text!r}"

    def place(self, action: dict) -> tuple[dict, str]:
        """Tọa độ trần. Model lẫn giữa phần nghìn và điểm ảnh: chỉ khi điểm tính theo phần nghìn rơi vào chỗ trống mà hiểu là điểm ảnh lại trúng nút hay ô nhập, hoặc số vượt 1000, thì mới lấy điểm ảnh."""
        assert self.screen
        (width, height), x, y = self.screen.size, float(action["x"]), float(action["y"])
        spot, raw = self.hit(x * width / 1000, y * height / 1000) if max(x, y) <= 1000 else "", self.hit(x, y) if x < width and y < height else ""
        pixel = 0 <= min(x, y) and x < width and y < height and (max(x, y) > 1000 or not spot and bool(raw and self.marks[raw].box))
        if pixel: action, spot = action | {"x": x * 1000 / width, "y": y * 1000 / height}, raw
        return action, (self.name_of(spot) if spot else "chỗ không có chữ hay ô nào") + (" (hiểu x, y là điểm ảnh)" if pixel else "")

    def field(self, label: str, action: dict, row: int | None = None) -> str:
        """Nút hoặc ô nhập ứng với một nhãn. Có x thì ô cùng hàng chứa x (phần nghìn hoặc điểm ảnh) được ưu tiên; không rõ là ô nào thì trả rỗng."""
        assert self.screen
        want = documents.plain(label)
        scores = {n: max(max(documents.likeness(label, name), 2 * (len(want) >= 6 and want in documents.plain(name))) for name in m.names) for n, m in self.marks.items() if m.box and m.names and not BUTTON.match(m.text)}
        named = [n for n, score in scores.items() if score >= 2 and score == max(scores.values())]
        rows = [self.marks[n].y for n in named] if row is None else [row]
        beside = [n for n, m in self.marks.items() if m.box and any(m.box[1] - 4 <= y <= m.box[3] + 4 for y in rows) and any(m.box[0] - 4 <= x <= m.box[2] + 4 for x in (action["x"] * self.screen.width / 1000, action["x"]))] if "x" in action else []
        return beside[0] if len(beside) == 1 else named[0] if len(named) == 1 else ""

    def choose(self, label: str, spots: list[str]) -> list[str]:
        """Một chữ có ở nhiều chỗ: lấy cái là nút hoặc ô nhập, không thì chỗ lần trước model đã chọn. Các dòng của cùng một cột là các bản ghi khác nhau nên luôn hỏi lại."""
        framed, lefts = [n for n in spots if self.marks[n].box], sorted(self.marks[n].x - self.marks[n].wide / 2 for n in spots)
        if len(framed) == 1: return framed
        if any(b - a <= 8 for a, b in zip(lefts, lefts[1:])): return spots
        x, y = self.chosen.get(documents.plain(label), (-99, -99))
        return [n for n in spots if abs(self.marks[n].x - x) <= 12 and abs(self.marks[n].y - y) <= 12] or spots

    def aim(self, action: dict, typing: bool = False) -> tuple[dict, str] | Result:
        """Đổi chữ, số hoặc tọa độ model nêu ra chỗ bấm (phần nghìn), kèm tên chỗ sẽ bấm. `typing`: ngay sau đó là gõ chữ nên đích là ô nhập. Số và chữ lệch nhau thì tin chữ, miễn là cả màn hình chỉ có một chỗ đủ chắc; không thì báo lại, chưa bấm."""
        a, mark, label = dict(action), str(action.get("mark") or ""), str(action.get("label") or "")
        if "x" not in NEED[a["type"]]: return Result("error", f"{a['type']} không nhận mark hay label; chưa làm thao tác nào", next="click vào ô trước, rồi mới key") if mark else (a, "")
        if not documents.plain(label): label = ""  # biểu tượng như ×, +: không có chữ để đối chiếu
        if not (mark or label): return self.place(a) if "click" in a["type"] and self.screen and "x" in a and "y" in a else (a, "")
        assert self.screen
        beside, field, right, sure = bool(a.get("x")) and "y" not in a, bool(FIELD.search(label)), [], []  # chỉ kèm x là ô trống cùng hàng với nhãn
        if (typing or field or LIST_WORD.search(label)) and label and (spot := self.field(KIND_WORD.sub("", label), a)): return self.into(a, spot)
        box = self.marks[mark] if mark in self.marks and self.marks[mark].box and not beside else None
        if box and (typing or field or not box.text) and not BUTTON.match(box.text) and (not documents.find_marks(label, self.marks) or any(documents.likeness(label, word) for word in (*box.names, box.text))): return self.into(a, mark)
        for name in dict.fromkeys(filter(None, [label, KIND_WORD.sub("", label)])):
            if not sure and (found := documents.find_marks(name, self.marks)): label, right, sure = name, found, [n for n in found if documents.likeness(name, self.marks[n][-1]) >= 2]
        if len(sure) > 1 and mark not in sure and not beside: sure = self.choose(label, sure)
        if len(right) > 1 and mark in right: self.chosen[documents.plain(label)] = self.marks[mark][:2]
        shown = documents.plain(self.marks[mark][-1]) if mark in self.marks else ""
        empty = field and mark in self.marks and len(shown) < 3  # khung ô trống OCR chỉ đọc ra vài ký tự rác: tin số
        if field and right and not beside and not empty: return Result("error", f"{label!r} là nhãn, bấm vào nhãn thì con trỏ không vào ô; chưa làm thao tác nào", "\n".join(self.where(n) for n in right[:4]), next="gọi lại với label này kèm x của ô nếu ô cùng hàng, hoặc x, y của ô")
        if mark in self.marks and (empty or not label or mark in right or shown.startswith(documents.plain(label)) or beside and len(sure) != 1): spot = mark
        elif len(sure) == 1: spot = sure[0]
        elif not mark and "x" in a and "y" in a: return self.place(a)
        elif right: return Result("error", f"chữ {label!r} chưa rõ là chỗ nào; chưa làm thao tác nào", "\n".join(self.where(n) for n in right[:8]), next="chọn một chỗ ở trên bằng mark, hoặc bằng x, y")
        else: return Result("error", f"màn hình không có chữ {label!r}; chưa làm thao tác nào" if label else f"ảnh gần nhất không có số {mark}; chưa làm thao tác nào", next="nhìn lại ảnh mới nhất, chép đúng chữ, hoặc bấm bằng x, y")
        (x, y), (*_, text), wide, (width, height) = documents.center_of("" if spot == mark and spot not in right else label, self.marks[spot]), self.marks[spot], self.marks[spot].wide, self.screen.size
        if beside: return self.into(a, near) if (near := self.field(label, a, y)) else (a | {"y": y * 1000 / height}, f"ô cùng hàng với {text!r}")
        for scale_x, scale_y in ((width / 1000, height / 1000), (1, 1)) if spot != mark and "x" in a and "y" in a else ():  # model lẫn giữa phần nghìn và điểm ảnh
            if abs(a["y"] * scale_y - y) <= 18 and abs(a["x"] * scale_x - x) > wide / 2 + 30: return a | {"x": a["x"] * scale_x * 1000 / width, "y": y * 1000 / height}, f"ô cùng hàng với {text!r}"
        return a | {"x": x * 1000 / width, "y": y * 1000 / height}, self.name_of(spot)

    def where(self, spot: str) -> str:
        assert self.screen
        mark = self.marks[spot]
        return f"- {self.name_of(spot)}: " + (f"số {spot}, " if spot.isdigit() else "") + f"x {mark.x * 1000 // self.screen.width}, y {mark.y * 1000 // self.screen.height}"

    def copy_screen_rules(self, picture: documents.Image.Image, title: str) -> str:
        """Đang mở quy chế trên màn hình: chép các dòng chữ đọc chắc để giữ lại suốt đề, vì ảnh chỉ còn trong lịch sử hai lượt. Trả lời nhắn cho model."""
        if not RULE_TITLE.search(title) and not RULE_FILE.search(title): return ""
        lines, have = documents.text_lines(picture), self.screen_rules
        if not any(CLAUSE.search(line) for line in lines) and not have: return ""
        self.screen_rules = documents.merge_lines(have, lines)[:config.SCREEN_RULE_LINES]
        if len(lines) < 4: return "vùng đang hiện gần như không có chữ: đã cuộn quá phần có chữ, cuộn ngược 2 nấc hoặc sang việc khác"
        return f"đã chép {len(self.screen_rules)} dòng quy chế vào phần Quy chế ở đầu hội thoại, không cần mở lại; chỉ cuộn tiếp nếu phần dưới còn chữ"

    async def gui_action(self, actions: list, region: list | None = None) -> Result:
        """Kiểm khuôn từng thao tác, đổi chữ, số hoặc tọa độ phần nghìn ra điểm ảnh, chạy lần lượt, trả ảnh màn hình đã đánh số hoặc một vùng đã phóng to."""
        blind = self.screen is None and bool(actions)  # chưa có ảnh nào thì chưa biết bấm vào đâu: chụp trước, không làm mất lượt
        actions, region = tidy_actions([] if blind else actions, region)
        if region and not (len(region) == 4 and 0 <= region[0] < region[2] <= 1000 and 0 <= region[1] < region[3] <= 1000): return Result("error", f"region sai: {region}; chưa làm thao tác nào", next="4 số từ 0 đến 1000 [trái, trên, phải, dưới], ví dụ [500, 0, 1000, 500] là góc trên phải")
        clean, words, before, need, typed, picked, moved, held = [], [], self.screen, NEED, [], False, False, False  # picked, moved: trong lần gọi này đã đụng tới ô lý do, đã bấm chỗ khác không phải để gõ chữ; held: dừng lại trước nút Từ chối; typed: chữ đã gõ kèm điểm bấm ngay trước đó, để đọc lại đúng ô đó
        width, height = before.size if before else (0, 0)
        for i, a in enumerate(actions):
            if not isinstance(a, dict) or a.get("type") not in need: return Result("error", f"thao tác {i + 1} sai loại: {str(a)[:120]}", next=f"type là một trong {list(need)}")
            fill, after = bool(a.pop("fill", False)), actions[i + 1] if i + 1 < len(actions) and isinstance(actions[i + 1], dict) else {}
            aimed = self.aim(a, fill or after.get("type") == "type" or [str(k).lower() for k in after.get("keys") or []] == ["ctrl", "a"])
            if isinstance(aimed, Result): aimed.summary = f"thao tác {i + 1}: {aimed.summary}"; return aimed
            a, word = aimed
            if fill and "x" not in actions[i] and not ((spot := self.hit(a["x"] * width / 1000, a["y"] * height / 1000)) and self.marks[spot].box): return Result("error", f"thao tác {i + 1}: không thấy ô nhập nào của {word}; chưa làm thao tác nào", next="gọi type kèm mark là số nền xanh cạnh ô, hoặc x, y của chính ô đó")
            if REJECT.match(word) and (held := self.check_reason(picked, moved)):
                if clean: break  # làm phần trước nút Từ chối (thường là chọn bản ghi) rồi trả ảnh để soi ô lý do
                return Result("warning", self.reason_shown(), next=prompts.CHECK_REASON, images=[self.view])
            if word: words.append(word)
            if a["type"] == "scroll": a = {"x": 500, "y": 500, **a, "dy": max(-config.SCROLL_STEPS, min(config.SCROLL_STEPS, int(a.get("dy", 4)) or 4))}
            if a["type"] == "key" and isinstance(a.get("keys"), str): a["keys"] = [k for k in re.split(r"[+\s]+", a["keys"]) if k]
            if a["type"] == "wait": a["seconds"] = max(0.1, min(10, float(a.get("seconds", 1))))
            if missing := [k for k in need[a["type"]] if k not in a]: return Result("error", f"thao tác {i + 1} ({a['type']}) thiếu {missing}", next="chưa làm thao tác nào; gọi lại cho đủ")
            points = {k: float(a[k]) for k in need[a["type"]] if k in ("x", "y", "to_x", "to_y")}
            if not all(0 <= v <= 1000 for v in points.values()): return Result("error", f"thao tác {i + 1} có tọa độ ngoài 0..1000: {points}; chưa làm thao tác nào", next="x, y là phần nghìn chiều rộng, chiều cao màn hình, không phải điểm ảnh")
            a |= {k: min((side := height if k.endswith("y") else width) - 1, round(v * side / 1000)) for k, v in points.items()}
            if a["type"] == "type" and len(a["text"]) > 2000: return Result("error", "chuỗi gõ quá 2.000 ký tự", next="chia thành nhiều thao tác type")
            if a["type"] != "type" or a["text"]: clean.append({k: a[k] for k in ("type", *need[a["type"]])})
            if a["type"] == "type": typed.append((a["text"], next(((c["x"], c["y"]) for c in reversed(clean) if "click" in c["type"]), None)))
            if "click" in a["type"]: typed = typed if fill or after.get("type") in ("type", "key") else []  # bấm nút thì màn hình có thể sang trang khác, không soi chữ đã gõ nữa
            if a["type"] == "key" and (a["keys"][-1:] in (["Return"], ["Enter"]) or a["keys"][0].lower() in ("ctrl", "alt") and a["keys"][-1].lower() != "a"): typed = []
            if fill and (spot := self.hit(a["x"], a["y"])) and self.marks[spot].box: clean.append({"type": "key", "keys": ["ctrl", "a"]})  # chỉ xóa chữ cũ khi chắc là ô nhập: ctrl+a ở chỗ khác bôi đen cả trang
            moved |= "click" in a["type"] and not fill and after.get("type") != "type"
            if "click" in a["type"]: picked |= bool(REASON_CODE.search(f"{word} {actions[i].get('label')}")) or bool((box := self.reason_box()) and box == self.marks.get(self.hit(a["x"], a["y"])))
        moves = [a for a in clean if a["type"] != "wait"]
        old = [(outcome, frozen) for shot, done, outcome, frozen in self.tried if done == moves and before and documents.same_screen(shot, before)] if moves else []
        if old and old[-1][1]: return Result("error", f"thao tác y hệt đã làm trên đúng màn hình này ở {old[-1][0]}; lần này CHƯA làm", next=prompts.SAME_ACTION, images=[self.view])
        try: report = await self.helper("gui", 100, actions=clean, base=self.gui_base)
        except (RuntimeError, ValueError) as err: return Result("error", "màn hình không phản hồi", str(err)[:400], next="chờ 2 giây rồi chụp lại bằng actions rỗng")
        local = self.local / "screen.png"
        await self.env.download_file(f"{WORK}/screen.png", local)
        self.screen = picture = documents.Image.open(local).convert("RGB")
        same, title = before is not None and documents.same_screen(before, picture), report.get("title", "")
        frozen, target = same and bool(moves), self.marks.get(self.hit(moves[-1]["x"], moves[-1]["y"])) if moves and "click" in moves[-1]["type"] else None
        spots = [(a["x"], a["y"]) for a in moves if "x" in a]
        idle = bool(moves) and before is not None and not same and "click" in moves[-1]["type"] and len(spots) == len(moves) and bool(self.pointer) and not (target and target.box and not target.text) and documents.only_pointer(before, picture, [*self.pointer, *spots])
        self.pointer = spots[-1:] or self.pointer
        if moves and before and not report["error"]: self.tried.append((before, moves, f"bước {self.step}, " + ("màn hình không đổi" if frozen else f"kết quả là cửa sổ {title!r}" if title else "màn hình có đổi"), frozen))
        (self.logs_dir / "screens").mkdir(exist_ok=True)
        (self.logs_dir / "screens" / f"{self.step:03d}.png").write_bytes(local.read_bytes())
        if region and not report["error"]:
            self.view, seen = documents.data_url(documents.crop(picture, region)), f"vùng {region} đã phóng to; tọa độ bấm vẫn tính theo toàn màn hình"
            if not same: self.marks = {f"~{n}": spot for n, spot in (await asyncio.to_thread(documents.number_labels, picture))[1].items()}  # model chưa thấy số nào của màn hình mới, nhưng vẫn bấm được theo chữ
        else:
            numbered, self.marks = await asyncio.to_thread(documents.number_labels, picture)
            self.view, seen = documents.png_url(numbered), "màn hình hiện tại"
            if self.marks: numbered.save(self.logs_dir / "screens" / f"{self.step:03d}_so.jpg", quality=80)
        hint = "" if same else await asyncio.to_thread(self.copy_screen_rules, picture, title) or self.copy_screen(title)
        if len(old) >= 2: hint = prompts.OPENED_AGAIN
        did = f"{report['done']} thao tác" + (f" (bấm {', '.join(words)})" if words else "")
        where = f"; cửa sổ: {title}" if title else ""
        blanks = "; ".join(f"số {n}: {self.name_of(n)}" for n, m in self.marks.items() if m.box and not m.text and m.names and n.isdigit())
        if report["error"]: return Result("error", f"làm được {report['done']}/{report['total']} thao tác{where}", report["error"], next="xem ảnh để biết đang ở đâu rồi làm tiếp", images=[self.view])
        if held: return Result("warning", f"đã làm {did}; {self.reason_shown()}{where}", next=prompts.CHECK_REASON, images=[self.view])
        if frozen: return Result("error", f"đã làm {did} nhưng màn hình KHÔNG đổi{where}", next="gọi một thao tác wait 1 giây để xem lại; vẫn không đổi thì bấm trượt hoặc đã cuộn hết: nhìn lại ảnh, bấm bằng mark, đổi điểm bấm hoặc dùng bàn phím, không lặp y nguyên", images=[self.view])
        lost = [text[:40] for text, point in typed if not self.typed_there(text, point, picture)]
        if lost: return Result("warning", f"đã làm {did} nhưng KHÔNG thấy chữ vừa gõ {lost} trên màn hình{where}", next=prompts.NOT_TYPED, images=[self.view])
        self.composing |= any("@" in text for text, _ in typed) or any(re.search(r"'\W*(trả lời|soạn)", w, re.I) for w in words)
        if not idle and (any(map(COMMIT.match, words)) or any(a["type"] == "key" and [k.lower() for k in a["keys"]] in (["ctrl", "s"], ["ctrl", "return"]) for a in moves)): self.saved |= {"lưu", "thư"} if self.composing else {"lưu"}
        if idle: return Result("warning", f"đã làm {did} nhưng ngoài con trỏ chuột thì màn hình không có gì đổi: cú bấm KHÔNG có tác dụng{where}", next=prompts.NO_EFFECT, images=[self.view])
        if blind: return Result("warning", f"trước lần này chưa có ảnh nào nên harness chỉ chụp màn hình, CHƯA làm thao tác nào{where}", next="nhìn ảnh rồi gọi thao tác", images=[self.view])
        return Result("ok", f"đã làm {did}, ảnh là {seen}{where}", f"ô nhập trống (số nền xanh): {blanks}" if blanks and not region else "", next=hint, images=[self.view])

    def typed_there(self, text: str, point: tuple[int, int] | None, picture: documents.Image.Image) -> bool:
        """Chữ vừa gõ có nằm trong đúng ô đã bấm không; không biết ô nào, hoặc máy không đọc được ô đó, thì tìm trên cả màn hình."""
        spot = self.hit(*point) if point else ""
        mark = self.marks.get(spot)
        if not mark or not mark.box: return documents.shows(text, self.marks)
        return documents.shows(text, {spot: mark}) if mark.text else not documents.is_blank(picture, mark.box) if len(documents.plain(text)) >= 4 else True

    def copy_screen(self, title: str) -> str:
        """Chép chữ của màn hình vừa mở vào phần Đã xem, vì ảnh chỉ còn trong lịch sử hai lượt. Lấy trọn khúc từ dòng mới đầu tiên tới dòng mới cuối cùng; gần như không có số liệu mới thì thôi. Trả lời nhắc cho model."""
        assert self.screen
        lines = documents.rows(self.marks, *((75, self.screen.height - 35) if "Chromium" in title else ()))  # bỏ thanh thẻ, thanh địa chỉ và thanh tác vụ
        have = {documents.plain(line) for copy in self.copies for line in copy.splitlines()}
        new = [i for i, line in enumerate(lines) if documents.plain(line) not in have]
        if sum(bool(re.search(r"\d", lines[i])) for i in new) < 2: return ""
        self.copies.append(f"## bước {self.step}{title and f', {title}'}\n" + "\n".join(lines[new[0]:new[-1] + 1]))
        while len(self.copies) > 1 and sum(map(len, self.copies)) > config.COPY_CHARS: self.copies.pop(0)
        return prompts.COPIED

    def reason_box(self) -> documents.Mark | None: return next((m for m in self.marks.values() if m.box and not BUTTON.match(m.text) and any(re.search("lydo|^mald$", documents.plain(name)) for name in m.names)), None)

    def reason_value(self) -> str | None:
        """Mã ô lý do đang hiện; None là màn hình không có ô lý do. Máy đọc chữ có khi gộp cả nhãn lẫn ô thành một cụm "Mã lý do khi từ chối: HET_PHEP"."""
        if box := self.reason_box(): return box.text
        return next((value for m in self.marks.values() if "lydo" in documents.plain(m.text) and re.fullmatch(r"\W*[A-Z]{2,}[A-Z_ ]+\W*", value := m.text.rpartition(":")[2])), None)

    def reason_shown(self) -> str: return f"CHƯA bấm Từ chối: ô lý do đang là {(self.reason_value() or '').strip() or '(trống)'!r}"

    def check_reason(self, picked: bool, moved: bool) -> bool:
        """Có nên dừng trước nút Từ chối không, vì từ chối rồi thì không sửa lại được. Cho qua khi note nêu đúng mã mà ô lý do đang hiện và chỉ mã đó; vừa bấm chỗ khác (thường là chọn bản ghi) trong cùng lần gọi thì ô có thể đã đổi nên phải xem lại, trừ khi chính model vừa chọn mã. Đã dừng mà bước kế tiếp vẫn bấm thì cho qua."""
        asked, self.asked_reason, value, named = self.step - self.asked_reason <= 1, -9, self.reason_value(), REASON_CODE.findall(self.note)
        if asked or picked or value is None: return False
        matches = bool(value) and (all(documents.likeness(code, value) >= 2 for code in named) if named else documents.plain(value) in documents.plain(self.note))
        if moved or not matches: self.asked_reason = self.step
        return moved or not matches

    async def calculate(self, code: str) -> Result:
        if problem := calc_error(code): return Result("error", problem, next="chỉ tính toán thuần, ghi dữ liệu trực tiếp trong code")
        rc, out, _ = await self.execute(code, "py", "python3 -I")
        return Result("error" if rc else "ok", f"code lỗi (mã {rc})" if rc else "đã tính", out, next="sửa rồi chạy lại" if rc else "")

    async def write_output(self, filename: str, content: str) -> Result:
        name = PurePosixPath(filename.removeprefix(checks.OUTPUT).lstrip("/"))
        if ".." in name.parts or not name.name: return Result("error", "tên tệp không hợp lệ", next="chỉ ghi trong /app/output")
        target = f"{checks.OUTPUT}/{name}"
        if len(name.parts) > 1 and target not in self.contract.files and not self.contract.folders: return Result("error", f"chưa ghi: đề không yêu cầu tệp {target}", next="ghi chú của bạn thì để trong note; tệp kết quả thì đặt thẳng trong /app/output")
        problems = checks.check_file(target, content.encode(), self.contract)
        if problems: return Result("error", "chưa ghi, nội dung sai khuôn", "\n".join(problems), next="sửa rồi ghi lại")
        local = self.local / "output.tmp"
        local.write_text(content, encoding="utf-8")
        await self.env.exec(f"mkdir -p {shlex.quote(str(PurePosixPath(target).parent))}", timeout_sec=20)
        await self.env.upload_file(local, target)
        return Result("ok", f"đã ghi {target}")

    # ---- kết thúc

    def ledger_text(self) -> str:
        """Sổ ghi web rút gọn, luôn có trong ngữ cảnh sau khi rút lịch sử."""
        if not self.ledger: return ""
        states = [e["state"] for e in self.ledger.values()]
        bad = [f"{e['url']} -> {e['state']} HTTP {e['status']} {e['message'][:100]}" for e in self.ledger.values() if e["state"] != "ok"]
        return f"{states.count('ok')} yêu cầu đã gửi thành công" + (f"; {len(bad)} mục chưa xong:\n" + "\n".join(bad[:10]) if bad else "")

    def has_written(self) -> bool: return any(e["state"] == "ok" for e in self.ledger.values())

    async def outputs_ok(self) -> bool:
        """Đã có kết quả dùng được chưa (dùng khi gateway hỏng để quyết định kết thúc hay để kit chạy lại)."""
        return not self.contract.no_output and not await checks.check_outputs(self.env, self.contract)

    async def finish(self, summary: str) -> Result:
        restored = await checks.restore(self.env, self.before, self.instruction) if self.before and (self.contract.files or self.contract.folders) else []
        errors = await checks.check_outputs(self.env, self.contract)
        if restored: log.info("đã khôi phục tệp đầu vào: %s", restored)
        errors += await self.lost_sheets() if self.finish_rounds == 0 else []
        if self.pending and self.seconds_left() <= config.WRITE_ONLY_SECONDS: await self.send_pending()
        elif self.pending and self.finish_rounds == 0: errors.append(prompts.unsent_note(self.pending))
        errors += [f"yêu cầu chưa thành công: {e['url']} HTTP {e['status']} {e['message'][:120]}" for e in self.ledger.values() if e["state"] in ("failed", "unknown")][:5] if self.finish_rounds == 0 else []
        errors += [f"bản ghi vừa tạo còn trống: {url}: {what}" for url, what in list(self.hollow.items())[:3]] if self.finish_rounds == 0 else []
        unread = [] if self.asked_unread else await self.unread()
        if unread: self.asked_unread = True; errors.append(f"các tệp này chưa thấy được đọc: {unread[:12]}; đọc rồi hãy kết thúc, đã đọc bằng code thì gọi finish lại")
        if self.mode == "web" and not self.asked_write and not self.has_written(): self.asked_write = True; errors.append(prompts.NOTHING_SENT)
        wanted = "" if not self.mode.startswith("gui") or self.asked_write else "thư" if MAIL_TASK.search(self.instruction) else "lưu" if self.contract.no_output else ""
        if wanted and wanted not in self.saved: self.asked_write = True; errors.append(prompts.NOT_SAVED)
        if errors and self.finish_rounds < config.MAX_CHECK_ROUNDS and self.seconds_left() > config.WRITE_ONLY_SECONDS:
            self.finish_rounds += 1
            return Result("error", "chưa kết thúc được", "\n".join(f"- {e}" for e in errors[:12]), next="sửa đúng các chỗ trên rồi gọi finish")
        if not errors and not self.reviewed and self.review != "off" and self.contract.files and self.seconds_left() > config.WARN_SECONDS:
            self.reviewed = True
            if doubts := await self.last_look(summary): return doubts
        return Result("ok", "hoàn thành" + (f", còn lỗi: {errors[:3]}" if errors else ""), done=True)

    async def lost_sheets(self) -> list[str]:
        """Tệp Excel nộp dựng từ một tệp gốc (có chung sheet) mà thiếu sheet của tệp đó, hoặc thêm sheet khi đề cấm."""
        def is_book(path: str) -> bool: return path.lower().endswith((".xlsx", ".xlsm"))
        sources, errors = [p for _, p in self.app_files if is_book(p) and not p.startswith(checks.OUTPUT)][:5], []
        try:
            for path in filter(is_book, self.contract.files if sources else []):
                have, originals = await self.sheet_names(path), [await self.sheet_names(p) for p in sources]
                origin = max(originals, key=lambda names: len(set(names) & set(have)))
                if not set(origin) & set(have): continue
                if gone := [s for s in origin if s not in have]: errors.append(f"{PurePosixPath(path).name}: mất sheet {gone} của tệp gốc; đề không bảo bỏ thì mở tệp gốc bằng openpyxl, ghi thêm vào đó rồi lưu lại")
                if (extra := [s for s in have if s not in origin]) and "không thêm sheet" in self.instruction.lower(): errors.append(f"{PurePosixPath(path).name}: thừa sheet {extra}, đề bảo không thêm sheet")
        except Exception as err: log.warning("không so được sheet: %s", err)  # tệp hỏng đã có check_outputs báo
        return errors

    async def sheet_names(self, path: str) -> list[str]: return openpyxl.load_workbook(await self._fetch(path), read_only=True).sheetnames

    async def unread(self) -> list[str]:
        """Tài liệu đầu vào chưa từng xuất hiện trong lệnh hay kết quả nào, và tệp trên web chưa tải về lần nào (chỉ thấy tên trong danh sách thì chưa tính là đọc)."""
        if self.mode.startswith("gui"): return []
        named = [p for _, p in self.app_files if p in self.contract.mentioned or (p.startswith("/app/files/") and PurePosixPath(p).suffix.lower() in DOC_TYPES)]
        opened = set(((await self.env.exec(f"ls {WORK}/files 2>/dev/null", timeout_sec=20)).stdout or "").split()) if self.web_files else set()
        return [p for p in named if PurePosixPath(p).name not in self.seen_text] + [url for url, name in self.web_files.items() if name not in opened]

    async def last_look(self, summary: str) -> Result | None:
        """Soát lần cuối, một lần mỗi đề. `self`: đưa lại đầu ra cho model chính tự đối chiếu. `pro`: V Pro đọc độc lập, không thấy lỗi thì cho qua."""
        material = await self.outputs_text()
        sent = [f"- {e['url']} {e['sent'][:200]}" for e in self.ledger.values() if e["state"] == "ok"]
        if sent: material += f"\n## Đã ghi vào ứng dụng ({len(sent)} yêu cầu)\n" + clip("\n".join(sent), 3_000)
        if self.review == "self": return Result("warning", "soát lần cuối, một lần duy nhất", material, next=prompts.REVIEW_SENT if sent else prompts.REVIEW)
        documents_text = "\n\n".join(f"### {p}\n{t}" for p, t in self.pinned.items())
        messages = [{"role": "system", "content": prompts.REVIEWER}, {"role": "user", "content": f"# Đề\n{self.instruction}\n\n# Quy chế, tài liệu\n{documents_text}\n\n# Kết quả nộp\n{material}\n\n# Cách làm, do người làm khai\n{summary}"}]
        try: reply, _ = await self.gateway.chat(config.ROLES["rescue"], messages, think=True, purpose="review")
        except (documents.GatewayDown, documents.ContextOverflow) as err: log.warning("bỏ qua bước soát: %s", err); return None
        return None if reply.text.strip().upper().startswith("OK") else Result("warning", "người soát nghi các chỗ sau", clip(reply.text, 2_500), next="kiểm lại từng chỗ bằng dữ liệu gốc; đúng là sai thì sửa, không sai thì gọi finish lại")

    async def outputs_text(self) -> str:
        """Nội dung đầu ra hiện tại, rút gọn."""
        parts = []
        for path in self.contract.files[:3]:
            if path.endswith((".xlsx", ".xlsm")): text = "\n".join(p.text for p in documents.load_pages(await self._fetch(path), PurePosixPath(path).name))
            else: text = (await self._fetch(path)).read_text(encoding="utf-8", errors="replace")
            parts.append(f"## {path}\n{clip(text, 2_500)}")
        return "\n".join(parts)

    async def _fetch(self, path: str) -> Path:
        local = self.local / f"out_{int(time.time() * 1000)}{PurePosixPath(path).suffix}"
        await self.env.download_file(path, local)
        return local

