"""Hàm trợ giúp chạy trong container đề. Chỉ dùng thư viện chuẩn vì đề vòng 2 không cài thêm gói được.

Model nạp trong run_code bằng: from helpers import *
"""
import collections, contextlib, hashlib, io, json, mimetypes, re, subprocess, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path

__all__ = ["fetch_page", "collect_table", "site_map", "show", "save_json", "load_json", "to_int", "to_date", "parse_amount_words"]
WORK, SESSION, GUI_TOKEN = Path("/tmp/work"), Path("/app/.session"), Path("/app/.gui_token")
MAX_PAGES, MAX_MAP, THREADS = 500, 40, 8
SHORT_LIST, INLINE_CHARS = 30, 4_000  # danh sách tối đa 30 dòng thì mở hết từng trang; nội dung quá 4.000 ký tự thì cất vào tệp
PAGE_WORDS = re.compile(r"^(sau|tiếp|tiep|next|trang sau|›|»|>|>>|\d+)$", re.I)
LOGOUT = re.compile(r"logout|dang-xuat|thoat", re.I)
CONFIRM_LINK = re.compile(r"^(/[\w-]*\d[\w-]*)?/((xac[-_]?nhan|confirm)([-_]\w+)*|luu|save|ghi|dong-y|commit|submit|hoan-(tat|thanh)|tiep-tuc|thuc-hien|(buoc|step)-?\d)/?$", re.I)  # đuôi địa chỉ của bước xác nhận; đuôi khác (duyet, in, mo-lai) là việc kế tiếp, không tự bấm
RISKY_LINK = re.compile(r"(^|[/_?=&-])(logout|dang-xuat|thoat|delete|xoa|huy|cancel)($|[/_?=&-])", re.I)  # có biên từ, để không chặn nhầm khuyen-mai
NEW_ROW = re.compile(r"^(\+|(thêm )?(dòng|dữ liệu|bản ghi) mới|thêm (mới|dòng))$", re.I)  # dòng trống để nhập liệu ở cuối bảng ERP
IS_FILE = re.compile(r"\.(pdf|png|jpe?g|xlsx?|docx?|csv|txt|zip|tar|t?gz|eml|json|xml)($|[?#])", re.I)


# ---------------------------------------------------------------- số, ngày, chữ

def strip_accents(text: str) -> str:
    """Bỏ dấu tiếng Việt, chữ thường."""
    return "".join(c for c in unicodedata.normalize("NFD", text.lower().replace("đ", "d")) if not unicodedata.combining(c))


def to_int(text) -> int | None:
    """'1.250.000 ₫' -> 1250000; '(5.000)' hay '-5.000' -> số âm; không có chữ số -> None."""
    raw = str(text if text is not None else "").replace("−", "-").strip()
    digits = re.sub(r"\D", "", re.sub(r"[.,]0{1,2}$", "", raw) if raw.count(".") + raw.count(",") > 1 and re.search(r"[.,]\d{3}[.,]0{1,2}$", raw) else raw)
    return None if not digits else -int(digits) if raw.startswith(("-", "(")) else int(digits)


def to_date(text) -> str | None:
    """Mọi dạng ngày thường gặp -> 'YYYY-MM-DD' (dd/mm/yyyy, dd-mm-yyyy, yyyy-mm-dd, 'ngày 5 tháng 9 năm 2026')."""
    s = str(text or "")
    if m := re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s): y, mo, d = m.groups()
    elif m := re.search(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", s): d, mo, y = m.groups()
    elif m := re.search(r"(\d{1,2})\s*thang\s*(\d{1,2})\s*nam\s*(\d{4})", strip_accents(s)): d, mo, y = m.groups()
    else: return None
    return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"


DIGITS = {"khong": 0, "mot": 1, "hai": 2, "ba": 3, "bon": 4, "tu": 4, "nam": 5, "lam": 5, "nham": 5, "sau": 6, "bay": 7, "tam": 8, "chin": 9}
UNITS = {"nghin": 10**3, "ngan": 10**3, "trieu": 10**6, "ty": 10**9, "ti": 10**9}


def parse_amount_words(text: str) -> int:
    """'Hai mươi ba triệu bốn trăm năm mươi nghìn đồng' -> 23450000."""
    total = section = group = 0
    digit, unit = None, 1
    for word in re.findall(r"[a-z]+", strip_accents(text)):
        if word in DIGITS: digit = DIGITS[word]
        elif word == "muoi": group, digit = group + 10 * (1 if digit is None else digit), None
        elif word == "tram": group, digit, unit = group + 100 * (1 if digit is None else digit), None, 100
        elif word == "ruoi": section += unit // 2
        elif word in UNITS:
            section, group, digit, unit = section + (group + (digit or 0)) * (UNITS[word] if UNITS[word] < 10**9 else 1), 0, None, UNITS[word]
            if unit == 10**9: total, section = total + section * unit, 0
    return total + section + group + (digit or 0)


# ---------------------------------------------------------------- cột chữ tự do

NOTE_COLUMN = re.compile(r"ghi chú|trạng thái|tình trạng|diễn giải|nội dung|lý do|mô tả", re.I)


def note_values(name, values) -> str:
    """Mọi giá trị khác nhau của một cột chữ tự do, để model xếp loại theo nghĩa. Cột khác, cột mã ngắn hoặc quá nhiều giá trị thì trả rỗng."""
    if not isinstance(name, str) or len(name) > 40 or not NOTE_COLUMN.search(name): return ""
    counts = collections.Counter(" ".join(v.split()) for v in values if isinstance(v, str) and v.strip())
    listed = " | ".join(f"{v} ×{n}" for v, n in counts.most_common())
    if not 4 <= len(counts) <= 40 or len(listed) > 3_000 or sum(len(v.split()) for v in counts) < 2.5 * len(counts): return ""
    return f"cột {name!r} có {len(counts)} giá trị khác nhau, xếp loại TỪNG giá trị theo nghĩa cả câu, không lọc theo từ khóa: {listed}"


# ---------------------------------------------------------------- HTTP

def request(url: str, data=None, json_body=None, method: str | None = None, timeout: int = 30) -> dict:
    """Gửi một yêu cầu kèm cookie phiên. Trả status, type, body (bytes), url cuối; lỗi mạng cho status 0."""
    body = json.dumps(json_body).encode() if json_body is not None else urllib.parse.urlencode(data, doseq=True).encode() if data is not None else None
    headers = {"Accept": "text/html,application/json,*/*", **({"Cookie": SESSION.read_text().strip()} if SESSION.is_file() else {})}
    if json_body is not None: headers["Content-Type"] = "application/json"
    parts = urllib.parse.urlsplit(url)
    url = urllib.parse.urlunsplit(parts._replace(path=urllib.parse.quote(parts.path, safe="/%:@"), query=urllib.parse.quote(parts.query, safe="=&%[]+,:@/?"), fragment=""))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, headers, method=method), timeout=timeout) as res:
            return {"status": res.status, "type": res.headers.get_content_type(), "body": res.read(), "url": res.url}
    except urllib.error.HTTPError as err:
        return {"status": err.code, "type": err.headers.get_content_type(), "body": err.read(), "url": url}
    except OSError as err:
        return {"status": 0, "type": "text/plain", "body": str(err).encode(), "url": url}


