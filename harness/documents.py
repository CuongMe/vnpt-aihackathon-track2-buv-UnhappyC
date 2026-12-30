"""Đọc tài liệu trong container harness: PDF có chữ, bản scan, ảnh chụp, docx, xlsx, tệp nén.

Phần nặng CPU là hàm thường, nơi gọi bọc bằng asyncio.to_thread. Chỉ read_scans gọi model.
"""
import asyncio, base64, gzip, io, json, logging, re, shutil, subprocess, tarfile, threading, zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from xml.etree import ElementTree

import openpyxl, pdfplumber, pypdfium2
from openpyxl.utils import get_column_letter
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from . import config
from .helpers import note_values, strip_accents
from .model import ContextOverflow, Gateway, GatewayDown, image_tokens

log = logging.getLogger("harness")
logging.getLogger("pdfminer").setLevel(logging.ERROR)
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
ARCHIVE = (".zip", ".tar", ".tar.gz", ".tgz")
MAX_MEMBERS, MAX_UNPACKED = 300, 500_000_000  # liệt kê .tar.gz là phải giải nén cả gói trong bộ nhớ đệm, nên dừng sau từng này byte
_pdfium = threading.Lock()  # PDFium không an toàn khi nhiều luồng cùng gọi


@dataclass
class Page:
    source: str
    number: int
    total: int
    text: str = ""
    image: Image.Image | None = None
    blank: bool = False
    drawn: bool = False  # trang có chữ nhưng kèm hình (dấu, chữ ký, tích) mà lớp chữ không thể hiện

    @property
    def picture(self) -> Image.Image:
        """Ảnh của trang, chỉ gọi khi đã biết trang có ảnh."""
        if self.image is None: raise ValueError(f"{self.label} không có ảnh")
        return self.image

    @property
    def label(self) -> str: return f"{self.source} trang {self.number}/{self.total}" if self.total > 1 else self.source


# ---------------------------------------------------------------- PDF có lớp chữ

def _struck(word: dict, bars: list[dict]) -> bool:
    """Chữ bị gạch ngang: có nét mảnh nằm ngang đi qua khoảng giữa thân chữ và phủ phần lớn bề rộng."""
    height, width = word["bottom"] - word["top"], word["x1"] - word["x0"]
    return any(min(b["x1"], word["x1"]) - max(b["x0"], word["x0"]) >= 0.6 * width and word["top"] + 0.3 * height < (b["top"] + b["bottom"]) / 2 < word["bottom"] - 0.25 * height for b in bars)


def _join(words: list[dict], bars: list[dict]) -> str:
    """Ghép các chữ thành dòng, đánh dấu đoạn bị gạch ngang."""
    lines: list[list[dict]] = []
    for word in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if lines and abs(lines[-1][-1]["top"] - word["top"]) <= 3.5: lines[-1].append(word)
        else: lines.append([word])
    out = []
    for line in lines:
        parts, open_mark = [], False
        for word in sorted(line, key=lambda w: w["x0"]):
            struck = _struck(word, bars)
            if struck != open_mark: parts.append("[GẠCH:" if struck else "]"); open_mark = struck
            parts.append(word["text"])
        out.append(" ".join(parts + ["]"] * open_mark).replace(" ]", "]"))
    return "\n".join(out)


def _within(item: dict, box, pad: float = 1) -> bool: return box[0] - pad <= (item["x0"] + item["x1"]) / 2 <= box[2] + pad and box[1] - pad <= (item["top"] + item["bottom"]) / 2 <= box[3] + pad


