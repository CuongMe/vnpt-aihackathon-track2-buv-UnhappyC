"""Đọc tài liệu trong container harness: PDF có chữ, bản scan, ảnh chụp, docx, xlsx, tệp nén.

Phần nặng CPU là hàm thường, nơi gọi bọc bằng asyncio.to_thread. Chỉ read_scans gọi model.
"""
import asyncio, base64, gzip, io, json, logging, re, shutil, subprocess, threading, zipfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import NamedTuple
from xml.etree import ElementTree

import openpyxl, pdfplumber, pypdfium2
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from . import config
from .helpers import note_values, strip_accents
from .model import ContextOverflow, Gateway, GatewayDown, image_tokens

log = logging.getLogger("harness")
logging.getLogger("pdfminer").setLevel(logging.ERROR)
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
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
    if kind == ".gz": return [Page(source, 1, 1, gzip.decompress(path.read_bytes()).decode("utf-8", "replace"))]
    if kind in IMAGE_TYPES:
        image, blank = trim(Image.open(path))
        return [Page(source, 1, 1, image=image, blank=blank)]
    if kind == ".docx": return [Page(source, 1, 1, docx_text(path))]
    if kind in (".xlsx", ".xlsm"): return [Page(source, 1, 1, xlsx_text(path))]
    if kind != ".pdf": return [Page(source, 1, 1, path.read_bytes().decode("utf-8-sig", "replace"))]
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


def xlsx_text(path: Path, rows: int = 25) -> str:
    """Tổng quan bảng tính: sheet, kích thước, vài dòng đầu kèm tọa độ, ô gộp, chỗ bị ẩn, ghi chú ô, mọi giá trị của cột chữ tự do."""
    book, out = openpyxl.load_workbook(path), []
    for sheet in book.worksheets:
        out.append(f"SHEET {sheet.title!r} {sheet.dimensions}" + (" (ẨN)" if sheet.sheet_state != "visible" else ""))
        if sheet.merged_cells.ranges: out.append("  ô gộp: " + ", ".join(str(r) for r in list(sheet.merged_cells.ranges)[:20]))
        hidden = [k for k, d in sheet.row_dimensions.items() if d.hidden][:20], [k for k, d in sheet.column_dimensions.items() if d.hidden][:20]
        if any(hidden): out.append(f"  dòng ẩn {hidden[0]}, cột ẩn {hidden[1]}")
        for row in sheet.iter_rows(max_row=min(sheet.max_row, rows)):
            cells = [f"{c.coordinate}={c.value!r}" + (f" [ghi chú: {c.comment.text}]" if c.comment else "") for c in row if c.value is not None]
            if cells: out.append("  " + " ".join(cells)[:900])
        if sheet.max_row > rows: out.append(f"  … còn {sheet.max_row - rows} dòng, đọc bằng openpyxl trong run_code")
        for column in sheet.iter_cols(values_only=True): out += [f"  {text}" for i, name in enumerate(column[:6]) if (text := note_values(name, column[i + 1:]))][:1]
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


def text_lines(image: Image.Image, zoom: int = 2) -> list[str]:
    """Các dòng chữ Tesseract đọc chắc, bỏ dòng rác (biểu tượng, dòng bị cắt nửa ở mép màn hình)."""
    lines: dict[tuple, list] = {}
    for row in tesseract(image.resize((image.width * zoom, image.height * zoom), Image.Resampling.LANCZOS), "--psm", "4", "tsv").splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) == 12 and cells[11].strip(): lines.setdefault(tuple(cells[1:5]), []).append((cells[11], float(cells[10])))
    return [" ".join(w for w, _ in words) for words in lines.values() if sum(sure for _, sure in words) >= 75 * len(words) and len(plain("".join(w for w, _ in words))) >= 6]