# ---------------------------------------------------------------- đọc HTML

def squeeze(parts) -> str:
    return re.sub(r"\s+", " ", "".join(parts)).strip()


class PageParser(HTMLParser):
    """Tách một trang thành chữ, trường 'nhãn: giá trị', bảng, form, liên kết. Không dựa vào giao diện cụ thể nào."""
    BLOCK = {"p", "div", "li", "h1", "h2", "h3", "h4", "br", "tr", "dt", "dd", "form", "section", "ul", "ol", "dl", "blockquote", "pre", "table", "main", "article", "footer"}
    HIDDEN, MENU = {"script", "style", "noscript", "template"}, {"nav", "aside", "header"}
    LOOSE, NEST = {"p", "li", "dt", "dd", "tr", "td", "th"}, {"table", "ul", "ol", "dl"}  # thẻ hay bị bỏ thẻ đóng, và thẻ cho phép chúng lồng nhau
    LINE = re.compile(r"text-decoration[^;]*line-through", re.I)

    def __init__(self, url: str):
        super().__init__(convert_charrefs=True)
        self.url, self.title, self.heading = url, "", ""
        self.lines, self.fields, self.tables, self.forms, self.links, self.scripts = [], {}, [], [], [], []
        self.buf, self.hidden, self.menu = [], 0, 0
        self.stack, self.row, self.cell, self.form, self.select, self.sink, self.link, self.term, self.hints = [], None, None, None, None, None, None, None, []
        self.hold = {}  # thuộc tính của button, textarea đang mở; trang có thẻ đóng thừa thì vẫn đọc được
        self.struck, self.strike_css = [], set()  # các thẻ đang mở kể từ thẻ bị gạch ngang; lớp CSS có gạch ngang

    def absolute(self, href: str) -> str: return urllib.parse.urljoin(self.url, href)
    def out(self) -> list: return self.cell["text"] if self.cell else self.buf

    def flush(self) -> str:
        line, self.buf = squeeze(self.buf), []
        if line and not self.menu: self.lines.append(line)
        return line

    def strike(self, tag: str, a: dict):
        """Theo dõi vùng chữ bị gạch ngang: thẻ s, del, strike, kiểu viết trong thẻ, hoặc lớp CSS khai trong trang."""
        if tag in self.LOOSE and tag in self.struck and not self.NEST & {*self.struck[(at := self.struck.index(tag)):]}: del self.struck[at:]
        if self.struck or tag in ("s", "del", "strike") or self.LINE.search(a.get("style", "")) or self.strike_css & {*a.get("class", "").split()}: self.struck.append(tag)

    def read_css(self, css: str):
        """Nhớ các lớp có gạch ngang; chỉ nhận bộ chọn đơn giản (.huy, tr.huy, .huy td) để không đánh dấu nhầm chỗ khác."""
        for rule in re.sub(r"/\*.*?\*/", "", css, flags=re.S).split("}"):
            names, _, body = rule.rpartition("{")
            if self.LINE.search(body): self.strike_css |= {m.group(1) for name in names.rpartition("{")[2].split(",") if (m := re.fullmatch(r"\s*\w*\.([\w-]+)(?:\s+(?:td|th|\*))?\s*", name))}

    def add_button(self, text: str, a: dict):
        """Nút của form; nút có formaction thì gửi tới địa chỉ khác với form."""
        if self.form is not None: self.form["buttons"].append(text + (f" [{a['name']}={a.get('value', '')}]" if a.get("name") else "") + (f" [gửi tới {self.absolute(a['formaction'])}]" if a.get("formaction") else ""))

    def add_field(self, name: str, value: str, kind: str, options=None):
        """Ghi một ô nhập vào form đang mở và vào ô bảng chứa nó."""
        label = next((squeeze([x]) for x in reversed(self.buf) if x.strip()), "") if not self.cell else ""
        if name and self.form is not None: self.form["fields"][name] = {"value": value, "type": kind, **({"label": label} if label else {}), **({"options": options} if options else {})}
        if name and self.cell: self.cell["inputs"].append(name)
        if kind != "hidden": self.out().append(f" {value} ")

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag in self.HIDDEN:
            self.hidden += 1
            if a.get("src"): self.scripts.append(self.absolute(a["src"]))
            return
        self.strike(tag, a)
        if tag in self.MENU: self.flush(); self.menu += 1
        if tag in self.BLOCK and not self.cell: self.flush()
        if tag == "title": self.sink = []
        elif tag == "table": self.stack.append({"caption": self.heading, "columns": [], "rows": [], "saved": (self.row, self.cell)}); self.row = self.cell = None
        elif tag == "tr": self.close_row(); self.row = []
        elif tag in ("td", "th"): self.close_cell(); self.cell = {"tag": tag, "text": [], "urls": [], "inputs": []}
        elif tag == "a" and a.get("href"): self.link = {"url": self.absolute(a["href"]), "text": [], "cell": bool(self.cell), "menu": bool(self.menu)}
        elif tag == "form": self.form = {"method": (a.get("method") or "get").upper(), "action": self.absolute(a.get("action") or self.url), "fields": {}, "buttons": []}; self.forms.append(self.form)
        elif tag == "input":
            kind, checked = a.get("type", "text"), "checked" in a
            if kind in ("submit", "button"): self.add_button(a.get("value", ""), a)
            elif kind not in ("checkbox", "radio") or checked or a.get("name") not in (self.form or {"fields": {}})["fields"]:
                self.add_field(a.get("name", ""), a.get("value", "") if kind not in ("checkbox", "radio") or checked else "", kind)
        elif tag == "select": self.select = {"name": a.get("name", ""), "title": a.get("title", ""), "options": []}
        elif tag == "option" and self.select is not None: self.close_option(); self.select["options"].append([a.get("value"), [], "selected" in a]); self.sink = self.select["options"][-1][1]
        elif tag in ("textarea", "button"): self.sink = []; self.hold = a
        elif a.get("title") and tag in ("span", "abbr", "b", "i"): self.hints.append((tag, a["title"]))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in ("input", "br", "img", "hr", "meta", "link"): self.handle_endtag(tag)

    def handle_data(self, data):
        if self.hidden:
            if self.LINE.search(data): self.read_css(data)
            return
        if self.sink is not None: self.sink.append(data); return
        if self.link is not None: self.link["text"].append(data)
        out = self.out()
        if self.struck and out and out[-1].startswith("[GẠCH: "): out[-1] = f"{out[-1][:-1]}{data}]"  # cùng một chỗ gạch, chỉ bị thẻ con cắt ra
        else: out.append(f"[GẠCH: {data}]" if self.struck and data.strip() else data)

    def close_option(self): self.sink = None

    def close_cell(self):
        if self.cell and self.row is not None: self.row.append({**self.cell, "text": squeeze(self.cell["text"])})
        self.cell = None

    def close_row(self):
        self.close_cell()
        row, self.row = self.row, None
        if not row or not self.stack: return
        table, texts = self.stack[-1], [c["text"] for c in row]
        if all(c["tag"] == "th" for c in row) and not table["columns"]: table["columns"] = [t or f"cột {i + 1}" for i, t in enumerate(texts)]; return
        if len(row) == 2 and row[0]["tag"] == "th": self.fields.setdefault(texts[0].rstrip(":"), texts[1])
        names = table["columns"] + [f"cột {i + 1}" for i in range(len(table["columns"]), len(row))]
        record = dict(zip(names, texts))
        if struck := [n for n, t in record.items() if re.fullmatch(r"\[GẠCH: [^\[]*\]", t)]:  # ô gạch cả thì giữ nguyên giá trị để code còn so và lọc được, tên cột bị gạch ghi riêng
            record |= {n: record[n][7:-1] for n in struck}
            record["GẠCH"] = ", ".join(struck) if any(t for n, t in record.items() if n not in struck) else "cả dòng"
        urls, inputs = [u for c in row for u in c["urls"]], {n: c["inputs"][0] for n, c in zip(names, row) if c["inputs"]}
        if inputs and not urls and NEW_ROW.match(texts[0]): return  # không phải dữ liệu; các ô của nó vẫn nằm trong form
        if urls: record["_url"] = urls[0]
        if len(urls) > 1: record["_links"] = urls
        if inputs: record["_inputs"] = inputs
        table["rows"].append(record)

    def handle_endtag(self, tag):
        if tag in self.HIDDEN: self.hidden = max(0, self.hidden - 1); return
        if self.struck: del self.struck[max((i for i, t in enumerate(self.struck) if t == tag), default=0):]  # thẻ đóng của thẻ bao ngoài thì vùng gạch cũng hết
        if tag == "title": self.title, self.sink = squeeze(self.sink or []), None
        elif tag in ("h1", "h2", "h3", "h4"): self.heading = self.flush() or self.heading
        elif tag == "caption" and self.stack: self.stack[-1]["caption"] = squeeze(self.buf); self.buf = []
        elif tag == "dt": self.term = self.flush()
        elif tag == "dd":
            value = self.flush()
            if self.term: self.fields[self.term.rstrip(":")], self.term = value, None
        elif tag in ("td", "th"): self.close_cell()
        elif tag == "tr": self.close_row()
        elif tag == "table" and self.stack:
            self.close_row()
            table = self.stack.pop()
            self.row, self.cell = table.pop("saved")
            if table["rows"] or table["columns"]: self.tables.append(table)
        elif tag == "a" and self.link:
            link, self.link = {**self.link, "text": squeeze(self.link["text"])}, None
            self.links.append(link)
            if self.cell: self.cell["urls"].append(link["url"])
        elif tag == "select" and self.select is not None:
            pick, self.select, self.sink = self.select, None, None
            options = [(squeeze(text) if value is None else value, squeeze(text), on) for value, text, on in pick["options"]]
            chosen = next((o for o in options if o[2]), options[0] if options else ("", "", False))
            hint = pick["title"] or (chosen[1] if chosen[1] != chosen[0] else "")
            self.add_field(pick["name"], chosen[0], "select", [v if v == t else f"{v}={t}" for v, t, _ in options])
            if hint: self.out().append(f"({hint})")
        elif tag == "textarea": text, self.sink = "".join(self.sink or []), None; self.add_field(self.hold.get("name", ""), text, "textarea")
        elif tag == "button":
            text, self.sink = squeeze(self.sink or []), None
            self.add_button(text, self.hold)
        elif tag == "form": self.flush(); self.form = None
        elif self.hints and self.hints[-1][0] == tag:
            hint = self.hints.pop()[1]
            if hint.lower() not in squeeze(self.out()).lower(): self.out().append(f" ({hint})")
        if tag in self.BLOCK and not self.cell: self.flush()
        if tag in self.MENU: self.buf = []; self.menu = max(0, self.menu - 1)

    def result(self) -> dict:
        self.flush()
        for line in self.lines:  # 'Trạng thái: Đã giao · Ngày giao: 2026-09-30' cũng thành trường
            for part in re.split(r"\s+[·|]\s+", line):
                key, colon, value = part.partition(":")
                if colon and 0 < len(key) <= 40 and not re.search(r"^http|\d$|\[GẠCH", key): self.fields.setdefault(key.strip(), value.strip())
        return {"title": self.title, "text": self.lines, "fields": self.fields, "tables": self.tables, "forms": self.forms, "links": self.links, "scripts": self.scripts}


