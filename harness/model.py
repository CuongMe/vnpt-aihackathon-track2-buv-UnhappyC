"""Gọi model qua gateway: hạn mức, phân loại lỗi, đổi model dự phòng, vớt lệnh công cụ viết sai kênh, ghi trajectory."""
import asyncio, base64, io, json, logging, re, time, uuid
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import openai
from PIL import Image

from . import config

log = logging.getLogger("harness")
OPTIONAL_PARAMS = ("parallel_tool_calls", "tool_choice", "response_format", "reasoning_effort", "chat_template_kwargs", "enable_thinking", "top_p", "temperature")


TRIAL: ContextVar[tuple[Path, str] | None] = ContextVar("TRIAL", default=None)  # (logs_dir, key) của lượt đang chạy; mỗi lượt là một ngữ cảnh asyncio riêng


class TrialLog(logging.Handler):
    """Ghi nhật ký vào logs_dir/harness.log của đúng lượt, vì vòng 1 chạy nhiều đề chung một tiến trình và Harbor không thu log của harness."""
    def emit(self, record: logging.LogRecord) -> None:
        if not (trial := TRIAL.get()): return
        text = self.format(record)
        try:
            with open(trial[0] / "harness.log", "a", encoding="utf-8") as f: f.write((text.replace(trial[1], "***") if trial[1] else text) + "\n")
        except OSError: pass


handler = TrialLog()
handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(handler); log.setLevel(logging.INFO)


class ContextOverflow(Exception): """Prompt vượt ngữ cảnh model; vòng lặp phải rút lịch sử rồi gọi lại."""


class GatewayDown(Exception):
    """Hết cách gọi model. `original` là lỗi gốc của SDK, vòng 1 cần nổi đúng lỗi này để kit chạy lại đề."""
    def __init__(self, message: str, original: Exception | None = None): super().__init__(message); self.original = original


@dataclass
class ToolCall:
    id: str
    name: str
    raw: str
    args: dict | None  # None là JSON hỏng