def merge_lines(have: list[str], new: list[str]) -> list[str]:
    """Ghép các dòng của màn hình mới cuộn vào bản đã chép: dòng trùng giữ bản dài hơn, dòng mới chèn ngay sau dòng trùng đứng trước nó."""
    out, at = list(have), len(have)
    for line in new:
        a = plain(line)
        same = next((i for i, old in enumerate(out) if a in plain(old) or plain(old) in a or SequenceMatcher(None, a, plain(old), autojunk=False).ratio() >= 0.85), None)
        if same is None: out.insert(at, line); at += 1
        else: out[same] = max(out[same], line, key=len); at = same + 1
    return out


def codes(text: str) -> set[str]:
    """Các số và mã từ 4 chữ số trở lên, bỏ dấu ngăn cách, để so hai cách đọc."""
    return {re.sub(r"\D", "", m) for m in re.findall(r"\d[\d.,/-]*\d", text) if len(re.sub(r"\D", "", m)) >= 4}


# ---------------------------------------------------------------- đánh số lên chữ trên ảnh chụp màn hình

NUMERIC = re.compile(r"[\d.,:/%+()\s₫đ-]+")  # số tiền, ngày, số lượng: không vẽ số bên cạnh, tránh đọc nhầm số đánh dấu vào dữ liệu


Box = tuple[int, int, int, int]  # trái, trên, phải, dưới
Label = tuple[str, Box, float]  # chữ, khung chữ, độ tin cậy trung bình của Tesseract (0..100)


def read_labels(image: Image.Image) -> list[Label]:
    """Các cụm chữ Tesseract đọc được. Phóng to gấp đôi vì chữ giao diện nhỏ; chữ cách xa nhau trên một dòng là hai ô khác nhau."""
    big, labels, before = image.resize((image.width * 2, image.height * 2), Image.Resampling.LANCZOS), [], None
    for row in tesseract(big, "--psm", "11", "tsv").splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) == 12 and re.fullmatch(r"[|¦›»>]+", cells[11].strip()): before = None  # dấu ngăn các mục menu: chữ hai bên là hai chỗ bấm khác nhau
        if len(cells) < 12 or float(cells[10]) < 40 or not re.search(r"[^|¦›»>\s]", cells[11]): continue
        x, y, w, h = (int(v) // 2 for v in cells[6:10])
        if labels and cells[2:5] == before and x - labels[-1][1][2] < max(h, labels[-1][1][3] - labels[-1][1][1]):
            text, (x0, y0, x1, y1), sure = labels[-1]
            labels[-1] = (f"{text} {cells[11]}", (x0, min(y0, y), max(x1, x + w), max(y1, y + h)), min(sure, float(cells[10])))
        else: labels.append((cells[11], (x, y, x + w, y + h), float(cells[10])))
        before = cells[2:5]
    return [label for label in labels if re.search(r"\w", label[0]) and 5 <= label[1][3] - label[1][1] <= 60]


def flatten(image: Image.Image) -> Image.Image:
    """Đưa mọi chữ về chữ tối trên nền trắng bằng cách lấy chênh lệch với nền quanh nó. Tesseract hay bỏ qua chữ trắng trên nút xanh, menu nền tối, dòng đang chọn."""
    gray = image.convert("L")
    return ImageChops.invert(ImageChops.difference(gray, gray.filter(ImageFilter.MedianFilter(13))))


def inside(point: tuple[float, float], box: Box, pad: int = 0) -> bool: return box[0] - pad <= point[0] <= box[2] + pad and box[1] - pad <= point[1] <= box[3] + pad
def middle(box: Box) -> tuple[int, int]: return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
def overlap(a: Box, b: Box) -> bool: return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def find_boxes(image: Image.Image) -> dict[Box, bool]:
    """Khung chữ nhật có cạnh thẳng, và khung đó có đứng riêng không. Đứng riêng là nút hoặc ô nhập; dính cạnh khung khác là ô của bảng.

    Tesseract đọc cả màn hình thì bỏ sót chữ trong nút có viền, còn ô nhập trống thì không có chữ nào để đọc; cả hai đều lộ ra ở đường viền.
    """
    gray, found = image.convert("L"), []
    across, along = (ImageChops.difference(gray, ImageChops.offset(gray, *step)).point([0] * 11 + [255] * 245) for step in ((0, 1), (1, 0)))
    rows = {y: spans for y in range(1, gray.height) if (spans := [m.span() for m in re.finditer(rb"\xff{14,}", across.crop((0, y, gray.width, y + 1)).tobytes())])}

    def side(x: int, y0: int, y1: int) -> bool:
        """Có nét dọc gần cột x; chừa hai đầu vì nút hay bo góc."""
        bend = min(8, (y1 - y0) // 4)
        return any(along.crop((c, y0 + bend, c + 1, y1 - bend)).tobytes().count(255) > 0.7 * (y1 - y0 - 2 * bend) for c in range(max(0, x - 9), min(gray.width, x + 10)))
    for y0, tops in rows.items():
        for x0, x1 in tops:
            for y1 in range(y0 + 14, y0 + 160):
                match = next((span for span in rows.get(y1, []) if abs(span[0] - x0) <= 3 and abs(span[1] - x1) <= 3), None)
                if not match or x1 - x0 > 1100 or not (side(x0, y0, y1) and side(x1, y0, y1)): continue
                box = (min(x0, match[0]), y0, max(x1, match[1]), y1)
                if y1 - y0 <= 48 and x1 - x0 <= 700 or is_blank(image, box): found.append(box)  # khung lớn chỉ lấy khi trống: ô nhập nhiều dòng
                break
    kept: list[Box] = []
    near = lambda p, q: abs(p - q) <= 3
    def with_gap(box: Box, other: Box) -> bool: return near(box[0], other[0]) and near(box[2], other[2]) and (near(box[1], other[1]) and box[3] > other[3] or near(box[3], other[3]) and box[1] < other[1])  # một khung cộng thêm khe hở tới khung ngay trên hoặc dưới nó
    for box in sorted(found, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])):  # viền dày cho hai khung lồng nhau: giữ một
        if not any(max(abs(p - q) for p, q in zip(box, other)) <= 5 or with_gap(box, other) for other in kept): kept.append(box)
    def joined(a: Box, b: Box) -> bool: return (near(a[2], b[0]) or near(a[0], b[2])) and near(a[1], b[1]) and near(a[3], b[3]) or (near(a[3], b[1]) or near(a[1], b[3])) and near(a[0], b[0]) and near(a[2], b[2])
    def holds(a: Box, b: Box) -> bool: return b[2] - b[0] >= 30 and inside(b[:2], a) and inside(b[2:], a)  # khung chứa khung khác là bảng hay ô bảng; mũi tên của ô chọn thì không tính
    return {box: not any(joined(box, other) or holds(box, other) for other in kept if other != box) for box in kept}