def _file_name(url: str) -> str:
    """Tên lưu của một tệp trên web: lấy phần có đuôi tệp, kể cả khi nó nằm trong tham số (/erp/dinh-kem?ten=a.pdf)."""
    parts = urllib.parse.urlsplit(url)
    names = [n for n in (parts.path.rsplit("/", 1)[-1], *dict(urllib.parse.parse_qsl(parts.query)).values()) if n]
    return re.sub(r"[^\w.-]+", "_", urllib.parse.unquote(next((n for n in names if IS_FILE.search(n)), "_".join(names)))) or "tep"


SAVED: dict[str, str] = {}  # tệp đã lưu trong lần chạy này -> địa chỉ của nó


def fetch_page(url: str) -> dict:
    """GET một địa chỉ. HTML -> title/text/fields/tables/forms/links; JSON -> json; tệp -> lưu về, trả 'file' để đọc bằng read_document."""
    res = request(url)
    page, name = {"url": res["url"], "status": res["status"]}, _file_name(res["url"])
    target = WORK / "files" / (name if IS_FILE.search(name) else name + (mimetypes.guess_extension(res["type"]) or ""))
    if SAVED.setdefault(str(target), res["url"]) != res["url"]: target = target.with_stem(f"{target.stem}-{hashlib.md5(res['url'].encode()).hexdigest()[:6]}")  # /1/cv.pdf và /2/cv.pdf tải cùng lúc: tệp sau không được đè tệp trước
    if res["status"] == 200 and IS_FILE.search(name) and "html" not in res["type"]: page["file"] = _save(target, res["body"])  # csv, xml, json đính kèm: vừa trả nội dung, vừa để read_document mở được
    if "json" in res["type"]: return {**page, "json": json.loads(res["body"].decode("utf-8", "replace") or "null")}
    if res["type"] in ("text/html", "application/xhtml+xml"):
        parser = PageParser(res["url"])
        parser.feed(res["body"].decode("utf-8", "replace"))
        return {**page, **parser.result()}
    if res["type"].startswith("text/") or "javascript" in res["type"]: return {**page, "text": res["body"].decode("utf-8", "replace").splitlines()}
    return {**page, "file": _save(target, res["body"]), "type": res["type"]}


