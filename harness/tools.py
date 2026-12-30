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
AMENDS = re.compile(r"phu_luc|bo_sung|dieu_chinh|dinh_chinh|sua_doi", re.I)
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
READ = _tool("read_document", "Đọc tài liệu: PDF, bản scan, ảnh, docx, xlsx; tệp nén (.zip, .tar.gz) thì liệt kê các tệp bên trong. Tự nhận dạng bản scan, dấu ✓/✗, chữ gạch ngang. Nên gộp nhiều tệp một lần bằng mẫu *.", {"path": {"type": "string", "description": "Đường dẫn, mẫu có *, thư mục, hoặc địa chỉ tệp trên ứng dụng web; nhiều mục thì cách nhau bằng dấu phẩy"}, "pages": {"type": "string", "description": "Ví dụ 2-4,7. Bỏ trống là mọi trang"}, "region": {"type": "array", "items": {"type": "number"}, "description": "Phóng to một vùng [trái, trên, phải, dưới] theo tỉ lệ 0..1"}, "as_image": {"type": "boolean", "description": "true để tự xem ảnh trang (chữ ký, con dấu, chỗ nghi đọc sai)"}}, ["path"])
POST = _tool("post_requests", "Cách DUY NHẤT để ghi vào ứng dụng web. Gửi lần lượt các yêu cầu trong một tệp JSON do run_code tạo, dừng ở lỗi đầu tiên. Lần gọi đầu chỉ cho xem trước để soát; gọi lại y nguyên để gửi thật. Tệp đã hiện XEM TRƯỚC trong kết quả của run_code thì gọi là gửi thật.", {"requests_file": {"type": "string", "description": f"Tệp trong {WORK}: danh sách {{\"url\", \"data\": {{trường form}}}} hoặc {{\"url\", \"json\": {{...}}}}"}, "expected_count": {"type": "integer", "description": "Số yêu cầu bạn tính là phải gửi, tự đếm từ nghiệp vụ chứ không đọc từ tệp"}}, ["requests_file", "expected_count"])
ACTION = {"type": "object", "additionalProperties": False, "required": ["type"], "properties": {"type": {"type": "string", "enum": ["click", "double_click", "drag", "type", "key", "scroll", "wait"]}, "mark": {"type": "integer", "description": "Số đỏ nền vàng nằm sát chữ cần bấm trên ảnh gần nhất, dùng thay cho x, y. Kèm riêng x: vẫn hàng của chữ đó nhưng ở cột x (ô nhập nằm bên phải nhãn)"}, "label": {"type": "string", "description": "Luôn kèm khi bấm, bằng mark hay bằng x, y: chữ định bấm, chép từ ảnh (ví dụ Lưu, HS-01). Harness đối chiếu với chữ của số đó trước khi bấm"}, "x": INT, "y": INT, "to_x": INT, "to_y": INT, "text": STR, "keys": {"type": "array", "items": STR, "description": "[\"ctrl\", \"s\"], [\"Tab\"], [\"Return\"]"}, "dy": {"type": "integer", "description": "-10..10, dương là cuộn xuống"}, "seconds": {"type": "number"}}}
GUI = _tool("gui_action", "Thao tác lần lượt trên màn hình rồi nhận ảnh màn hình mới. Gộp được các bước chắc chắn (bấm ô, gõ, Tab, gõ). Nút không hoàn tác được (Lưu, Duyệt, Từ chối, Gửi, Đóng) phải là thao tác CUỐI của một lần gọi. Danh sách rỗng là chỉ chụp ảnh. x, y, to_x, to_y tính theo phần nghìn chiều rộng và chiều cao màn hình (0..1000), không phải điểm ảnh; chữ nào có số thì bấm bằng mark, chính xác hơn x, y.", {"actions": {"type": "array", "items": ACTION}, "region": {"type": "array", "items": {"type": "number"}, "description": "Bỏ trống là cả màn hình. [trái, trên, phải, dưới] theo phần nghìn màn hình (0..1000): chụp xong chỉ trả vùng này, phóng to để đọc chữ nhỏ, con dấu, chữ ký"}}, ["actions"])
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

CODE_VALUE = re.compile(r"[A-Za-z]\S*\d\S*|[A-Z]+(?:-[A-Z0-9]+)+|\S+@\S+")  # mã đơn, mã hàng, email; số tiền, ngày, câu chữ thì không khớp
INSTALLS = re.compile(r"\b(pip3?|apt|apt-get|conda|npm)\s+install\b")
CALC_MODULES = {"math", "datetime", "decimal", "itertools", "collections", "json", "re", "fractions", "statistics", "calendar"}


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


def sent_text(item: dict) -> str: return json.dumps(item.get("json", item.get("data")), ensure_ascii=False)


DECIDES = re.compile(r"(không |phê |xác nhận )?(duyệt|từ chối|đồng ý|không chi|xác nhận|gửi|lưu)\b", re.I)  # nút trên màn hình bấm rồi không hoàn tác được; "Chờ duyệt" là trạng thái nên không tính
LABEL_LINE = re.compile(r"^[ \t]*([^\n:]{2,40}:[ \t]*\S.*)$", re.M)


def draft_text(item: dict, room: int) -> str:
    """Một yêu cầu trong bản xem trước. Dài quá phần của nó thì thư chỉ còn các dòng 'nhãn: giá trị', và luôn ghi rõ là đã rút gọn."""
    text, data = sent_text(item), item.get("json", item.get("data"))
    if len(text) > room and isinstance(data, dict): text = json.dumps({k: "(rút gọn) " + (" / ".join(LABEL_LINE.findall(v)) or v[:120]) if isinstance(v, str) and len(v) > 120 else v for k, v in data.items()}, ensure_ascii=False)
    return text if len(text) <= room else f"{text[:room]}… (còn {len(text) - room} ký tự)"