def is_blank(image: Image.Image, box: Box) -> bool:
    low, high = image.crop((box[0] + 4, box[1] + 4, box[2] - 4, box[3] - (18 if box[3] - box[1] > 48 else 4))).convert("L").getextrema()  # ô nhiều dòng có tay kéo ở góc dưới
    return high - low < 60  # pyright: ignore[reportOperatorIssue]


def read_boxes(image: Image.Image, boxes: list[Box]) -> list[Label]:
    """Cắt riêng từng khung, xếp thành một cột chữ tối trên nền trắng rồi đọc một lượt: nhanh hơn gọi Tesseract cho từng khung."""
    parts, top, height, words = [], [], 20, {}
    for box in boxes:
        part = image.crop((box[0] + 2, box[1] + 2, box[2] - 2, box[3] - 2)).convert("L"); shades = part.histogram()
        part = ImageOps.autocontrast(part if shades.index(max(shades)) > 127 else ImageChops.invert(part))
        parts.append(part.resize((part.width * 3, part.height * 3), Image.Resampling.LANCZOS)); top.append(height); height += part.height * 3 + 30
    if not parts: return []
    sheet = Image.new("L", (max(p.width for p in parts) + 60, height), 255)
    for part, y in zip(parts, top): sheet.paste(part, (30, y))
    for row in tesseract(sheet, "--psm", "6", "tsv").splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) < 12 or float(cells[10]) < 40 or not re.search(r"\w", cells[11]): continue
        words.setdefault(sum(y <= int(cells[7]) + int(cells[9]) / 2 for y in top) - 1, []).append((cells[11], float(cells[10])))
    return [(" ".join(w for w, _ in words[i]), boxes[i], min(sure for _, sure in words[i])) for i in words if i >= 0]


