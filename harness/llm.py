"""Gọi gateway VNPT AI: hạn mức chung cho mọi task song song, thử lại theo thời gian còn lại, đổi model khi lỗi."""
import asyncio
import re
import time
from collections import deque
from datetime import datetime, timezone

import openai
from openai import AsyncOpenAI

# Khi dùng cả ba model, token mỗi phút chia theo tỉ lệ 6:5:4 (mục 3.8). Hết phần của model này thì chuyển việc sang model còn phần.
SHARE = {"v-flash": 6 / 15, "v-swift": 5 / 15, "v-pro": 4 / 15}
WINDOW = 60.0


class ContextOverflow(Exception):
    """Đầu vào vượt ngữ cảnh: phải rút gọn lịch sử."""


class OutOfTime(Exception):
    """Hết thời gian của task."""


class Gate:
    """Cửa sổ trượt 60 giây dùng chung trong tiến trình (mọi task chung một API key)."""
    def __init__(self, rpm, tpm):
        self.rpm, self.tpm = rpm, tpm
        self.log = deque()            # [thời điểm, model, token]
        self.blocked = {}             # model -> thời điểm được gọi lại

    def _trim(self, now):
        while self.log and now - self.log[0][0] >= WINDOW:
            self.log.popleft()

    def used(self, model=None):
        return sum(t for _, m, t in self.log if model in (None, m))

    def delay(self, model, tokens):
        now = time.monotonic()
        self._trim(now)
        waits = [self.blocked.get(model, 0) - now]
        if len(self.log) >= self.rpm:
            waits.append(self.log[len(self.log) - self.rpm][0] + WINDOW - now)
        caps = [(None, self.tpm)]
        if model in SHARE:
            caps.append((model, self.tpm * SHARE[model]))
        for who, cap in caps:
            over = self.used(who) + tokens - cap
            for t, m, n in self.log:
                if over <= 0:
                    break
                if who in (None, m):
                    over -= n
                    waits.append(t + WINDOW - now)
        return max(0.0, *waits)

    def take(self, model, tokens):
        entry = [time.monotonic(), model, tokens]
        self.log.append(entry)
        return entry

    def hit_429(self, model, retry_after=None):
        self.blocked[model] = time.monotonic() + (retry_after or 61 - time.time() % 60)


_gates = {}


def gate_for(key, rpm, tpm):
    loop = asyncio.get_running_loop()
    return _gates.setdefault((id(loop), hash(key)), Gate(rpm, tpm))


def message_of(e):
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        body = body.get("error", body)
        if isinstance(body, dict):
            return "%s %s" % (body.get("code", ""), body.get("message", ""))
    return str(e)


OVERFLOW = re.compile(r"context|maximum.*(length|token)|too long|too many tokens|exceed", re.I)
BAD_PARAM = re.compile(r"param|invalid|unsupported|not support|must be|expected|validation|template|schema|tool_choice", re.I)


