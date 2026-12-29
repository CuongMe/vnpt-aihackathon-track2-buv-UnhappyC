"""Bộ công cụ chạy BÊN TRONG container của task (harness upload vào /tmp/.agent/box.py).

Chỉ cần thư viện chuẩn; thư viện ngoài (pdfplumber, pypdfium2, openpyxl, pillow) được cài từ PyPI khi thật sự cần.
Gọi:   python3 /tmp/.agent/box.py <lệnh> <tham số JSON mã hóa base64>
In ra: dòng @@BOX@@ rồi một JSON {"text": ..., "image": base64?, "mime": ...}
Script do model viết cũng dùng lại được: from box import web, doc
"""
import base64, hashlib, html, html.parser, io, json, os, re, shutil, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request, zipfile

HOME = os.environ.get("BOX_HOME", "/tmp/.agent")
APP = os.environ.get("BOX_APP", "/app")
MARK = "@@BOX@@"


def need(module, package=None):
    """Nạp thư viện, thiếu thì cài từ PyPI. Cài hỏng thì nhớ lại 5 phút, để các lệnh sau không mất thêm giờ của task."""
    try:
        return __import__(module)
    except ImportError:
        pass
    failed = os.path.join(HOME, "no_" + module)
    if os.path.exists(failed) and time.time() - os.path.getmtime(failed) < 300:
        raise RuntimeError("không có thư viện %s và không cài được" % module)
    cmd = [sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--retries", "1", "--timeout", "10", package or module]
    why = ""
    for extra in ([], ["--break-system-packages"]):
        try:
            r = subprocess.run(cmd + extra, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            why = "quá 60 giây"
            break
        if not r.returncode:
            import importlib
            importlib.invalidate_caches()
            return __import__(module)
        why = r.stderr[-300:]
    try:
        os.makedirs(HOME, exist_ok=True)
        open(failed, "w").close()
    except OSError:
        pass
    raise RuntimeError("không cài được %s: %s" % (package or module, why))


def have(module, package=None):
    try:
        need(module, package)
        return True
    except (RuntimeError, ImportError):
        return False


# ---------------------------------------------------------------- tài liệu
SCANS = []      # [đường dẫn, trang] không có lớp chữ: harness sẽ nhờ model đọc bằng mắt
DIGESTS = {}    # "đường dẫn#trang" -> mã băm nội dung trang; trang trùng hệt chỉ phải chép một lần


def scan_text(path, page, digest=""):
    """Bản chép của trang quét/ảnh do harness lưu lại; None nếu chưa có (khi đó ghi vào SCANS)."""
    path = os.path.abspath(path)
    key = "%s#%d" % (path, page)
    try:
        with open(os.path.join(HOME, "scans.json"), encoding="utf-8") as f:
            saved = json.load(f)
        text = saved.get(key) or (saved.get("h:" + digest) if digest else None)
    except (OSError, ValueError):
        text = None
    if text is None:
        SCANS.append([path, page])
        DIGESTS[key] = digest or key
        return None
    return text + amount_note(text)


DIGIT = {"không": 0, "một": 1, "mốt": 1, "hai": 2, "ba": 3, "bốn": 4, "tư": 4, "năm": 5, "lăm": 5, "nhăm": 5, "sáu": 6, "bảy": 7, "bẩy": 7, "tám": 8, "chín": 9}
SCALE = {"nghìn": 10**3, "ngàn": 10**3, "triệu": 10**6, "tỷ": 10**9, "tỉ": 10**9}


def so_chu(text):
    """Số viết bằng chữ tiếng Việt -> số nguyên; None nếu không hiểu hết. so_chu("ba mươi sáu triệu năm trăm nghìn đồng") = 36500000"""
    import unicodedata
    words = re.findall(r"[^\W\d_]+", unicodedata.normalize("NFC", text).lower())
    total = group = last = 0
    got = False
    for w in words:
        if w in DIGIT:
            group, last, got = group + DIGIT[w], DIGIT[w], True
        elif w == "trăm":
            group, last = group - last + last * 100, 0
        elif w == "mươi":
            group, last = group - last + last * 10, 0
        elif w == "mười":
            group, last, got = group + 10, 0, True
        elif w in SCALE:
            if w in ("tỷ", "tỉ"):
                total, group = (total + group) * SCALE[w], 0
            else:
                total, group = total + group * SCALE[w], 0
            last = 0
        elif w in ("linh", "lẻ", "đồng", "chẵn", "việt", "nam", "và"):
            if w == "đồng":
                break
        else:
            return None
    return total + group if got else None


def amount_note(text):
    """Trang quét có số tiền bằng chữ: so với các số trên cùng trang. Lệch thì hoặc chép sai, hoặc chứng từ sai thật."""
    nums = {int(re.sub(r"\D", "", n)) for rx in (r"\d[\d.,]*\d", r"\d[\d., ]*\d") for n in re.findall(rx, text)}
    out = ""
    for m in re.finditer(r"(?i)bằng chữ[^\w\n]*(?:là)?[^\w\n]*([^\n|\[(]+)", text):
        v = so_chu(m.group(1))
        if v and v >= 1000 and v not in nums:
            out += "\n[KIỂM: số tiền bằng chữ đọc ra %s, không khớp số nào trên trang; phóng to bằng view_image để biết chép nhầm hay chứng từ lệch thật]" % format(v, ",").replace(",", ".")
    return out


def _marks(p):
    """Dấu tích, dấu chéo, gạch ngang được VẼ trên trang có lớp chữ: đổi thành chữ, vì extract_text bỏ qua nét vẽ."""
    chars, add = p.chars, []
    if not chars:
        return 0
    def put(text, x0, x1, like):
        add.append(dict(like, text=text, x0=x0, x1=x1, width=x1 - x0))
    flat = [o for o in p.lines + p.rects if abs(o["height"]) < 2.5 and o["width"] > 4]
    for o in flat:
        y = (o["top"] + o["bottom"]) / 2
        hit = sorted((c for c in chars if o["x0"] - 1 <= (c["x0"] + c["x1"]) / 2 <= o["x1"] + 1
                      and 0.35 < (y - c["top"]) / max(1, c["bottom"] - c["top"]) < 0.75 and c["text"].strip()), key=lambda c: c["x0"])
        # đường kẻ trang trí dài hơn hẳn đoạn chữ thì không phải gạch bỏ
        if hit and hit[-1]["x1"] - hit[0]["x0"] > 0.6 * o["width"]:
            put("~~", hit[0]["x0"] - 0.02, hit[0]["x0"] - 0.01, hit[0])
            put("~~", hit[-1]["x1"] + 0.01, hit[-1]["x1"] + 0.02, hit[-1])
    small = [o for o in p.lines + p.curves if 3.5 <= o["width"] <= 18 and 2.5 <= o["height"] <= 18]
    inside = lambda a, b: a is not b and a["x0"] >= b["x0"] - 1 and a["x1"] <= b["x1"] + 1 and a["top"] >= b["top"] - 1 and a["bottom"] <= b["bottom"] + 1
    outer = lambda o: any(inside(o, q) and q["width"] > o["width"] * 1.3 for q in small)
    done = []
    for o in small:
        if any(inside(o, d) for d in done):
            continue
        parts = [q for q in small if inside(q, o)] + [o]
        sign = None
        for q in parts:
            pts = q.get("pts") or []
            if len(pts) == 3 and max(pts, key=lambda t: t[1]) == pts[1] and pts[2][1] < pts[0][1]:
                sign = "✓"                 # xuống ngắn rồi lên dài
        strokes = [q for q in parts if len(q.get("pts") or []) == 2]
        if not sign and len(strokes) == 2:
            a, b = [[t for t in sorted(q["pts"])] for q in strokes]
            down = lambda t: t[1][1] > t[0][1]
            if down(a) != down(b):
                near = abs(strokes[0]["x0"] - strokes[1]["x0"]) < 1.5 and abs(strokes[0]["x1"] - strokes[1]["x1"]) < 1.5
                sign = "✗" if near else "✓"
        if sign and not outer(o):
            y = (o["top"] + o["bottom"]) / 2
            like = min(chars, key=lambda c: abs((c["top"] + c["bottom"]) / 2 - y) * 5 + abs(c["x0"] - o["x0"]))
            if abs((like["top"] + like["bottom"]) / 2 - y) < 8:
                put(sign, o["x0"], o["x1"], like)
                done.append(o)
    p.objects["char"].extend(add)
    return len(add)


def _poppler(path, pages=None):
    """Đọc PDF bằng pdftotext khi không có pdfplumber: mất phần nhận dấu vẽ và bảng, nhưng vẫn có chữ và biết trang nào là trang quét."""
    r = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, timeout=60)
    if r.returncode:
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[-200:])
    texts = r.stdout.decode("utf-8", "replace").split("\f")[:-1]
    with open(path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    out = ["[PDF %d trang]" % len(texts)]
    for i in _pages(pages, len(texts)):
        text, note = texts[i].strip(), ""
        if len(text) < 40:
            seen = scan_text(path, i + 1, "%s#%d" % (digest, i))
            note = "  (trang quét, không có lớp chữ: đọc bằng read_docs hoặc view_image)" if seen is None else "  (trang quét, chép bằng mắt; số quan trọng nên kiểm lại bằng view_image)"
            text = text if seen is None else seen
        out.append("--- trang %d%s\n%s" % (i + 1, note, text))
    return "\n".join(out)


def _pdf(path, pages=None):
    if not have("pdfplumber") and shutil.which("pdftotext"):
        return _poppler(path, pages)
    pl = need("pdfplumber")
    out = []
    with pl.open(path) as d:
        out.append("[PDF %d trang]" % len(d.pages))
        for i in _pages(pages, len(d.pages)):
            p = d.pages[i]
            try:
                drawn = _marks(p)
            except Exception:                # nét vẽ lạ: vẫn phải đọc được phần chữ
                drawn = 0
            text = (p.extract_text() or "").strip()
            note = ""
            if len(text) < 40:
                h = hashlib.sha256(text.encode())
                for im in p.images:
                    h.update(im["stream"].get_rawdata() or b"")
                h.update(repr([(o["object_type"], round(o["x0"]), round(o["top"]), round(o["x1"]), round(o["bottom"]))
                               for o in p.images + p.lines + p.curves + p.rects] + [p.rotation]).encode())
                seen = scan_text(path, i + 1, h.hexdigest() if p.images else "")
                note = "  (trang quét, không có lớp chữ: đọc bằng read_docs hoặc view_image)"
                if seen is not None:
                    text, note = seen, "  (trang quét, chép bằng mắt; số quan trọng nên kiểm lại bằng view_image)"
            elif p.images:
                note = "  (có %d ảnh nhúng: dùng view_image nếu cần xem dấu, chữ ký, bảng ảnh)" % len(p.images)
            if drawn and not note:
                note = "  (✓ ✗ ~~gạch~~ ở trang này đọc từ nét vẽ; cần chắc thì xem lại bằng view_image)"
            out.append("--- trang %d%s\n%s" % (i + 1, note, text))
            for t in p.extract_tables():
                rows = [[(c or "").replace("\n", " ").strip() for c in r] for r in t]
                if len(rows) > 1 and len(rows[0]) > 1:
                    out.append("[bảng của trang %d]\n" % (i + 1) + "\n".join(" | ".join(r) for r in rows))
    return "\n".join(out)


def _pages(spec, n):
    if not spec:
        return list(range(n))
    out = []
    for part in str(spec).split(","):
        a, _, b = part.strip().partition("-")
        out += range(int(a) - 1, int(b or a))
    return [i for i in out if 0 <= i < n]


def _xlsx(path):
    ox = need("openpyxl")
    wb, vals = ox.load_workbook(path), ox.load_workbook(path, data_only=True)
    out = []
    for ws in wb.worksheets:
        extra = ("" if ws.sheet_state == "visible" else " (ẨN)") + \
                (" ô gộp: " + ", ".join(map(str, list(ws.merged_cells.ranges)[:30])) if ws.merged_cells.ranges else "")
        out.append("=== sheet %r %s%s" % (ws.title, ws.dimensions, extra))
        for row in ws.iter_rows():
            cells = []
            for c in row:
                if c.value is None:
                    continue
                v = repr(c.value) if isinstance(c.value, str) else str(c.value)
                if isinstance(c.value, str) and c.value.startswith("="):
                    v += " => %r" % vals[ws.title][c.coordinate].value
                if c.comment:
                    v += " {ghi chú: %s}" % c.comment.text
                if c.font and c.font.strike:
                    v += " {gạch ngang}"
                cells.append("%s=%s" % (c.coordinate, v))
            if cells:
                out.append(" ; ".join(cells))
    return "\n".join(out)


def _docx(path):
    with zipfile.ZipFile(path) as z:
        parts = [n for n in z.namelist() if re.match(r"word/(document|header\d*|footer\d*|footnotes|comments)\.xml$", n)]
        media = [n for n in z.namelist() if n.startswith("word/media/")]
        out = []
        for n in sorted(parts, key=lambda x: x != "word/document.xml"):
            x = z.read(n).decode("utf-8", "replace")
            def run(m):
                r = m.group(0)
                t = "".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", r))
                return "<w:t>~~%s~~</w:t>" % t if t and re.search(r"<w:d?strike(?: w:val=\"(?:1|true)\")?/>", r) else r
            x = re.sub(r"<w:r[ >].*?</w:r>", run, x, flags=re.S)
            x = re.sub(r"</w:tc>", " | ", x)
            x = re.sub(r"</w:p>(?!\s*\|)|</w:tr>|<w:br/>", "\n", x)
            x = re.sub(r"<w:tab/>", "\t", x)
            out.append("[%s]\n%s" % (n, html.unescape(re.sub(r"<[^>]+>", "", x)).strip()))
        if media:
            out.append("[ảnh nhúng: %s; giải nén bằng unzip rồi view_image]" % ", ".join(media))
    return "\n".join(out)


def _archive(path):
    """SHA-256 của tệp nén và danh sách tệp bên trong; hỏng thì nói rõ hỏng ở đâu."""
    import tarfile
    rows, err = [], ""
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                for n in z.infolist():
                    rows.append((n.filename, n.file_size))
                broken = z.testzip()
                if broken:
                    raise ValueError("sai CRC ở " + broken)
        else:
            with tarfile.open(path, "r:*") as t:
                for m in t:
                    rows.append((m.name + ("/" if m.isdir() else ""), m.size))
    except Exception as e:
        err = "\n[TỆP NÉN HỎNG, dừng sau %d mục: %s: %s]" % (len(rows), type(e).__name__, e)
    with open(path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    return "[tệp nén, sha256 %s, %d mục]\n%s%s" % (digest, len(rows), "\n".join("%d %s" % (b, a) for a, b in rows), err)


def doc(path, pages=None):
    """Đọc một tệp bất kỳ thành chữ."""
    if os.path.isdir(path):
        rows = []
        for root, _, names in os.walk(path):
            rows += ["%9d  %s" % (os.path.getsize(os.path.join(root, n)), os.path.relpath(os.path.join(root, n), path))
                     for n in names]
        return "[thư mục, %d tệp]\n%s" % (len(rows), "\n".join(sorted(rows, key=lambda r: r[11:])))
    with open(path, "rb") as f:
        raw = f.read()
    low = path.lower()
    if raw[:4] == b"%PDF":
        return _pdf(path, pages)
    if low.endswith((".xlsx", ".xlsm")):
        return _xlsx(path)
    if low.endswith(".docx"):
        return _docx(path)
    if raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:2] == b"\xff\xd8" or raw[:4] in (b"GIF8", b"RIFF"):
        seen = scan_text(path, 1, hashlib.sha256(raw).hexdigest())
        if seen is not None:
            return "(ảnh, chép bằng mắt; số quan trọng nên kiểm lại bằng view_image)\n" + seen
        return "[tệp ảnh: đọc bằng read_docs hoặc view_image]"
    if low.endswith((".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        return _archive(path)
    if raw[:2] == b"\x1f\x8b" and not low.endswith((".tar.gz", ".tgz")):
        import gzip
        raw = gzip.decompress(raw)
    if b"\0" in raw[:2000]:
        return "[tệp nhị phân %d byte, đầu tệp: %r]" % (len(raw), raw[:40])
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "[không phải UTF-8; tạm giải mã latin-1, cần xác định bảng mã]\n" + raw.decode("latin-1")


# ---------------------------------------------------------------- ảnh
def encode(im, max_pixels):
    im = im.convert("RGB")
    w, h = im.size
    if w * h > max_pixels:
        k = (max_pixels / (w * h)) ** 0.5
        im = im.resize((max(1, int(w * k)), max(1, int(h * k))))
    b = io.BytesIO()
    im.save(b, "PNG")
    mime = "image/png"
    if b.tell() > 700000:
        b = io.BytesIO()
        im.save(b, "JPEG", quality=88)
        mime = "image/jpeg"
    return base64.b64encode(b.getvalue()).decode(), mime, im.size


def paper(im):
    """Ảnh chụp tờ giấy sáng trên nền tối: cắt bỏ nền rồi phóng to, để model dồn điểm ảnh cho chữ. Không chắc thì trả nguyên ảnh."""
    g = im.convert("L")
    k = 160 / max(g.size)
    g = g.resize((max(8, int(g.size[0] * k)), max(8, int(g.size[1] * k))))
    w, h = g.size
    px = list(g.getdata())
    edge = sorted([px[y * w + x] for y in range(h) for x in range(w) if x < 3 or y < 3 or x >= w - 3 or y >= h - 3])
    back, light = edge[len(edge) * 9 // 10], sorted(px)[len(px) * 95 // 100]
    if light - back < 60:
        return im
    cut = (back + light) / 2
    cols = [x for x in range(w) if sum(px[y * w + x] > cut for y in range(h)) > h * 0.12]
    rows = [y for y in range(h) if sum(px[y * w + x] > cut for x in range(w)) > w * 0.25]
    if not cols or not rows:
        return im
    l, r, t, b = cols[0] - 4, cols[-1] + 5, rows[0] - 5, rows[-1] + 6
    if (r - l) * (b - t) > 0.85 * w * h or r - l < w * 0.3 or b - t < h * 0.12:
        return im
    im = im.crop((max(0, int(l / k)), max(0, int(t / k)), min(im.size[0], int(r / k)), min(im.size[1], int(b / k))))
    if im.size[0] < 900:
        im = im.resize((im.size[0] * 2, im.size[1] * 2), 3)
    return im


def unmargin(im):
    """Cắt phần giấy trắng thừa quanh trang quét. Trang có nhiễu hay viền thì giữ nguyên."""
    from PIL import ImageChops, Image
    g = im.convert("L")
    back = sorted(g.resize((40, 40)).getdata())[800]
    box = ImageChops.difference(g, Image.new("L", g.size, back)).point(lambda v: 255 if v > 10 else 0).getbbox()
    if not box:
        return im
    w, h = im.size
    l, t, r, b = max(0, box[0] - 25), max(0, box[1] - 25), min(w, box[2] + 25), min(h, box[3] + 25)
    return im.crop((l, t, r, b)) if (r - l) * (b - t) < 0.75 * w * h and (r - l) > 150 and (b - t) > 60 else im


def red_ink(im):
    """Vùng có mực đỏ trên ảnh, theo lưới 3x3: gợi ý tìm con dấu đỏ. Đếm điểm ảnh bằng code nên không lệ thuộc mắt model."""
    g = im.convert("RGB")
    g.thumbnail((300, 300))
    w, h = g.size
    px, cells = g.load(), {}
    for y in range(h):
        for x in range(w):
            r, a, b = px[x, y]
            if r > 110 and r - a > 45 and r - b > 35:
                cells[(y * 3 // h, x * 3 // w)] = cells.get((y * 3 // h, x * 3 // w), 0) + 1
    names = [[a + "-" + b for b in ("trái", "giữa", "phải")] for a in ("trên", "giữa", "dưới")]
    return ", ".join(names[r][c] for (r, c), n in sorted(cells.items()) if n > w * h / 9 * 0.02)


def _ppm(path, page, dpi):
    r = subprocess.run(["pdftoppm", "-png", "-r", str(dpi), "-f", str(page), "-l", str(page), path], capture_output=True, timeout=60)
    if not r.stdout:
        raise ValueError("không mở được trang %s: %s" % (page, r.stderr.decode("utf-8", "replace")[-200:]))
    return r.stdout


def _view_plain(path, page, crop):
    """Không có Pillow: gửi nguyên ảnh, không cắt được."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:4] == b"%PDF":
        raw = _ppm(path, page, 110)
    mime = "image/jpeg" if raw[:2] == b"\xff\xd8" else "image/webp" if raw[8:12] == b"WEBP" else "image/png"
    return {"text": "%s trang %s%s" % (path, page, " (không cắt được ảnh, đây là cả trang)" if crop else ""), "image": base64.b64encode(raw).decode(), "mime": mime, "red": ""}


def view(path, page=1, crop=None, max_pixels=1300000, trim=False):
    """crop = [trái, trên, phải, dưới] theo tỉ lệ 0..1."""
    if not have("PIL", "pillow"):
        return _view_plain(path, page, crop)
    from PIL import Image, ImageOps
    with open(path, "rb") as f:
        head = f.read(4)
    if head == b"%PDF":
        if have("pypdfium2") or not shutil.which("pdftoppm"):
            d = need("pypdfium2").PdfDocument(path)
            if not 1 <= int(page) <= len(d):
                raise ValueError("PDF chỉ có %d trang" % len(d))
            im = d[int(page) - 1].render(scale=(220 if crop else 130) / 72).to_pil()
            note = "trang %s/%d" % (page, len(d))
        else:
            im = Image.open(io.BytesIO(_ppm(path, page, 220 if crop else 130)))
            note = "trang %s" % page
        if trim:
            im = unmargin(im.convert("RGB"))
    else:
        im = ImageOps.exif_transpose(Image.open(path))
        note = "ảnh"
        if trim:
            im = paper(im.convert("RGB"))
    full = im.size
    if crop:
        l, t, r, b = [min(1.0, max(0.0, float(v))) for v in crop]
        if r <= l or b <= t:
            raise ValueError("crop phải là [trái, trên, phải, dưới] với giá trị 0..1")
        im = im.crop((int(l * full[0]), int(t * full[1]), max(int(r * full[0]), int(l * full[0]) + 1),
                      max(int(b * full[1]), int(t * full[1]) + 1)))
        if im.size[0] * im.size[1] < max_pixels / 3:
            im = im.resize((im.size[0] * 2, im.size[1] * 2))
    data, mime, size = encode(im, max_pixels)
    red = red_ink(im)
    return {"text": "%s %s, gốc %dx%d, gửi %dx%d%s" % (path, note, full[0], full[1], size[0], size[1], "; mực đỏ ở: " + red if red else ""),
            "image": data, "mime": mime, "red": red}


# ---------------------------------------------------------------- web
VOID = {"br", "hr", "img", "input", "meta", "link"}


class Page(html.parser.HTMLParser):
    """HTML thành chữ gọn: bảng dạng a | b, liên kết [chữ](href), form liệt kê đủ trường."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.href, self.sel, self.opt, self.scripts = [], 0, None, None, None, []
        self.struck = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and a.get("src"):
            self.scripts.append(a["src"])
        if tag in ("s", "del", "strike") or re.search(r"line-through", a.get("style") or ""):
            self.out.append("~~")
            self.struck.append(tag)
        if tag in ("script", "style", "svg"):
            self.skip += 1
        elif tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "h4", "section", "table", "br", "dt", "pre", "ul", "fieldset"):
            self.out.append("\n")
        elif tag == "a":
            self.href = a.get("href")
            self.out.append("[")
        elif tag == "img":
            self.out.append("{ảnh %s src=%s}" % (a.get("alt", ""), a.get("src", "")))
        elif tag == "form":
            self.out.append("\n<FORM %s action=%s enctype=%s>" % ((a.get("method") or "get").upper(), a.get("action", "(trang này)"), a.get("enctype", "urlencoded")))
        elif tag == "input":
            t = a.get("type", "text")
            flags = "".join(" " + k for k in ("checked", "required", "readonly", "disabled") if k in a)
            self.out.append("{input %s name=%s value=%r%s}" % (t, a.get("name"), a.get("value", ""), flags))
        elif tag == "textarea":
            self.out.append("{textarea name=%s: " % a.get("name"))
        elif tag == "button":
            self.out.append("{nút name=%s value=%s%s: " % (a.get("name"), a.get("value"), " gửi tới=" + a["formaction"] if a.get("formaction") else ""))
        elif tag == "select":
            self.sel = []
            self.out.append("{select name=%s: " % a.get("name"))
        elif tag == "option" and self.sel is not None:
            self.opt = [a.get("value"), "selected" in a, ""]
        if a.get("title") and tag not in ("html",):
            self.out.append("(%s)" % a["title"])

    def _close_opt(self):
        if self.opt:
            v, s, t = self.opt
            t = " ".join(t.split())
            self.sel.append(("*" if s else "") + (t if v in (None, t) else "%s=%s" % (v, t)))
            self.opt = None

    def handle_endtag(self, tag):
        if self.struck and self.struck[-1] == tag:
            self.struck.pop()
            self.out.append("~~")
        if tag in ("script", "style", "svg"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a":
            self.out.append("](%s)" % (self.href or ""))
            self.href = None
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag == "form":
            self.out.append("\n</FORM>\n")
        elif tag in ("textarea", "button"):
            self.out.append("}")
        elif tag == "option":
            self._close_opt()
        elif tag == "select" and self.sel is not None:
            self._close_opt()
            self.out.append(" / ".join(self.sel) + "}")
            self.sel = None
        elif tag in ("h1", "h2", "h3", "table", "p", "div", "nav", "header", "footer", "ul"):
            self.out.append("\n")

    def handle_data(self, data):
        if self.skip:
            return
        if self.opt is not None:
            self.opt[2] += data
        elif self.sel is None:
            self.out.append(re.sub(r"\s+", " ", data))

    def text(self):
        t = re.sub(r"[ \t]+", " ", "".join(self.out))
        return re.sub(r"\s*\n\s*", "\n", t).strip()


def page_text(source):
    p = Page()
    p.feed(source)
    p.close()
    t = p.text()
    if len(t) < 300 and p.scripts:
        t += "\n[trang dựng bằng JavaScript: đọc %s để tìm địa chỉ API]" % ", ".join(p.scripts)
    return t


def _session():
    try:
        with open(os.path.join(APP, ".session")) as f:
            return f.read().strip()
    except OSError:
        return ""


def _ledger():
    try:
        with open(os.path.join(HOME, "posts.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


READLIKE = re.compile(r"log-?in|dang-?nhap|search|tim-?kiem", re.I)
_gate = []      # tiến trình này đã bị cửa chặn


def _fields(form):
    """(trường ngắn, địa chỉ người nhận, có trường văn bản dài không): đủ để nhận ra một request viết lại câu chữ."""
    form = form if isinstance(form, dict) else {}
    long = {k for k, v in form.items() if isinstance(v, str) and (len(v) > 60 or "\n" in v)}
    short = {k: str(v) for k, v in form.items() if k not in long}
    return short, sorted(set(re.findall(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+", " ".join(short.values())))), bool(long)


def _blocked(method, url, form, sig, repeat):
    """Lý do không cho gửi một request ghi, hoặc None."""
    if os.environ.get("BOX_READONLY"):
        return "người soát chỉ được đọc, không được ghi"
    lock = os.path.join(HOME, "lock")
    if not READLIKE.search(url) and (_gate or os.path.exists(lock)):
        if not _gate:
            _gate.append(1)
            with open(lock) as f:
                n = int(f.read() or 0) + 1
            if n > 2:                    # model không chịu chốt bảng: không để task kẹt ở đây
                os.remove(lock)
                _gate.clear()
            else:
                with open(lock, "w") as f:
                    f.write(str(n))
        if _gate:
            return "CHƯA gửi. Đây là thao tác ghi đầu tiên: gọi công cụ commit_plan với bảng quyết định cho MỌI mục trong phạm vi, rồi gửi lại request này"
    if repeat:
        return None
    short, to, _ = _fields(form)
    for old in _ledger():
        if old["sig"] == sig:
            return "request ghi y hệt đã gửi trước đó; nếu thật sự cần gửi lại, đặt repeat=true"
        if old["url"] == url and _fields(form)[2] and (old["short"] == short or (to and old["to"] == to)):
            return "đã gửi một request cùng địa chỉ%s, chỉ khác câu chữ; mỗi việc thường chỉ gửi một lần. Nếu đề thật sự cần gửi thêm, đặt repeat=true" % (
                " tới " + ", ".join(to) if to else " và cùng các trường")
    return None


def _record(method, url, form, sig, result):
    short, to, _ = _fields(form)
    if result.isdigit() and int(result) < 400:
        done = _ledger() + [{"sig": sig, "url": url, "short": short, "to": to}]
        with open(os.path.join(HOME, "posts.json"), "w") as f:
            json.dump(done, f)
    with open(os.path.join(HOME, "actions.log"), "a", encoding="utf-8") as f:
        f.write("%s %s %s -> %s\n" % (method, url, json.dumps(form, ensure_ascii=False), "HTTP " + result if result.isdigit() else result))


def web(url, method="GET", form=None, json_body=None, headers=None, repeat=False, raw=False):
    """Gửi một request kèm cookie phiên. raw=True trả về nguyên thân (str hoặc bytes)."""
    parts = urllib.parse.urlsplit(url)
    url = urllib.parse.urlunsplit(parts._replace(path=urllib.parse.quote(parts.path, safe="/%:@,;=+~!$&'()*"),
                                                 query=urllib.parse.quote(parts.query, safe="=&%/:+,;@?!$'()*~")))
    method = method.upper()
    data, head = None, dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode()
        head.setdefault("Content-Type", "application/json")
    elif form is not None:
        data = urllib.parse.urlencode(form, doseq=True).encode()
        head.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif method not in ("GET", "HEAD"):
        data = b""
    if _session() and (parts.hostname or "").endswith((".local", "localhost", "127.0.0.1")):
        head.setdefault("Cookie", _session())
    write = method not in ("GET", "HEAD")
    sent = json_body if json_body is not None else form
    sig = hashlib.sha256(("%s %s " % (method, url)).encode() + (data or b"")).hexdigest()
    why = _blocked(method, url, sent, sig, repeat) if write else None
    if why:
        if _gate:                        # trong script: dừng hẳn, không chạy tiếp các lệnh ghi sau
            raise RuntimeError("[CHẶN: %s]" % why)
        return "[CHẶN: %s]" % why
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=head, method=method), timeout=40) as r:
            code, final, body, info = r.status, r.geturl(), r.read(), r.headers
    except urllib.error.HTTPError as e:
        code, final, body, info = e.code, e.geturl(), e.read(), e.headers
    except OSError as e:
        if not write:
            raise
        _record(method, url, sent, sig, "KHÔNG RÕ KẾT QUẢ (%s)" % e)
        raise RuntimeError("mất kết nối khi đang ghi (%s): KHÔNG RÕ đã ghi hay chưa. Tải lại trang để kiểm, chỉ gửi lại nếu chắc chắn chưa ghi" % e)
    if write:
        _record(method, url, sent, sig, str(code))
    kind = info.get_content_type()
    is_text = kind.startswith("text/") or "json" in kind or "xml" in kind or "javascript" in kind
    if raw:
        return body.decode(info.get_content_charset() or "utf-8", "replace") if is_text else body
    line = "[%s %s -> HTTP %d %s%s]\n" % (method, url, code, kind, "" if final == url else ", chuyển tới " + final)
    if LOGIN.search(final) and not LOGIN.search(url):
        line += "[CHÚ Ý: bị chuyển về trang đăng nhập, nội dung cần xem CHƯA có]\n"
    if write and code >= 500:
        line += "[CHÚ Ý: máy chủ lỗi khi đang ghi, KHÔNG RÕ đã ghi hay chưa. Tải lại trang để kiểm trước khi gửi lại]\n"
    elif write and is_text and re.search(r"không hợp lệ|thất bại|không thành công|bắt buộc nhập|chưa được|invalid|failed", page_text(body.decode("utf-8", "replace"))[:3000], re.I):
        line += "[CHÚ Ý: trang trả về có vẻ báo lỗi; HTTP %d không có nghĩa là đã ghi được]\n" % code
    name = info.get_filename() or os.path.basename(urllib.parse.urlsplit(final).path) or "tep"
    if not is_text or info.get_content_disposition() == "attachment":
        folder = os.path.join(HOME, "dl")
        os.makedirs(folder, exist_ok=True)
        name = re.sub(r"[^\w.\-]", "_", name)
        if kind == "application/pdf" and not name.endswith(".pdf"):
            name += ".pdf"
        if kind.startswith("image/") and "." not in name:
            name += "." + kind.split("/")[1]
        path = os.path.join(folder, name)
        if os.path.exists(path):
            with open(path, "rb") as f:
                if f.read() != body:
                    path = os.path.join(folder, hashlib.md5(body).hexdigest()[:6] + "_" + name)
        with open(path, "wb") as f:
            f.write(body)
        try:
            return line + "[đã lưu %s]\n%s" % (path, doc(path))
        except Exception as e:
            return line + "[đã lưu %s; chưa đọc được: %s]" % (path, e)
    text = body.decode(info.get_content_charset() or "utf-8", "replace")
    return line + (page_text(text) if "html" in kind else text)


LOGIN = re.compile(r"/(?:log-?in|dang-?nhap|sign-?in|auth)\b", re.I)
NEVER = re.compile(r"log-?out|dang-?xuat|delete|xoa|remove", re.I)


def crawl(url, follow=None, limit=80):
    """Mở một trang danh sách, tự đi hết các trang phân trang, rồi mở mọi liên kết khớp regex follow. Chỉ GET.
    Phần lặp ở mọi trang (menu, chân trang) chỉ in một lần để đỡ tốn chữ."""
    from concurrent.futures import ThreadPoolExecutor
    host = urllib.parse.urlsplit(url).netloc

    def get(u):
        body = web(u, raw=True)
        return (body, page_text(body) if "<" in body[:2000] else body) if isinstance(body, str) else ("", web(u))

    def links(base, source):
        for h in re.findall(r"""href=["']([^"'#]+)""", source):
            u = urllib.parse.urljoin(base, html.unescape(h))
            if urllib.parse.urlsplit(u).netloc == host and not NEVER.search(u):
                yield u

    pages, queue = {}, [url]
    path = urllib.parse.urlsplit(url).path
    with ThreadPoolExecutor(6) as pool:
        while queue and len(pages) < limit:
            batch = queue[:limit - len(pages)]
            for u, got in zip(batch, pool.map(get, batch)):
                pages[u] = got
            queue = []
            for u in batch:
                for v in links(u, pages[u][0]):
                    q = urllib.parse.urlsplit(v)
                    if q.path == path and re.search(r"(?:^|&)(?:page|trang|p)=\d+", q.query) and v not in pages and v not in queue:
                        queue.append(v)
        items = []
        if follow:
            rx = re.compile(follow)
            for u in list(pages):
                items += [v for v in links(u, pages[u][0]) if rx.search(v) and v not in pages and v not in items]
        left = max(0, limit - len(pages))
        for u, got in zip(items[:left], pool.map(get, items[:left])):
            pages[u] = got
    seen = {}
    for _, text in pages.values():
        for line in set(text.split("\n")):
            seen[line] = seen.get(line, 0) + 1
    common = {x for x, n in seen.items() if n == len(pages)} if len(pages) >= 3 else set()
    out = ["[%d trang%s]" % (len(pages), "; còn %d liên kết chưa mở vì quá limit" % (len(items) - left) if len(items) > left else "")]
    if common:
        first = next(iter(pages.values()))[1]
        out.append("[phần giống nhau ở mọi trang]\n" + "\n".join(x for x in first.split("\n") if x in common))
    for u, (_, text) in pages.items():
        out.append("=== %s\n%s" % (u, "\n".join(x for x in text.split("\n") if x not in common)))
    return "\n".join(out)


# ---------------------------------------------------------------- màn hình
KEYS = {"enter": "Return", "esc": "Escape", "backspace": "BackSpace", "del": "Delete", "pagedown": "Page_Down", "page_down": "Page_Down", "pageup": "Page_Up",
        "page_up": "Page_Up", "arrowdown": "Down", "arrowup": "Up", "arrowleft": "Left", "arrowright": "Right", "space": "space", "control": "ctrl"}
SHOT = lambda: os.path.join(HOME, "screen.png")


def _is_gui():
    return os.path.exists(os.path.join(APP, ".gui_token"))


def _x(*cmd, **kw):
    env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY") or ":99", LC_ALL="C.UTF-8")     # LC_ALL=C làm xdotool dừng giữa chữ có dấu
    return subprocess.run(cmd, env=env, capture_output=True, timeout=kw.get("timeout", 30))


def keyname(k):
    """Enter, PageDown, Ctrl+A... về tên phím chuẩn của X11."""
    parts = [q for q in re.split(r"\s*\+\s*", str(k).strip()) if q] or ["plus"]
    parts = [KEYS.get(q.lower(), q.lower() if q.lower() in ("ctrl", "alt", "shift", "super") else q) for q in parts]
    return "+".join(q.lower() if len(parts) > 1 and len(q) == 1 else q for q in parts)


def _grab():
    """Chụp màn hình, trả về byte PNG."""
    if _is_gui():
        code, png = _gui_call("/v1/screenshot")
        if code >= 400:
            raise RuntimeError("screenshot HTTP %d: %s" % (code, png[:300]))
        if png[:1] == b"{":
            j = json.loads(png)
            png = base64.b64decode(next(v for v in j.values() if isinstance(v, str) and len(v) > 1000).split(",")[-1])
        return png
    path = os.path.join(HOME, "grab.png")
    for _ in range(3):
        r = _x("import", "-window", "root", path)
        if not r.returncode:
            with open(path, "rb") as f:
                return f.read()
        time.sleep(1)
    raise RuntimeError("không chụp được màn hình: " + r.stderr.decode("utf-8", "replace")[-200:])


def _size(png):
    return int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")


def _open(png):
    from PIL import Image
    return Image.open(io.BytesIO(png)).convert("RGB")


def _changed(a, b):
    """Vùng khác nhau giữa hai ảnh màn hình; None nếu giống nhau hoặc chỉ khác con trỏ nhấp nháy."""
    if a == b or not a or not b:
        return None
    if not have("PIL", "pillow"):
        return (0, 0) + _size(b)
    from PIL import ImageChops
    x, y = _open(a), _open(b)
    if x.size != y.size:
        return (0, 0) + y.size
    d = ImageChops.difference(x, y).convert("L").point(lambda v: 255 if v > 14 else 0)
    box = d.getbbox()
    if not box or (box[2] - box[0] <= 4 and box[3] - box[1] <= 40):
        return None
    return box


def _settle(last=None, most=3.0):
    """Chờ màn hình đứng yên (trang tải xong, hộp thoại mở xong) rồi mới trả ảnh."""
    end = time.time() + most
    time.sleep(0.25)
    now = _grab()
    # chưa thấy gì đổi thì chờ thêm chút: ứng dụng có thể phản hồi chậm
    while last is not None and _changed(last, now) is None and time.time() < end - most + 1.2:
        time.sleep(0.25)
        now = _grab()
    while time.time() < end:
        time.sleep(0.25)
        after = _grab()
        if _changed(now, after) is None:
            return after
        now = after
    return now


def _shift(a, b):
    """Nội dung trôi dọc bao nhiêu pixel giữa hai ảnh (dương = cuộn xuống); 0 nếu không xác định được."""
    if not have("PIL", "pillow"):
        return 0
    rows = []
    for png in (a, b):
        im = _open(png)
        im = im.crop((im.size[0] // 4, 0, im.size[0] * 3 // 4, im.size[1])).convert("L")
        raw, w = im.tobytes(), im.size[0]
        rows.append([hash(raw[k * w:(k + 1) * w]) if len(set(raw[k * w:(k + 1) * w])) > 3 else None for k in range(im.size[1])])
    best, score = 0, 25
    for d in range(-600, 601):
        n = sum(1 for k in range(max(0, -d), min(len(rows[0]) - d, len(rows[0]))) if rows[1][k] is not None and rows[1][k] == rows[0][k + d]) if d else 0
        if n > score:
            best, score = d, n
    return best


def _x11_do(a):
    k = a["action"]
    if k in ("click", "double_click", "right_click"):
        btn = "3" if k == "right_click" else str(a.get("button", 1))
        r = _x("xdotool", "mousemove", str(a["x"]), str(a["y"]), "sleep", "0.05", "click", "--repeat", "2" if k == "double_click" else "1", "--delay", "90", btn)
    elif k == "drag":
        r = _x("xdotool", "mousemove", str(a["x"]), str(a["y"]), "mousedown", "1", "sleep", "0.1", "mousemove", str(a["x2"]), str(a["y2"]), "sleep", "0.1", "mouseup", "1")
    elif k == "type":
        # 40 ms mỗi phím: nhanh hơn thì chữ có dấu thỉnh thoảng mất ("đường" thành "ường")
        r = _x("xdotool", "type", "--delay", "40", "--", a["text"], timeout=90)
    elif k == "key":
        r = _x("xdotool", "key", "--delay", "60", *[keyname(q) for q in str(a["key"]).split()])
    elif k == "scroll":
        n = a["amount"]
        r = _x("xdotool", "mousemove", str(a["x"]), str(a["y"]), "click", "--repeat", str(max(1, abs(n))), "--delay", "40", "5" if n > 0 else "4")
    else:
        raise ValueError("action không hỗ trợ: %r" % k)
    return "%s lỗi: %s" % (k, r.stderr.decode("utf-8", "replace")[-200:]) if r.returncode else None


def _gui_call(path, body=None):
    with open(os.path.join(APP, ".gui_token")) as f:
        token = f.read().strip()
    head = {"Authorization": "Bearer " + token}
    if body is not None:
        head["Content-Type"] = "application/json"
    base = os.environ.get("BOX_GUI", "http://gui.local:8000")
    req = urllib.request.Request(base + path, headers=head, data=None if body is None else json.dumps(body, ensure_ascii=False).encode())
    for n in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except OSError as e:
            if body is not None:         # có thể đã bấm rồi: không tự gửi lại
                return 599, ("không nhận được trả lời (%s). KHÔNG RÕ thao tác đã chạy chưa, xem ảnh rồi mới làm tiếp" % e).encode()
            if n == 2:
                raise
            time.sleep(1)


def _gui_forms(a):
    """Đề chỉ nêu tên thao tác, không nêu tên trường: thử lần lượt vài dạng JSON, nhớ dạng máy chủ nhận."""
    k = a["action"]
    if k == "raw":
        return [("raw", a["body"])]
    rest = {n: v for n, v in a.items() if n != "action" and v is not None}
    alts = [rest]
    if k == "drag":
        p = (rest.get("x"), rest.get("y"), rest.get("x2"), rest.get("y2"))
        alts = [dict(zip(("x1", "y1", "x2", "y2"), p)), dict(zip(("x", "y", "to_x", "to_y"), p)),
                dict(zip(("from_x", "from_y", "to_x", "to_y"), p)), dict(zip(("start_x", "start_y", "end_x", "end_y"), p)), rest]
    elif k == "key":
        v = keyname(rest.get("key"))
        alts = [{"key": v}, {"keys": v}, {"keys": v.split("+")}, {"text": v}]
    elif k == "scroll":
        n = rest["amount"]
        at = {"x": rest["x"], "y": rest["y"]}
        alts = [dict(at, dy=n), dict(at, delta_y=n), dict(at, amount=n), dict(at, clicks=n), dict(at, scroll_y=n),
                dict(at, direction="down" if n > 0 else "up", amount=abs(n)), dict(at, direction="down" if n > 0 else "up", clicks=abs(n)), dict(at, amount=-n), dict(at, dy=-n)]
    elif k == "wait":
        t = float(rest.get("seconds", 1))
        alts = [{"seconds": t}, {"ms": int(t * 1000)}, {"duration": t}, {}]
    return [("%s/%d" % (key, i), dict({key: k}, **alt)) for i, alt in enumerate(alts)
            for key in ("type", "action", "kind")]


def _memo(new=None):
    path = os.path.join(HOME, "gui.json")
    if new is not None:
        with open(path, "w") as f:
            json.dump(new, f)
        return new
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _gui_do(a):
    memo, k = _memo(), a["action"]
    if k == "scroll" and memo.get("unit"):
        a = dict(a, amount=a["amount"] * memo["unit"])
    forms = _gui_forms(a)
    key = memo.get("_key")
    order = {memo.get(k): -2}
    forms.sort(key=lambda f: order.get(f[0], -1 if key and f[0].startswith(key + "/") else 0))
    # máy chủ có thể nhận cả JSON sai tên trường rồi lờ đi: lần cuộn/bấm phím đầu phải thấy màn hình đổi thật mới nhớ dạng đó.
    # Enter và phím cách không thử kiểu này, vì có thể gửi biểu mẫu hai lần.
    quiet = k == "key" and re.search(r"Return|space", keyname(a.get("key")))
    prove = k in ("scroll", "key") and not memo.get(k) and not quiet and memo.get("tries_" + k, 0) < 4
    before = _grab() if prove else None
    first = taken = None
    for name, body in forms:
        code, resp = _gui_call("/v1/action", body)
        if code < 400:
            if "/" in name:
                memo["_key"] = name.split("/")[0]
            extra = resp.decode("utf-8", "replace") if len(resp) < 400 else ""
            taken = taken or name
            if prove:
                now = _settle(None, 1.5)
                if _changed(before, now) is None:
                    continue
                moved = _shift(before, now) if k == "scroll" else 0
                if moved and (moved > 0) != (a["amount"] > 0):       # cuộn ngược chiều: thử dạng khác
                    before = now
                    continue
                if moved and abs(abs(moved) - abs(a["amount"])) <= 1:        # trôi đúng từng ấy pixel: máy chủ tính theo pixel, không theo nấc chuột
                    memo["unit"] = 100
                    _memo(dict(memo, scroll=name))
                    return _gui_do(a)
            if not quiet:
                memo[k] = name
            _memo(memo)
            return "%s: %s" % (k, extra) if re.search(r'"ok":\s*false|"error":\s*"', extra) else None
        first = first or "HTTP %d %s (gửi %s)" % (code, resp.decode("utf-8", "replace")[:500], json.dumps(body, ensure_ascii=False))
        if code not in (400, 404, 415, 422):
            return "%s lỗi: %s" % (k, first)
    if taken and k == "scroll" and not memo.get("big"):
        # vài nấc không nhúc nhích: có thể máy chủ tính theo pixel, nên thử một lần với 20 lần giá trị đó
        memo["big"] = True
        for name, body in _gui_forms(dict(a, amount=a["amount"] * 20)):
            if name.startswith(memo["_key"] + "/") and {"dy", "delta_y", "amount", "scroll_y"} & set(body) and "direction" not in body:
                code, _ = _gui_call("/v1/action", body)
                now = _settle(None, 1.5) if code < 400 else before
                if _changed(before, now):
                    moved = _shift(before, now)
                    if moved and (moved > 0) != (a["amount"] > 0):
                        before = now
                        continue
                    _memo(dict(memo, scroll=name, unit=100))
                    return None
    if taken:                            # có dạng được nhận nhưng màn hình không đổi: có thể chỉ là không có gì để cuộn
        memo["tries_" + k] = memo.get("tries_" + k, 0) + 1
        _memo(memo)
        return None
    return "%s bị từ chối: %s. Dùng action=raw với body đúng tên trường mà lỗi này nêu." % (k, first)


def _plain(a, size, scale):
    """Một thao tác của model thành các thao tác cơ bản đã kiểm tra tọa độ."""
    import unicodedata
    a = {k: v for k, v in a.items() if v is not None}
    k = a["action"] = str(a.get("action") or a.pop("type", "")).lower()
    for name in ("coordinate", "point", "position"):           # vài model quen ghi [x, y]
        if isinstance(a.get(name), list) and len(a[name]) >= 2:
            a["x"], a["y"] = a.pop(name)[:2]
    if isinstance(a.get("x"), list) and len(a["x"]) >= 2:
        a["x"], a["y"] = a["x"][:2]
    for n, side in (("x", 0), ("y", 1), ("x2", 0), ("y2", 1)):
        if n in a:
            v = float(a[n])
            v = v * size[side] / scale if scale else v
            if not 0 <= v <= size[side]:
                raise ValueError("%s=%s nằm ngoài màn hình %dx%d" % (n, a[n], size[0], size[1]))
            a[n] = min(int(round(v)), size[side] - 1)
    if k in ("click", "double_click", "right_click", "drag") and not ("x" in a and "y" in a):
        raise ValueError("%s cần x và y" % k)
    if "text" in a:
        a["text"] = unicodedata.normalize("NFC", str(a["text"]))
    if k == "right_click" and _is_gui():
        a.update(action="click", button="right")
    if k == "scroll":
        a["amount"] = int(float(a.get("amount") or 5))
        a.setdefault("x", size[0] // 2)
        a.setdefault("y", size[1] // 2)
    if k == "fill":                       # bấm vào ô, xóa nội dung cũ, gõ nội dung mới
        many = "\n" in a.get("text", "")
        click = [{"action": "click", "x": a["x"], "y": a["y"]}] if "x" in a else []
        return click + [{"action": "key", "key": q} for q in (("ctrl+End", "ctrl+shift+Home") if many else ("End", "shift+Home"))] + [
            {"action": "key", "key": "BackSpace"}] + ([{"action": "type", "text": a["text"]}] if a.get("text") else [])
    return [a]


def ready(most=25):
    """Chờ phần mềm vẽ xong lần đầu: màn hình đen hoặc một màu nghĩa là chưa mở."""
    end = time.time() + most
    while True:
        try:
            png = _grab()
            if not have("PIL", "pillow"):        # ảnh một màu nén còn vài KB
                if len(png) > 6000:
                    return _settle()
                raise OSError("màn hình trống")
            colors = _open(png).resize((160, 100)).getcolors(16000) or []
            if len(colors) > 12 and max(n for n, _ in colors) < 15600:
                return _settle()
        except (OSError, RuntimeError):
            if time.time() > end:
                raise
        if time.time() > end:
            return png
        time.sleep(0.7)


def screen(actions=None, crop=None, scale=None, each=False, wait_ready=False):
    try:
        with open(SHOT(), "rb") as f:
            last = f.read()
    except OSError:
        last = None
    log, frames, start, err = [], [], last, None
    size = _size(last) if last else None
    for n, a in enumerate(actions or []):
        if size is None:
            last = start = _grab()
            size = _size(last)
        try:
            if str(a.get("action")).lower() == "wait":
                time.sleep(min(8.0, float(a.get("seconds") or 1)))
                continue
            err = None
            for b in _plain(a, size, scale) if a.get("action") != "raw" else [a]:
                err = _gui_do(b) if _is_gui() else _x11_do(b)
                if err:
                    break
                time.sleep(0.12)
        except (ValueError, TypeError, KeyError) as e:
            err = "%s: %s" % (type(e).__name__, e)
        if err:
            log.append("Thao tác %d/%d bị lỗi, các thao tác sau CHƯA chạy: %s" % (n + 1, len(actions), err))
            break
        if each and n < len(actions) - 1:
            now = _settle(last, 2.0)
            if _changed(last, now) is None:
                log.append("Từ thao tác %d màn hình không đổi nữa (đã hết trang?), các thao tác sau CHƯA chạy." % (n + 1))
                break
            frames.append(now)
            last = now
    png = ready() if wait_ready else _settle(last if actions else None)
    with open(SHOT(), "wb") as f:
        f.write(png)
    size = _size(png)
    text = "màn hình %dx%d" % size
    if actions and start:
        box = _changed(start, png)
        text += ". Vùng thay đổi so với ảnh trước: x %d-%d, y %d-%d" % (box[0], box[2], box[1], box[3]) if box else (
            ". KHÔNG có gì thay đổi so với ảnh trước: có thể bấm trượt, nút không bấm được, hoặc đã cuộn hết")
    if crop:
        out = view(SHOT(), crop=crop)
        out["text"] = text + ". Ảnh là phần phóng to %s; tọa độ bấm vẫn tính theo TOÀN màn hình%s" % (crop, "; mực đỏ trong phần này: " + out["red"] if out["red"] else "")
    else:
        frames = [f for k, f in enumerate(frames) if _changed(f, frames[k + 1] if k + 1 < len(frames) else png)][-5:]
        out = {"text": text, "image": base64.b64encode(png).decode(), "mime": "image/png"}
        if frames:
            out["before"] = [base64.b64encode(f).decode() for f in frames]
            out["text"] += ". %d ảnh theo thứ tự thao tác, ảnh cuối là hiện tại" % (len(frames) + 1)
    if log:
        out["text"] += "\n" + "\n".join(log)
        out["error"] = bool(err)
    out["same"] = bool(actions and start and not _changed(start, png))
    return out


# ---------------------------------------------------------------- theo dõi tệp gốc
def _tree():
    out = {}
    for root, dirs, names in os.walk(APP):
        if root == APP:
            dirs[:] = [d for d in dirs if d != "output"]
        for n in names:
            p = os.path.join(root, n)
            if os.path.isfile(p) and not os.path.islink(p):
                with open(p, "rb") as f:
                    out[p] = hashlib.sha256(f.read()).hexdigest()
    return out


def snap(gate=False):
    os.makedirs(HOME, exist_ok=True)
    t = _tree()
    with open(os.path.join(HOME, "snap.json"), "w") as f:
        json.dump(t, f)
    if gate:                             # cửa chặn thao tác ghi đầu tiên, mở bằng commit_plan
        with open(os.path.join(HOME, "lock"), "w") as f:
            f.write("0")
    if sum(os.path.getsize(p) for p in t) < 200 * 10**6:
        shutil.copytree(APP, os.path.join(HOME, "orig"), dirs_exist_ok=True, symlinks=True,
                        ignore=lambda d, n: ["output"] if d == APP else [])
    names = sorted(os.path.relpath(p, APP) for p in t)
    tools = [x for x in ("curl", "pdftotext", "pdftoppm", "tesseract", "xdotool", "import", "libreoffice", "jq") if shutil.which(x)]
    mods = []
    for m in ("pdfplumber", "openpyxl", "PIL", "pandas", "docx", "requests", "lxml"):
        try:
            __import__(m)
            mods.append(m)
        except Exception:
            pass
    shown = "\n".join(names[:150]) + ("\n... và %d tệp nữa" % (len(names) - 150) if len(names) > 150 else "")
    return "Tệp trong /app (trừ output):\n%s\nPython %s; có sẵn: %s; module: %s" % (
        shown, sys.version.split()[0], ", ".join(tools) or "-", ", ".join(mods) or "-")


ARCHIVE = (".zip", ".tar", ".tar.gz", ".tgz")
DATA = (".csv", ".tsv", ".json", ".jsonl", ".log", ".xlsx", ".xlsm", ".xml", ".gz")
TEXT = (".pdf", ".docx", ".txt", ".md", ".eml", ".html", ".yaml", ".yml", ".ini", ".conf", ".png", ".jpg", ".jpeg", ".webp")


def warm():
    """Cài sẵn thư viện cần cho loại tệp có trong /app, để không tốn giờ của task."""
    names = [n.lower() for _, _, ns in os.walk(APP) for n in ns]
    for ext, mods in ((".pdf", [("pdfplumber", None), ("pypdfium2", None), ("PIL", "pillow")]), (".xlsx", [("openpyxl", None)]),
                      ((".png", ".jpg", ".jpeg"), [("PIL", "pillow")])):
        if any(n.endswith(ext) for n in names):
            for m, p in mods:
                have(m, p)
    return "ok"


def readable(path):
    """Đọc được thành chữ: theo đuôi tệp, hoặc theo nội dung (.env, .service, .jobs, .log.1, tệp không đuôi)."""
    if path.lower().endswith(TEXT + DATA + ARCHIVE):
        return True
    try:
        with open(path, "rb") as f:
            head = f.read(4000)
        return b"\0" not in head and head[:4] != b"%PDF" and bool(head.decode("utf-8", "ignore").strip())
    except OSError:
        return False


def inside(folder, most=60):
    """Tệp đọc được trong thư mục (kể cả thư mục con, tệp ẩn) và ghi chú về phần bị bỏ lại."""
    files = sorted(os.path.join(r, n) for r, ds, ns in os.walk(folder) for n in ns if "/.git/" not in r + "/")
    ok = [f for f in files if readable(f)]
    if not ok or len(ok) > most:
        return [folder], ""
    left = [os.path.relpath(f, folder) for f in files if f not in ok]
    return ok, "[KHÔNG đọc được thành chữ trong %s: %s]" % (folder, ", ".join(left[:40])) if left else ""


POLICY = re.compile(r"quy[_\- ]?(?:che|dinh|trinh)|chinh[_\- ]?sach|phu[_\- ]?luc|the[_\- ]?le|huong[_\- ]?dan|noi[_\- ]?quy|thong[_\- ]?bao|cong[_\- ]?van|polic|readme|rule", re.I)


def prefetch(task, limit):
    """Nội dung tệp đầu vào cho tin nhắn đầu tiên: quy chế trước, chứng từ sau, dữ liệu cuối. Bớt 1-3 lượt gọi model mỗi task."""
    files = []
    for root, dirs, names in os.walk(APP):
        dirs[:] = [d for d in dirs if d != ".git" and not (root == APP and d == "output")]
        files += [os.path.join(root, n) for n in names if not (root == APP and n.startswith("."))]
    files = sorted(f for f in files if os.path.getsize(f) < 20 * 10**6 and readable(f))
    named = {f for f in files if os.path.basename(f) in task}
    rules = {f for f in files if POLICY.search(os.path.relpath(f, APP))}
    # thư mục quá nhiều tệp thì chỉ đọc tệp được đề nhắc tên và quy chế; phần còn lại model tự lọc bằng code
    chosen = files if len(files) <= 40 else [f for f in files if f in named or f in rules][:25]
    data = lambda f: f.lower().endswith(DATA + ARCHIVE)
    chosen.sort(key=lambda f: (data(f), f not in rules, f not in named, f))
    family = {}
    for f in chosen:
        family.setdefault((os.path.dirname(f), re.sub(r"\d+", "#", os.path.basename(f))), []).append(f)
    texts, skipped = [], []
    for f in chosen:
        mark = len(SCANS)
        try:
            text = doc(f)
        except Exception as e:
            text = "LỖI đọc: %s" % e
        fs = family[os.path.dirname(f), re.sub(r"\d+", "#", os.path.basename(f))]
        # nhiều trang quét cùng mẫu tên (phieu_01, phieu_02...): chỉ chép 2 tệp làm mẫu, vì chép hết rất tốn token
        if len(fs) >= 8 and fs.index(f) >= 2 and f not in named and len(SCANS) > mark:
            del SCANS[mark:]
            skipped.append(f)
        else:
            texts.append([f, text])
    # vòng 1: tài liệu gần như trọn, dữ liệu lấy mẫu; vòng 2: chỗ còn thừa dành cho tệp đang bị cắt
    room, caps = limit, []
    for i, (f, text) in enumerate(texts):
        want = 400 if f.lower().endswith(ARCHIVE) else 1800 if data(f) else max(2500, room // max(1, min(4, len(texts) - i)))
        cap = min(len(text), want, max(0, room))
        cap = 0 if cap < min(300, len(text)) else cap
        caps.append(cap)
        room -= cap + (len(f) + 60 if cap else 0)
    for i, (f, text) in enumerate(texts):
        if 0 < caps[i] < len(text) and room > 500 and not (data(f) and len(text) > min(room, 8000)):    # bảng lớn thì để code đọc
            more = min(room, len(text) - caps[i])
            caps[i] += more
            room -= more
    out, short = [], []
    for (f, text), cap in zip(texts, caps):
        if not cap and text:
            short.append(f)
            continue
        if len(text) > cap:
            text = "%s\n...[MỚI XEM %d/%d ký tự; đọc tiếp bằng doc() trong python]" % (text[:cap], cap, len(text))
        out.append("##### %s\n%s" % (f, text))
    rel = lambda fs: ", ".join(os.path.relpath(f, APP) for f in fs[:40]) + (" ... và %d tệp nữa" % (len(fs) - 40) if len(fs) > 40 else "")
    if skipped:
        out.append("[%d tệp quét cùng mẫu tên CHƯA đọc: %s. Cần thì đưa cả thư mục vào một lần read_docs]" % (len(skipped), rel(skipped)))
    if short:
        out.append("[CHƯA in vì hết chỗ, dùng doc() trong python: %s]" % rel(short))
    rest = [f for f in files if f not in chosen]
    if rest:
        out.append("[%d tệp khác CHƯA đọc: %s]" % (len(rest), rel(rest)))
    return "\n\n".join(out)


# ---------------------------------------------------------------- soát tệp kết quả
def _template(text):
    """Mẫu JSON trong đề, có chỗ trống <...>, "..." và "A" | "B", thành cây mô tả kiểu. Không hiểu thì báo ValueError."""
    toks = re.findall(r'"(?:[^"\\]|\\.)*"|<[^>]*>|\.{3,}|-?\d+(?:\.\d+)?|true|false|null|[{}\[\]:,|]', text)
    pos = [0]
    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else ""
    def take(want=None):
        t = peek()
        if not t or (want and t != want):
            raise ValueError("mẫu lạ")
        pos[0] += 1
        return t
    def value():
        alts = [one()]
        while peek() == "|":
            take()
            alts.append(one())
        return alts[0] if len(alts) == 1 else ("alt", alts)
    def one():
        t = take()
        if t == "{":
            keys, anykey = {}, None
            while peek() != "}":
                k = take()
                if k.startswith("..."):
                    pass
                else:
                    take(":")
                    v = value()
                    if "<" in k or ".." in k:
                        anykey = v
                    else:
                        keys[json.loads(k)] = v
                if peek() == ",":
                    take()
            take()
            return ("obj", keys, anykey)
        if t == "[":
            items = []
            while peek() != "]":
                if peek().startswith("..."):
                    take()
                else:
                    items.append(value())
                if peek() == ",":
                    take()
            take()
            return ("arr", items)
        if t[0] == '"':
            return ("str", json.loads(t))
        if t[0] == "<":
            low = t.lower()
            if "null" in low:
                return ("any",)
            return ("num", "nguyên" in low or "đồng" in low) if re.search(r"^<số>$|\bsố (?!phiếu|đề nghị|hóa đơn|hợp đồng|chứng từ|đơn hàng)|tổng", low) and "mã" not in low else ("any",)
        if t in ("true", "false"):
            return ("bool",)
        if t == "null":
            return ("null",)
        return ("num", False)
    v = value()
    if pos[0] != len(toks):
        raise ValueError("mẫu lạ")
    return v


def _match(t, v, at="", out=None):
    """So giá trị với cây mẫu; trả về danh sách chỗ khác mẫu."""
    out = [] if out is None else out
    kind = {dict: "object", list: "mảng", str: "chuỗi", bool: "true/false", int: "số", float: "số", type(None): "null"}[type(v)]
    here = at or "gốc"
    if t[0] == "alt":
        words = [a[1] for a in t[1] if a[0] == "str"]
        fixed = words and not any(".." in w or "<" in w for w in words)
        if isinstance(v, str) and fixed and v not in words:
            out.append("%s = %r, đề chỉ nêu %s" % (here, v, " / ".join(words)))
        elif all(_match(a, v, at) for a in t[1]) and not isinstance(v, str):
            out.append("%s là %s, khác mẫu trong đề" % (here, kind))
    elif t[0] == "obj":
        if not isinstance(v, dict):
            out.append("%s phải là object, đang là %s" % (here, kind))
            return out
        for k, sub in t[1].items():
            if k in v:
                _match(sub, v[k], at + "." + k, out)
            else:
                out.append("%s thiếu khóa %r" % (here, k))
        for k in v:
            if k not in t[1]:
                if t[2]:
                    _match(t[2], v[k], at + "." + k, out)
                elif t[1]:
                    out.append("%s thừa khóa %r" % (here, k))
    elif t[0] == "arr":
        if not isinstance(v, list):
            out.append("%s phải là mảng, đang là %s" % (here, kind))
        elif len(t[1]) == 1:
            for i, x in enumerate(v):
                _match(t[1][0], x, "%s[%d]" % (at, i), out)
        elif t[1] and all(a[0] == "str" for a in t[1]) and any(not isinstance(x, str) for x in v):
            out.append("%s phải gồm các chuỗi" % here)
        elif t[1] and t[1][-1][0] == "alt":
            for i, x in enumerate(v):
                _match(t[1][-1], x, "%s[%d]" % (at, i), out)
    elif t[0] == "str" and not isinstance(v, str):
        out.append("%s phải là chuỗi, đang là %s" % (here, kind))
    elif t[0] == "num":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            out.append("%s phải là số, đang là %s" % (here, kind))
        elif t[1] and isinstance(v, float):
            out.append("%s nên là số nguyên, đang là %r" % (here, v))
    elif t[0] == "bool" and not isinstance(v, bool):
        out.append("%s phải là true/false, đang là %s" % (here, kind))
    elif t[0] == "null" and v is not None:
        out.append("%s phải là null" % here)
    return out


def shape(task, paths):
    """{tệp kết quả: mẫu}: chỉ ghép khi không thể nhầm (một mẫu cho một tệp cùng loại)."""
    blocks = [b.strip() for b in re.findall(r"```\w*\n(.*?)```", task, re.S)]
    found = {}
    for ext, mine in ((".json", [b for b in blocks if b[:1] in "{["]), (".csv", [b for b in blocks if b[:1] not in "{[" and "," in b])):
        fs = [p for p in paths if p.endswith(ext)]
        if len(fs) == 1 and len(mine) == 1:
            found[fs[0]] = mine[0]
    return found


def book_diff(old, new):
    """So sổ tính kết quả với bản gốc cùng tên. Trả về (lỗi chắc chắn, bản kê thay đổi)."""
    ox = need("openpyxl")
    a, b = ox.load_workbook(old), ox.load_workbook(new)
    bad, rows, n, lost = [], [], 0, []
    gone = [x for x in a.sheetnames if x not in b.sheetnames]
    more = [x for x in b.sheetnames if x not in a.sheetnames]
    if gone:
        bad.append("mất sheet so với bản gốc: %s" % ", ".join(gone))
    if more:
        rows.append("sheet mới: " + ", ".join(more))
    for name in a.sheetnames:
        if name in gone:
            continue
        p, q = a[name], b[name]
        for r in range(1, max(p.max_row, q.max_row) + 1):
            for c in range(1, max(p.max_column, q.max_column) + 1):
                u, v = p.cell(r, c).value, q.cell(r, c).value
                if u != v:
                    n += 1
                    if isinstance(u, str) and u.startswith("=") and not (isinstance(v, str) and v.startswith("=")):
                        lost.append("%s!%s" % (name, q.cell(r, c).coordinate))
                    if len(rows) < 40:
                        rows.append("%s!%s: %r -> %r" % (name, q.cell(r, c).coordinate, u, v))
        if set(map(str, p.merged_cells.ranges)) != set(map(str, q.merged_cells.ranges)):
            rows.append("%s: ô gộp thay đổi" % name)
    if lost:
        rows.append("CÔNG THỨC GỐC BỊ THAY: " + ", ".join(lost[:20]))
    return bad, "[so với bản gốc: %d ô khác]\n%s" % (n, "\n".join(rows))


def uncovered(ids, paths):
    """Mã có trong bảng quyết định nhưng không thấy trong thao tác đã gửi lẫn tệp kết quả. Không mã nào thấy thì coi như không so được."""
    text = ""
    for p in [os.path.join(HOME, "actions.log")] + [os.path.join(APP, os.path.relpath(p, "/app")) for p in paths]:
        try:
            text += doc(p) if os.path.isfile(p) and p.endswith((".xlsx", ".docx")) else open(p, encoding="utf-8", errors="replace").read()
        except (OSError, ValueError):
            pass
    miss = [i for i in ids if str(i) not in text]
    return miss if len(miss) < len(ids) else []


def check(paths, task=""):
    """Kiểm tệp kết quả và tệp gốc trước khi kết thúc. Trả về (vấn đề, tóm tắt)."""
    bad, seen = [], []
    want = shape(task, paths)
    for p in paths:
        real = os.path.join(APP, os.path.relpath(p, "/app"))
        if not os.path.exists(real):
            bad.append("chưa có %s" % p)
            continue
        if os.path.isdir(real):
            seen.append("%s:\n%s" % (p, doc(real)[:2500]))
            continue
        try:
            extra = ""
            if os.path.getsize(real) == 0:
                bad.append("%s rỗng" % p)
            if real.endswith(".json"):
                with open(real, encoding="utf-8") as f:
                    value = json.load(f)
                if p in want:
                    try:
                        diff = _match(_template(want[p]), value)
                    except (ValueError, KeyError):
                        diff = []
                    bad += ["%s: %s" % (p, d) for d in diff[:8]]
            elif real.endswith((".csv", ".txt")):
                with open(real, "rb") as f:
                    text = f.read().decode("utf-8-sig")
                head = want.get(p, "").split("\n")[0].strip()
                if head and "<" not in head and text.split("\n")[0].strip() != head:
                    bad.append("%s: dòng đầu là %r, đề ghi %r" % (p, text.split("\n")[0].strip()[:200], head))
            elif real.endswith((".xlsx", ".xlsm")):
                olds = [o for o in _tree() if os.path.basename(o) == os.path.basename(real)]
                if len(olds) == 1:
                    wrong, extra = book_diff(olds[0], real)
                    bad += ["%s: %s" % (p, w) for w in wrong]
            seen.append("%s:\n%s%s" % (p, extra[:3000] + "\n" if extra else "", doc(real)[:4000]))
        except Exception as e:
            bad.append("%s không đọc được: %s" % (p, e))
    try:
        with open(os.path.join(HOME, "snap.json")) as f:
            old = json.load(f)
        new = _tree()
        for p in sorted(set(old) | set(new)):
            if old.get(p) != new.get(p):
                what = "bị sửa" if p in old and p in new else "bị xóa" if p in old else "mới thêm"
                bad.append("tệp ngoài output %s: %s (bản gốc ở %s)" % (what, p, os.path.join(HOME, "orig", os.path.relpath(p, APP))))
    except (OSError, ValueError):
        pass
    return bad, "\n\n".join(seen)


def main():
    cmd = sys.argv[1]
    a = json.loads(base64.b64decode(sys.argv[2])) if len(sys.argv) > 2 else {}
    os.makedirs(HOME, exist_ok=True)
    try:
        if cmd == "snap":
            r = {"text": snap(a.get("gate"))}
        elif cmd == "doc":
            texts, paths = [], []
            for p in a["paths"]:                 # thư mục có tệp đọc được: đọc luôn các tệp trong đó
                more, note = inside(p) if os.path.isdir(p) else ([p], "")
                paths += more
                texts += [note] if note else []
            for p in paths:
                try:
                    texts.append("##### %s\n%s" % (p, doc(p, a.get("pages"))))
                except Exception as e:
                    texts.append("##### %s\nLỖI: %s" % (p, e))
            room = int(a.get("limit") or 0)
            if room and len(texts) > 1 and sum(map(len, texts)) > room:     # chia đều chỗ, tránh mất hẳn các tệp ở giữa
                cap = room // len(texts)
                spare = sum(cap - len(t) for t in texts if len(t) < cap)
                cap += spare // max(1, sum(len(t) >= cap for t in texts)) - 80
                texts = [t if len(t) <= cap else "%s\n...[mới in %d/%d ký tự; phần còn lại: doc() trong python]" % (t[:max(200, cap)], cap, len(t)) for t in texts]
                a["limit"] = 0
            r = {"text": "\n\n".join(texts), "scans": SCANS, "digests": DIGESTS}
        elif cmd == "render":
            r = {"text": "", "images": [dict(view(q[0], q[1], max_pixels=1100000, trim=len(q) < 3, crop=q[2] if len(q) > 2 else None), path=q[0], page=q[1]) for q in a["items"]]}
        elif cmd == "view":
            r = view(a["path"], a.get("page") or 1, a.get("crop"))
        elif cmd == "web":
            texts = []

            def one(q):
                try:
                    if q.get("follow") or q.get("all_pages"):
                        return crawl(q["url"], q.get("follow"))
                    return web(q["url"], q.get("method") or "GET", q.get("form"), q.get("json"), repeat=bool(q.get("repeat")))
                except Exception as e:
                    return "[%s %s LỖI: %s]" % (q.get("method", "GET"), q.get("url"), e)
            if all((q.get("method") or "GET") == "GET" for q in a["requests"]):
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(6) as pool:         # chỉ đọc nên chạy song song được
                    texts = list(pool.map(one, a["requests"]))
            else:
                texts = [one(q) for q in a["requests"]]
            r = {"text": "\n\n".join(texts), "scans": SCANS, "digests": DIGESTS}
        elif cmd == "warm":
            r = {"text": warm()}
        elif cmd == "prefetch":
            r = {"text": prefetch(a["task"], a["room"]), "scans": SCANS, "digests": DIGESTS}
        elif cmd == "screen":
            r = screen(a.get("actions"), a.get("crop"), a.get("scale"), a.get("each"), a.get("wait_ready"))
        elif cmd == "check":
            bad, seen = check(a["paths"], a.get("task") or "")
            lack = uncovered(a["ids"], a["paths"]) if a.get("ids") else []
            r = {"text": seen, "bad": bad, "lack": lack}
        else:
            r = {"text": "lệnh lạ " + cmd, "error": True}
    except Exception as e:
        r = {"text": "LỖI %s: %s" % (type(e).__name__, e), "error": True}
    limit = int(a.get("limit") or 0)
    if limit and len(r["text"]) > limit:
        fd, path = tempfile.mkstemp(dir=HOME, prefix="full_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(r["text"])
        n = len(r["text"])
        r["text"] = "%s\n...[cắt %d ký tự; bản đầy đủ: %s, dùng grep/sed để đọc tiếp]...\n%s" % (
            r["text"][:limit * 2 // 3], n - limit, path, r["text"][-(limit // 3):])
    print("\n" + MARK)
    print(json.dumps(r, ensure_ascii=True))


if __name__ == "__main__":
    main()