def _mark(shapes: list[dict]) -> str:
    """Đọc ký hiệu vẽ bằng nét trong một ô không có chữ: nét gãy 3 điểm là ✓, hai nét chéo ngược chiều là ✗."""
    slanted = [s for s in shapes if s["object_type"] == "line" and abs(s["x1"] - s["x0"]) > 1.5 and abs(s["bottom"] - s["top"]) > 1.5]
    down = [(s["pts"][0][0] - s["pts"][-1][0]) * (s["pts"][0][1] - s["pts"][-1][1]) > 0 for s in slanted]
    if len(slanted) == 2 and down[0] != down[1]: return "[✗]"
    bent = [s for s in shapes if s["object_type"] == "curve" and len(s["pts"]) == 3]
    return "[✓]" if len(bent) == 1 and not slanted else "[HÌNH VẼ]" if shapes else ""


def _page_text(page) -> tuple[str, bool]:
    """Chữ của một trang PDF theo thứ tự đọc; bảng ghi thành từng dòng | ô | ô |; chữ xoay (dấu chìm) ghi riêng.

    Trả thêm cờ "có hình": trang có ảnh, dấu hay nét vẽ mà phần chữ không diễn tả được.
    """
    words = page.extract_words(keep_blank_chars=False, use_text_flow=False)
    bars = [b for b in [*page.lines, *page.rects] if abs(b["bottom"] - b["top"]) < 2.5 and b["x1"] - b["x0"] > 6]
    upright = [w for w in words if w.get("upright", True)]
    blocks, inside, shapes, used = [], set(), [*page.curves, *(b for b in page.lines if b["x1"] - b["x0"] < 40 and b["bottom"] - b["top"] < 40)], 0
    for table in page.find_tables():
        rows = []
        for row in table.rows:
            cells = []
            for cell in row.cells:
                picked = [i for i, w in enumerate(upright) if cell and i not in inside and _within(w, cell)]
                inside.update(picked)
                drawn = [s for s in shapes if cell and not picked and _within(s, cell, -1)]
                used += sum(s["object_type"] == "curve" for s in drawn)
                cells.append(_join([upright[i] for i in picked], bars).replace("-\n", "-").replace("\n", " ") or _mark(drawn))
            if any(cells): rows.append("| " + " | ".join(cells) + " |")
        if rows: blocks.append((table.bbox[1], "\n".join(rows)))
    free = [w for i, w in enumerate(upright) if i not in inside]
    marks = sorted(top for top, _ in blocks)
    for low, high in zip([-1e9, *marks], [*marks, 1e9]):  # chữ nằm giữa các bảng giữ đúng vị trí
        part = [w for w in free if low <= w["top"] < high]
        if part: blocks.append((part[0]["top"] if low < 0 else low + 0.1, _join(part, bars)))
    turned = "".join(c["text"] for c in page.chars if not c.get("upright", True)).strip()
    text = "\n".join(text for _, text in sorted(blocks, key=lambda b: b[0])) + (f"\n[CHỮ XOAY/ĐÓNG CHÌM: {turned}]" if turned else "")
    big = [c for c in page.curves if c["x1"] - c["x0"] > 6 and c["bottom"] - c["top"] > 6]  # nét nhỏ là dấu đầu dòng, viền nét đứt
    loose = sum(not any(_within(w, (c["x0"], c["top"], c["x1"], c["bottom"])) for w in words) for c in big) - used  # nền tô sau chữ không tính
    return text, bool(page.images) or "[HÌNH VẼ]" in text or loose > 3


# ---------------------------------------------------------------- ảnh