def _save(target: Path, body: bytes) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)
    return str(target)


# ---------------------------------------------------------------- gom bảng nhiều trang

def _query(url: str) -> tuple[str, dict[str, str]]:
    parts = urllib.parse.urlsplit(url)
    return parts.netloc + parts.path, dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))


def _page_links(page: dict, start: str) -> list[str]:
    """Liên kết phân trang: cùng đường dẫn, chỉ khác một tham số số nguyên, nằm ngoài bảng."""
    base, first = _query(start)
    found = []
    for link in page["links"]:
        path, query = _query(link["url"])
        differ = [k for k in {*first, *query} if first.get(k) != query.get(k)]
        if link["cell"] or path != base or len(differ) != 1 or not query.get(differ[0], "").isdigit() or not PAGE_WORDS.match(link["text"]): continue
        if query[differ[0]] == "1" and differ[0] not in first: continue  # trang 1 chính là trang đầu
        found.append(link["url"])
    return found


def _rows_json(url: str, data) -> list[dict]:
    """Gom danh sách từ API JSON kiểu items + nextOffset, hoặc một mảng trả thẳng."""
    rows, parts = [], urllib.parse.urlsplit(url)
    for _ in range(MAX_PAGES):
        if isinstance(data, list): return rows + data
        items = next((data[k] for k in ("items", "data", "rows", "results") if isinstance(data.get(k), list)), None)
        if items is None: raise ValueError(f"JSON không có danh sách, các khóa: {list(data)}")
        rows += items
        step = data.get("nextOffset") or data.get("next_offset")
        if not step or not items:
            if isinstance(data.get("total"), int) and data["total"] != len(rows): print(f"CẢNH BÁO: API ghi tổng {data['total']} nhưng gom được {len(rows)}")
            return rows
        query = {**dict(urllib.parse.parse_qsl(parts.query)), "offset": step}
        data = fetch_page(urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))).get("json") or {}
    return rows


def _detail(row: dict, url: str) -> dict:
    """Mở trang chi tiết của một dòng, gắn kết quả vào khóa _detail."""
    page = fetch_page(url)
    bad = {"lỗi HTTP": page["status"]} if page["status"] != 200 else {}  # khóa riêng, vì bản ghi JSON có thể tự có khóa status, text
    if "json" in page: return {**row, "_detail": {**bad, "json": page["json"]} if bad else page["json"]}
    if "tables" not in page: return {**row, "_detail": {**bad, **{k: page[k] for k in ("file", "text", "status") if k in page}}}
    files = [link["url"].split("#")[0] for link in page["links"] if IS_FILE.search(link["url"])]
    tables: dict[str, list] = {}
    for i, t in enumerate(sorted(page["tables"], key=lambda t: not t["columns"]), 1):  # nhiều bảng chung một tiêu đề: bảng dữ liệu giữ tên, bảng sau thêm số
        name = t["caption"] or f"bảng {i}"
        tables[name if name not in tables else f"{name} ({i})"] = t["rows"]
    return {**row, "_detail": {"fields": page["fields"], "tables": tables, "text": page["text"], **bad, **({"files": files} if files else {})}}


def _row_url(url: str, row) -> str:
    """Địa chỉ chi tiết của một dòng trong danh sách JSON: <danh sách>/<mã>."""
    code = next((str(row[k]) for k in ("id", "code", "sku", "ma") if isinstance(row, dict) and row.get(k)), "")
    return f"{url.split('?')[0].rstrip('/')}/{urllib.parse.quote(code, safe='')}" if code else ""


def _stated_total(page: dict) -> int | None:
    """Số dòng mà chính trang ghi ra, ví dụ '87 dòng' hay '43 dòng · trang 1/3'."""
    return next((to_int(m.group(1)) for line in page["text"] if (m := re.search(r"(?:^|\s)(\d[\d.,]*) (?:dòng|bản ghi|kết quả)\b", line))), None)


