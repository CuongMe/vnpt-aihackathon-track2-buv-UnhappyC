"""Harness Track 2: một vòng lặp gọi công cụ, viết theo ý tưởng của DeepSeek Harness (MIT), xem NOTICE.md.

    track2 run -p tasks/examples/<task> --agent-import-path harness.agent:VAgent
"""
import asyncio
import base64
import hashlib
import json
import os
import re
import struct
import time
import zlib
from pathlib import Path

import openai
from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2

from . import box
from . import context as ctx
from . import prompts as P
from .config import Config
from .llm import LLM, ContextOverflow, OutOfTime
from .trajectory import Trajectory

VERSION = "1.7.0"
BOX = "/tmp/.agent/box.py"
MARK = "@@BOX@@"
DOUBT = re.compile(r"không đọc được|\d\?|\?\d")
# ghi lên web không qua box.web: harness không ghi được nhật ký và không chặn được gửi trùng
RAW_WRITE = re.compile(r"""\b(?:requests|httpx|sess\w*|client|s)\.(?:post|put|patch|delete)\(|curl\b[^\n|;]*\s(?:-d|--data[\w-]*|--json|-F|--form|-X\s*(?:POST|PUT|PATCH|DELETE))\b|urlopen\([^\n]*data=|Request\([^\n]*(?:data=|method=["'](?!GET))""")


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
        try:                             # cài sẵn thư viện, không tính vào 10 phút của task; hỏng thì box tự cài khi cần
            await environment.exec("timeout 80 python3 %s warm" % BOX, timeout_sec=90)
        except Exception as e:
            self.logger.debug("warm: %s", e)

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
            context.metadata = {"steps": run.step, "usage": llm.usage, "time": {k: round(v) for k, v in llm.spent.items()}}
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
            system += "\n" + P.WEB.replace("{gate}", P.GATE if cfg.gate else "")
            if cfg.gate:
                self.tools.append(P.COMMIT)
        if self.is_x11 or self.is_gui:
            self.tools.append(P.SCREEN)
            system += "\n" + P.GUI.replace("{gate}", P.GUI_GATE if cfg.gate else "")
            if cfg.gate and P.COMMIT not in self.tools:
                self.tools.append(P.COMMIT)
            cfg.keep_images, cfg.max_steps = cfg.keep_screens, max(cfg.max_steps, cfg.screen_steps)
        self.tools.append(P.FINISH)
        self.names = {t["function"]["name"]: t["function"]["parameters"] for t in self.tools}
        self.messages = [{"role": "system", "content": system}]
        self.fix_script = False      # script python vừa lỗi: bước sau giao cho V Flash viết lại
        self.repeats, self.errors, self.reviewed, self.hard_until = {}, 0, False, 0
        self.scan_texts, self.spills, self.turn_error = {}, 0, False
        self.readonly, self.criticized, self.brief = False, False, task
        self.gui_log, self.writes = [], {}
        self.shots, self.still = [], 0      # ảnh màn hình đã xem (cho người soát); số lần liên tiếp thao tác không có tác dụng
        self.table, self.ids, self.refused, self.covered = "", [], 0, False     # bảng quyết định đã nộp, mã trong phạm vi
        self.size, self.actor = None, cfg.main       # cỡ màn hình; model vừa ra lệnh
        self.known = (0, 0)      # (số tin nhắn, prompt_tokens) của lần gọi gần nhất

    # ---- container
    async def exec(self, command, timeout):
        timeout = int(max(3, min(timeout, self.llm.left() - 5)))
        try:
            prefix = "BOX_READONLY=1 " if self.readonly else ""
            r = await self.env.exec("%stimeout -k 2 %d bash -c %s" % (prefix, timeout, quote(command)), timeout_sec=timeout + 10)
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
            if self.is_web and RAW_WRITE.search(a.get("command") or a.get("code") or ""):
                return {"text": "CHƯA chạy: script ghi thẳng lên web. Mọi thao tác ghi dùng công cụ web, hoặc trong python: from box import web; web(url, \"POST\", form={...}).", "error": True}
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
            r = await self.box("web", requests=a["requests"])
            if r.get("scans"):           # tệp đính kèm là trang quét: chép luôn, khỏi thêm một lượt read_docs
                done = await self.read_scans(r["scans"], r.get("digests"))
                r["text"] += "".join("\n\n##### %s trang %d (chép bằng mắt)\n%s" % (p, n, self.scan_texts["%s#%d" % (p, n)]) for p, n in done)
                r["text"] = await self.clip(r["text"], self.cfg.tool_chars * 3 // 2)
            return r
        if name == "commit_plan":
            return await self.commit(a)
        if name == "screen":
            return await self.screen(a)
        raise KeyError(name)

    async def screen(self, a):
        """Thao tác lên màn hình. Ghi chú được lưu vào sổ tay; ảnh được giữ lại cho người soát."""
        note = str(a.get("note") or "").strip()
        if note:
            blob = base64.b64encode(("- %s\n" % note[:3000]).encode("utf-8", "replace")).decode()
            await self.exec("echo %s | base64 -d >> /tmp/ghi_chu.md" % blob, 10)
        scale = await self.scale_of(self.actor) if a.get("actions") else None
        r = await self.box("screen", actions=a.get("actions") or [], crop=a.get("crop"), each=bool(a.get("each")), scale=scale)
        self.keep_shots(r)
        self.still = self.still + 1 if r.get("same") else 0
        if self.still == 2:
            r["text"] += "\n[Hai lần liền không có tác dụng. Đổi cách: phóng to để tìm đúng nút, dùng Tab/Enter, hoặc cuộn cho mục hiện ra.]"
        elif self.still == 4:
            self.hard_until = self.step + 4
        return r

    def keep_shots(self, r):
        for im in [*(r.get("before") or []), r.get("image")]:
            if im and im not in self.shots:
                self.shots.append(im)
        del self.shots[:-self.cfg.critic_shots]

    async def scale_of(self, short):
        """Model trả tọa độ theo pixel hay theo thang 0-1000? Mỗi hãng một kiểu và nhìn số thì không phân biệt được, nên đo bằng ảnh mẫu, một lần mỗi model."""
        if not self.cfg.calibrate or not self.size:
            return None
        key = (id(asyncio.get_running_loop()), short, self.size)
        if key not in SCALES:
            SCALES[key] = asyncio.ensure_future(self.measure(short))
        try:
            return await asyncio.shield(SCALES[key])
        except asyncio.CancelledError:
            raise
        except Exception:
            SCALES.pop(key, None)
            return None

    async def measure(self, short):
        w, h = self.size
        spots = {"do": (0.86, 0.21), "xanh_la": (0.13, 0.62), "xanh_duong": (0.57, 0.88), "vang": (0.37, 0.12)}
        real = {k: (x * w, y * h) for k, (x, y) in spots.items()}
        png = squares(w, h, zip(real.values(), ((220, 30, 30), (30, 160, 60), (30, 70, 220), (240, 200, 20))))
        body = [{"role": "user", "content": [{"type": "text", "text": P.CALIBRATE.format(w=w, h=h)},
                                             {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}}]}]
        r, used = await self.llm.chat(body, model=short, est=1500, thinking=False, max_tokens=500)
        self.traj.model(r, used, "calibrate")
        if used != short:                # gateway đổi model giữa chừng: kết quả không nói gì về model cần đo
            raise ValueError(used)
        found = json.loads(re.search(r"\{.*\}", r.choices[0].message.content or "", re.S).group(0))
        miss = {}
        for scale in (None, 1000, 1):
            d = [max(abs(float(found[k][0]) * (w / scale if scale else 1) - x), abs(float(found[k][1]) * (h / scale if scale else 1) - y)) for k, (x, y) in real.items()]
            miss[scale] = sorted(d)[-2]           # cho phép một ô lệch
        best = min(miss, key=miss.get)
        self.traj.add("system", "Tọa độ của %s: %s, lệch %.0f pixel" % (used, "pixel" if best is None else "thang 0-%d" % best, miss[best]))
        return best if miss[best] < 40 else None

    async def read_docs(self, a):
        r = await self.box("doc", paths=a["paths"], pages=a.get("pages"))
        scans = r.get("scans") or []
        if not scans:
            return r
        done = await self.read_scans(scans, r.get("digests"))
        r = await self.box("doc", paths=a["paths"], pages=a.get("pages"), limit=self.cfg.tool_chars * 5 // 2)
        left = [s for s in scans if s not in done]
        if left:
            files = sorted({s[0] for s in left})
            r["text"] = "[CÒN %d trang quét CHƯA chép, thuộc %d tệp: %s%s. Gọi read_docs lần nữa với các tệp này]\n\n%s" % (
                len(left), len(files), ", ".join(files[:30]), " ..." if len(files) > 30 else "", r["text"])
        return r

    async def read_scans(self, scans, digests=None, most=None):
        """Chép các trang quét chưa chép, song song; trang trùng hệt chỉ chép một lần. Trả về những trang đã có bản chép."""
        key = lambda s: "%s#%d" % tuple(s)
        mark = lambda s: "h:" + (digests or {}).get(key(s), key(s))
        fresh = {}
        for s in scans:
            if key(s) not in self.scan_texts and mark(s) not in self.scan_texts:
                fresh.setdefault(mark(s), s)
        todo = list(fresh.values())[:most or self.cfg.max_scans]
        k = self.cfg.scan_batch
        await asyncio.gather(*(self.transcribe(todo[i:i + k]) for i in range(0, len(todo), k)))
        doubt = [s for s in todo if DOUBT.search(self.scan_texts.get(key(s), "")) or box.amount_note(self.scan_texts.get(key(s), ""))][:8]
        if doubt and self.cfg.second and self.llm.left() > 150:
            await asyncio.gather(*(self.reread(doubt[i:i + 2]) for i in range(0, len(doubt), 2)))
        for h, s in fresh.items():
            if key(s) in self.scan_texts:
                self.scan_texts[h] = self.scan_texts[key(s)]
        for s in scans:
            if mark(s) in self.scan_texts:
                self.scan_texts.setdefault(key(s), self.scan_texts[mark(s)])
        # Lưu bản chép vào container: read_docs lần sau và doc() trong script python đọc được ngay, không tốn lượt gọi.
        copy = Path(self.traj.path).with_name("scans.json")
        copy.write_text(json.dumps(self.scan_texts, ensure_ascii=False), encoding="utf-8", errors="replace")
        await self.env.upload_file(copy, "/tmp/.agent/scans.json")
        return [s for s in scans if key(s) in self.scan_texts]

    async def reread(self, items):
        """Đọc lần hai CHỈ những trang đáng ngờ (chỗ mờ, số tiền bằng chữ lệch bằng số): ảnh phóng to từng phần, model khác, không cho biết lần đọc đầu."""
        r = await self.box("render", items=[[*s, c] for s in items for c in ([0, 0, 1, 0.4], [0, 0.3, 1, 0.7], [0, 0.6, 1, 1])])
        parts, last = [], None
        for im in r.get("images") or []:
            name = "%s trang %d" % (im["path"], im["page"])
            if name != last:
                parts.append({"type": "text", "text": name})
                last = name
            parts += pictures([im["image"]], im["mime"])
        if not parts:
            return
        body = [{"role": "system", "content": P.REREAD}, {"role": "user", "content": parts}]
        try:
            resp, short = await self.llm.chat(body, model=self.cfg.second, est=ctx.size(body), thinking=False, max_tokens=3000, exact=True)
        except (openai.APIError, ContextOverflow, OutOfTime):
            return                       # đọc lần hai chỉ để đối chiếu, hỏng thì thôi
        self.traj.model(resp, short, "reread")
        blocks = re.split(r"(?m)^#{3,}\s*", resp.choices[0].message.content or "")[1:]
        if len(blocks) != len(items):
            return
        for s, b in zip(items, blocks):
            self.scan_texts["%s#%d" % tuple(s)] += "\n[ĐỌC LẦN HAI bằng ảnh phóng to; khác bản trên thì dùng view_image với crop để xác định]\n" + b.partition("\n")[2].strip()[:1500]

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
            resp, short = await self.llm.chat(body, model=self.cfg.main, est=ctx.size(body), thinking=False, max_tokens=8000, exact=True)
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
        red = {(im["path"], im["page"]): im.get("red") for im in r["images"]}
        for it, b in zip(items, blocks):
            text = b.partition("\n")[2].strip() if "\n" in b else b
            if red.get(tuple(it)):
                text += "\n[đếm bằng code: có mực đỏ ở %s]" % red[tuple(it)]
            elif re.search(r"\[dấu:[^\]]*đỏ", text):
                text += "\n[đếm bằng code: KHÔNG thấy mực đỏ trên trang; xem lại con dấu bằng view_image]"
            self.scan_texts["%s#%d" % tuple(it)] = text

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
        ctx.trim_tools(self.messages, keep_last=4)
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

    async def prefetch(self):
        """Việc task nào cũng phải làm đầu tiên thì harness tự làm, không tốn lượt gọi model. Trả về (chữ, ảnh)."""
        n = self.cfg.prefetch_chars
        parts, image = [], None
        r = await self.box("prefetch", task=self.task, room=n, limit=n * 3 // 2)
        if r.get("scans"):
            await self.read_scans(r["scans"], r.get("digests"), self.cfg.prefetch_scans)
            r = await self.box("prefetch", task=self.task, room=n, limit=n * 3 // 2)
        if r["text"] and not r.get("error"):
            parts.append("[Tệp đọc sẵn]\n" + r["text"])
        if self.is_web:
            url = re.search(r"https?://(?!gui\.local)[\w.\-]+\.local(?::\d+)?[^\s`'\"<>)\],;]*", self.task)
            if url:
                r = await self.box("web", timeout=30, requests=[{"url": url.group(0).rstrip(".")}], limit=5000)
                if not r.get("error"):
                    parts.append("[Trang web đầu tiên]\n" + r["text"])
        if self.is_x11 or self.is_gui:
            r = await self.box("screen", timeout=60, wait_ready=True)
            size = re.match(r"màn hình (\d+)x(\d+)", r["text"])
            self.size = (int(size[1]), int(size[2])) if size else None
            if self.size:                 # đo song song với lượt gọi đầu tiên, khỏi chờ
                self.warm_up = asyncio.ensure_future(self.scale_of(self.cfg.main))
            self.keep_shots(r)
            if r.get("image"):
                parts.append("[Màn hình lúc bắt đầu, xem ảnh] " + r["text"])
                image = r
        return "\n\n".join(parts), image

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
        gate = self.is_web and self.cfg.gate
        env = await self.box("snap", timeout=60, gate=gate)
        first = "%s\n\n---\n[Môi trường]\n%s" % (self.task, env["text"])
        image = None
        if self.cfg.prefetch:
            text, image = await self.prefetch()
            first += "\n\n" + text if text else ""
        self.brief = first
        want = str(self.cfg.plan).lower()
        if want in ("1", "true", "yes") or (want == "auto" and (self.is_x11 or self.is_gui or self.is_web) and not self.cfg.gate):
            first += await self.plan(first)     # có gate thì V Pro soát bảng quyết định thay cho kế hoạch đoán trước
        self.messages.append({"role": "user", "content": first if not image else [
            {"type": "text", "text": first},
            {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (image["mime"], image["image"])}}]})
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
            self.actor = short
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
            self.turn_error = False
            for c in calls:                 # mỗi tool_call_id có đúng một tin nhắn tool
                if c["function"]["name"] == "finish" and self.turn_error:
                    content, end = "Chưa kết thúc: lệnh ngay trước bị lỗi. Sửa rồi gọi finish lại.", False
                else:
                    content, end = await self.handle(c)
                done = done or end
                self.messages.append({"role": "tool", "tool_call_id": c["id"], "content": content})
                text = content if isinstance(content, str) else content[0]["text"] + "\n[ảnh]"
                self.traj.observe(step, c["id"], text)
            if done:
                return
            left = self.llm.left()
            stage = 2 if left < 90 else 1 if left < 210 else 0
            if self.step in (8, 16) and P.COMMIT in self.tools and not self.table and (self.is_x11 or self.is_gui):
                self.append_note("[Chưa nộp commit_plan. Đọc xong thì nộp bảng trước khi bấm bất cứ nút duyệt/từ chối/gửi/lưu nào.]")
            if self.step % 10 == 0 and stage == warned:
                self.append_note("[Lượt %d/%d. Đích của bài: %s. Tự hỏi còn thiếu gì, rồi làm thẳng việc đó.]" % (
                    self.step, self.cfg.max_steps, ", ".join(self.outputs) or "trạng thái đúng trên phần mềm"))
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
            self.turn_error = True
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
        if name == "screen" and a.get("actions"):
            self.gui_log.append(json.dumps(a["actions"], ensure_ascii=False)[:600])
        if name == "python":             # ghi đi ghi lại cùng một tệp: nhiều khả năng đang sa lầy
            for p in self.outputs:
                if p in a["code"]:
                    self.writes[p] = self.writes.get(p, 0) + 1
                    if self.writes[p] in (4, 7):
                        text += "\n[Đã ghi %s %d lần. Dừng sửa vụn: đọc lại đề và quy chế, xét lại cách làm từ đầu.]" % (p, self.writes[p])
        if r.get("error"):
            self.turn_error = True
            self.fix_script = name == "python"
            self.stuck()
        else:
            self.errors = 0
        if r.get("image"):
            return [{"type": "text", "text": text}, *pictures(r.get("before") or []), *pictures([r["image"]], r["mime"])], False
        return text, False

    def stuck(self):
        self.errors += 1
        if self.errors >= 3:
            self.errors = 0
            self.hard_until = self.step + 4      # bốn bước tới giao cho V Pro

    async def finish(self):
        r = await self.box("check", timeout=60, paths=self.outputs, task=self.task, ids=self.ids if self.is_web else [])
        bad = r.get("bad") or []
        if self.llm.left() < 45:
            return "Đã kết thúc.", True
        if r.get("lack") and not self.covered:      # bỏ sót việc là lỗi hay gặp nhất: so mã trong phạm vi với việc đã làm, nhắc một lần
            self.covered = True
            return P.COVER % ", ".join(map(str, r["lack"][:30])), False
        mode = str(self.cfg.review).lower()
        looks = self.is_x11 or self.is_gui
        if looks and mode != "false" and not self.reviewed and self.llm.left() > 80:
            self.reviewed = 1            # task màn hình: chính agent nhìn lại phần mềm, vì chỉ nó điều khiển được màn hình
            return P.GUI_LAST.format(problems="VẤN ĐỀ PHÁT HIỆN:\n- " + "\n- ".join(bad) if bad else "", seen=r["text"] or "(đề không yêu cầu tệp)",
                                     table="Bảng quyết định đã chốt:\n" + self.table[:6000] if self.table else ""), False
        own = mode == "self" and not self.reviewed
        if own or (bad and self.reviewed < 3):
            self.reviewed = int(self.reviewed) + 1
            problems = "VẤN ĐỀ PHÁT HIỆN:\n- " + "\n- ".join(bad) if bad else "Kiểm tra tự động: không thấy lỗi định dạng."
            return P.REVIEW.format(problems=problems, seen=r["text"] or "(không có tệp)"), False
        if mode in ("critic", "true", "1") and not looks and not self.criticized and self.llm.left() > 130:
            self.criticized = True
            found = await self.critic(r["text"], after=bool(self.table))
            if found:
                return P.FINDINGS.format(findings="\n".join("- " + f for f in found)), False
            again = (await self.box("check", timeout=30, paths=self.outputs, task=self.task)).get("bad") or []
            if set(again) - set(bad):           # người soát lỡ làm hỏng gì đó
                return P.REVIEW.format(problems="VẤN ĐỀ PHÁT HIỆN:\n- " + "\n- ".join(again), seen=r["text"]), False
        return "Đã kết thúc.", True

    async def commit(self, a):
        """Soát bảng quyết định trước khi cho ghi. Có lỗi hay không thì khóa vẫn mở: người soát chỉ góp ý, không chặn bài."""
        ids = [str(i).strip() for i in (a.get("ids") or []) if str(i).strip()]
        miss = [i for i in ids if i not in a["table"]]
        if miss and self.refused < 2:
            self.refused += 1
            return {"text": P.PLAN_MISS % ", ".join(miss[:30]), "error": True}
        self.ids = ids
        first, self.table = not self.table, "%s\n%s" % (a.get("scope") or "", a["table"])
        found = []
        soat = first and str(self.cfg.review).lower() in ("critic", "true", "1") and self.llm.left() > (150 if self.is_x11 or self.is_gui else 230)
        if soat:
            found = await self.critic("", plan=True)
        blob = base64.b64encode(("\n## Bảng quyết định đã nộp\n%s\n" % self.table[:6000]).encode("utf-8", "replace")).decode()
        await self.exec("rm -f /tmp/.agent/lock; echo %s | base64 -d >> /tmp/ghi_chu.md" % blob, 10)
        if found:
            return {"text": P.PLAN_FINDINGS.format(findings="\n".join("- " + f for f in found))}
        return {"text": P.PLAN_OK if soat and self.verdict else P.PLAN_OPEN}

    # ---- người soát độc lập: ngữ cảnh mới, chỉ thấy đề, tài liệu và kết quả (không thấy quá trình làm)
    async def critic(self, seen, plan=False, after=False):
        self.verdict = False             # người soát có thật sự kết luận hay không
        await self.exec("rm -rf /tmp/.agent/keep && cp -a /app/output /tmp/.agent/keep", 20)
        self.readonly = True
        try:
            return await asyncio.wait_for(self._critic(seen, plan, after), min(self.cfg.critic_time, self.llm.left() - 60))
        except (asyncio.TimeoutError, openai.APIError, ContextOverflow, OutOfTime) as e:
            self.traj.add("system", "Bỏ qua bước soát độc lập: %s" % type(e).__name__)
            return []
        finally:
            self.readonly = False
            await self.exec("[ ! -d /tmp/.agent/keep ] || diff -rq /tmp/.agent/keep /app/output >/dev/null || "
                            "{ find /app/output -mindepth 1 -delete; cp -a /tmp/.agent/keep/. /app/output/; }", 20)

    async def _critic(self, seen, plan, after):
        steps = min(2, self.cfg.critic_steps) if after else self.cfg.critic_steps
        done, _ = await self.exec("tail -n 60 /tmp/.agent/actions.log 2>/dev/null", 10)
        done = "\n".join(x for x in (done.strip(), "\n".join(self.gui_log[-25:])) if x)
        text = "%s\n\n=====\n[KẾT QUẢ CẦN SOÁT]\n%s\n\n[THAO TÁC ĐÃ GỬI TRÊN PHẦN MỀM]\n%s" % (self.brief, seen[:9000] or "(không có tệp)", done[:6000] or "(không có)")
        if plan:
            text = "%s\n\n=====\n[BẢNG QUYẾT ĐỊNH CẦN SOÁT]\n%s" % (self.brief, self.table[:14000])
        elif after:
            text += "\n\n[BẢNG QUYẾT ĐỊNH ĐÃ SOÁT]\n" + self.table[:8000]
        content = text
        looks = self.is_x11 or self.is_gui
        if looks:                        # một lượt duy nhất: xem lại chính các ảnh agent đã đọc
            steps = 1
            own, _ = await self.exec("tail -n 120 /tmp/ghi_chu.md 2>/dev/null", 10)
            content = [{"type": "text", "text": text + "\n\n[Ghi chú của agent khi đọc màn hình]\n%s\n\n[%d ảnh màn hình gần nhất, theo thứ tự]" % (own[-7000:], len(self.shots))},
                       *pictures(self.shots)]
        tools = [P.PYTHON, P.READ, P.VIEW] + ([P.WEBTOOL] if self.is_web else []) + [P.VERDICT]
        allowed = {t["function"]["name"] for t in tools}
        msgs = [{"role": "system", "content": P.CRITIC.format(steps=steps) + (P.CRITIC_SCREEN if looks else P.CRITIC_PLAN if plan else P.CRITIC_AFTER if after else "")}, {"role": "user", "content": content}]
        for i in range(steps):
            last = i == steps - 1
            r, short = await self.llm.chat(msgs, model=self.cfg.critic_model, est=ctx.size(msgs) + 1000,
                                           tools=[P.VERDICT] if last else tools, force_tool=True)
            step = self.traj.model(r, short, "critic")
            m = r.choices[0].message
            calls = [{"id": c.id or "critic_%d_%d" % (i, k), "type": "function",
                      "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}} for k, c in enumerate(m.tool_calls or [])]
            if not calls:
                return []                # không kết luận được thì không cản bài
            msgs.append({"role": "assistant", "content": m.content or "", "tool_calls": calls})
            for c in calls:
                name = c["function"]["name"]
                if name == "verdict":
                    try:
                        v = json.loads(c["function"]["arguments"], strict=False)
                    except ValueError:
                        return []
                    self.verdict = True
                    found = v.get("findings") if isinstance(v, dict) and not v.get("ok") else []
                    return [f for f in map(evidence, found if isinstance(found, list) else [found]) if f][:8]
                a, err = self.parse(c) if name in allowed else (None, "Công cụ không dùng được ở bước soát.")
                if not err:
                    try:
                        out = await self.tool(name, a)
                    except (KeyError, TypeError, ValueError, AttributeError) as e:
                        out = {"text": "LỖI tham số: %s" % e}
                body = err or out["text"] or "[trống]"
                self.traj.observe(step, c["id"], body)
                if not err and out.get("image"):
                    body = [{"type": "text", "text": body}, {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (out["mime"], out["image"])}}]
                msgs.append({"role": "tool", "tool_call_id": c["id"], "content": body})
        return []


SCALES = {}      # (model, cỡ màn hình) -> thang tọa độ, dùng chung cho mọi task trong tiến trình


def pictures(images, mime="image/png"):
    return [{"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (mime, b)}} for b in images]


def squares(w, h, spots, half=22):
    """Ảnh PNG nền xám có các ô vuông màu, chỉ dùng thư viện chuẩn."""
    line = [bytearray(b"\xe8\xe8\xe8" * w) for _ in range(h)]
    for (x, y), color in spots:
        for row in range(int(y) - half, int(y) + half):
            line[row][3 * (int(x) - half):3 * (int(x) + half)] = bytes(color) * (2 * half)
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) +
                            chunk(b"IDAT", zlib.compress(b"".join(b"\0" + bytes(q) for q in line))) + chunk(b"IEND", b"")).decode()


def evidence(f):
    """Một phát hiện của người soát thành một câu; thiếu căn cứ hoặc không khác giá trị đang có thì bỏ."""
    if not isinstance(f, dict):
        return str(f)[:600] if f else ""
    item, now, right, basis = [str(f.get(k) if f.get(k) is not None else "").strip() for k in ("item", "current", "correct", "basis")]
    if not item or not right or len(basis) < 5 or now == right:
        return ""
    return ("%s: đang là %s, đúng phải là %s. Căn cứ: %s" % (item, now or "(chưa có)", right, basis))[:700]


def quote(s):
    return "'" + s.replace("'", "'\"'\"'") + "'"
