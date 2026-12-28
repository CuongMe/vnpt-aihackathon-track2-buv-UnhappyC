"""Harness Track 2: một vòng lặp gọi công cụ, viết theo ý tưởng của DeepSeek Harness (MIT), xem NOTICE.md.

    track2 run -p tasks/examples/<task> --agent-import-path harness.agent:VAgent
"""
import asyncio
import base64
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

import openai
from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2

from . import context as ctx
from . import prompts as P
from .config import Config
from .llm import LLM, ContextOverflow, OutOfTime
from .trajectory import Trajectory

VERSION = "1.2.0"
BOX = "/tmp/.agent/box.py"
MARK = "@@BOX@@"


class VAgent(BaseAgent):
    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True, atif=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cfg = Config.build(kwargs)

    @staticmethod
    def name():
        return "vnpt-track2-harness"

    def version(self):
        return VERSION

    async def setup(self, environment):
        await environment.exec("mkdir -p /tmp/.agent", timeout_sec=20)
        await environment.upload_file(Path(__file__).with_name("box.py"), BOX)

    async def run(self, instruction, environment, context):
        conn = self.model_connection
        names = [n.strip() for n in os.environ.get("VNPTAI_MODELS", "").split(",") if n.strip()] or [conn.model_id]
        deadline = time.monotonic() + self.cfg.time_limit
        llm = LLM(conn.resolved_base_url, conn.api_key, names, self.cfg, deadline)
        traj = Trajectory(self.logs_dir / "trajectory.json", self.name(), VERSION, self.cfg.main, self.session_id, conn.api_key)
        llm.on_error = traj.gateway_error
        run = Run(self.cfg, llm, traj, environment, instruction, self.logger)
        try:
            await run.loop()
        except OutOfTime:
            traj.add("system", "Dừng vì hết thời gian.")
        except openai.APIError as e:
            # Đã có kết quả thì giữ để chấm. Chưa có thì để lỗi nổi lên: track2 tự chạy lại lượt hỏng vì gateway.
            traj.add("system", "Gateway lỗi: %s %s" % (type(e).__name__, str(e)[:500]))
            if not await run.has_output():
                raise
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.logger.exception("harness lỗi")
            traj.add("system", "Harness lỗi: %s: %s" % (type(e).__name__, e))
        finally:
            u = llm.usage.values()
            context.n_input_tokens = sum(x[0] for x in u)
            context.n_output_tokens = sum(x[1] for x in u)
            context.n_cache_tokens = sum(x[2] for x in u)
            context.metadata = {"steps": run.step, "usage": llm.usage}
            await llm.client.close()