def _rows_html(page: dict, caption: str) -> list[dict]:
    """Gom một bảng qua mọi trang. Bộ cột chốt từ trang đầu; các bảng cùng cột trên một trang được gộp, thêm khóa _bảng."""
    wanted = [t for t in page["tables"] if strip_accents(caption) in strip_accents(t["caption"])]
    if not wanted: return []
    columns = max(wanted, key=lambda t: len(t["rows"]))["columns"]
    several = sum(t["columns"] == columns for t in wanted) > 1
    rows, queue, seen, taken, current = [], [], {page["url"]}, [], page
    while True:
        for t in current["tables"]:
            if t["columns"] != columns or strip_accents(caption) not in strip_accents(t["caption"]) or not t["rows"] or (t["caption"], t["rows"]) in taken: continue  # bảng lặp lại y hệt ở mọi trang chỉ lấy một lần
            taken.append((t["caption"], t["rows"]))
            rows += [{**r, "_bảng": t["caption"]} if several else r for r in t["rows"]]
        for link in _page_links(current, page["url"]):
            if link not in seen and len(seen) <= MAX_PAGES: seen.add(link); queue.append(link)
        if not queue: break
        current = fetch_page(queue.pop(0))
        if current["status"] != 200: raise ValueError(f"HTTP {current['status']} khi mở {current['url']}, danh sách chưa đủ")
    others = [f"{t['caption']!r} ({len(t['rows'])} dòng/trang, cột {t['columns']})" for t in page["tables"] if t["columns"] and t["columns"] != columns]
    if others and not caption: print("CHÚ Ý: trang còn bảng khác, lấy bằng caption=...:", "; ".join(others))
    total = _stated_total(page)
    if total is not None and not caption and total != len(rows): print(f"CẢNH BÁO: trang ghi {total} dòng nhưng gom được {len(rows)}, kiểm lại phân trang hoặc bộ lọc")
    return rows


def collect_table(url: str, detail: bool = False, caption: str = "", save: str = "") -> list[dict]:
    """Gom một bảng qua MỌI trang (HTML hay API JSON). detail=True mở thêm trang chi tiết từng dòng vào khóa '_detail'.

    caption: chọn bảng có tiêu đề chứa chữ này; bỏ trống thì lấy bảng nhiều dòng nhất. Kết quả lưu ở /tmp/work/<save>.json.
    """
    page = fetch_page(url)
    if page["status"] != 200: raise ValueError(f"HTTP {page['status']} khi mở {url}")
    if "json" in page:
        rows = _rows_json(url, page["json"])
        links = [_row_url(url, r) for r in rows]
    elif "tables" in page:
        rows = _rows_html(page, caption)
        links = [r.get("_url", "") for r in rows]
    else: raise ValueError(f"{url} không phải trang có bảng: {list(page)}")
    if detail:
        with ThreadPoolExecutor(THREADS) as pool: rows = list(pool.map(lambda pair: _detail(*pair) if pair[1] else pair[0], zip(rows, links)))
        if bad := [u for r, u in zip(rows, links) if u and isinstance(r["_detail"], dict) and "lỗi HTTP" in r["_detail"]]: print(f"CẢNH BÁO: {len(bad)} trang chi tiết không mở được, dữ liệu của chúng đang trống: {bad[:5]}")
    name = save or re.sub(r"\W+", "_", urllib.parse.urlsplit(url).path + "_" + urllib.parse.urlsplit(url).query).strip("_") or "bang"
    print(f"{len(rows)} dòng từ {url}, đã lưu {save_json(rows, name)}; cột: {list(rows[0]) if rows and isinstance(rows[0], dict) else []}")
    if struck := sum(isinstance(r, dict) and "GẠCH" in r for r in rows): print(f"CHÚ Ý: {struck} dòng có chữ bị gạch ngang, tên cột bị gạch nằm ở khóa 'GẠCH' của dòng đó")
    for column in rows[0] if rows and isinstance(rows[0], dict) else ():
        if text := note_values(column, (r.get(column) for r in rows)): print(text)
    return rows


def save_text(text: str, name: str) -> str:
    (WORK / name).write_text(text, encoding="utf-8")
    return str(WORK / name)


def save_json(data, name: str) -> str:
    """Lưu dữ liệu trung gian vào /tmp/work/<name>.json để bước sau dùng lại."""
    return save_text(json.dumps(data, ensure_ascii=False, indent=1), f"{name.removesuffix('.json')}.json")