def merge_labels(labels: list[Label], extra: list[Label], cells: bool = False) -> list[Label]:
    """Thêm chữ mới vào chỗ chưa có chữ; chỗ đã có thì chỉ thay khi bản cũ đọc kém và bản mới chắc hơn hẳn, hoặc bản mới đọc trọn cụm mà bản cũ chỉ được một phần. `cells`: extra là chữ của từng khung; cụm cũ trùm qua nhiều khung thì để nguyên và thêm chữ của khung."""
    def better(text: str, box: Box, sure: float, old: Label) -> bool: return inside(old[1][:2], box, 12) and inside(old[1][2:], box, 12) and (old[2] < min(80, sure - 10) or sure >= 70 and plain(old[0]) != plain(text) and plain(old[0]) in plain(text))
    out = list(labels)
    for text, box, sure in extra:
        old = [label for label in out if overlap(label[1], box) and not (cells and plain(label[0]) != plain(text) and (label[1][0] < box[0] - 6 or label[1][2] > box[2] + 6))]
        if old and not all(better(text, box, sure, label) for label in old) or not old and len(re.findall(r"\w", text)) < 2: continue
        out = [label for label in out if label not in old] + [(text, box, sure)]
    return out


def find_labels(image: Image.Image, boxes: Iterable[Box] = ()) -> list[tuple[str, Box]]:
    """Các cụm chữ trên màn hình: đọc ảnh gốc và ảnh đã làm phẳng nền, rồi đọc riêng những khung mà hai lượt trên chưa đọc chắc."""
    with ThreadPoolExecutor(2) as pool: plain_labels, flat = pool.map(read_labels, (image, flatten(image)))
    labels = merge_labels(plain_labels, flat)
    blank = {box: is_blank(image, box) for box in boxes}
    labels = [label for label in labels if not any(empty and inside(middle(label[1]), box) for box, empty in blank.items())]  # viền của ô trống bị đọc thành "L___]"
    unread = [box for box, empty in blank.items() if not empty and not any(sure >= 80 and inside(middle(seen), box) and seen[0] >= box[0] - 6 and seen[2] <= box[2] + 6 for _, seen, sure in labels)]
    labels = sorted(merge_labels(labels, read_boxes(image, unread), cells=True), key=lambda item: ((item[1][1] + item[1][3]) // 24, item[1][0]))
    out = []
    for text, box, _ in labels:  # mã bị ngắt dòng trong ô hẹp: "NP-" trên, "6137" dưới
        tail = next((t for t, b, _ in labels if abs(b[0] - box[0]) <= 6 and 0 <= b[1] - box[3] <= 12), "") if text.endswith("-") else ""
        out.append((text + tail, box))
    return out


def plain(text: str) -> str: return re.sub(r"[\W_]", "", strip_accents(text))


def likeness(label: str, text: str) -> int:
    """Chữ định bấm giống chữ OCR đọc được tới đâu. 3: đúng chữ; 2: đủ chắc để harness tự bấm; 1: gần giống, chỉ để gợi ý; 0: khác."""
    a, b = plain(label), plain(text)
    if a == b: return 3 if a else 0
    if not a or not b or b.isdigit() or "khong" in (a.removesuffix(b), b.removesuffix(a)): return 0  # "Duyệt" và "Không duyệt" ngược nghĩa nhau; số tiền thì phải đúng hẳn
    if a in b: return 2 if len(a) >= 0.8 * len(b) or len(a) > 3 and re.search(r"[\d_]", label) else 1  # mã hay tên tệp nằm trong chữ của cả dòng là đủ chắc; "Duyệt" với "Duyệt tất cả" thì chưa
    if b in a: return 2 if len(b) >= 0.85 * len(a) else 1 if len(b) > 3 else 0
    ratio = 0 if re.search(r"\d", a + b) else SequenceMatcher(None, a, b).ratio()  # mã khác nhau một chữ số là hai bản ghi khác nhau
    return 2 if ratio >= 0.85 else 1 if ratio >= 0.7 else 0


class Mark(NamedTuple):
    """Một chỗ bấm được. box là nút hoặc ô nhập chứa nó (chữ trần, ô bảng thì không có); names là các nhãn đứng ngay trên và ngay trái khung đó; chữ rỗng là ô trống."""
    x: int
    y: int
    wide: int
    box: Box | None
    names: tuple[str, ...]
    text: str


Marks = dict[str, Mark]  # khóa là số trên ảnh, hoặc ~n khi không vẽ số


def find_marks(label: str, marks: Marks) -> list[str]:
    """Các chỗ mang đúng chữ `label`; không có thì các chỗ có chữ gần giống, giống nhất đứng trước, vì OCR hay sai dấu hoặc gộp cả dòng."""
    scores = {n: likeness(label, word) for n, (*_, word) in marks.items()}
    return [n for n, score in scores.items() if score == 3] or sorted((n for n, score in scores.items() if score), key=lambda n: (-scores[n], len(marks[n][-1])))


def rows(marks: Marks, top: int = 0, bottom: int = 10_000) -> list[str]:
    """Xếp các cụm chữ thành từng dòng như trên màn hình, các cụm cùng hàng cách nhau bằng |. Chỉ lấy phần có y nằm giữa top và bottom."""
    lines: list[list[Mark]] = []
    for mark in sorted((m for m in marks.values() if m.text and top < m.y < bottom), key=lambda m: (m.y, m.x)):
        if lines and mark.y - lines[-1][0].y <= 7: lines[-1].append(mark)
        else: lines.append([mark])
    return [" | ".join(m.text for m in sorted(line, key=lambda m: m.x)) for line in lines]


def center_of(label: str, mark: Mark) -> tuple[int, int]:
    """Điểm giữa của đoạn chữ `label` trong một cụm chữ dài hơn, ước theo vị trí ký tự; không thấy thì giữa cả cụm."""
    x, y, wide, *_, text = mark
    whole, part = strip_accents(text), strip_accents(label).strip()
    start = whole.find(part) if part else -1
    return (x, y) if start < 0 else (round(x - wide / 2 + wide * (start + len(part) / 2) / len(whole)), y)


def shows(text: str, marks: Marks) -> bool:
    """Chữ vừa gõ có trên màn hình không. OCR hay sai vài chữ nên câu dài chỉ cần khớp liền một nửa ở đầu hoặc cuối (ô hẹp chỉ hiện phần cuối); mã ngắn phải khớp gần đủ, không thì "HET_PHEP" lọt nhờ chữ "phép" ở chỗ khác."""
    want, seen = plain(text), plain(" ".join(word for *_, word in marks.values()))
    return len(want) < 4 or any(SequenceMatcher(None, part, seen, autojunk=False).find_longest_match().size >= len(part) * (0.8 if len(part) <= 12 else 0.5) for part in (want[:24], want[-24:]))


def same_screen(a: Image.Image, b: Image.Image) -> bool:
    """Hai ảnh chụp là cùng một màn hình: giống từng điểm ảnh, hoặc chỉ khác con trỏ nhấp nháy trong ô nhập (nét dọc rộng tối đa 2 điểm ảnh)."""
    box = ImageChops.difference(a, b).getbbox() if a.size == b.size else (0, 0, *a.size)
    return not box or (box[2] - box[0] <= 2 and box[3] - box[1] <= 40)


def only_pointer(a: Image.Image, b: Image.Image, spots: list[tuple[int, int]]) -> bool:
    """Hai ảnh chỉ khác nhau ở quanh vị trí cũ và mới của con trỏ chuột: cú bấm vừa rồi không làm phần mềm thay đổi gì."""
    if a.size != b.size: return False
    a, b = a.copy(), b.copy()
    for x, y in spots:
        for picture in (a, b): picture.paste("white", (x - 14, y - 14, x + 26, y + 30))
    return same_screen(a, b)


def box_names(box: Box, labels: list[tuple[str, Box]], controls: list[Box]) -> tuple[str, ...]:
    """Nhãn của một ô nhập: chữ ngay trên, thẳng mép trái (tiêu đề cột), và chữ gần nhất bên trái cùng hàng. Chữ nằm trong nút hay ô khác thì không phải nhãn."""
    outside = [(text, b) for text, b in labels if not any(inside(middle(b), c) for c in controls)]
    above = [(box[1] - b[3], text) for text, b in outside if abs(b[0] - box[0]) <= 14 and -4 <= box[1] - b[3] <= 26]
    left = [(box[0] - b[2], text, b) for text, b in outside if -4 <= box[0] - b[2] <= 200 and min(b[3], box[3]) - max(b[1], box[1]) >= 5]
    names = [min(above)[1]] if above else []
    if left:
        gap, text, b = min(left)
        if not any(b[2] - 4 <= c[0] and c[2] <= box[0] + 4 and min(c[3], box[3]) - max(c[1], box[1]) >= 5 for c in controls if c != box): names.append(text)
    return tuple(names)


def number_labels(image: Image.Image) -> tuple[Image.Image, Marks]:
    """Vẽ số cạnh từng cụm chữ và từng ô nhập trống trên bản sao của ảnh. Trả ảnh và bảng Marks.

    Số chỉ đặt vào chỗ nền trơn, sát chữ của nó và cách xa chữ khác; chữ trong nút hẹp thì đặt ngay dưới hoặc trên nút. Ô trống mang số nền xanh. Không còn chỗ như vậy, hoặc chữ chỉ là số liệu, thì không vẽ số; vẫn có trong bảng với khóa "~n" để bấm được theo chữ.
    """
    boxes = find_boxes(image)
    labels = find_labels(image, boxes)
    controls = [box for box, alone in boxes.items() if alone and sum(inside(middle(b), box) for _, b in labels) <= 1]  # khung có nhiều cụm chữ là dòng đang chọn, không phải nút
    empty = [("", box) for box in controls if box[2] - box[0] >= 40 and not any(inside(middle(b), box) for _, b in labels)]
    out, marks, drawn, font = image.convert("RGB"), {}, 0, ImageFont.load_default(11)
    pen = ImageDraw.Draw(out)
    for text, (x0, y0, x1, y1) in labels + empty:
        holder = next((box for box in controls if inside(middle((x0, y0, x1, y1)), box)), None)
        number, high, center = str(drawn + 1), 12, Mark((x0 + x1) // 2, (y0 + y1) // 2, x1 - x0, holder, box_names(holder, labels, controls) if holder else (), text)
        wide, top = 7 * len(number) + 3, (y0 + y1 - high) // 2
        near = [(x0 - wide - 2, top, -8, 0), (x1 + 2, top, 8, 0), (x0, y0 - high - 2, 0, -4), (x0, y1 + 2, 0, 4)]
        outside = [(x0, y, 0, 0) for gap in (8, 11, 14) for y in (y1 + gap, y0 - high - gap)]
        for x, y, dx, dy in [] if text and NUMERIC.fullmatch(text) else near + outside:
            area = (x + min(dx, 0), y + min(dy, 0), x + wide + max(dx, 0), y + high + max(dy, 0))
            if area[0] < 0 or area[1] < 0 or area[2] > out.width or area[3] > out.height: continue
            low, bright = out.crop(area).convert("L").getextrema()
            if bright - low > 40: continue  # đè lên chữ, ô tích, đường kẻ đậm hoặc số khác  # pyright: ignore[reportOperatorIssue]
            pen.rectangle((x, y, x + wide - 1, y + high - 1), fill="yellow" if text else "cyan"); pen.text((x + 2, y - 1), number, fill="red", font=font)
            marks[number], drawn = center, drawn + 1
            break
        else: marks[f"~{len(marks)}"] = center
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