# ---------------------------------------------------------------- bộ chạy

async def install(env) -> None:
    """Tạo thư mục tạm, tải helpers.py, chốt chặn và openpyxl (máy của đề không có) vào container đề. Không tùy loại đề, để setup() làm xong trước khi đồng hồ của đề chạy. tools.py để `from tools import ...` mà model hay viết cũng chạy."""
    await env.exec(f"mkdir -p {GUARD} && echo 'from helpers import *' > {WORK}/tools.py", timeout_sec=30)
    await asyncio.gather(env.upload_file(HERE / "helpers.py", f"{WORK}/helpers.py"), env.upload_file(HERE / "guard.py", f"{GUARD}/sitecustomize.py"), *(env.upload_dir(Path(str(module.__file__)).parent, f"{WORK}/{module.__name__}") for module in (openpyxl, et_xmlfile)))
    await env.exec(f"cp {GUARD}/sitecustomize.py {GUARD}/curl && chmod +x {GUARD}/curl", timeout_sec=30)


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
        self.unsent = self.batches = 0; self.drafts: set[str] = set()  # số lần xem trước từ lần gửi gần nhất; số lô đã xem trước, không tính các bản sửa; yêu cầu đã cho xem trước nhưng chưa gửi
        self.compared: list[str] = []  # chỗ khác bản gốc của bảng tính đã báo, chỉ báo một lần; mới báo là chưa đổi gì thì lần sau vẫn so lại
        self.before: dict[str, str] = {}
        self.asked_write = self.looked = False  # looked: đã đưa ảnh kèm lời nhắc soát lần cuối, và từ đó chưa thao tác gì thêm
        self.screen: documents.Image.Image | None = None  # ảnh chụp gần nhất: để đổi tọa độ và biết màn hình có đổi không
        self.view = ""  # ảnh gần nhất đã đưa cho model, có số hoặc đã phóng to
        self.marks: dict[str, tuple[int, int, str]] = {}  # số trên ảnh gần nhất -> (x, y, chữ)
        self.tried: list[tuple[documents.Image.Image, list, str]] = []  # màn hình, thao tác đã làm trên nó, kết quả lần đó
        self.app_files: list[tuple[int, str]] = []
        self.copying, self.opening = asyncio.Semaphore(5), asyncio.Lock()  # tải nhiều tệp cùng lúc, nhưng mở từng tệp một vì pdfium không chạy được trên hai luồng
        self.web_files: dict[str, str] = {}  # địa chỉ tệp trên web -> tên khi đã tải về
        self.gui_base = next((u for u in contract.urls if "gui" in urlsplit(u).netloc), contract.urls[0] if contract.urls else "") if mode == "gui_api" else ""
        self.gui_base = "{0.scheme}://{0.netloc}".format(urlsplit(self.gui_base)) if self.gui_base else ""

    # ---- khởi tạo trong container đề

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
        for _, path in sorted(self.app_files, key=lambda item: self.pin_order(item[1])):
            kind = PurePosixPath(path).suffix.lower()
            if not path.startswith("/app/files/") or kind not in DOC_TYPES | {".txt", ".md", ".csv"} and not path.lower().endswith(documents.ARCHIVE): continue
            if self.mode == "gui_x" and path not in self.contract.mentioned: continue
            try: pages = await self.load(path)
            except Exception as err: log.warning("không đọc sẵn được %s: %s", path, err); continue
            text = "\n".join(p.text for p in pages)
            if kind == ".csv" and text.count("\n") > 30: text = "\n".join(text.splitlines()[:6]) + f"\n… còn {text.count(chr(10)) - 5} dòng, đọc bằng code; dòng cuối: {text.splitlines()[-1][:300]}"
            if kind in (".xlsx", ".xlsm") and estimate_tokens([{"content": text}]) > config.PIN_DOCUMENT: text = documents.xlsx_text(self.local / path.removeprefix("/app/"), 6)  # bảng nhiều sheet: ít dòng mẫu hơn nhưng vẫn đủ tên cột và các giá trị ghi chú
            scan = any(p.image is not None for p in pages)
            if (scan or not self.pin(path, text)) and kind not in (".csv", ".xlsx", ".xlsm"): waiting[path] = len(pages)
        if not waiting: return []
        names = ", ".join(f"{p} ({n} trang)" for p, n in waiting.items()) if len(waiting) <= 10 else "mọi tệp trong /app/files chưa có nội dung ở trên"
        return [f"{len(waiting)} tệp, {sum(waiting.values())} trang, là bản scan, ảnh hoặc tài liệu dài: {names}", "Đọc hết bằng read_document, gộp một hai lần gọi với mẫu *."]

    def pin(self, path: str, text: str) -> bool:
        if path.startswith("/app/output/"): return False  # kết quả còn sửa nữa, ghim là giữ bản cũ
        if self.pinned.get(path) == text: return True
        self.pinned.pop(path, None)  # nội dung đã đổi thì bản cũ không còn đúng, kể cả khi bản mới không đủ chỗ ghim
        size = estimate_tokens([{"content": text}])
        room = config.PIN_TOTAL - sum(estimate_tokens([{"content": t}]) for t in self.pinned.values())
        if not text.strip() or size > config.PIN_DOCUMENT or size > room: return False
        self.pinned[path] = text
        self.new_rules |= is_rules(text)
        self.seen_text += f" {path}"
        return True

    async def load(self, path: str, only: set[int] | None = None, as_image: bool = False, dpi: int = config.RENDER_DPI) -> list[documents.Page]:
        local = self.local / path.removeprefix("/app/") if path.startswith("/app/files/") else self.local / (hashlib.md5(path.encode()).hexdigest()[:10] + PurePosixPath(path).suffix.lower())
        if not local.exists() or not path.startswith("/app/files/") or self.contract.in_place:
            local.parent.mkdir(parents=True, exist_ok=True)
            async with self.copying: await self.env.download_file(path, local)
        async with self.opening: return await asyncio.to_thread(documents.load_pages, local, PurePosixPath(path).name, only, as_image, dpi)

    # ---- điều phối

    async def call(self, name: str, args: dict | None, raw: str = "") -> Result:
        """Kiểm tham số rồi chạy công cụ. Lỗi của harness hay của môi trường đều thành kết quả, không làm sập vòng lặp."""
        self.step += 1
        if name not in self.specs: return Result("error", f"không có công cụ {name}", next=f"dùng một trong {list(self.specs)}")
        if args is None: return Result("error", "tham số không phải JSON hợp lệ", raw[:300], next="gọi lại với JSON đúng; code dài thì chia nhỏ")
        if problem := validate(args, self.specs[name]): return Result("error", problem, next=f"mẫu tham số: {json.dumps(self.specs[name]['function']['parameters']['properties'], ensure_ascii=False)[:600]}")
        if name != "finish": self.seen_text += " " + json.dumps(args, ensure_ascii=False)
        args = {k: v for k, v in args.items() if k != "note"}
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
        half = limit * 3  # byte, chữ tiếng Việt tốn tới 3 byte
        run = f"mkdir -p {WORK} && cd {WORK} && echo {packed} | base64 -d > {script} && timeout -k 3 {seconds} {command} {script} > {out} 2>&1; echo @hx $?; if [ $(wc -c < {out}) -le {2 * half} ]; then cat {out}; else head -c {half} {out}; echo; echo '…'; tail -c {half} {out}; fi"
        res = (await self.env.exec(run, timeout_sec=seconds + 15)).stdout or ""
        rc = re.search(r"^@hx (\d+)\n", res, re.M)
        return int(rc[1]) if rc else 1, clip(res[rc.end():] if rc else res, limit), out

    async def helper(self, function: str, seconds: int = 60, **payload) -> Any:
        """Gọi một hàm của helpers.py trong container đề, trả JSON ở dòng in cuối. Không có JSON thì báo ValueError."""
        data = json.dumps(payload, ensure_ascii=False).encode()
        feed, source = f"echo {base64.b64encode(data).decode()} | base64 -d | ", "/dev/stdin"
        if len(feed) > config.INLINE_CHARS:
            local, feed, source = self.local / "payload.json", "", f"{WORK}/.payload_{self.step}.json"
            local.write_bytes(data)
            await self.env.upload_file(local, source)
        out = ((await self.env.exec(f"cd {WORK} && {feed}timeout {seconds} python3 helpers.py {function} {source}", timeout_sec=seconds + 15)).stdout or "").strip()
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
        files = [path] if "ký tự ở giữa" in out else []
        if self.mode == "web" and (seen := await self.next_draft(script)): return Result("warning", f"đã chạy; {seen.summary}", f"{out}\n{seen.body}".strip(), files, seen.next, script=script)
        return Result("ok", "đã chạy" if out else "đã chạy, không in gì", out, files, script=script)

    async def next_draft(self, script: str) -> Result | None:
        """Từ lô ghi thứ hai: code vừa tạo tệp yêu cầu thì xem trước ngay trong kết quả của nó, để lượt sau gọi post_requests là gửi được luôn, đỡ một lượt mỗi lô."""
        if self.batches >= config.BATCH_PREVIEWS or not any(e["state"] == "ok" for e in self.ledger.values()): return None
        try:
            made = (await self.env.exec(f"find {WORK} -maxdepth 1 -name '[!.]*.json' -size -900k -newer {script}", timeout_sec=30)).stdout or ""
            for path in made.split()[:3]:
                if (seen := await self.post_requests(path, 0, draft=True)).status == "warning": return seen
        except Exception as err: log.warning("không xem trước được tệp yêu cầu: %s", err)  # code đã chạy xong, đừng báo thành lỗi
        return None

    async def read_html(self, path: str) -> str:
        """Tách HTML thô mà code vừa in ra; hỏng hoặc gần như không có gì thì trả rỗng để giữ nguyên bản thô."""
        try: page = (await self.helper("parse_html", path=path, base=self.contract.urls[0] if self.contract.urls else ""))["text"]
        except (RuntimeError, ValueError, KeyError) as err: log.warning("không tách được HTML: %s", err); return ""
        return page if len(page) > 200 else ""

    async def expand(self, path: str) -> list[str]:
        """Đường dẫn, mẫu *, thư mục hoặc địa chỉ web -> danh sách tệp trong container đề."""
        items = [p.strip() for p in re.split(r"[,\n]", path) if p.strip()]
        web = [item for item in items if item.startswith("http")]
        if strange := [item for item in web if urlsplit(item).netloc not in self.contract.hosts]: raise ValueError(f"địa chỉ ngoài ứng dụng của đề: {strange[0]}")
        got = dict(zip(web, await self.helper("fetch_files", config.CODE_TIMEOUT, urls=web))) if web else {}
        for item, page in got.items():
            if "file" not in page: raise ValueError(f"{item} không phải tệp (HTTP {page['status']}); trang web thì dùng fetch_page trong run_code")
        names = [got[item]["file"] if item in got else item if item.startswith("/") else f"/app/files/{item}" for item in items]
        if len(web) == len(items): return list(dict.fromkeys(names))
        patterns = [shlex.quote(name).replace("*", "'*'").replace("?", "'?'") for name in names]
        res = await self.env.exec("shopt -s globstar nullglob 2>/dev/null; " + "; ".join(f"for p in {pattern}; do find \"$p\" -type f; done | sort" for pattern in patterns), timeout_sec=30)
        return list(dict.fromkeys(p for p in (res.stdout or "").splitlines() if p.startswith("/")))

    async def read_document(self, path: str, pages: str = "", region: list | None = None, as_image: bool = False) -> Result:
        files = await self.expand(path)
        if self.mode == "gui_x": files = [f for f in files if f in self.contract.mentioned]  # đề GUI: chỉ tệp đề nêu tên
        if not files: return Result("error", f"không thấy tệp {path}", next={"web": "xem lại danh mục tệp ở đầu; tài liệu nằm trên ứng dụng web thì lấy địa chỉ ở links của fetch_page rồi truyền vào path", "gui_x": "chỉ đọc được tệp đề nêu tên"}.get(self.mode, "xem lại danh mục tệp ở đầu"))
        only = {n for a, b in re.findall(r"(\d+)(?:\s*-\s*(\d+))?", pages or "") for n in range(int(a), int(b or a) + 1)} or None
        dpi = config.ZOOM_DPI if region or (as_image and only) else config.RENDER_DPI
        loaded, failed = [], []
        for name, got in zip(files, await asyncio.gather(*(self.load(name, only, as_image or bool(region), dpi) for name in files), return_exceptions=True)):
            if isinstance(got, BaseException): failed.append(f"{name}: {type(got).__name__} {got}"[:160])
            else: loaded += [(name, p) for p in got]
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
        images, how, copied = [], "lớp chữ", {name for name, p in loaded if p.image is not None and not p.blank and not p.text}
        if scans and direct:
            images, how = [await asyncio.to_thread(documents.data_url, p.image) for p in scans], "ảnh kèm theo"
            if not only and not region: await self.copy_rules(loaded)
        elif scans: how = "bản chép từ ảnh"; warnings += await documents.read_scans(self.gateway, [p for p in scans if not p.text], min(config.READ_SECONDS, self.seconds_left() - config.WARN_SECONDS / 2))
        parts, last = {name: [] for name in files}, ""
        for name, p in loaded:
            head = f"## {name}" if name != last else ""
            last, shown = name, p.text or ("(trang trắng)" if p.blank else "(xem ảnh)" if direct else "(chưa đọc được)")
            parts[name].append((head + "\n" if head else "") + (f"-- trang {p.number}/{p.total}\n" if p.total > 1 else "") + shown + ("\n(trang có hình, dấu hoặc chữ ký: xem ảnh)" if p.drawn and direct else ""))
        overview = {n: self.pinned[n] for n in files if n in self.pinned and n.startswith("/app/files/") and not self.contract.in_place}  # tệp không đổi: bản tóm tắt ghim lúc đầu vẫn đúng
        for name in sorted(files, key=self.pin_order) if not only and not region else []:
            if name.lower().endswith(documents.ARCHIVE): continue  # chỉ là danh sách tệp bên trong, không giành chỗ của quy chế
            own = [p for n, p in loaded if n == name]
            if not direct or all(p.image is None or p.blank or (p.text and self.key_scan(name)) for p in own): self.pin(name, "\n".join(["(bản chép từ ảnh; nghi ngờ thì xem lại bằng as_image=true)"] * (name in copied) + [p.text for p in own]))
        texts = {name: "\n".join(items) for name, items in parts.items() if items}
        body, saved, keep = "\n".join(texts.values()), [], any(name not in self.pinned for name in files)
        if len(body) > (config.OLD_RESULT if keep else config.DOCUMENT_CHARS) or (scans and not direct):
            target, local = f"{WORK}/doc_{self.step}.md", self.local / f"doc_{self.step}.md"
            local.write_text(body, encoding="utf-8")
            await self.env.upload_file(local, target)
            saved.append(target)
        view = body if only or len(body) <= config.DOCUMENT_CHARS else "\n".join(t for n, t in texts.items() if n not in self.pinned)  # tệp đã ghim nằm sẵn ở tin nhắn đầu của lượt sau
        shown = clip(view, config.DOCUMENT_CHARS)
        cut = [n for n, t in texts.items() if t.strip() not in shown and n not in self.pinned] if view is not body else []
        pointer = f"{sum(n in self.pinned for n in texts)} tệp đã ghim nguyên văn ở mục Tài liệu đầu tin nhắn, không lặp lại ở đây" if view is not body else ""
        for name, text in overview.items():  # ghim lại sau khi đã chọn phần hiện ra ở trên, để bản đọc đầy đủ của lượt này không bị giấu đi
            if name not in self.pinned: self.pin(name, text)
        labels = "; ".join(f"ảnh {i}: {p.label}" for i, p in enumerate(scans, 1)) if direct and scans else ""
        hint = "ảnh sẽ bị bỏ sau lượt này: ghi vào note mọi số, mã, dấu ✓/✗, chỗ gạch ngang đọc được" if images else f"CHƯA hiện đủ {len(cut)} tệp: {', '.join(cut[:20])}; đọc tiếp bằng run_code từ tệp trên" if cut else "phần còn lại đọc tiếp bằng run_code từ tệp trên" if len(view) > config.DOCUMENT_CHARS else ""
        return Result("warning" if warnings else "ok", f"đọc {len(files)} tệp, {len(everything)} trang, cách đọc: {how}", "\n".join(filter(None, [shown, pointer, labels, *(f"! {w}" for w in warnings[:12])])), saved, hint or ("kiểm các chỗ được cảnh báo" if warnings else ""), images, keep=keep)

    def pin_order(self, path: str) -> tuple[bool, ...]:
        """Chỗ ghim có hạn: quy chế trước, rồi tệp đề nêu tên, rồi phụ lục và bản điều chỉnh, sau cùng là chứng từ. Trong mỗi nhóm vẫn theo tên tệp."""
        name = PurePosixPath(path).name
        return not RULE_FILE.search(name), name not in self.instruction, not AMENDS.search(name)

    def key_scan(self, name: str) -> bool:
        """Bản scan phải giữ lâu dài: quy chế, hoặc tệp mà đề nêu đích danh."""
        return bool(RULE_FILE.search(name)) or PurePosixPath(name).name in self.instruction

    async def copy_rules(self, loaded: list[tuple[str, documents.Page]]) -> None:
        """Quy chế, hoặc tệp đề nêu đích danh, là bản scan ngắn: model chính vẫn xem ảnh, đồng thời chép thành chữ để ghim lâu dài và lập phiếu nhắc."""
        pages = [p for name, p in loaded if self.key_scan(name) and name not in self.pinned and p.image is not None and not p.blank and not p.text]
        try: await documents.read_scans(self.gateway, pages, min(config.COPY_SECONDS, self.seconds_left() - config.WARN_SECONDS / 2))
        except documents.GatewayDown as err: log.warning("không chép được quy chế scan: %s", err)

    async def post_requests(self, requests_file: str, expected_count: int, draft: bool = False) -> Result:
        """draft: chỉ xem trước tệp mà run_code vừa tạo, không bao giờ gửi; lô không cần xem trước hoặc tệp không phải danh sách yêu cầu thì trả về khác warning."""
        path = requests_file if requests_file.startswith("/") else f"{WORK}/{requests_file}"
        res = await self.env.exec(f"cat {shlex.quote(path)}", timeout_sec=30)
        fix = "sửa tệp bằng run_code rồi gọi lại"
        try: items = json.loads(res.stdout or "")
        except ValueError: return Result("error", f"{path} không phải JSON", (res.stdout or "")[:200], next=fix)
        if not isinstance(items, list) or not items: return Result("error", "tệp phải là danh sách không rỗng", next=fix)
        keys: list[str] = []
        for i, item in enumerate(items):
            if not isinstance(item, dict) or not item.get("url") or draft and set(item) - {"url", "data", "json", "method"} or not (isinstance(item.get("data"), dict) or "json" in item or item.get("data") is None and not draft): return Result("error", f"mục {i} sai khuôn: {str(item)[:200]}", next='mỗi mục là {"url": ..., "data": {...}} hoặc {"url": ..., "json": {...}}')
            item["url"] = urljoin(self.contract.urls[0] if self.contract.urls else "", item["url"])
            if urlsplit(item["url"]).netloc not in self.contract.hosts: return Result("error", f"mục {i}: máy chủ ngoài đề {item['url']}", next=fix)
            if item.get("data") is None and "json" not in item: item["data"] = {}
            if item.get("data"): item["data"] = {k: "" if v is None else v for k, v in item["data"].items()}  # urlencode gửi None thành chữ "None"
            keys.append(json.dumps([item.get("method", "POST"), item["url"], item.get("data"), item.get("json")], ensure_ascii=False, sort_keys=True))
        if len(items) != expected_count and not draft: return Result("error", f"tệp có {len(items)} yêu cầu, bạn khai {expected_count}; chưa gửi gì", next="tìm nguyên nhân lệch: lọc sai, trùng, hay thiếu trang")
        if len(items) > config.MAX_POSTS: return Result("error", f"quá {config.MAX_POSTS} yêu cầu một lần", next="soát lại phạm vi việc")
        if repeated := [i for i, k in enumerate(keys) if k in keys[:i]]: return Result("error", f"các mục {repeated[:10]} trùng y hệt mục trước; chưa gửi gì", next=fix)
        unknown = [i for i, k in enumerate(keys) if self.ledger.get(k, {}).get("state") == "unknown" and self.ledger[k]["step"] >= self.step - 1]
        if unknown: return Result("error", f"các mục {unknown[:10]} đã gửi nhưng không rõ kết quả", next="mở lại trang bằng fetch_page xem đã ghi chưa, rồi mới quyết định gửi lại")
        todo = [(k, item) for k, item in zip(keys, items) if self.ledger.get(k, {}).get("state") != "ok"]
        skipped = len(items) - len(todo)
        if not todo: return Result("ok", f"cả {skipped} yêu cầu này đã gửi thành công trước đó, không gửi lại")
        digest = hashlib.md5("".join(keys).encode()).hexdigest()
        if digest not in self.previews:
            written = {e["target"]: e for e in self.ledger.values() if e["state"] == "ok"}
            again = [f"! mục {i}: đối tượng này ĐÃ được ghi ở bước {old['step']} với nội dung khác: {old['sent'][:300]} -> {old['message'][:120]}" for i, (_, item) in enumerate(todo, 1) if (old := written.get(write_target(item)))]
            if draft and again: return Result("ok", "ghi lần hai: để chính post_requests cảnh báo")  # xem trước ở đây thì lệnh post_requests model đã định sẵn sẽ gửi luôn bản thứ hai
            targets = [write_target(item) for _, item in todo]
            twice = [f"! mục {targets.index(t) + 1} và {i}: hai thư cho cùng một người trong tệp này; chỉ đúng khi đề đòi một thư cho MỖI phiếu hay yêu cầu, còn một thư mỗi người thì chỉ giữ một" for i, t in enumerate(targets, 1) if "@" in t and targets.index(t) + 1 < i]
            unread = [] if self.asked_unread else await self.unread()
            revised = self.drafts and any(k not in self.drafts for k, _ in todo)  # sửa bản vừa xem trước thì bản sửa cũng phải được xem
            if len(self.previews) < 2 or again or unread or ((len(todo) > 1 and self.batches < config.BATCH_PREVIEWS or revised) and self.unsent < config.MAX_PREVIEWS - draft and config.MAX_STEPS - self.step >= 2 and self.seconds_left() > config.WRITE_ONLY_SECONDS):
                self.batches += not self.unsent; self.unsent += 1; self.drafts = {k for k, _ in todo}
                self.previews.add(digest); self.asked_unread |= bool(unread)
                lines = [f"{i}. {item['url']} {draft_text(item, max(300, config.DOCUMENT_CHARS // len(todo) - 60))}" for i, (_, item) in enumerate(todo, 1)]
                warned = [f"! {len(unread)} tệp chưa mở lần nào: {', '.join(unread[:12])}"] * bool(unread) + twice[:10] + again[:10]
                return Result("warning", f"XEM TRƯỚC {len(todo)} yêu cầu, CHƯA gửi (ghi rồi không hoàn tác được)", "\n".join([clip("\n".join(lines), config.DOCUMENT_CHARS), *warned]), next=(prompts.OPEN_FILES if unread else "") + (prompts.SECOND_WRITE if again else "") + prompts.BEFORE_SEND)
        if draft: return Result("ok", "không cần xem trước")
        self.unsent = 0; self.drafts -= {k for k, _ in todo}
        for k, item in todo: self.ledger.setdefault(k, {"state": "unsent", "step": self.step, "url": item["url"], "status": None, "message": "", "target": write_target(item), "sent": sent_text(item)})
        try: done = await self.helper("send_requests", config.CODE_TIMEOUT, items=[item for _, item in todo])
        except (RuntimeError, ValueError) as err:  # RuntimeError là quá giờ của môi trường
            for k, _ in todo: self.ledger[k] |= {"state": "unknown", "step": self.step}
            return Result("error", f"không rõ đã gửi tới đâu ({type(err).__name__})", next="mở lại trang bằng fetch_page để biết mục nào đã ghi, chỉ gửi phần còn thiếu")
        for entry in done:
            entry["ok"] = 200 <= entry["status"] < 400 and not entry["pending"]
            self.ledger[todo[entry["index"]][0]] |= {"state": "ok" if entry["ok"] else "failed" if entry["pending"] or 400 <= entry["status"] < 500 else "unknown", "status": entry["status"], "message": entry["message"], "step": self.step}
        good = sum(e["ok"] for e in done)
        body = "\n".join(f"{e['index'] + 1}. HTTP {e['status']} {e['message'][:160]}" for e in (done if len(done) <= 25 else done[:12] + done[-12:]))
        note = f", bỏ qua {skipped} yêu cầu đã gửi trước đó" if skipped else ""
        if good == len(todo): return Result("ok", f"đã gửi đủ {good} yêu cầu{note}", body, next="đọc lại ứng dụng để xác nhận đúng trạng thái; trang trả về báo lỗi thì xử lý")
        return Result("error", f"gửi được {good}/{len(todo)} yêu cầu{note}, dừng ở mục {len(done)}", body, next=("phần mềm mới hỏi xác nhận, CHƯA ghi: mở form xác nhận, thêm ô xác nhận vào data rồi gửi lại" if done[-1]["pending"] else "đọc thông báo lỗi, sửa tệp rồi gọi lại") + "; mục đã thành công sẽ tự được bỏ qua")

    # ---- công cụ màn hình

    async def gui_action(self, actions: list, region: list | None = None) -> Result:
        """Kiểm khuôn từng thao tác, đổi số trên ảnh hoặc tọa độ phần nghìn ra điểm ảnh, chạy lần lượt, trả ảnh màn hình đã đánh số hoặc một vùng đã phóng to."""
        if region and not (len(region) == 4 and 0 <= region[0] < region[2] <= 1000 and 0 <= region[1] < region[3] <= 1000): return Result("error", f"region sai: {region}; chưa làm thao tác nào", next="4 số từ 0 đến 1000 [trái, trên, phải, dưới], ví dụ [500, 0, 1000, 500] là góc trên phải")
        need = {"click": ("x", "y"), "double_click": ("x", "y"), "drag": ("x", "y", "to_x", "to_y"), "type": ("text",), "key": ("keys",), "scroll": ("x", "y", "dy"), "wait": ("seconds",)}
        clean, words, before = [], [], self.screen
        width, height = before.size if before else (0, 0)
        for i, a in enumerate(actions):
            if not isinstance(a, dict) or a.get("type") not in need: return Result("error", f"thao tác {i + 1} sai loại: {str(a)[:120]}", next=f"type là một trong {list(need)}")
            a = {k: v for k, v in a.items() if v is not None}
            if mark := a.pop("mark", None):
                if "x" not in need[a["type"]]: return Result("error", f"thao tác {i + 1}: {a['type']} không nhận mark; chưa làm thao tác nào", next="click vào ô bằng mark trước, rồi mới type hoặc key")
                if str(mark) not in self.marks: return Result("error", f"thao tác {i + 1}: ảnh gần nhất không có số {mark}; chưa làm thao tác nào", next="nhìn lại số trên ảnh mới nhất; chữ không có số thì dùng x, y")
                x, y, word = self.marks[str(mark)]
                beside = bool(a.get("x")) and "y" not in a  # chỉ kèm x là ô trống cùng hàng với nhãn
                if (label := str(a.get("label", ""))) and not beside and str(mark) not in (right := documents.find_marks(label, self.marks)):
                    return Result("error", f"thao tác {i + 1}: số {mark} là chữ {word!r}, không phải {label!r}; chưa làm thao tác nào", next=f"chữ đó mang số {', '.join(right[:5])}" if right else "không có số nào mang chữ đó: nhìn lại ảnh, hoặc bấm bằng x, y")
                a |= {"x": a["x"] if beside else x * 1000 / width, "y": y * 1000 / height}
                words.append(f"{word!r}")
            if a["type"] == "scroll": a = {"x": 500, "y": 500, **a, "dy": max(-10, min(10, int(a.get("dy", 5)) or 5))}
            if a["type"] == "key" and isinstance(a.get("keys"), str): a["keys"] = [k for k in re.split(r"[+\s]+", a["keys"]) if k]
            if a["type"] == "wait": a["seconds"] = max(0.1, min(10, float(a.get("seconds", 1))))
            if missing := [k for k in need[a["type"]] if k not in a]: return Result("error", f"thao tác {i + 1} ({a['type']}) thiếu {missing}", next="chưa làm thao tác nào; gọi lại cho đủ")
            points = {k: float(a[k]) for k in need[a["type"]] if k in ("x", "y", "to_x", "to_y")}
            if points and not before: return Result("error", "chưa xem màn hình lần nào, chưa làm thao tác nào", next="gọi với actions rỗng để xem trước rồi mới bấm")
            if not all(0 <= v <= 1000 for v in points.values()): return Result("error", f"thao tác {i + 1} có tọa độ ngoài 0..1000: {points}; chưa làm thao tác nào", next="x, y là phần nghìn chiều rộng, chiều cao màn hình, không phải điểm ảnh")
            a |= {k: min((side := height if k.endswith("y") else width) - 1, round(v * side / 1000)) for k, v in points.items()}
            if a["type"] == "type" and len(a["text"]) > 2000: return Result("error", "chuỗi gõ quá 2.000 ký tự", next="chia thành nhiều thao tác type")
            if a["type"] != "type" or a["text"]: clean.append({k: a[k] for k in ("type", *need[a["type"]])})
        moves = [a for a in clean if a["type"] != "wait"]
        past = [outcome for shot, done, outcome in self.tried if done == moves and before and documents.same_screen(shot, before)] if moves else []
        old = past[-1] if past else ""
        if len(past) > 1 or "không đổi" in old or old and any(DECIDES.match(w.strip("' ")) for w in [*words, *(str(a.get("label") or "") for a in actions)]): return Result("error", f"thao tác y hệt đã làm trên đúng màn hình này ở {old}; lần này CHƯA làm", next=prompts.SAME_ACTION, images=[self.view])
        if moves: self.looked = False
        try: report = await self.helper("gui", 100, actions=clean, base=self.gui_base)
        except (RuntimeError, ValueError) as err: return Result("error", "màn hình không phản hồi", str(err)[:400], next="chờ 2 giây rồi chụp lại bằng actions rỗng")
        local = self.local / "screen.png"
        await self.env.download_file(f"{WORK}/screen.png", local)
        self.screen = picture = documents.Image.open(local).convert("RGB")
        same = before is not None and documents.same_screen(before, picture)
        frozen = same and bool(moves)
        if moves and before and not report["error"]: self.tried.append((before, moves, f"bước {self.step}, " + ("màn hình không đổi" if frozen else "màn hình có đổi")))
        (self.logs_dir / "screens").mkdir(exist_ok=True)
        (self.logs_dir / "screens" / f"{self.step:03d}.png").write_bytes(local.read_bytes())
        if region and not report["error"]:
            self.view, seen = documents.data_url(documents.crop(picture, region)), f"vùng {region} đã phóng to; tọa độ bấm vẫn tính theo toàn màn hình"
            if not same: self.marks = {}  # model chưa thấy số nào của màn hình mới
        else:
            numbered, self.marks = await asyncio.to_thread(documents.number_labels, picture)
            self.view, seen = documents.png_url(numbered), "màn hình hiện tại"
            if self.marks: numbered.save(self.logs_dir / "screens" / f"{self.step:03d}_so.jpg", quality=80)
        did = f"{report['done']} thao tác" + (f" (bấm chữ {', '.join(words)})" if words else "")
        if report["error"]: return Result("error", f"làm được {report['done']}/{report['total']} thao tác", report["error"], next="xem ảnh để biết đang ở đâu rồi làm tiếp", images=[self.view])
        if frozen: return Result("error", f"đã làm {did} nhưng màn hình KHÔNG đổi", next="gọi một thao tác wait 1 giây để xem lại; vẫn không đổi thì bấm trượt hoặc đã cuộn hết: nhìn lại ảnh, bấm bằng mark, đổi điểm bấm hoặc dùng bàn phím, không lặp y nguyên", images=[self.view])
        return Result("ok", f"đã làm {did}, ảnh là {seen}", images=[self.view])

    async def calculate(self, code: str) -> Result:
        if problem := calc_error(code): return Result("error", problem, next="chỉ tính toán thuần, ghi dữ liệu trực tiếp trong code")
        rc, out, _ = await self.execute(code, "py", "python3 -I")
        return Result("error" if rc else "ok", f"code lỗi (mã {rc})" if rc else "đã tính", out, next="sửa rồi chạy lại" if rc else "")

    async def write_output(self, filename: str, content: str) -> Result:
        name = PurePosixPath(filename.removeprefix(checks.OUTPUT).lstrip("/"))
        if ".." in name.parts or not name.name: return Result("error", "tên tệp không hợp lệ", next="chỉ ghi trong /app/output")
        target = f"{checks.OUTPUT}/{name}"
        problems = checks.check_file(target, content.encode(), self.contract)
        if problems: return Result("error", "chưa ghi, nội dung sai khuôn", "\n".join(problems), next="sửa rồi ghi lại")
        local = self.local / "output.tmp"
        local.write_text(content, encoding="utf-8")
        await self.env.exec(f"mkdir -p {shlex.quote(str(PurePosixPath(target).parent))}", timeout_sec=20)
        await self.env.upload_file(local, target)
        if images := await self.look(): return Result("ok", f"đã ghi {target}", next=prompts.LAST_LOOK, images=images)
        return Result("ok", f"đã ghi {target}")

    async def look(self) -> list[str]:
        """Ảnh màn hình để soát lần cuối, gửi kèm kết quả của write_output hoặc finish: bắt model tự đi chụp thì mất thêm hai lượt."""
        if not self.mode.startswith("gui") or self.looked or self.seconds_left() <= config.WRITE_ONLY_SECONDS: return []
        try: images = (await self.gui_action([])).images
        except Exception as err: log.warning("không chụp được màn hình: %s", err); images = []  # tệp kết quả đã ghi xong, không được báo lỗi
        self.looked = bool(images)
        return images

    # ---- kết thúc

    def replaced(self, entry: dict) -> bool:
        """Bản bị từ chối mà sau đó bản sửa cho đúng đối tượng ấy đã ghi được."""
        return entry["state"] in ("failed", "unsent") and not entry["target"].endswith("[]]") and any(e["state"] == "ok" and e["target"] == entry["target"] and e["step"] > entry["step"] for e in self.ledger.values())

    def ledger_text(self) -> str:
        """Sổ ghi web rút gọn, luôn có trong ngữ cảnh sau khi rút lịch sử."""
        if not self.ledger: return ""
        states = [e["state"] for e in self.ledger.values()]
        bad = [f"{e['url']} -> {e['state']} HTTP {e['status']} {e['message'][:100]}" for e in self.ledger.values() if e["state"] != "ok" and not self.replaced(e)]
        return f"{states.count('ok')} yêu cầu đã gửi thành công" + (f"; {len(bad)} mục chưa xong:\n" + "\n".join(bad[:10]) if bad else "")

    async def outputs_ok(self) -> bool:
        """Đã có kết quả dùng được chưa (dùng khi gateway hỏng để quyết định kết thúc hay để kit chạy lại)."""
        return not self.contract.no_output and not await checks.check_outputs(self.env, self.contract, self.before)

    async def finish(self, summary: str) -> Result:
        restored = await checks.restore(self.env, self.before, self.instruction) if self.before and (self.contract.files or self.contract.folders) else []
        errors = await checks.check_outputs(self.env, self.contract, self.before)
        if restored: log.info("đã khôi phục tệp đầu vào: %s", restored)
        errors += [f"yêu cầu chưa thành công: {e['url']} HTTP {e['status']} {e['message'][:120]}" for e in self.ledger.values() if e["state"] in ("failed", "unknown") and not self.replaced(e)][:5] if self.finish_rounds == 0 else []
        unread = [] if self.asked_unread else await self.unread()
        if unread: self.asked_unread = True; errors.append(f"các tệp này chưa thấy được đọc: {unread[:12]}; đọc rồi hãy kết thúc, đã đọc bằng code thì gọi finish lại")
        missing = any(e.startswith("chưa có /") for e in errors)  # còn thiếu tệp kết quả thì chưa có gì để so, lần finish sau mới so
        if not missing and (not self.compared or checks.UNCHANGED in str(self.compared)) and self.seconds_left() > config.WRITE_ONLY_SECONDS and (changed := await checks.changed_books(self.env, self.contract, self.before, self.instruction)) and changed != self.compared: self.compared = changed; errors += changed
        if self.mode == "web" and not self.asked_write and not any(e["state"] == "ok" for e in self.ledger.values()): self.asked_write = True; errors.append(prompts.NOTHING_SENT)
        images = []
        if self.mode.startswith("gui") and not self.asked_write and not self.looked: self.asked_write = True; images = await self.look(); errors.append(prompts.LAST_LOOK)
        if errors and self.finish_rounds < config.MAX_CHECK_ROUNDS and self.seconds_left() > config.WRITE_ONLY_SECONDS:
            self.finish_rounds += 1
            return Result("error", "chưa kết thúc được", "\n".join(f"- {e}" for e in errors[:12]), next="sửa đúng các chỗ trên rồi gọi finish", images=images)
        if not errors and not self.reviewed and self.review != "off" and self.contract.files and self.seconds_left() > config.WARN_SECONDS:
            self.reviewed = True
            if doubts := await self.last_look(summary): return doubts
        return Result("ok", "hoàn thành" + (f", còn lỗi: {errors[:3]}" if errors else ""), done=True)

    async def unread(self) -> list[str]:
        """Tài liệu đầu vào chưa từng xuất hiện trong lệnh hay kết quả nào, và tệp trên web chưa tải về lần nào (chỉ thấy tên trong danh sách thì chưa tính là đọc)."""
        if self.mode.startswith("gui"): return []
        inputs = [PurePosixPath(p) for _, p in self.app_files if not p.startswith(checks.OUTPUT + "/")]
        named = [str(p) for p in inputs if str(p) in self.contract.mentioned or p.suffix.lower() in DOC_TYPES]
        folders = {str(PurePosixPath(*p.parts[:3])): None for p in inputs if len(p.parts) > 3 and p.suffix.lower() not in DOC_TYPES}  # nhật ký, cấu hình, gói sao lưu: code thường mở cả thư mục mà không nêu tên từng tệp
        opened = set(((await self.env.exec(f"ls {WORK}/files 2>/dev/null", timeout_sec=20)).stdout or "").split()) if self.web_files else set()
        return [p for p in named if PurePosixPath(p).name not in self.seen_text] + [f"mọi tệp trong {d}/" for d in folders if d not in self.seen_text] + [url for url, name in self.web_files.items() if name not in opened]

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

