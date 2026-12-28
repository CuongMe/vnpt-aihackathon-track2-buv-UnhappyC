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
    try:
        return __import__(module)
    except ImportError:
        cmd = [sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", package or module]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if r.returncode:
            r = subprocess.run(cmd + ["--break-system-packages"], capture_output=True, text=True, timeout=90)
        if r.returncode:
            raise RuntimeError("không cài được %s: %s" % (package or module, r.stderr[-300:]))
        import importlib
        importlib.invalidate_caches()
        return __import__(module)


# ---------------------------------------------------------------- tài liệu
SCANS = []      # [đường dẫn, trang] không có lớp chữ: harness sẽ nhờ model đọc bằng mắt


def scan_text(path, page):
    """Bản chép của trang quét/ảnh do harness lưu lại; None nếu chưa có (khi đó ghi vào SCANS)."""
    path = os.path.abspath(path)
    try:
        with open(os.path.join(HOME, "scans.json"), encoding="utf-8") as f:
            text = json.load(f).get("%s#%d" % (path, page))
    except (OSError, ValueError):
        text = None
    if text is None:
        SCANS.append([path, page])
    return text


def _pdf(path, pages=None):
    pl = need("pdfplumber")
    out = []
    with pl.open(path) as d:
        out.append("[PDF %d trang]" % len(d.pages))
        for i in _pages(pages, len(d.pages)):
            p = d.pages[i]
            text = (p.extract_text() or "").strip()
            note = ""
            if len(text) < 40:
                seen = scan_text(path, i + 1)
                note = "  (trang quét, không có lớp chữ: đọc bằng read_docs hoặc view_image)"
                if seen is not None:
                    text, note = seen, "  (trang quét, chép bằng mắt; số quan trọng nên kiểm lại bằng view_image)"
            elif p.images:
                note = "  (có %d ảnh nhúng: dùng view_image nếu cần xem dấu, chữ ký, bảng ảnh)" % len(p.images)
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
        seen = scan_text(path, 1)
        if seen is not None:
            return "(ảnh, chép bằng mắt; số quan trọng nên kiểm lại bằng view_image)\n" + seen
        return "[tệp ảnh: đọc bằng read_docs hoặc view_image]"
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


def view(path, page=1, crop=None, max_pixels=1300000):
    """crop = [trái, trên, phải, dưới] theo tỉ lệ 0..1."""
    need("PIL", "pillow")
    from PIL import Image, ImageOps
    with open(path, "rb") as f:
        head = f.read(4)
    if head == b"%PDF":
        d = need("pypdfium2").PdfDocument(path)
        if not 1 <= int(page) <= len(d):
            raise ValueError("PDF chỉ có %d trang" % len(d))
        im = d[int(page) - 1].render(scale=(220 if crop else 130) / 72).to_pil()
        note = "trang %s/%d" % (page, len(d))
    else:
        im = ImageOps.exif_transpose(Image.open(path))
        note = "ảnh"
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
    return {"text": "%s %s, gốc %dx%d, gửi %dx%d" % (path, note, full[0], full[1], size[0], size[1]), "image": data, "mime": mime}


# ---------------------------------------------------------------- web
VOID = {"br", "hr", "img", "input", "meta", "link"}


class Page(html.parser.HTMLParser):
    """HTML thành chữ gọn: bảng dạng a | b, liên kết [chữ](href), form liệt kê đủ trường."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.href, self.sel, self.opt, self.scripts = [], 0, None, None, None, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and a.get("src"):
            self.scripts.append(a["src"])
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
            self.out.append("{nút name=%s value=%s: " % (a.get("name"), a.get("value")))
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
        elif tag in ("h1", "h2", "h3", "table"):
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
    sig = hashlib.sha256(("%s %s " % (method, url)).encode() + (data or b"")).hexdigest()
    if method not in ("GET", "HEAD") and sig in _ledger() and not repeat:
        return "[CHẶN: request ghi y hệt đã thành công trước đó; nếu thật sự cần gửi lại, đặt repeat=true]"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=head, method=method), timeout=40) as r:
            code, final, body, info = r.status, r.geturl(), r.read(), r.headers
    except urllib.error.HTTPError as e:
        code, final, body, info = e.code, e.geturl(), e.read(), e.headers
    if method not in ("GET", "HEAD") and code < 400:
        done = _ledger() + [sig]
        with open(os.path.join(HOME, "posts.json"), "w") as f:
            json.dump(done, f)
    kind = info.get_content_type()
    is_text = kind.startswith("text/") or "json" in kind or "xml" in kind or "javascript" in kind
    if raw:
        return body.decode(info.get_content_charset() or "utf-8", "replace") if is_text else body
    line = "[%s %s -> HTTP %d %s%s]\n" % (method, url, code, kind, "" if final == url else ", chuyển tới " + final)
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


# ---------------------------------------------------------------- màn hình
def _x(*cmd, **kw):
    env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY") or ":99")
    return subprocess.run(cmd, env=env, capture_output=True, timeout=kw.get("timeout", 20))


def x11(actions):
    log = []
    for a in actions:
        k = a.get("action")
        if k in ("click", "double_click", "right_click"):
            btn = "3" if k == "right_click" else str(a.get("button", 1))
            r = _x("xdotool", "mousemove", str(int(a["x"])), str(int(a["y"])), "click",
                   "--repeat", "2" if k == "double_click" else "1", "--delay", "90", btn)
        elif k == "drag":
            r = _x("xdotool", "mousemove", str(int(a["x"])), str(int(a["y"])), "mousedown", "1",
                   "mousemove", str(int(a["x2"])), str(int(a["y2"])), "mouseup", "1")
        elif k == "type":
            r = _x("xdotool", "type", "--delay", "20", "--", str(a["text"]), timeout=60)
        elif k == "key":
            r = _x("xdotool", "key", "--delay", "40", *str(a["key"]).split())
        elif k == "scroll":
            n = int(a.get("amount", 3))
            r = _x("xdotool", "mousemove", str(int(a.get("x", 640))), str(int(a.get("y", 400))), "click",
                   "--repeat", str(max(1, abs(n))), "--delay", "40", "5" if n > 0 else "4")
        elif k == "wait":
            time.sleep(min(5.0, float(a.get("seconds", 1))))
            r = None
        else:
            raise ValueError("action không hỗ trợ: %r" % k)
        if r is not None and r.returncode:
            log.append("%s lỗi: %s" % (k, r.stderr.decode("utf-8", "replace")[-200:]))
            break
        time.sleep(0.25)
    time.sleep(0.4)
    path = os.path.join(HOME, "screen.png")
    r = _x("import", "-window", "root", path)
    if r.returncode:
        raise RuntimeError("không chụp được màn hình: " + r.stderr.decode("utf-8", "replace")[-200:])
    return path, log


def _gui_call(path, body=None):
    with open(os.path.join(APP, ".gui_token")) as f:
        token = f.read().strip()
    head = {"Authorization": "Bearer " + token}
    if body is not None:
        head["Content-Type"] = "application/json"
    base = os.environ.get("BOX_GUI", "http://gui.local:8000")
    req = urllib.request.Request(base + path, headers=head, data=None if body is None else json.dumps(body, ensure_ascii=False).encode())
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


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
        v = rest.get("key")
        alts = [{"key": v}, {"keys": v}, {"keys": str(v).split("+")}, {"text": v}]
    elif k == "scroll":
        n = int(rest.get("amount", 3))
        at = {"x": rest.get("x", 640), "y": rest.get("y", 360)}
        alts = [dict(at, dy=n), dict(at, delta_y=n), dict(at, amount=n), dict(at, clicks=n),
                dict(at, direction="down" if n > 0 else "up", amount=abs(n))]
    elif k == "wait":
        s = float(rest.get("seconds", 1))
        alts = [{"seconds": s}, {"ms": int(s * 1000)}, {"duration": s}, {}]
    return [("%s/%d" % (key, i), dict({key: k}, **alt)) for i, alt in enumerate(alts)
            for key in ("type", "action", "kind")]


def gui(actions):
    log, memo_path = [], os.path.join(HOME, "gui.json")
    try:
        with open(memo_path) as f:
            memo = json.load(f)
    except (OSError, ValueError):
        memo = {}
    for a in actions:
        k = a.get("action")
        forms = _gui_forms(a)
        key = memo.get("_key")
        order = {memo.get(k): -2}
        forms.sort(key=lambda f: order.get(f[0], -1 if key and f[0].startswith(key + "/") else 0))
        first = None
        for name, body in forms:
            code, resp = _gui_call("/v1/action", body)
            if code < 400:
                memo[k] = name
                if "/" in name:
                    memo["_key"] = name.split("/")[0]
                extra = resp.decode("utf-8", "replace") if len(resp) < 400 else ""
                if '"ok": false' in extra or '"ok":false' in extra or '"error"' in extra:
                    log.append("%s: %s" % (k, extra))
                break
            first = first or "HTTP %d %s (gửi %s)" % (code, resp.decode("utf-8", "replace")[:400], json.dumps(body, ensure_ascii=False))
            if code not in (400, 404, 415, 422):
                forms = []
                log.append("%s lỗi: %s" % (k, first))
                break
        else:
            log.append("%s bị từ chối: %s. Có thể dùng action=raw với body đúng định dạng." % (k, first))
            break
        if not forms:
            break
        time.sleep(0.2)
    with open(memo_path, "w") as f:
        json.dump(memo, f)
    time.sleep(0.5)
    code, png = _gui_call("/v1/screenshot")
    if code >= 400:
        raise RuntimeError("screenshot HTTP %d: %s" % (code, png[:300]))
    if png[:1] == b"{":
        j = json.loads(png)
        png = base64.b64decode(next(v for v in j.values() if isinstance(v, str) and len(v) > 1000).split(",")[-1])
    path = os.path.join(HOME, "screen.png")
    with open(path, "wb") as f:
        f.write(png)
    return path, log


def screen(actions=None, crop=None):
    path, log = (gui if os.path.exists(os.path.join(APP, ".gui_token")) else x11)(actions or [])
    with open(path, "rb") as f:
        raw = f.read()
    log_text = "\n".join(log)
    if crop:
        out = view(path, crop=crop)
        out["text"] = "phần màn hình %s (tọa độ bấm vẫn tính theo TOÀN màn hình)" % crop
    else:
        out = {"text": "màn hình %dx%d" % (int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")),
               "image": base64.b64encode(raw).decode(), "mime": "image/png"}
    if log_text:
        out["text"] += "\n" + log_text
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


def snap():
    os.makedirs(HOME, exist_ok=True)
    t = _tree()
    with open(os.path.join(HOME, "snap.json"), "w") as f:
        json.dump(t, f)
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


def check(paths):
    """Kiểm tệp kết quả và tệp gốc trước khi kết thúc. Trả về (vấn đề, tóm tắt)."""
    bad, seen = [], []
    for p in paths:
        real = os.path.join(APP, os.path.relpath(p, "/app"))
        if not os.path.exists(real):
            bad.append("chưa có %s" % p)
            continue
        if os.path.isdir(real):
            seen.append("%s:\n%s" % (p, doc(real)[:2500]))
            continue
        try:
            if os.path.getsize(real) == 0:
                bad.append("%s rỗng" % p)
            if real.endswith(".json"):
                with open(real, encoding="utf-8") as f:
                    json.load(f)
            elif real.endswith((".csv", ".txt")):
                with open(real, "rb") as f:
                    f.read().decode("utf-8")
            seen.append("%s:\n%s" % (p, doc(real)[:4000]))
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
            r = {"text": snap()}
        elif cmd == "doc":
            texts = []
            for p in a["paths"]:
                try:
                    texts.append("##### %s\n%s" % (p, doc(p, a.get("pages"))))
                except Exception as e:
                    texts.append("##### %s\nLỖI: %s" % (p, e))
            r = {"text": "\n\n".join(texts), "scans": SCANS}
        elif cmd == "render":
            r = {"text": "", "images": [dict(view(p, n, max_pixels=1100000), path=p, page=n) for p, n in a["items"]]}
        elif cmd == "view":
            r = view(a["path"], a.get("page") or 1, a.get("crop"))
        elif cmd == "web":
            texts = []
            for q in a["requests"]:
                try:
                    texts.append(web(q["url"], q.get("method") or "GET", q.get("form"), q.get("json"), repeat=bool(q.get("repeat"))))
                except Exception as e:
                    texts.append("[%s %s LỖI: %s]" % (q.get("method", "GET"), q.get("url"), e))
            r = {"text": "\n\n".join(texts)}
        elif cmd == "screen":
            r = screen(a.get("actions"), a.get("crop"))
        elif cmd == "check":
            bad, seen = check(a["paths"])
            r = {"text": seen, "bad": bad}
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