class Run:
    def __init__(self, cfg, llm, traj, env, task, logger):
        self.cfg, self.llm, self.traj, self.env, self.task, self.log = cfg, llm, traj, env, task, logger
        self.step = 0
        self.outputs = sorted({p.rstrip(".,;:") for p in re.findall(r"/app/output/[\w./\-]*\w", task)})
        self.is_x11 = "DISPLAY=:99" in task
        self.is_gui = "/v1/screenshot" in task or "gui.local" in task or ".gui_token" in task
        self.is_web = ".session" in task or bool(re.search(r"https?://(?!gui\.local)[\w.\-]+\.local", task))
        self.tools = [P.SHELL, P.PYTHON, P.READ, P.VIEW]
        system = P.SYSTEM
        if self.is_web:
            self.tools.append(P.WEBTOOL)
            system += "\n" + P.WEB
        if self.is_x11 or self.is_gui:
            self.tools.append(P.SCREEN)
            system += "\n" + P.GUI
        self.tools.append(P.FINISH)
        self.names = {t["function"]["name"]: t["function"]["parameters"] for t in self.tools}
        self.messages = [{"role": "system", "content": system}]
        self.fix_script = False      # script python vừa lỗi: bước sau giao cho V Flash viết lại
        self.repeats, self.errors, self.reviewed, self.hard_until = {}, 0, False, 0
        self.scan_texts, self.spills = {}, 0
        self.known = (0, 0)      # (số tin nhắn, prompt_tokens) của lần gọi gần nhất

    # ---- container
    async def exec(self, command, timeout):
        timeout = int(max(3, min(timeout, self.llm.left() - 5)))
        try:
            r = await self.env.exec("timeout -k 2 %d bash -c %s" % (timeout, quote(command)), timeout_sec=timeout + 10)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return "LỖI chạy lệnh: %s: %s" % (type(e).__name__, str(e)[:300]), 1
        out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.stderr else "")
        if r.return_code == 124:
            out += "\n[quá %d giây, đã dừng]" % timeout
        return out, r.return_code

    async def box(self, cmd, timeout=100, **args):
        args.setdefault("limit", self.cfg.tool_chars)
        blob = base64.b64encode(json.dumps(args, ensure_ascii=False).encode()).decode()
        out, _ = await self.exec("python3 %s %s %s" % (BOX, cmd, blob), timeout)
        try:
            return json.loads(out.rsplit(MARK, 1)[1].strip().splitlines()[0])
        except (IndexError, ValueError):
            return {"text": "LỖI công cụ: " + out[-1500:], "error": True}

    async def has_output(self):
        if not self.outputs:
            return False
        r = await self.box("check", timeout=20, paths=self.outputs)
        return "bad" in r and not any("chưa có" in b for b in r["bad"])

    # ---- công cụ
    async def tool(self, name, a):
        if name in ("shell", "python"):
            cmd = a.get("command", "")
            if name == "python":
                code = base64.b64encode(a["code"].encode()).decode()
                cmd = "echo %s | base64 -d > /tmp/.agent/s.py && PYTHONPATH=/tmp/.agent PYTHONIOENCODING=utf-8 python3 /tmp/.agent/s.py" % code
            out, rc = await self.exec(cmd, int(a.get("timeout") or 60))
            return {"text": await self.clip(out) + ("\n[mã thoát %d]" % rc if rc else "") or "[không có gì in ra]", "error": bool(rc)}
        if name == "read_docs":
            return await self.read_docs(a)
        if name == "view_image":
            return await self.box("view", path=a["path"], page=a.get("page"), crop=a.get("crop"))
        if name == "web":
            return await self.box("web", requests=a["requests"])
        if name == "screen":
            return await self.box("screen", actions=a.get("actions") or [], crop=a.get("crop"))
        raise KeyError(name)

    async def read_docs(self, a):
        r = await self.box("doc", paths=a["paths"], pages=a.get("pages"))
        scans = r.get("scans") or []
        if not scans:
            return r
        todo = scans[:self.cfg.max_scans]
        k = self.cfg.scan_batch
        await asyncio.gather(*(self.transcribe(todo[i:i + k]) for i in range(0, len(todo), k)))
        # Lưu bản chép vào container: read_docs lần sau và doc() trong script python đọc được ngay, không tốn lượt gọi.
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", errors="replace") as f:
            json.dump(self.scan_texts, f, ensure_ascii=False)
            f.flush()
            await self.env.upload_file(Path(f.name), "/tmp/.agent/scans.json")
        return await self.box("doc", paths=a["paths"], pages=a.get("pages"), limit=self.cfg.tool_chars * 3 // 2)

    async def transcribe(self, items):
        """Một request vision đọc nhiều trang; kết quả nhớ lại để không đọc hai lần."""
        r = await self.box("render", items=items)
        parts = []
        for im in r.get("images") or []:
            parts += [{"type": "text", "text": "%s trang %d" % (im["path"], im["page"])},
                      {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (im["mime"], im["image"])}}]
        if not parts:
            return
        body = [{"role": "system", "content": P.TRANSCRIBE}, {"role": "user", "content": parts}]
        try:
            resp, short = await self.llm.chat(body, model=self.cfg.main, est=ctx.size(body), thinking=False, max_tokens=8000)
        except ContextOverflow:
            return
        self.traj.model(resp, short, "transcribe")
        text = resp.choices[0].message.content or ""
        blocks = re.split(r"(?m)^#{3,}\s*", text)[1:]
        if resp.choices[0].finish_reason == "length" or len(blocks) != len(items):
            if len(items) > 1:                  # bị cắt hoặc lẫn ảnh: chia đôi rồi đọc lại
                mid = len(items) // 2
                await self.transcribe(items[:mid])
                await self.transcribe(items[mid:])
                return
            blocks = [text]
        for it, b in zip(items, blocks):
            self.scan_texts["%s#%d" % tuple(it)] = b.partition("\n")[2].strip() if "\n" in b else b

    async def clip(self, text, n=None):
        n = n or self.cfg.tool_chars
        if len(text) <= n:
            return text
        self.spills += 1
        path = "/tmp/.agent/full_out_%d.txt" % self.spills
        note = "in ít hơn hoặc lọc bằng grep"
        blob = base64.b64encode(text.encode("utf-8", "replace")).decode()
        if len(blob) < 90000:
            await self.exec("echo %s | base64 -d > %s" % (blob, path), 10)
            note = "bản đầy đủ: " + path
        return "%s\n...[cắt %d ký tự; %s]...\n%s" % (text[:n * 2 // 3], len(text) - n, note, text[-(n // 3):])

    def parse(self, call):
        """Kiểm tra tên công cụ và tham số trước khi thực thi. Trả về (args, lỗi)."""
        name = call["function"]["name"]
        if name not in self.names:
            return None, "Không có công cụ %r. Dùng: %s" % (name, ", ".join(self.names))
        raw = call["function"]["arguments"]
        try:
            a = json.loads(raw or "{}", strict=False)
        except ValueError as e:
            call["function"]["arguments"] = "{}"      # JSON hỏng trong lịch sử có thể làm gateway trả 500
            return None, "Tham số không phải JSON hợp lệ (%s). Gửi lại đầy đủ." % e
        if not isinstance(a, dict):
            call["function"]["arguments"] = "{}"
            return None, "Tham số phải là một object JSON."
        spec = self.names[name]
        for k, v in list(a.items()):                   # mảng/object đôi khi bị bọc thành chuỗi
            want = spec["properties"].get(k, {}).get("type")
            if want in ("array", "object") and isinstance(v, str):
                try:
                    a[k] = json.loads(v)
                except ValueError:
                    if want == "array":
                        a[k] = [v]
            if want == "string" and not isinstance(v, str):
                a[k] = json.dumps(v, ensure_ascii=False)
        miss = [k for k in spec["required"] if a.get(k) in (None, "", [])]
        if miss:
            return None, "Thiếu tham số %s. Các tham số: %s" % (", ".join(miss), ", ".join(spec["properties"]))
        for k, v in a.items():
            want = spec["properties"].get(k, {}).get("type")
            if want == "array" and v is not None and not isinstance(v, list):
                return None, "Tham số %s phải là mảng." % k
        if any(not isinstance(x, dict) for x in (a.get("requests") or []) + (a.get("actions") or [])):
            return None, "Mỗi phần tử của requests/actions phải là một object."
        return a, None

    # ---- ngữ cảnh
    def tokens(self):
        n, real = self.known
        return real + ctx.size(self.messages[n:]) if real else ctx.size(self.messages) + 1800

    async def compact(self, force=False):
        ctx.drop_images(self.messages, self.cfg.keep_images)
        if not force and self.tokens() < self.cfg.context_soft:
            return
        self.known = (0, 0)
        before = ctx.size(self.messages)
        # gateway đã báo tràn thì ước lượng của mình đang thấp: phải giảm ít nhất một nửa
        goal = min(self.cfg.context_soft * 0.7, before * 0.5 if force else before)
        ctx.trim_tools(self.messages)
        if ctx.size(self.messages) < goal:
            return
        head, old, recent = ctx.split(self.messages)
        if not old:
            ctx.drop_images(self.messages, 1)
            ctx.trim_tools(self.messages, keep_last=1, limit=3000)
            return
        try:
            body = [{"role": "system", "content": P.SUMMARY},
                    {"role": "user", "content": "ĐỀ BÀI:\n%s\n\nNHẬT KÝ:\n%s" % (self.task, ctx.plain(old))}]
            r, short = await self.llm.chat(body, model=self.cfg.long, est=ctx.size(body), thinking=False, max_tokens=4000)
            self.traj.model(r, short, "summary")
            note = r.choices[0].message.content or ctx.plain(old, 600)
        except ContextOverflow:
            note = ctx.plain(old, 600)[-20000:]
        own, _ = await self.exec("tail -n 150 /tmp/ghi_chu.md 2>/dev/null", 10)
        if own.strip():
            note += "\n\n[Sổ tay /tmp/ghi_chu.md do chính bạn ghi]\n" + own[-8000:]
        self.messages = [*head, {"role": "user", "content": "[Tóm tắt các bước trước]\n" + note}, *recent]

    async def plan(self, first):
        """V Pro lập kế hoạch từ đề bài. Hỏng hoặc chậm thì bỏ qua: kế hoạch chỉ là gợi ý."""
        body = [{"role": "system", "content": P.PLAN}, {"role": "user", "content": first}]
        try:
            r, short = await asyncio.wait_for(
                self.llm.chat(body, model=self.cfg.hard, est=ctx.size(body), thinking=True), self.cfg.plan_timeout)
        except (asyncio.TimeoutError, openai.APIError, ContextOverflow, OutOfTime) as e:
            self.traj.add("system", "Bỏ qua bước lập kế hoạch: %s" % type(e).__name__)
            return ""
        self.traj.model(r, short, "plan")
        text = (r.choices[0].message.content or "").strip()
        return "\n\n[Kế hoạch gợi ý, lập trước khi đọc tài liệu; tài liệu nói khác thì theo tài liệu]\n" + text[:4000] if text else ""

    # ---- vòng lặp
    async def loop(self):
        self.traj.add("user", self.task)
        env = await self.box("snap", timeout=60)
        first = "%s\n\n---\n[Môi trường]\n%s" % (self.task, env["text"])
        if self.cfg.plan:
            first += await self.plan(first)
        self.messages.append({"role": "user", "content": first})
        force, think, warned = False, self.cfg.thinking, 0
        while self.step < self.cfg.max_steps:
            self.step += 1
            await self.compact()
            hard = self.step <= self.hard_until
            coding, self.fix_script = self.fix_script and not hard, False
            model = self.cfg.hard if hard else self.cfg.code if coding else self.cfg.main
            for attempt in range(3):
                try:
                    r, short = await self.llm.chat(self.messages, model=model, est=self.tokens(), tools=self.tools,
                                                   force_tool=force or coding, thinking=think)
                    break
                except ContextOverflow:
                    if attempt == 2:
                        raise
                    self.cfg.context_soft = min(self.cfg.context_soft, 30000)
                    await self.compact(force=True)
            step = self.traj.model(r, short, "act")
            msg, reason = r.choices[0].message, r.choices[0].finish_reason
            calls = [{"id": c.id or "call_%d_%d" % (self.step, i), "type": "function",
                      "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}}
                     for i, c in enumerate(msg.tool_calls or [])]
            if r.usage and r.usage.prompt_tokens:
                self.known = (len(self.messages), r.usage.prompt_tokens)
            force, think = False, self.cfg.thinking
            if not calls:
                self.messages.append({"role": "assistant", "content": msg.content or "(trống)"})
                if reason == "length":
                    think = False        # suy luận đã dùng hết max_tokens
                    note = "Câu trả lời bị cắt vì quá dài. Làm từng phần nhỏ hơn, gọi công cụ ngay."
                else:
                    force = True
                    note = "Hãy gọi công cụ để làm tiếp; nếu đã xong thật sự thì gọi finish."
                self.messages.append({"role": "user", "content": note})
                continue
            self.messages.append({"role": "assistant", "content": msg.content or "", "tool_calls": calls})
            done = False
            for c in calls:                 # mỗi tool_call_id có đúng một tin nhắn tool
                content, end = await self.handle(c)
                done = done or end
                self.messages.append({"role": "tool", "tool_call_id": c["id"], "content": content})
                text = content if isinstance(content, str) else content[0]["text"] + "\n[ảnh]"
                self.traj.observe(step, c["id"], text)
            if done:
                return
            left = self.llm.left()
            stage = 2 if left < 90 else 1 if left < 210 else 0
            if stage > warned:
                warned = stage
                self.append_note("[Còn %d giây. %s]" % (left, "Ghi ngay kết quả tốt nhất hiện có rồi gọi finish."
                                 if stage == 2 else "Ưu tiên hoàn thành phần chính và ghi tệp kết quả sớm."))

    def append_note(self, note):
        last = self.messages[-1]
        if isinstance(last["content"], str):
            last["content"] += "\n" + note
        else:
            last["content"][0]["text"] += "\n" + note

    async def handle(self, call):
        a, err = self.parse(call)
        name = call["function"]["name"]
        if err:
            self.stuck()
            return err, False
        if name == "finish":
            return await self.finish()
        try:
            r = await self.tool(name, a)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            r = {"text": "LỖI tham số: %s: %s" % (type(e).__name__, e), "error": True}
        text = r["text"] or "[trống]"
        # nhắc khi gọi lặp y hệt mà kết quả cũng y hệt
        sig = hashlib.md5((name + json.dumps(a, sort_keys=True) + text + (r.get("image") or "")).encode("utf-8", "replace")).hexdigest()
        n = self.repeats[sig] = self.repeats.get(sig, 0) + 1
        if n in (3, 5, 8):
            text += "\n[Bạn đã gọi y hệt %d lần với cùng kết quả. Xem lại kết quả và đổi cách làm, hoặc kết thúc.]" % n
            self.hard_until = self.step + 4
        if r.get("error"):
            self.fix_script = name == "python"
            self.stuck()
        else:
            self.errors = 0
        if r.get("image"):
            return [{"type": "text", "text": text},
                    {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (r["mime"], r["image"])}}], False
        return text, False

    def stuck(self):
        self.errors += 1
        if self.errors >= 3:
            self.errors = 0
            self.hard_until = self.step + 4      # bốn bước tới giao cho V Pro

    async def finish(self):
        r = await self.box("check", timeout=60, paths=self.outputs)
        bad = r.get("bad") or []
        if self.llm.left() < 45 or (self.reviewed and (not bad or self.reviewed >= 3)):
            return "Đã kết thúc.", True
        if not self.cfg.review and not bad:
            return "Đã kết thúc.", True
        self.reviewed = int(self.reviewed) + 1
        problems = "VẤN ĐỀ PHÁT HIỆN:\n- " + "\n- ".join(bad) if bad else "Kiểm tra tự động: không thấy lỗi định dạng."
        return P.REVIEW.format(problems=problems, seen=r["text"] or "(không có tệp)", task=self.task), False


def quote(s):
    return "'" + s.replace("'", "'\"'\"'") + "'"