def load_json(name: str): return json.loads((WORK / f"{name.removesuffix('.json')}.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- in gọn

def _stem(name: str) -> str: return re.sub(r"\[[^\]]*\d[^\]]*\]", "[…]", name)  # GB[SP-1] gộp được; MOI[MA_KH] là tên cột nên giữ


def _form_text(form: dict) -> str:
    """Một dòng mô tả form; nhóm các ô cùng kiểu tên GN[...] lại làm một."""
    stems = {name: _stem(name) for name in form["fields"]}
    shown, groups, total = [], {}, collections.Counter(stems.values())
    for name, f in form["fields"].items():
        stem = stems[name]
        groups[stem] = groups.get(stem, 0) + 1
        if groups[stem] > 6 or (groups[stem] > 1 and total[stem] > 6): continue
        options = f.get("options")
        shown.append(f"{name}" + (f" ({f['label']})" if f.get("label") else "") + (f"={f['value'][:40]!r}" if f["value"] else "") + (f" chọn {options[:12]}" + (f" … còn {len(options) - 12}" if len(options) > 12 else "") if options else ""))
    extra = [f"{k} ×{n}" for k, n in total.items() if n > 6]
    return f"{form['method']} {form['action']} | {'; '.join(shown + extra)} | nút {form['buttons']}"


def show(page, rows: int = 5) -> None:
    """In gọn một trang của fetch_page, hoặc vài dòng đầu của một danh sách."""
    if isinstance(page, list): print(f"{len(page)} dòng"); [print(json.dumps(r, ensure_ascii=False)[:600]) for r in page[:rows]]; return
    print(f"{page.get('url')} [{page.get('status')}] {page.get('title', '')}")
    if "json" in page: print(json.dumps(page["json"], ensure_ascii=False)[:2500]); return
    if "file" in page and "text" not in page: print(f"tệp {page['type']}: {page['file']} (đọc bằng read_document)"); return
    print("\n".join(page.get("text", []))[:2500])
    for t in page.get("tables", []):
        print(f"BẢNG {t['caption']!r}: {len(t['rows'])} dòng, cột {t['columns']}")
        for r in t["rows"][:rows]: print("  ", json.dumps(r, ensure_ascii=False)[:500])
    here = str(page.get("url") or "").split("?")[0]  # nút của chính bản ghi này (…/DH-1/huy) in trước, vì dòng bị cắt ở 900 ký tự
    links = dict.fromkeys(f"{link['text']} -> {link['url']}" for link in sorted(page.get("links", []), key=lambda link: not link["url"].startswith(here)) if not link["cell"] and not link["menu"] and not PAGE_WORDS.match(link["text"]))
    if links: print("LIÊN KẾT", "; ".join(links)[:900])
    for f in page.get("forms", []): print("FORM", _form_text(f))
    files = [link["url"] for link in page.get("links", []) if IS_FILE.search(link["url"])]
    if files: print("TỆP", files[:20])


def parse_html(path: str, base: str) -> dict:
    """Code của model in HTML thô ra tệp: tách thành chữ, bảng, form, liên kết rồi in gọn như show()."""
    parser = PageParser(base); parser.feed(Path(path).read_text(encoding="utf-8", errors="replace"))
    page = {"url": path, "status": "đã tách", **parser.result()}
    with contextlib.redirect_stdout(io.StringIO()) as out: show(page, 20)
    return {"text": out.getvalue()}


# ---------------------------------------------------------------- bản đồ trang

def _pattern(url: str) -> str:
    """Đưa địa chỉ về mẫu: phần có chữ số thành {id}, để mỗi loại trang chỉ mở vài lần."""
    path, query = _query(url)
    def clean(s: str) -> str: return "{id}" if re.search(r"\d", s) else s
    return "/".join(clean(s) if i else s for i, s in enumerate(path.split("/"))) + "?" + "&".join(f"{k}={clean(v)}" for k, v in sorted(query.items()))


def _open_all(urls) -> dict[str, dict]:
    urls = list(urls)
    with ThreadPoolExecutor(THREADS) as pool: return dict(zip(urls, pool.map(fetch_page, urls)))


def _brief(page: dict) -> str:
    """Nội dung một trang chi tiết trên một dòng: chữ, rồi các bảng dữ liệu (bảng không có tên cột là khung nhập liệu, bỏ)."""
    if "json" in page: return json.dumps({k: v for k, v in page["json"].items() if v not in (None, "", [])} if isinstance(page["json"], dict) else page["json"], ensure_ascii=False)
    rows = ["; ".join(f"{k}={v}" for k, v in r.items() if not k.startswith("_") and v) for t in page.get("tables", []) if t["columns"] for r in t["rows"]]
    pairs = [f"{k}: {r['cột 2']}" for t in page.get("tables", []) if not t["columns"] for r in t["rows"] if r.get("cột 2") and (k := r["cột 1"].rstrip(":")) in page["fields"]]  # hàng <th>nhãn</th><td>giá trị</td>; các kiểu nhãn khác đã nằm trong chữ
    return " | ".join([*page.get("text", []), *pairs, *rows])


def _contents(groups: dict[str, dict[str, dict]]) -> list[str]:
    """Nội dung các danh sách ngắn đã mở hết, danh sách nhỏ trước: vừa thì đưa thẳng vào bản đồ, dài thì cất vào tệp."""
    out, room = [], INLINE_CHARS
    bodies = {kind: "\n".join(f"- {url}: {_brief(page)}" for url, page in pages.items()) for kind, pages in groups.items()}
    for kind, body in sorted(bodies.items(), key=lambda item: len(item[1])):
        if len(body) <= room: room -= len(body); out += [f"NỘI DUNG {len(groups[kind])} trang {kind} (đã mở hết, không cần mở lại):", body]
        else: out.append(f"ĐÃ MỞ HẾT {len(groups[kind])} trang {kind}, nội dung ở {save_text(body, 'trang_' + re.sub(r'[^A-Za-z0-9]+', '_', kind).strip('_') + '.txt')} ({len(body):,} ký tự, đọc bằng read_document)")
    return out


def _api_map(page: dict, files: dict, groups: dict) -> list[str]:
    """Trang chỉ có vỏ JavaScript: lấy địa chỉ API trong mã nguồn, thử các danh sách, trích đoạn mã gọi POST. Danh sách ngắn thì mở hết như trang HTML."""
    out, posts = [], []
    for script in page["scripts"]:
        lines = fetch_page(script).get("text", [])
        save_text("\n".join(lines), "app.js")
        plain = sorted({m for line in lines for m in re.findall(r"[\"'](/api/[\w/.-]+)[\"']", line)})
        folder = next((m.group(1) for line in lines if (m := re.search(r"(/[\w/.-]*(?:attachment|file|tep|dinh-kem|upload)[\w.-]*/)\$\{", line))), "")  # nơi chứa tệp đính kèm
        live = {}
        for path in plain:
            url = urllib.parse.urljoin(page["url"], path)
            res = fetch_page(url)
            if res["status"] != 200 or "json" not in res: continue
            data = live[path] = res["json"]
            items = next((data[k] for k in ("items", "data") if isinstance(data, dict) and isinstance(data.get(k), list)), None)
            if items is None: out.append(f"GET {path}: {json.dumps(data, ensure_ascii=False)[:900]}"); continue
            total = data.get("total") or len(items)
            if not items or total > SHORT_LIST: out.append(f"GET {path}: tổng {total}, dòng đầu {json.dumps(items[:1], ensure_ascii=False)[:500]}"); continue
            out.append(f"GET {path}: tổng {total}, chi tiết ở {path}/<mã>")
            rows = _rows_json(url, data)
            opened = _open_all(filter(None, (_row_url(url, r) for r in rows)))
            groups[path + "/{id}"] = {u: p for u, p in opened.items() if p["status"] == 200 and "json" in p} or {f"{url} dòng {i}": {"json": r} for i, r in enumerate(rows, 1)}
            for name in re.findall(r'"([^"\\\s]+\.(?:pdf|png|jpe?g|xlsx?|docx?|csv|txt|zip|tar|t?gz|eml|xml))"', json.dumps([rows, [p["json"] for p in groups[path + "/{id}"].values()]], ensure_ascii=False), re.I):
                if folder or "/" in name: files.setdefault(urllib.parse.urljoin(page["url"], name if "/" in name else folder + urllib.parse.quote(name)))
        for i, line in enumerate(lines):
            call = re.search(r"api\([`\"'](/api/[^`\"']+)[`\"'],", line)
            if call and any(call.group(1).startswith(p) for p in live): posts.append((i, call.group(1)))
        shown = set()
        for i, path in posts:
            split = bool(re.search(r"api\([`\"'][^`\"']+[`\"'],\s*$", lines[i]))  # thân yêu cầu nằm ở dòng sau, và dựng từ vài dòng trước
            block = [k for k in range(max(0, i - 7), i + 2) if k not in shown and k < len(lines) and (split and k >= i - 4 or re.search(r"name:|api\(|dialog\(|options", lines[k]))]
            shown.update(block)
            out += [f"POST {path}, mã nguồn:"] + ["   " + lines[k].strip()[:420] for k in block]
        out.append(f"(thân POST là JSON; mã đầy đủ ở {WORK / 'app.js'})")
    return out


def _targets(page: dict, url: str) -> tuple[dict[str, str], bool]:
    """Liên kết cùng máy chủ trên một trang kèm loại trang của nó, bỏ phân trang (collect_table tự lật) và các địa chỉ có thể làm đổi dữ liệu. Trả thêm: trang có phân trang không."""
    paging, here = set(_page_links(page, url)), _query(url)[1]
    links = {link["url"].split("#")[0]: link["cell"] for link in page["links"] if link["url"] not in paging}
    found = {t: _pattern(t) for t in links if urllib.parse.urlsplit(t).netloc == urllib.parse.urlsplit(url).netloc and not RISKY_LINK.search(t)}
    details = {kind for t, kind in found.items() if links[t] and "{id}" in kind}
    for target in [t for t, kind in found.items() if links[t] and "{id}" not in kind]:  # mã không có chữ số (CHAOHE) nằm cùng bảng với các mã có chữ số
        path, query = _query(target)
        like = _pattern(urllib.parse.urlunsplit(("http", path.partition("/")[0], path.partition("/")[2], urllib.parse.urlencode({k: v if here.get(k) == v else "0" for k, v in query.items()}), "")) if query else target.rsplit("/", 1)[0] + "/0")
        if like in details: found[target] = like
    return found, bool(paging)


def site_map(*starts: str) -> str:
    """Đi một vòng các trang (chỉ GET), in: tiêu đề, bảng, cột, số dòng, form ghi, tệp đính kèm. Mỗi loại trang mở 2 trang mẫu; danh sách ngắn (như hộp thư) thì mở hết, kèm nội dung."""
    queue, queued, printed, out, forms = list(starts), {}, set(), [], set()
    seen, opened, files, groups = set(queue), {}, {}, {}  # files: địa chỉ -> None, giữ thứ tự gặp
    risky = {}  # loại trang -> một địa chỉ mẫu
    short, long = {}, set()  # loại trang chi tiết -> các địa chỉ, và loại thuộc danh sách dài (có phân trang hoặc quá nhiều dòng)
    while queue and len(opened) < MAX_MAP:
        url = queue.pop(0)
        pattern, page = _pattern(url), fetch_page(url)
        opened[url] = page
        if "tables" not in page: continue
        if not page["text"] or (page["scripts"] and not page["links"]): out += [f"# {url} (ứng dụng JavaScript)"] + _api_map(page, files, groups)
        if pattern not in printed:
            printed.add(pattern)
            out.append(f"# {url} [{page['status']}] {page['title']}" + (f" | trường: {list(page['fields'])[:14]}" if page["fields"] else ""))
            out += [f"  bảng {t['caption']!r}: {len(t['rows'])} dòng/trang, cột {t['columns']}" for t in page["tables"]]
        kinds = set()  # trên một trang, form cùng địa chỉ, cùng ô, cùng nút mà chỉ khác giá trị ô ẩn là form của từng dòng: chỉ in một
        for f in page["forms"]:
            kind = f["method"] + _pattern(f["action"]) + str(sorted({re.sub(r"\[.*\]", "", n) for n in f["fields"]})) + re.sub(r" \[[^\]]*\]", "", str(f["buttons"]))
            if kind in kinds: continue
            kinds.add(kind)
            key = f["method"] + _pattern(f["action"]) + str(sorted({_stem(n) + (x["value"] if x["type"] == "hidden" and not re.search(r"\d", x["value"]) else "") for n, x in f["fields"].items()}))
            if f["method"] != "GET" and key not in forms: forms.add(key); out.append("  form " + _form_text(f)[:900])
        risky.update({_pattern(link["url"]): link["url"] for link in page["links"] if RISKY_LINK.search(link["url"]) and not LOGOUT.search(link["url"])})
        targets, paged = _targets(page, url)
        files.update(dict.fromkeys(t for t in targets if IS_FILE.search(t)))
        targets = {t: kind for t, kind in targets.items() if not IS_FILE.search(t)}
        counts = collections.Counter(targets.values())
        for target, kind in targets.items():
            if "{id}" in kind and "{id}" not in pattern:  # trang này là danh sách của các trang chi tiết đó
                if paged or counts[kind] > SHORT_LIST: long.add(kind)
                else: short.setdefault(kind, {})[target] = None
            if target in seen: continue
            seen.add(target)
            queued[kind] = queued.get(kind, 0) + 1
            if queued[kind] <= 2: queue.append(target)
    short = {kind: urls for kind, urls in short.items() if kind not in long}
    more = _open_all(u for urls in short.values() for u in urls if u not in opened)
    for url, page in more.items(): files.update(dict.fromkeys(t for t in (_targets(page, url)[0] if "links" in page else ()) if IS_FILE.search(t)))
    opened |= more
    groups |= {kind: pages for kind, urls in short.items() if (pages := {u: opened[u] for u in urls if "tables" in opened[u]})}
    if risky: out.append(f"CHƯA MỞ vì có thể làm đổi dữ liệu: {', '.join(list(risky.values())[:8])}")
    if files: out.append(f"TỆP trên web ({len(files)}, đọc bằng read_document với chính địa chỉ này, cách nhau bằng dấu phẩy): " + ", ".join(list(files)[:40]))
    text = "\n".join(out + _contents(groups))
    save_text(text, "site_map.txt")
    save_json({url: _file_name(url) for url in files}, "site_files")
    return text


# ---------------------------------------------------------------- ghi web, chỉ harness gọi

def _confirm_step(page: dict, sent: dict) -> tuple[str, dict] | None:
    """Trang 'Xác nhận thao tác': trả 200 nhưng CHƯA ghi, có form toàn ô ẩn chép lại đúng dữ liệu vừa gửi cộng thêm ô xác nhận."""
    for form in page["forms"]:
        fields = form["fields"]
        extra = {k: f["value"] for k, f in fields.items() if k not in sent}
        if form["method"] == "POST" and extra and all(f["type"] == "hidden" for f in fields.values()) and all(k in fields and (isinstance(v, list) or fields[k]["value"] == str(v)) for k, v in sent.items()): return form["action"], {**sent, **extra}
    return None


def send_requests(items: list[dict]) -> list[dict]:
    """Gửi lần lượt, không tự gửi lại, dừng ở lỗi đầu tiên. Phần mềm hỏi xác nhận thì xác nhận luôn, vì harness đã bắt xem trước. Mỗi mục: {url, data | json, method?}."""
    done = []
    for i, item in enumerate(items):
        res, sent, confirmed, pending = request(item["url"], item.get("data"), item.get("json"), item.get("method") or "POST"), item.get("data") or {}, False, False
        message = ""
        for _ in range(3):
            if "html" not in res["type"]: message = res["body"].decode("utf-8", "replace"); break
            parser = PageParser(res["url"]); parser.feed(res["body"].decode("utf-8", "replace"))
            page = parser.result()
            message = " / ".join([page["title"], *page["text"][:4]])
            asks = bool(res["status"] == 200 and page["forms"] and re.search(r"có chắc|chắc chắn muốn|(?<!đã )(?<!chờ )(?<!chưa )(?<!được )xác nhận", " ".join([page["title"], *page["text"][:3]]), re.I))  # "Đã xác nhận", "Chờ xác nhận" là trạng thái của phiếu
            step = _confirm_step(page, sent) if res["status"] == 200 and "json" not in item and (sent or asks) else None
            here = item["url"].split("?")[0]
            path = step[0].split("?")[0] if step else here
            known = path == here or path.startswith(here) and CONFIRM_LINK.search(path[len(here):]) or len(sent) > 1 and not RISKY_LINK.search(path)  # chép lại từ hai ô vừa gửi trở lên là đang hỏi lại, nút của việc kế tiếp thường chỉ mang mã phiếu
            if not known and not (asks and sent): step = None  # nút khác trên trang kết quả (Mở lại, Hủy đơn), không phải bước xác nhận
            pending = step is not None or asks
            if step is None: break
            (action, sent), confirmed = step, True
            res = request(action, sent)
        done.append({"index": i, "status": res["status"], "url": res["url"], "message": ("(đã qua bước xác nhận) " if confirmed else "") + message[:300], "pending": pending})
        if pending or not 200 <= res["status"] < 400: break
    return done


# ---------------------------------------------------------------- màn hình, chỉ harness gọi

XDO_KEYS = {"enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "tab": "Tab", "space": "space", "backspace": "BackSpace", "delete": "Delete", "up": "Up", "down": "Down", "left": "Left", "right": "Right", "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next", "page_up": "Prior", "page_down": "Next", "+": "plus", "-": "minus"}


def _xdo(action: dict) -> None:
    """Một thao tác trên màn hình cục bộ bằng xdotool."""
    kind, x, y = action["type"], str(action.get("x", "")), str(action.get("y", ""))
    button = {"left": "1", "middle": "2", "right": "3"}.get(str(action.get("button", "left")), "1")
    if kind in ("click", "double_click"): args = ["mousemove", x, y, "click", *(["--repeat", "2", "--delay", "80"] if kind == "double_click" else []), button]
    elif kind == "drag": args = ["mousemove", x, y, "mousedown", button, "mousemove", str(action["to_x"]), str(action["to_y"]), "mouseup", button]
    elif kind == "type": args = ["type", "--delay", "20", "--", action["text"]]
    elif kind == "key":
        combo = "+".join(XDO_KEYS.get(str(k).lower(), str(k)) for k in action["keys"])
        args = ["key", "--", combo, *(["Home", "shift+End"] if combo.lower() in ("ctrl+a", "control+a") else [])]  # ctrl+a của Tk chỉ đưa con trỏ về đầu ô, không chọn chữ
    elif kind == "scroll": args = ["mousemove", x, y, "click", "--repeat", str(abs(action["dy"])), "--delay", "30", "5" if action["dy"] > 0 else "4"]
    else: time.sleep(min(10, float(action.get("seconds", 1)))); return
    subprocess.run(["xdotool", *args], check=True, timeout=60, capture_output=True, text=True)


def _gui_http(base: str, path: str, body=None) -> bytes:
    req = urllib.request.Request(base.rstrip("/") + path, None if body is None else json.dumps(body).encode(), {"Authorization": f"Bearer {GUI_TOKEN.read_text().strip()}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as res: return res.read()
    except urllib.error.HTTPError as err: raise RuntimeError(err.read().decode("utf-8", "replace")[:300]) from err


def gui(actions: list[dict], base: str = "") -> dict:
    """Thực hiện lần lượt các thao tác rồi chụp màn hình vào /tmp/work/screen.png. base rỗng là màn hình cục bộ (Xvfb)."""
    done, error = 0, ""
    for action in actions:
        try: _gui_http(base, "/v1/action", action) if base else _xdo(action)
        except subprocess.CalledProcessError as err: error = (err.stderr or str(err))[:300]; break
        except (RuntimeError, OSError, subprocess.SubprocessError, KeyError) as err: error = f"{type(err).__name__}: {err}"[:300]; break
        done += 1
    screen = WORK / "screen.png"
    if base: screen.write_bytes(_gui_http(base, "/v1/screenshot"))
    else: time.sleep(0.4); subprocess.run(["import", "-window", "root", str(screen)], check=True, timeout=30, capture_output=True)
    return {"done": done, "total": len(actions), "error": error}


def fetch_files(urls: list[str]) -> list[dict]: return [{k: v for k, v in fetch_page(url).items() if k in ("file", "status")} for url in urls]


if __name__ == "__main__":  # harness gọi: python3 helpers.py <tên hàm> <tệp JSON chứa tham số>
    command = {"send_requests": send_requests, "gui": gui, "fetch_files": fetch_files, "parse_html": parse_html, "site_map": lambda starts: {"text": site_map(*starts), "files": load_json("site_files")}}[sys.argv[1]]
    print(json.dumps(command(**json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))), ensure_ascii=False))