def trim(image: Image.Image) -> tuple[Image.Image, bool]:
    """Cắt lề trắng của trang scan. Trả (ảnh, trang trắng hay không)."""
    gray = ImageOps.exif_transpose(image).convert("L")
    small = gray.resize((max(1, gray.width // 8), max(1, gray.height // 8)), Image.Resampling.BOX)
    values = small.tobytes()  # ảnh xám 8 bit: mỗi điểm một byte
    limit = sorted(values)[int(len(values) * 0.8)] - 14  # sáng hơn mức này coi là nền giấy
    ink = small.point([255 * (v < limit) for v in range(256)])
    box, amount = ink.getbbox(), sum(v < limit for v in values)
    if not box or amount < 12: return image, True
    pad = 3
    area = (max(0, box[0] - pad) * 8, max(0, box[1] - pad) * 8, min(small.width, box[2] + pad) * 8, min(small.height, box[3] + pad) * 8)
    return ImageOps.exif_transpose(image).crop(area), False


def enlarge_photo(image: Image.Image, longest: int = 1300) -> Image.Image:
    """Ảnh chụp nhỏ: cắt lấy tờ giấy sáng trên nền tối, rồi phóng to, vì chữ cao 10 điểm ảnh thì khó đọc dấu. Không thấy rõ tờ giấy, hoặc ngoài tờ giấy còn chữ sáng, thì giữ nguyên ảnh."""
    small = image.convert("L").resize((max(1, image.width // 8), max(1, image.height // 8)), Image.Resampling.BOX).filter(ImageFilter.MedianFilter(5))
    values = sorted(small.tobytes())
    low, high = values[len(values) // 20], values[len(values) * 19 // 20]
    box = small.point([255 * (v > low + (high - low) // 4) for v in range(256)]).getbbox() if high - low > 80 else None  # ngưỡng thấp vì phần giấy nằm trong bóng tay vẫn là giấy
    if not (box and 0.1 < (box[2] - box[0]) * (box[3] - box[1]) / (small.width * small.height) < 0.9): return image
    area, rest = (max(0, box[0] - 1) * 8, max(0, box[1] - 1) * 8, min(image.width, (box[2] + 1) * 8), min(image.height, (box[3] + 1) * 8)), image.convert("L")
    rest.paste(0, area)
    if sum(rest.histogram()[(low + high) // 2:]) > 40: return image  # chữ trắng trên nền màu
    image = image.crop(area)
    zoom = min(3.0, longest / max(image.size))
    return image.resize((int(image.width * zoom), int(image.height * zoom)), Image.Resampling.LANCZOS) if zoom > 1 else image


def crop(image: Image.Image, region: list[float]) -> Image.Image:
    """Cắt vùng [trái, trên, phải, dưới], phóng to để đọc chữ nhỏ. Nhận tỉ lệ 0..1 lẫn phần nghìn 0..1000, là thang model quen dùng."""
    scale = 1000 if max(region) > 1 else 1
    x0, y0, x1, y1 = (min(1.0, max(0.0, float(v) / scale)) for v in region)
    part = image.crop((int(x0 * image.width), int(y0 * image.height), max(int(x1 * image.width), int(x0 * image.width) + 8), max(int(y1 * image.height), int(y0 * image.height) + 8)))
    zoom = min(3.0, 1600 / max(part.size))
    return part.resize((int(part.width * zoom), int(part.height * zoom)), Image.Resampling.LANCZOS) if zoom > 1 else part


def data_url(image: Image.Image, longest: int = 1700) -> str:
    """Ảnh thành data URL JPEG (nhẹ hơn PNG nhiều lần với ảnh scan)."""
    if max(image.size) > longest: image = image.copy(); image.thumbnail((longest, longest), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()


def png_url(image: Image.Image) -> str:
    """Ảnh thành data URL PNG, giữ nguyên nét chữ nhỏ của ảnh chụp màn hình."""
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def image_part(url: str) -> dict: return {"type": "image_url", "image_url": {"url": url}}


# ---------------------------------------------------------------- nạp tệp

def load_pages(path: Path, source: str, only: set[int] | None = None, as_image: bool = False, dpi: int = config.RENDER_DPI) -> list[Page]:
    """Nạp một tệp thành các trang; trang scan có `image`, trang có chữ có `text`."""
    kind = path.suffix.lower()
    if kind in (".zip", ".tar", ".tgz", ".gz") and (members := archive_text(path)): return [Page(source, 1, 1, members)]
    if kind == ".gz": return [Page(source, 1, 1, gzip.decompress(path.read_bytes()).decode("utf-8", "replace"))]
    if kind in IMAGE_TYPES:
        image, blank = trim(Image.open(path))
        return [Page(source, 1, 1, image=image if blank else enlarge_photo(image), blank=blank)]
    if kind == ".docx": return [Page(source, 1, 1, docx_text(path))]
    if kind in (".xlsx", ".xlsm"): return [Page(source, 1, 1, xlsx_text(path))]
    if kind != ".pdf": return [Page(source, 1, 1, path.read_bytes().decode("utf-8-sig", "backslashreplace"))]
    pages = []
    with _pdfium, pdfplumber.open(path) as pdf:
        doc, total = pypdfium2.PdfDocument(path), len(pdf.pages)
        try:
            for i, page in enumerate(pdf.pages, 1):
                if only and i not in only: continue
                has_text = len(page.chars) >= 20
                text, drawn = _page_text(page) if has_text else ("", False)
                item = Page(source, i, total, text, drawn=drawn)
                if as_image or drawn or not has_text: item.image, item.blank = trim(doc[i - 1].render(scale=dpi / 72).to_pil())  # pyright: ignore[reportArgumentType]  (thư viện nhận số thực, khai kiểu sai)
                item.blank = item.blank and not has_text
                pages.append(item)
                page.close()
        finally: doc.close()
    return pages


def archive_text(path: Path) -> str:
    """Tên và cỡ các tệp bên trong .zip, .tar, .tar.gz; không giải nén ra đĩa. Tệp .gz không phải gói nhiều tệp thì trả rỗng để đọc như chữ."""
    rows, size, note = [], 0, ""
    try:
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as pack: rows = [f"{m.filename} ({m.file_size:,}B)" for m in pack.infolist()]
        else:
            with tarfile.open(path) as pack:
                for m in pack:
                    rows.append(m.name + ("/" if m.isdir() else f" ({m.size:,}B)")); size += m.size
                    if size > MAX_UNPACKED: note = "\n… gói quá lớn, xem phần còn lại bằng run_code"; break
    except Exception as err: note = f"\n! gói hỏng sau {len(rows)} mục: {type(err).__name__} {err}"  # zlib, EOF, CRC, tarfile: mỗi kiểu hỏng ném một loại lỗi
    if not rows and path.suffix.lower() == ".gz": return ""
    return f"(tệp nén, {len(rows)} mục, chưa kiểm checksum; muốn đọc bên trong thì giải nén vào /tmp/work bằng run_code)\n" + "\n".join(rows[:MAX_MEMBERS]) + (f"\n… còn {len(rows) - MAX_MEMBERS} mục" if len(rows) > MAX_MEMBERS else "") + note


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_text(path: Path) -> str:
    """Chữ của tệp Word theo thứ tự, bảng theo dòng, đoạn gạch ngang được đánh dấu. Chữ đã xóa bằng track changes không lấy."""
    def paragraph(node) -> str:
        out = ""
        for run in node.iter(f"{W}r"):
            text = "".join(t.text or "" if t.tag == f"{W}t" else "\t" if t.tag == f"{W}tab" else "\n" if t.tag == f"{W}br" else "" for t in run)
            strike = next((s for s in run.iter() if s.tag in (f"{W}strike", f"{W}dstrike") and s.get(f"{W}val", "1") not in ("0", "false")), None) if text.strip() else None
            out += f"[GẠCH: {text}]" if strike is not None else text
        return out
    with zipfile.ZipFile(path) as z: body = ElementTree.fromstring(z.read("word/document.xml")).find(f"{W}body")
    lines = []
    for node in body if body is not None else []:
        if node.tag == f"{W}p": lines.append(paragraph(node))
        if node.tag == f"{W}tbl": lines += ["| " + " | ".join(" ".join(paragraph(p) for p in cell.iter(f"{W}p")) for cell in row.iter(f"{W}tc")) + " |" for row in node.iter(f"{W}tr")]
    return "\n".join(line for line in lines if line.strip())


TAIL_ROW = re.compile(r"='\W*(tổng|cộng|ghi chú|lưu ý|chú thích)\b", re.I)


def xlsx_text(path: Path, rows: int = 25) -> str:
    """Tổng quan bảng tính: sheet, kích thước, vài dòng đầu kèm tọa độ, ô gộp, chỗ bị ẩn, ghi chú ô, mọi giá trị của cột chữ tự do."""
    book, out = openpyxl.load_workbook(path), []
    for sheet in book.worksheets:
        out.append(f"SHEET {sheet.title!r} {sheet.dimensions}" + (" (ẨN)" if sheet.sheet_state != "visible" else ""))
        if sheet.merged_cells.ranges: out.append("  ô gộp: " + ", ".join(str(r) for r in list(sheet.merged_cells.ranges)[:20]))
        hidden = [k for k, d in sheet.row_dimensions.items() if d.hidden], [k if d.max in (None, d.min) else f"{k}:{get_column_letter(d.max)}" for k, d in sheet.column_dimensions.items() if d.hidden][:20]  # các cột ẩn liền nhau được lưu gộp thành một mục
        if any(hidden): out.append(f"  {len(hidden[0])} dòng ẩn {hidden[0][:20]}, cột ẩn {hidden[1]}")
        lines = [" ".join(f"{c.coordinate}={c.value!r}" + (f" [ghi chú: {c.comment.text}]" if c.comment else "") for c in row if c.value is not None) for row in sheet.iter_rows()]
        out += [f"  {line[:900]}" for line in lines[:rows] if line]
        if sheet.max_row > rows:
            out.append(f"  … còn {sheet.max_row - rows} dòng, đọc bằng openpyxl trong run_code")
            marked = [line for above, line in zip(lines[rows - 1:], lines[rows:]) if line and (not above or TAIL_ROW.search(line))]  # khối mới sau dòng trống, dòng tổng, ghi chú cuối bảng
            out += [f"  {line[:200]}" for line in dict.fromkeys([*marked[:4], *[line for line in lines[rows:] if line][-1:]])]
        for column in sheet.iter_cols(values_only=True): out += [f"  {text}" for i, name in enumerate(column[:40]) if (i < 6 or column[i - 1] is None) and (text := note_values(name, column[i + 1:]))][:1]  # dưới dòng 6 là tiêu đề của bảng thứ hai, phía trên nó phải trống
    return "\n".join(out)


# ---------------------------------------------------------------- OCR trên CPU, đối chiếu số với lớp model

def tesseract(image: Image.Image, *options: str) -> str:
    """Đọc chữ in bằng Tesseract nếu máy có; không có hoặc lỗi thì trả rỗng, lớp model vẫn chạy."""
    if not shutil.which("tesseract"): return ""
    buffer = io.BytesIO()
    image.convert("L").save(buffer, "PNG")
    try: return subprocess.run(["tesseract", "-", "-", "-l", "vie", *options], input=buffer.getvalue(), capture_output=True, timeout=30, env={"OMP_THREAD_LIMIT": "1", "PATH": "/usr/bin:/usr/local/bin"}).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError): return ""


def ocr(image: Image.Image) -> str: return tesseract(image, "--psm", "4")


def codes(text: str) -> set[str]:
    """Các số và mã từ 4 chữ số trở lên, bỏ dấu ngăn cách, để so hai cách đọc."""
    return {re.sub(r"\D", "", m) for m in re.findall(r"\d[\d.,/-]*\d", text) if len(re.sub(r"\D", "", m)) >= 4}


# ---------------------------------------------------------------- đánh số lên chữ trên ảnh chụp màn hình

NUMERIC = re.compile(r"[\d.,:/%+()\s₫đ-]+")  # số tiền, ngày, số lượng: không đánh số, tránh đọc nhầm số đánh dấu vào dữ liệu


def read_labels(image: Image.Image) -> list[tuple[str, tuple[int, int, int, int]]]:
    """Các cụm chữ Tesseract đọc được kèm khung (trái, trên, phải, dưới). Phóng to gấp đôi vì chữ giao diện nhỏ; chữ cách xa nhau trên một dòng là hai ô khác nhau."""
    big, labels, before = image.resize((image.width * 2, image.height * 2), Image.Resampling.LANCZOS), [], None
    for row in tesseract(big, "--psm", "11", "tsv").splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) < 12 or float(cells[10]) < 40 or not cells[11].strip(): continue
        x, y, w, h = (int(v) // 2 for v in cells[6:10])
        if labels and cells[2:5] == before and x - labels[-1][1][2] < max(h, labels[-1][1][3] - labels[-1][1][1]):
            text, (x0, y0, x1, y1) = labels[-1]
            labels[-1] = (f"{text} {cells[11]}", (x0, min(y0, y), max(x1, x + w), max(y1, y + h)))
        else: labels.append((cells[11], (x, y, x + w, y + h)))
        before = cells[2:5]
    return [(text, box) for text, box in labels if re.search(r"\w", text) and not NUMERIC.fullmatch(text) and 5 <= box[3] - box[1] <= 60]


def flatten(image: Image.Image) -> Image.Image:
    """Đưa mọi chữ về chữ tối trên nền trắng bằng cách lấy chênh lệch với nền quanh nó. Tesseract hay bỏ qua chữ trắng trên nút xanh, menu nền tối, dòng đang chọn."""
    gray = image.convert("L")
    return ImageChops.invert(ImageChops.difference(gray, gray.filter(ImageFilter.MedianFilter(13))))


def find_labels(image: Image.Image) -> list[tuple[str, tuple[int, int, int, int]]]:
    """Các cụm chữ trên màn hình: đọc ảnh gốc, rồi thêm những chữ chỉ thấy ở ảnh đã làm phẳng nền."""
    def overlap(a, b) -> bool: return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])
    with ThreadPoolExecutor(2) as pool: plain, flat = pool.map(read_labels, (image, flatten(image)))
    extra = [(text, box) for text, box in flat if len(re.findall(r"\w", text)) > 1 and not any(overlap(box, seen) for _, seen in plain)]
    return sorted(plain + extra, key=lambda item: ((item[1][1] + item[1][3]) // 24, item[1][0]))


def find_marks(label: str, marks: dict[str, tuple[int, int, str]]) -> list[str]:
    """Các số mang đúng chữ `label`; không có thì các số có chữ gần giống, vì OCR hay sai dấu hoặc gộp cả dòng."""
    def clean(text: str) -> str: return re.sub(r"[\W_]", "", strip_accents(text))
    def close(a: str, b: str) -> bool:
        if not a or not b or "khong" in (a.removesuffix(b), b.removesuffix(a)): return False  # "Duyệt" và "Không duyệt" ngược nghĩa nhau
        if a in b or (len(b) > 3 and b in a): return True
        return not re.search(r"\d", a + b) and SequenceMatcher(None, a, b).ratio() >= 0.7  # mã khác nhau một chữ số là hai bản ghi khác nhau
    want, words = clean(label), {n: clean(word) for n, (*_, word) in marks.items()}
    return [n for n, word in words.items() if word == want] or [n for n, word in words.items() if close(want, word)]


def same_screen(a: Image.Image, b: Image.Image) -> bool:
    """Hai ảnh chụp là cùng một màn hình: giống từng điểm ảnh, hoặc chỉ khác con trỏ nhấp nháy trong ô nhập (nét dọc rộng tối đa 2 điểm ảnh)."""
    box = ImageChops.difference(a, b).getbbox() if a.size == b.size else (0, 0, *a.size)
    return not box or (box[2] - box[0] <= 2 and box[3] - box[1] <= 40)


def number_labels(image: Image.Image) -> tuple[Image.Image, dict[str, tuple[int, int, str]]]:
    """Vẽ số cạnh từng cụm chữ trên bản sao của ảnh. Trả ảnh và bảng số -> (x, y, chữ).

    Số chỉ đặt vào chỗ nền trơn, sát chữ của nó và cách xa chữ khác; chữ trong nút hẹp thì đặt ngay dưới hoặc trên nút. Không còn chỗ như vậy thì cụm chữ đó không có số.
    """
    out, marks, labels = image.convert("RGB"), {}, find_labels(image)
    pen = ImageDraw.Draw(out)
    for size, digit, guard, faint in ((11, 7, 8, 40), (9, 5, 3, 64)):  # lượt hai chỉ cho mã bản ghi trong bảng dày: số nhỏ hơn, sát hơn, được đè đường kẻ nhạt, vì bấm lệch một hàng là sai bản ghi
        font, high, left = ImageFont.load_default(size), size + 1, []
        for text, (x0, y0, x1, y1) in labels:
            number = str(len(marks) + 1)
            wide, top = digit * len(number) + 3, (y0 + y1 - high) // 2
            near = [(x0 - wide - 2, top, -guard, 0), (x1 + 2, top, guard, 0), (x0, y0 - high - 2, 0, -4), (x0, y1 + 2, 0, 4)]
            outside = [(x0, y, 0, 0) for gap in (8, 11, 14) for y in (y1 + gap, y0 - high - gap)]
            for x, y, dx, dy in near + outside:
                area = (x + min(dx, 0), y + min(dy, 0), x + wide + max(dx, 0), y + high + max(dy, 0))
                if area[0] < 0 or area[1] < 0 or area[2] > out.width or area[3] > out.height: continue
                low, bright = out.crop(area).convert("L").getextrema()
                if bright - low > faint: continue  # đè lên chữ, ô tích, đường kẻ đậm hoặc số khác  # pyright: ignore[reportOperatorIssue]
                pen.rectangle((x, y, x + wide - 1, y + high - 1), fill="yellow"); pen.text((x + 2, y - 1), number, fill="red", font=font)
                marks[number] = ((x0 + x1) // 2, (y0 + y1) // 2, text)
                break
            else:
                if re.search(r"\d{2}", text): left.append((text, (x0, y0, x1, y1)))
        labels = left
    return out, marks


# ---------------------------------------------------------------- đọc nhiều trang bằng model

READER_PROMPT = """Bạn là máy chép tài liệu tiếng Việt. Chép NGUYÊN VĂN chữ trên từng ảnh, đúng dấu, đúng chữ số, không tóm tắt, không suy đoán, không sửa lỗi của bản gốc.
- Bảng: mỗi hàng một dòng, các ô ngăn bằng |, giữ đủ cột kể cả ô trống.
- Ký hiệu phải ghi rõ ngay tại chỗ: [✓] ô được tích, [✗] ô bị gạch chéo, [ ] ô trống, [GẠCH: ...] chữ bị gạch ngang, [DẤU: chữ trên con dấu], [KÝ: tên nếu đọc được], [VIẾT TAY: ...], [MỜ] chỗ không đọc được.
- Hai hàng gần giống nhau vẫn chép cả hai, kèm đúng ký hiệu của từng hàng.
- printed_page là số trang in trên giấy (ví dụ "3/4"), không có thì để rỗng."""
READER_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["pages"], "properties": {"pages": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["index", "printed_page", "text"], "properties": {"index": {"type": "integer"}, "printed_page": {"type": "string"}, "text": {"type": "string"}}}}}}


async def _read_group(gateway: Gateway, pages: list[Page], zoom: float = 1) -> dict[int, str]:
    """Một request đọc vài trang, trả {vị trí trang trong nhóm: chữ}; trang model bỏ sót thì không có trong kết quả."""
    content: list[dict] = [{"type": "text", "text": f"Có {len(pages)} ảnh, index từ 1. Trả JSON {{\"pages\": [{{\"index\", \"printed_page\", \"text\"}}]}}."}]
    for i, page in enumerate(pages, 1):
        image = page.picture if zoom == 1 else page.picture.resize((int(page.picture.width * zoom), int(page.picture.height * zoom)), Image.Resampling.LANCZOS)
        content += [{"type": "text", "text": f"Ảnh index {i}:"}, image_part(await asyncio.to_thread(data_url, image, 2_200))]
    reply, _ = await gateway.chat(config.ROLES["reader"], [{"role": "system", "content": READER_PROMPT}, {"role": "user", "content": content}], schema=READER_SCHEMA, max_tokens=8_192, purpose="read")
    raw, out = re.sub(r"^```(?:json)?\s*|\s*```$", "", reply.text.strip()), {}
    try: items = json.loads(raw, strict=False)["pages"]
    except (ValueError, KeyError, TypeError): items = [{"index": 1, "text": raw}] if len(pages) == 1 else []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not str(item.get("index")).isdigit() or not 1 <= int(item["index"]) <= len(pages): continue
        printed = str(item.get("printed_page") or "").strip()
        out[int(item["index"]) - 1] = (f"(số trang in: {printed})\n" if printed else "") + str(item.get("text", "")).strip()
    return out


def group_pages(pages: list[Page]) -> list[list[Page]]:
    """Gom trang thành từng request, chặn theo số trang và theo token ảnh (trang đặc chữ cho ra nhiều chữ)."""
    groups, tokens = [], 0
    for page in pages:
        size = image_tokens(data_url(page.picture))
        if not groups or len(groups[-1]) >= config.PAGES_PER_REQUEST or tokens + size > config.GROUP_IMAGE_TOKENS: groups.append([]); tokens = 0
        groups[-1].append(page); tokens += size
    return groups


async def read_scans(gateway: Gateway, pages: list[Page], seconds: float) -> list[str]:
    """Điền `text` cho các trang ảnh. Trả các cảnh báo: trang chưa đọc được, số mà các lần đọc không khớp."""
    todo, warnings = [p for p in pages if p.image is not None and not p.blank], []
    gate = asyncio.Semaphore(2)  # container vòng 2 có 2 vCPU

    async def read(items: list[Page]) -> None:
        try: texts = await _read_group(gateway, items)
        except ContextOverflow: texts = {}
        for i, page in enumerate(items):
            page.text = texts.get(i) or ((await _read_group(gateway, [page])).get(0, "") if len(items) > 1 else "")

    async def doubt(page: Page) -> set[str]:
        async with gate: seen = codes(await asyncio.to_thread(ocr, page.picture))
        return codes(page.text) - seen if seen else set()

    async def recheck(items: list[Page]) -> None:
        for i, text in (await _read_group(gateway, items, 1.5)).items():
            odd = codes(items[i].text) ^ codes(text)
            if odd: warnings.append(f"{items[i].label}: hai lần đọc khác nhau ở {sorted(odd)[:6]}, xem lại bằng read_document với as_image=true")

    try:
        async with asyncio.timeout(seconds):
            done = await asyncio.gather(*(read(g) for g in await asyncio.to_thread(group_pages, todo)), return_exceptions=True)
            for err in done:
                if isinstance(err, GatewayDown) and not any(p.text for p in todo): raise err
                if isinstance(err, BaseException): warnings.append(f"một nhóm trang lỗi: {err}"[:200])
            if shutil.which("tesseract"):
                read_pages = [p for p in todo if codes(p.text)]
                odd_pages = [p for p, odd in zip(read_pages, await asyncio.gather(*(doubt(p) for p in read_pages))) if odd]
                await asyncio.gather(*(recheck(g) for g in group_pages(odd_pages)), return_exceptions=True)
    except TimeoutError: warnings.append("hết giờ đọc tài liệu")
    missing = [p.label for p in todo if not p.text]
    if missing: warnings.append(f"chưa đọc được {len(missing)} trang: {missing[:12]}, gọi lại read_document với đúng các trang này")
    return warnings


def total_image_tokens(pages: list[Page]) -> int: return sum(image_tokens(data_url(p.picture)) for p in pages if p.image is not None and not p.blank)