@dataclass
class Reply:
    kind: str
    id: str
    text: str
    reasoning: str
    calls: list[ToolCall]
    finish: str
    prompt_tokens: int
    completion_tokens: int
    rescued: bool = False

    def message(self) -> dict:
        """Tin nhắn assistant để gửi lại trong lịch sử; giữ nguyên lệnh công cụ và phần suy luận (API 3.5)."""
        msg: dict[str, Any] = {"role": "assistant", "content": "" if self.rescued else self.text}  # lệnh đã vớt nằm ở tool_calls, không lặp lại trong chữ
        if self.reasoning: msg["reasoning_content"] = self.reasoning
        if self.calls: msg["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.raw if c.args is not None else "{}"}} for c in self.calls]
        return msg


# ---------------------------------------------------------------- ước lượng token

@lru_cache(512)
def image_tokens(url: str) -> int:
    """Khoảng 1 token cho mỗi 1.024 điểm ảnh (API 3.4)."""
    width, height = Image.open(io.BytesIO(base64.b64decode(url.partition(",")[2]))).size
    return width * height // 1024 + 8


def estimate_tokens(messages: list[dict], tools: list | None = None, chars_per_token: float = 2.8) -> int:
    chars = len(json.dumps(tools, ensure_ascii=False)) if tools else 0
    images = 0
    for msg in messages:
        content = msg.get("content") or ""
        parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
        chars += sum(len(p["text"]) for p in parts if p["type"] == "text") + len(msg.get("reasoning_content") or "") + 12
        chars += sum(len(c["function"]["arguments"]) + 40 for c in msg.get("tool_calls", []))
        images += sum(image_tokens(p["image_url"]["url"]) for p in parts if p["type"] == "image_url")
    return int(chars / chars_per_token) + images


# ---------------------------------------------------------------- hạn mức

class Limiter:
    """Cửa sổ trượt 60 giây: token/phút riêng từng model, request/phút và số lệnh đồng thời chung.

    Chờ bằng asyncio.sleep, không dùng khóa gắn với vòng lặp sự kiện, nên một bộ đếm dùng chung được cho mọi đề ở vòng 1.
    """
    def __init__(self, tpm: dict[str, int], rpm: int, concurrent: int):
        self.tpm, self.rpm, self.concurrent, self.active = tpm, rpm, concurrent, 0
        self.starts: deque[float] = deque()
        self.spent: dict[str, deque[list]] = {kind: deque() for kind in tpm}
        self.blocked: dict[str, float] = {}  # model bị 429 tới lúc nào
        self.held: list[float] = []  # lệnh đã bỏ nhưng gateway có thể còn xử lý: giữ chỗ tới lúc nào

    def used(self, kind: str) -> int:
        old = time.monotonic() - 60
        while self.starts and self.starts[0] < old: self.starts.popleft()
        self.spent[kind] = deque(e for e in self.spent[kind] if e[0] >= old)
        return sum(tokens for _, tokens in self.spent[kind])

    def ready(self, kind: str, tokens: int) -> bool:
        used, cap, now = self.used(kind), self.tpm[kind] * config.LIMIT_MARGIN, time.monotonic()
        fits = used + tokens <= cap or used == 0  # prompt lớn hơn cả phút thì chờ phút trống rồi vẫn gửi
        self.held = [end for end in self.held if end > now]
        return fits and len(self.starts) < self.rpm and self.active + len(self.held) < self.concurrent and self.blocked.get(kind, 0) <= now

    def delay(self, kind: str, tokens: int) -> float:
        """Số giây phải chờ để model đủ token trong cửa sổ 60 giây, tính từ các lệnh đã ghi sổ."""
        used, cap, now = self.used(kind), self.tpm[kind] * config.LIMIT_MARGIN, time.monotonic()
        wait = max(0.0, self.blocked.get(kind, 0) - now)
        for start, size in sorted(self.spent[kind]):
            if used + tokens <= cap: break
            used -= size; wait = max(wait, start + 60 - now)
        return wait

    async def acquire(self, kind: str, tokens: int, seconds: float) -> list:
        """Giữ chỗ; quá `seconds` mà chưa tới lượt thì báo TimeoutError."""
        end = time.monotonic() + seconds
        while not self.ready(kind, tokens):
            if time.monotonic() >= end: raise TimeoutError(f"hết hạn mức {kind}")
            await asyncio.sleep(0.25)
        entry = [time.monotonic(), tokens]
        self.starts.append(entry[0]); self.spent[kind].append(entry); self.active += 1
        return entry

    def release(self, entry: list, tokens: int | None, hold: bool = False) -> None:
        """Trả chỗ, thay số ước lượng bằng số thật và tính từ lúc xong, vì không rõ gateway trừ vào đầu hay cuối. `hold`: lệnh bị bỏ giữa chừng."""
        self.active -= 1
        if hold: self.held.append(time.monotonic() + config.HOLD_SECONDS)
        if tokens is not None: entry[0], entry[1] = time.monotonic(), tokens


_shared: dict[int, Limiter] = {}


def make_limiter(round_no: int) -> Limiter:
    """Vòng 1: một bộ đếm cho cả tiến trình. Vòng 2: mỗi đề một bộ đếm."""
    if round_no == 1 and 1 in _shared: return _shared[1]
    limiter = Limiter(**config.LIMITS[round_no])
    if round_no == 1: _shared[1] = limiter
    return limiter


# ---------------------------------------------------------------- phân loại lỗi

def classify(err: Exception) -> str:
    """Trả overflow | param | model | fatal | rate | server | timeout, theo bảng mã lỗi API 3.7."""
    if isinstance(err, openai.APITimeoutError): return "timeout"
    status, text = getattr(err, "status_code", None), f"{getattr(err, 'code', '')} {getattr(err, 'body', '')} {err}".lower()
    if status is None: return "server"
    if status == 429: return "rate"
    if status == 403 or "proxy model" in text: return "model"
    if status in (401, 404) or "virtual key" in text or "policy_service_error" in text: return "fatal"
    if status == 400 and "invalid_request" in text and "context" not in text: return "param"
    if status in (400, 413): return "overflow"
    named = any(p in text for p in OPTIONAL_PARAMS) or re.search(r"invalid (param|value|type)|validation error|unsupported|not supported|unexpected keyword", text)
    return "param" if status == 500 and named else "server"


# ---------------------------------------------------------------- lệnh công cụ

def parse_arguments(raw: str) -> dict | None:
    """Đọc tham số JSON; sửa các lỗi nhẹ hay gặp (rào ```json, xuống dòng thật trong chuỗi, phẩy thừa)."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip()) or "{}"
    for candidate in (text, re.sub(r",\s*([}\]])", r"\1", text)):
        try: value = json.loads(candidate, strict=False)
        except ValueError: continue
        if isinstance(value, str): return parse_arguments(value) if value != raw else None  # JSON bọc hai lần
        return value if isinstance(value, dict) else None
    return None


def rescue_calls(text: str, names: set[str]) -> list[ToolCall]:
    """Vớt lệnh công cụ mà model viết thành chữ trong content (hay gặp ở V Flash, API 3.5)."""
    found, decoder = [], json.JSONDecoder(strict=False)
    for m in re.finditer(r"<function=([\w-]+)>(.*?)(?:</function>|$)", text, re.S):
        args = {k: _loose(v.strip("\n")) for k, v in re.findall(r"<parameter=([\w-]+)>(.*?)</parameter>", m.group(2), re.S)}
        found.append((m.group(1), args))
    pos = 0
    while not found or pos:
        start = text.find("{", pos)
        if start < 0: break
        try: value, pos = decoder.raw_decode(text, start)
        except ValueError: pos = start + 1; continue
        value = value.get("function", value) if isinstance(value, dict) else {}
        args = value.get("arguments", value.get("parameters")) if isinstance(value, dict) else None
        if isinstance(args, str): args = parse_arguments(args)
        if isinstance(args, dict) and value.get("name") in names: found.append((value["name"], args))
    return [ToolCall(f"rescued_{uuid.uuid4().hex[:8]}", name, json.dumps(args, ensure_ascii=False), args) for name, args in found if name in names]


def _loose(value: str):
    try: return json.loads(value, strict=False)
    except ValueError: return value


# ---------------------------------------------------------------- trajectory (ATIF)

class Trajectory:
    """Ghi logs_dir/trajectory.json sau mỗi bước: nội dung model trả về và id phản hồi là phần BTC bắt buộc phải có."""
    def __init__(self, logs_dir: Path, name: str, version: str, model: str, secret: str = ""):
        self.path, self.secret = Path(logs_dir) / "trajectory.json", secret
        self.data = {"schema_version": "ATIF-v1.6", "session_id": uuid.uuid4().hex, "agent": {"name": name, "version": version, "model_name": model}, "steps": []}
        self.usage: dict[str, list[int]] = {}

    def add(self, source: str, message: str, **fields) -> dict:
        step = {"step_id": len(self.data["steps"]) + 1, "timestamp": datetime.now(UTC).isoformat(), "source": source, "message": message, **fields}
        self.data["steps"].append(step)
        self.save()
        return step

    def add_reply(self, reply: Reply, model: str, purpose: str) -> dict:
        used = self.usage.setdefault(model, [0, 0])
        used[0] += reply.prompt_tokens; used[1] += reply.completion_tokens
        extra = {"response_id": reply.id, "finish_reason": reply.finish, "purpose": purpose, **({"rescued_tool_calls": True} if reply.rescued else {})}
        fields: dict[str, Any] = {"model_name": model, "metrics": {"prompt_tokens": reply.prompt_tokens, "completion_tokens": reply.completion_tokens}, "extra": extra}
        if reply.reasoning: fields["reasoning_content"] = reply.reasoning
        if reply.calls: fields["tool_calls"] = [{"tool_call_id": c.id, "function_name": c.name, "arguments": c.args if c.args is not None else {"_raw": c.raw}} for c in reply.calls]
        return self.add("agent", reply.text, **fields)

    def add_results(self, step: dict, results: list[tuple[str, str]]) -> None:
        step["observation"] = {"results": [{"source_call_id": call_id, "content": content} for call_id, content in results]}
        self.save()

    def save(self) -> None:
        steps = self.data["steps"]
        total = [sum(u[i] for u in self.usage.values()) for i in (0, 1)]
        text = json.dumps({**self.data, "final_metrics": {"total_prompt_tokens": total[0], "total_completion_tokens": total[1], "total_steps": len(steps)}}, ensure_ascii=False, indent=1)
        if self.secret: text = text.replace(self.secret, "***")
        try:
            temp = self.path.with_suffix(".tmp")
            temp.write_text(text, encoding="utf-8")
            temp.replace(self.path)
        except OSError: log.exception("không ghi được trajectory")


# ---------------------------------------------------------------- gateway

@dataclass
class Gateway:
    base_url: str
    api_key: str
    models: list[str]
    limiter: Limiter
    trajectory: Trajectory
    seconds_left: Any  # hàm trả số giây còn lại của đề
    logs_dir: Path = Path(".")
    dropped: dict[str, set] = field(default_factory=dict)  # tham số mà gateway đã chê
    broken: set = field(default_factory=set)  # model không dùng được
    chars_per_token: float = 2.8
    slow: int = 0  # số lần suy luận quá giờ
    last_ok: float = 0.0  # lần gần nhất có model trả lời

    def __post_init__(self):
        self.client = openai.AsyncOpenAI(base_url=self.base_url, api_key=self.api_key or "none", max_retries=0)
        self.names = {kind: next((m for m in self.models if m.rstrip("/").endswith(kind)), "") for kind in config.CONTEXT}
        self.broken |= {kind for kind, name in self.names.items() if not name}

    def spent(self) -> int:
        """Token quy đổi đã dùng (Flash ×1, Swift ×2, Pro ×4)."""
        kinds = {name: kind for kind, name in self.names.items()}
        return sum(sum(used) * config.TOKEN_WEIGHT[kinds[name]] for name, used in self.trajectory.usage.items())

    def estimate(self, messages: list[dict], tools: list | None = None) -> int: return estimate_tokens(messages, tools, self.chars_per_token)

    def note_error(self, kind: str, err: Exception, what: str) -> None:
        """Nhật ký lỗi đúng các thông tin BTC cần khi báo sự cố (câu 34), không có key."""
        body = {"time": datetime.now().isoformat(timespec="seconds"), "model": self.names.get(kind), "what": what, "type": type(err).__name__, "http": getattr(err, "status_code", None), "message": str(err)[:600], "id": getattr(err, "request_id", None)}
        line = json.dumps(body, ensure_ascii=False).replace(self.api_key or "\0", "***")
        log.warning("lỗi gateway %s", line)
        try:
            with open(self.logs_dir / "gateway_errors.jsonl", "a", encoding="utf-8") as f: f.write(line + "\n")
        except OSError: pass

    def payload(self, kind: str, messages, tools, tool_choice, think: bool, max_tokens: int, schema, parallel) -> dict:
        body: dict[str, Any] = {"model": self.names[kind], "messages": messages, "max_tokens": max_tokens, **config.SAMPLING[think]}
        if tools: body |= {"tools": tools, "tool_choice": tool_choice or "required"}
        if tools and parallel is False: body["parallel_tool_calls"] = False
        if schema: body["response_format"] = {"type": "json_schema", "json_schema": {"name": "ket_qua", "schema": schema, "strict": True}}
        if think: body |= {"reasoning_effort": config.PRO_EFFORT} if kind == "pro" else {"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}}
        for name in self.dropped.get(kind, ()): body.pop("extra_body" if name in ("chat_template_kwargs", "enable_thinking") else name, None)
        return body

    async def chat(self, kind: str, messages: list[dict], *, tools=None, tool_choice=None, think=False, max_tokens: int | None = None, schema=None, parallel: bool | None = None, purpose: str = "main") -> tuple[Reply, dict]:
        """Gọi một lượt, tự xử lý lỗi theo mục 8 của PLAN. Trả câu trả lời và bước trajectory tương ứng."""
        wanted, outages, failed = (kind, *config.FALLBACK[kind]), 0, 0.0
        order = [k for k in wanted if k not in self.broken]
        names, limit, tries, last = {t["function"]["name"] for t in tools or []}, max_tokens or config.MAX_TOKENS[think], {}, None
        while order or ((purpose == "main" or self.last_ok <= failed) and await self.wait_out(tries, outages)):  # việc phụ: lệnh song song vẫn được trả lời thì không phải gateway sập, đừng chờ; lượt chính bỏ cuộc là hỏng cả đề nên luôn chờ
            if not order: outages += 1; order = [k for k in wanted if k not in self.broken]; continue  # sau lần đầu mỗi model chỉ thử một lần mỗi vòng, vì `tries` không đặt lại
            kind, left = order[0], self.seconds_left() - config.STOP_SECONDS
            if left < 5: raise GatewayDown("hết giờ", last)
            prompt = self.estimate(messages, tools)
            limit = min(limit, max(1024, config.CONTEXT[kind] - int(prompt * 1.1) - 500))
            need = prompt + min(limit, 2_000)
            other = "swift" if kind == "pro" else "pro"
            if purpose == "main" and other in order and self.limiter.delay(kind, need) > self.limiter.delay(other, need) + config.SWITCH_WAIT: order.remove(other); order.insert(0, other); continue  # hết hạn mức: giao lượt này cho model kia thay vì ngồi chờ
            wait = left if len(order) == 1 or purpose == "main" else 20  # việc đọc trang sang ngay model còn hạn mức
            try: entry = await self.limiter.acquire(kind, need, wait)
            except TimeoutError as err: last = last or err; order.pop(0); continue
            tokens, hold = None, True
            try:
                res = await self.client.chat.completions.create(**self.payload(kind, messages, tools, tool_choice, think, limit, schema, parallel), timeout=max(5, min(config.REQUEST_TIMEOUT, self.seconds_left() - (config.WRITE_ONLY_SECONDS if think else config.STOP_SECONDS))))
                if not res.choices: raise ValueError("phản hồi không có choices")
                tokens, hold = res.usage.total_tokens if res.usage else None, False
            except (openai.APIError, ValueError, TypeError) as err:
                what, last = classify(err) if isinstance(err, openai.APIError) else "server", err
                hold, failed = what == "timeout", failed or time.monotonic()
                if what != "rate" and (getattr(err, "status_code", None) or 504) < 504: tokens = 0  # gateway từ chối ngay thì chưa tốn token, giữ số ước lượng là lượt gọi lại phải chờ cả phút dù gateway đã khỏe; 429 thì giữ, vì hạn mức đang cạn thật
                self.note_error(kind, err, what)
                tries[kind, what] = count = tries.get((kind, what), 0) + 1
                if what == "overflow": raise ContextOverflow(str(err)[:300]) from err
                if what == "fatal": raise GatewayDown(str(err)[:300], err) from err
                if what == "model": self.broken.add(kind); order.pop(0)
                elif what == "param" and count <= 3: self.drop_param(kind, str(err))
                elif what == "rate" and count <= 4:
                    self.limiter.blocked[kind] = time.monotonic() + min(5 * 2 ** (count - 1), 30)
                    if purpose != "main" and len(order) > 1: order.append(order.pop(0))
                elif what == "server" and count <= 2: await asyncio.sleep(3)
                elif what == "timeout" and count <= 1: self.slow += think; think, limit = False, min(limit, config.MAX_TOKENS[False])  # suy luận quá lâu: gọi lại không suy luận
                else: order.pop(0)
                continue
            finally: self.limiter.release(entry, tokens, hold)  # bị hủy từ ngoài thì hold vẫn là True
            reply, self.last_ok = self.read(kind, res, names), time.monotonic()
            if reply.prompt_tokens > 2_000: self.chars_per_token = min(4.0, max(1.8, self.chars_per_token * prompt / reply.prompt_tokens))
            step = self.trajectory.add_reply(reply, self.names[kind], purpose)
            tries["length"] = tries.get("length", 0) + (reply.finish == "length")
            if reply.finish == "length" and tries["length"] <= 2:  # bị cắt: lần đầu nới, lần sau tắt suy luận; không chạy lệnh dở
                think, limit = think and tries["length"] == 1, limit * 2
                if calls := step.pop("tool_calls", None): step["extra"]["cut_tool_calls"] = calls  # BTC yêu cầu giữ phần đã nhận được
                continue
            return reply, step
        raise GatewayDown(f"không model nào trả lời: {last}"[:300], last)

    async def wait_out(self, tries: dict, outages: int) -> bool:
        """Mọi model đều vừa lỗi tạm thời: nghỉ rồi cho thử lại tới khi gần hết giờ, vì vòng 2 không chạy lại đề. Lỗi loại khác thì thôi."""
        pause = min(5 * 2 ** outages, 30)
        if self.broken >= set(config.CONTEXT) or not any((kind, what) in tries for kind in config.CONTEXT for what in ("server", "rate", "timeout")) or self.seconds_left() - config.STOP_SECONDS < pause + 5: return False
        await asyncio.sleep(pause)
        return True

    def drop_param(self, kind: str, message: str) -> None:
        """Bỏ tham số mà thông báo lỗi nêu tên; không nêu rõ thì bỏ dần từ tham số ít quan trọng nhất."""
        dropped, text = self.dropped.setdefault(kind, set()), message.lower()
        name = next((p for p in OPTIONAL_PARAMS if p in text and p not in dropped), None) or next(p for p in (*OPTIONAL_PARAMS, "") if p not in dropped)
        dropped.add(name)

    def read(self, kind: str, res, names: set[str]) -> Reply:
        choice, usage = res.choices[0], res.usage
        msg, finish = choice.message, choice.finish_reason or "stop"
        text = re.sub(r"<think>.*?</think>", "", msg.content or "", flags=re.S).strip()
        calls = [ToolCall(c.id or f"call_{uuid.uuid4().hex[:8]}", c.function.name, c.function.arguments or "{}", parse_arguments(c.function.arguments)) for c in msg.tool_calls or [] if getattr(c, "function", None)]
        rescued = rescue_calls(text or getattr(msg, "reasoning_content", None) or "", names) if names and not calls and finish != "length" else []
        return Reply(kind, res.id or "", text, getattr(msg, "reasoning_content", None) or "", calls or rescued, finish, usage.prompt_tokens if usage else 0, usage.completion_tokens if usage else 0, bool(rescued))