class LLM:
    def __init__(self, base_url, api_key, names, cfg, deadline):
        self.models = {n.split("/")[-1]: n for n in names}
        self.cfg, self.deadline = cfg, deadline
        self.client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=cfg.call_timeout, max_retries=0)
        self.gate = gate_for(api_key, cfg.rpm, cfg.tpm)
        self.dead = set()
        self.usage = {}
        self.spent = {"cho_han_muc": 0.0, "goi_model": 0.0, "qua_gio": 0}     # giây chờ hạn mức, giây chờ model, số lần model quá giờ
        self.on_error = None          # hàm nhận một dict cho mỗi lỗi gateway (mục 4.4)

    def left(self):
        return self.deadline - time.monotonic()

    def pick(self, short):
        """Model yêu cầu, hoặc model khác trong danh sách BTC cấp nếu model đó không dùng được."""
        for s in (short, self.cfg.main, self.cfg.hard, self.cfg.long, *self.models):
            if s in self.models and s not in self.dead:
                return s
        raise RuntimeError("không còn model nào dùng được trong VNPTAI_MODELS")

    def other(self, short, tokens):
        rest = [s for s in self.models if s != short and s not in self.dead]
        return min(rest, key=lambda s: self.gate.delay(s, tokens)) if rest else short

    def note(self, short, e):
        """Đủ thông tin mục 4.4 cần khi báo lỗi cho BTC: thời điểm, model, mã HTTP, nội dung lỗi, id."""
        if self.on_error:
            body = e.body if isinstance(getattr(e, "body", None), dict) else {}
            self.on_error({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": self.models[short],
                           "http": getattr(e, "status_code", None), "type": type(e).__name__, "error": message_of(e)[:500],
                           "id": body.get("id") or getattr(e, "request_id", None)})

    def params(self, short, thinking, plain, exact=False):
        think = thinking and not plain
        p = {} if plain else {"temperature": 1.0 if think else 0.1 if exact else 0.7, "top_p": 0.95 if think else 0.8}
        if think and short == "v-pro":
            p["reasoning_effort"] = self.cfg.effort
        elif think:
            p["extra_body"] = {"chat_template_kwargs": {"enable_thinking": True}}
        return p

    async def chat(self, messages, *, model, est, tools=None, force_tool=False, thinking=True, max_tokens=None, exact=False):
        """Trả về (response, tên ngắn của model). exact: việc chép lại, cần ít dao động. Lỗi gateway kéo dài được ném lại đúng lớp của SDK."""
        short, plain, fails, last = self.pick(model), False, 0, None
        max_tokens = max_tokens or self.cfg.max_tokens
        while True:
            need = est + min(max_tokens, 2500)
            wait = self.gate.delay(short, need)
            if wait > 3:
                alt = self.other(short, need)
                if self.gate.delay(alt, need) + 3 < wait:
                    short, wait = alt, self.gate.delay(alt, need)
            if self.left() - wait < 8:
                if last:
                    raise last
                raise OutOfTime()
            if wait:
                self.spent["cho_han_muc"] += min(wait, 5) + 0.05
                await asyncio.sleep(min(wait, 5) + 0.05)
                continue
            entry = self.gate.take(short, need)
            kw = dict(model=self.models[short], messages=messages, max_tokens=max_tokens, stream=False,
                      timeout=min(self.cfg.call_timeout, max(5, self.left() - 3)), **self.params(short, thinking, plain, exact))
            if tools:
                kw.update(tools=tools, tool_choice="required" if force_tool else "auto")
            begin = time.monotonic()
            try:
                try:
                    r = await self.client.chat.completions.create(**kw)
                except openai.APIError as e:
                    self.note(short, e)
                    raise
                finally:
                    self.spent["goi_model"] += time.monotonic() - begin
                if not r.choices:
                    raise ValueError("phản hồi không có choices")
                if r.usage:
                    entry[2] = r.usage.total_tokens or need
                    u = self.usage.setdefault(short, [0, 0, 0])
                    u[0] += r.usage.prompt_tokens or 0
                    u[1] += r.usage.completion_tokens or 0
                    u[2] += getattr(r.usage.prompt_tokens_details, "cached_tokens", 0) or 0
                return r, short
            except openai.RateLimitError as e:
                last = e
                entry[2] = 0
                after = e.response.headers.get("retry-after", "")
                self.gate.hit_429(short, float(after) if after.replace(".", "", 1).isdigit() else None)
                continue
            except (openai.NotFoundError, openai.AuthenticationError):
                raise                # sai địa chỉ gateway hoặc sai key: gửi lại vô ích
            except openai.PermissionDeniedError as e:
                last = e
                self.dead.add(short)
                short = self.pick(model)
                continue
            except openai.BadRequestError as e:
                msg = message_of(e)
                if "IDG-00000418" in msg and "model" in msg.lower():
                    self.dead.add(short)
                    short = self.pick(model)
                    continue
                if "IDG-00000418" in msg or "policy_service_error" in msg:
                    raise            # sai hoặc thiếu API key: thử lại vô ích
                if OVERFLOW.search(msg) or "bad_request" in msg:
                    raise ContextOverflow(msg) from e
                if plain:
                    raise
                plain, last = True, e
                continue
            except openai.InternalServerError as e:     # 500 và 503
                last = e
                msg = message_of(e)
                if OVERFLOW.search(msg):
                    raise ContextOverflow(msg) from e
                if e.status_code == 500 and not plain and BAD_PARAM.search(msg):
                    plain = True     # 500 do tham số: bỏ tham số tùy chọn rồi gửi lại
                    continue
            except openai.APITimeoutError as e:
                last = openai.APIConnectionError(message="hết thời gian chờ", request=e.request)
                # gửi lại y hệt thì rất dễ lại quá giờ: lần sau bỏ suy luận và viết ngắn hơn
                self.spent["qua_gio"] += 1
                thinking, max_tokens = False, min(max_tokens, 4096)
            except openai.APIConnectionError as e:
                last = e
            except (openai.APIError, ValueError) as e:
                last = e
            fails += 1
            if fails >= 8:
                raise last
            if fails % 2 == 0:
                short = self.other(short, need)
            await asyncio.sleep(min(2 ** min(fails, 4), max(0, self.left() - 10)))
