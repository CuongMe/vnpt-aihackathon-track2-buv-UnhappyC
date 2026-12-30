"""HarnessAgent: vòng lặp chính, đồng hồ, rút lịch sử. Điểm vào của kit: harness.agent:HarnessAgent"""
import asyncio, json, logging, os, re, time
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import PurePosixPath

import openai
from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2
from harbor.models.agent.context import AgentContext, ModelUsage

from . import checks, config, prompts
from .model import TRIAL, ContextOverflow, Gateway, GatewayDown, Trajectory, make_limiter, parse_arguments
from .tools import CALC, CUT, DECIDES, FINISH, GUI, POST, RUN_CODE, WRITE, Result, Tools, clip, install

log = logging.getLogger("harness")
RETRYABLE = (openai.InternalServerError, openai.RateLimitError, openai.APIConnectionError)  # vòng 1: kit tự chạy lại đề khi thấy các lỗi này


@dataclass
class Turn:
    """Một lượt: tin nhắn assistant và các câu trả lời của nó. Luôn giữ hoặc bỏ cùng nhau (API 3.5)."""
    message: dict
    replies: list[dict] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    results: dict[str, Result] = field(default_factory=dict)  # mã lệnh -> kết quả, để rút gọn khi lượt đã cũ
    status: str = "ok"
    tools: tuple[str, ...] = ()
    thought: bool = True  # False khi đã bật suy luận mà model không trả phần suy luận


SENTENCE = re.compile(r"(?<=[.;])(?=\s)|(?<=\n)")


def drop_repeats(old: str, new: str) -> str:
    """Đoạn dài (quy chế, bảng) mà dòng mới chép lại y nguyên thì dòng cũ chỉ còn mấy chữ đầu, để ghi nhớ không cộng dồn mà vẫn thấy bản ghi đó đã có kết luận. Câu ngắn trùng nhau giữa hai bản ghi ("thiếu chữ ký") thì giữ."""
    fresh = {p.strip(" .;\n") for p in SENTENCE.split(new)}
    runs = groupby(SENTENCE.split(old), lambda p: p.strip(" .;\n") in fresh)
    return "".join(f" [{text.strip()[:40]}… trùng nguyên văn một dòng dưới]\n" if seen and len(text) >= 200 and text.strip(" .;\n") in new else text for seen, run in runs if (text := "".join(run)))


class Loop:
    """Vòng lặp làm việc của một đề."""

    def __init__(self, tools: Tools, gateway: Gateway, instruction: str, seconds_left, think: str, planner: str = ""):
        self.tools, self.gateway, self.instruction, self.left, self.think_policy = tools, gateway, instruction, seconds_left, think
        self.planner, self.plan, self.plans = planner or config.ROLES["planner"], "", 0
        self.turns: list[Turn] = []
        self.history: list[str] = []
        self.files, self.site, self.scans = "", "", []
        self.failed_calls: set[str] = set()
        self.silent = self.stuck = 0
        self.gui = tools.mode.startswith("gui")
        self.finished = self.asked_table = self.reasoned = False

    async def prepare(self) -> None:
        """Việc làm bằng code trước lượt gọi đầu tiên; phần nào hỏng thì bỏ qua, model vẫn tự tìm được."""
        async def safely(job, seconds: float, fallback):
            try: return await asyncio.wait_for(job, seconds)
            except Exception as err: log.warning("bỏ qua bước chuẩn bị: %s %s", type(err).__name__, err); return fallback
        t = self.tools
        async def read() -> None:
            self.files = await safely(t.survey(), 30, "")
            self.scans = await safely(t.preread(), 60, []) if t.mode != "gui_api" else []
            await self.make_plan()
        async def site() -> None:
            if t.mode != "web": return
            found = await safely(t.helper("site_map", 40, starts=t.contract.urls), 60, {})
            self.site, t.web_files = clip(found.get("text", ""), config.SITE_CHARS), found.get("files", {})
        t.before, *_ = await asyncio.gather(safely(checks.snapshot(t.env), 60, {}), read(), site())  # ba việc không cần kết quả của nhau

    async def make_plan(self) -> None:
        """V Pro đọc đề và quy chế một lần rồi lập phiếu nhắc. Chậm hoặc hỏng thì bỏ qua, quy chế nguyên văn vẫn được ghim."""
        t = self.tools
        if not t.new_rules or self.planner == "off" or self.plans >= config.MAX_PLANS or self.closing: return
        t.new_rules, self.plans = False, self.plans + 1
        try: reply, _ = await asyncio.wait_for(self.gateway.chat(self.planner, prompts.plan_messages(self.instruction, t.pinned), think=True, purpose="plan"), config.PLAN_SECONDS)
        except Exception as err: log.warning("bỏ qua phiếu nhắc: %s %s", type(err).__name__, err); return
        self.plan = clip(reply.text, config.PLAN_CHARS) or self.plan

    # ---- ghép tin nhắn

    def messages(self) -> list[dict]:
        t = self.tools
        first = prompts.first_message(self.instruction, t.contract.text(), self.files, t.pinned, self.plan, [] if self.turns else self.scans, self.site, self.history, t.ledger_text())
        out = [{"role": "system", "content": prompts.SYSTEM + prompts.CARDS[t.mode]}, {"role": "user", "content": first}]
        for index, turn in enumerate(self.turns):
            age = len(self.turns) - 1 - index
            message = {k: v for k, v in turn.message.items() if k != "reasoning_content" or age == 0}  # suy luận chỉ gửi lại của lượt gần nhất
            replies = self.fade_images(index, age)
            if age >= config.FULL_TURNS and not self.gui: message, replies = self.shorten(turn, message, replies)
            out += [message, *replies]
        return out

    def fade_images(self, index: int, age: int) -> list[dict]:
        """Bỏ ảnh của lượt cũ. Đề màn hình giữ hai ảnh gần nhất; đề khác thay ảnh bằng phần model đã đọc được, chưa đọc được gì thì giữ ảnh thêm."""
        replies, read = self.turns[index].replies, "" if self.gui else self.read_from_images(index)
        if age < (config.GUI_IMAGES if self.gui else 1 if read else config.FULL_TURNS): return replies
        note = f"(ảnh đã bỏ khỏi lịch sử; bạn đã đọc được:\n{read})" if read else "(ảnh đã bỏ khỏi lịch sử)"
        return [{**r, "content": self.without_images(r["content"], note)} for r in replies]

    def read_from_images(self, index: int) -> str:
        """Phần suy luận của lượt ngay sau lượt có ảnh, tức là những gì model đã đọc được từ ảnh đó."""
        after = self.turns[index + 1].message if index + 1 < len(self.turns) else {}
        return clip(after.get("reasoning_content") or "", config.OLD_IMAGE)

    @staticmethod
    def without_images(content, note: str = "(ảnh đã bỏ khỏi lịch sử)") -> str:
        if isinstance(content, str): return content
        return "\n".join([p["text"] for p in content if p["type"] == "text"] + [note])

    @staticmethod
    def shorten(turn: Turn, message: dict, replies: list[dict]) -> tuple[dict, list[dict]]:
        """Lượt cũ chỉ còn đầu code kèm đường dẫn tệp đã lưu, và đầu đuôi kết quả. Tài liệu không ghim được thì giữ nguyên."""
        def code_of(call: dict) -> dict:
            args = parse_arguments(call["function"]["arguments"]) or {}
            code, script = str(args.get("code", "")), turn.results[call["id"]].script if call["id"] in turn.results else ""
            if len(code) <= config.OLD_CODE: return call
            args["code"] = code[:config.OLD_CODE].rsplit("\n", 1)[0] + f"\n{CUT}" + (f", đủ ở {script}" if script else "")
            return {**call, "function": {**call["function"], "arguments": json.dumps(args, ensure_ascii=False)}}

        def result_of(reply: dict) -> dict:
            result, text = turn.results.get(reply.get("tool_call_id", "")), reply["content"]
            if not result or result.keep or not isinstance(text, str) or len(text) <= config.OLD_RESULT: return reply
            return {**reply, "content": clip(text, config.OLD_RESULT) + (f"\n(đủ ở {PurePosixPath(result.script).with_suffix('.out')})" if result.script else "")}

        if "tool_calls" in message: message = {**message, "tool_calls": [code_of(call) for call in message["tool_calls"]]}
        return message, [result_of(reply) for reply in replies]

    def compact(self, keep: int = config.KEEP_TURNS) -> None:
        """Bỏ các lượt cũ, mỗi lượt để lại vài dòng: đã gọi gì, kết quả, ghi nhớ, phần đã đọc từ ảnh. Đề, quy chế, phiếu nhắc và sổ ghi luôn được dựng lại."""
        for index, turn in enumerate(self.turns[:-keep]):
            for line in turn.log: self.history = ([drop_repeats(old, line) for old in self.history] if self.gui else self.history) + [line]
            if any(r.images for r in turn.results.values()) and (read := self.read_from_images(index)): self.history.append(f"  đọc được từ ảnh: {read}")
        self.turns = self.turns[-keep:]

    # ---- quyết định cho lượt tới

    @property
    def closing(self) -> bool: return self.left() < config.WRITE_ONLY_SECONDS or self.gateway.spent() > config.TOKEN_BUDGET or self.steps_left() <= config.CLOSING_STEPS

    def steps_left(self) -> int: return config.MAX_STEPS - self.tools.step

    def thinks(self) -> bool:
        """Bật suy luận trừ khi đang thao tác màn hình trôi chảy hoặc sắp hết giờ."""
        if self.think_policy in ("always", "never"): return self.think_policy == "always"
        if self.closing or self.gateway.slow >= 3: return False  # suy luận đã quá giờ ba lần: thêm lần nữa là mất thêm 90 giây
        last = self.turns[-1] if self.turns else None
        return not (self.gui and last and last.status == "ok" and last.tools == ("gui_action",))

    def offered(self) -> list[dict]:
        if not self.closing: return list(self.tools.specs.values())
        return [GUI, *[CALC] * (self.left() >= config.WRITE_ONLY_SECONDS), WRITE, FINISH] if self.gui else [RUN_CODE, POST, FINISH] if self.tools.mode == "web" else [RUN_CODE, FINISH]

    # ---- chạy

    async def step(self) -> None:
        """Một lượt: gọi model, chạy công cụ, ghi lại."""
        if self.tools.new_rules: await self.make_plan()  # quy chế scan vừa đọc xong ở lượt trước
        writing = bool(self.turns) and "post_requests" in self.turns[-1].tools
        messages, specs = self.messages(), self.offered()
        size = self.gateway.estimate(messages, specs)
        limit = config.GUI_COMPACT_AT if self.gui else config.COMPACT_AT * (1.6 if writing else 1)
        if size > limit and len(self.turns) > config.KEEP_TURNS: self.compact(); messages = self.messages()
        rescue = self.stuck >= 4
        if rescue: self.stuck = 0; messages.append({"role": "user", "content": prompts.RESCUE})
        think = self.thinks()
        if think and self.turns and not self.turns[-1].thought and messages[-1]["role"] != "user": messages.append({"role": "user", "content": prompts.THINK})
        choice = {"type": "function", "function": {"name": specs[0]["function"]["name"]}} if self.silent >= 2 else "required"
        for keep in (2, 1, 1):
            try: reply, step = await self.gateway.chat(config.ROLES["rescue" if rescue else "main"], messages, tools=specs, tool_choice=choice, think=think, parallel=False if self.gui else None); break
            except ContextOverflow: self.compact(keep); self.shrink(); messages = self.messages()
        else: raise GatewayDown("prompt vượt ngữ cảnh sau ba lần rút")
        self.reasoned = bool(reply.reasoning)
        turn = Turn(reply.message(), thought=self.reasoned or not think)
        self.turns.append(turn)
        if not reply.calls:
            self.silent += 1; self.stuck += 1
            turn.replies.append({"role": "user", "content": prompts.NO_CALL})
            return
        self.silent, results = 0, []
        for call in reply.calls:
            late = self.closing and turn.status == "warning" and call.name == "post_requests" and not any(prompts.SECOND_WRITE in r.next for r in turn.results.values())  # sắp hết giờ hay hết lượt: lô vừa xem trước được gửi luôn, vì có thể không còn lượt sau; ghi lần hai cho cùng đối tượng thì model phải đọc cảnh báo đã
            result = Result(turn.status, prompts.NOT_RUN) if call.name in ("finish", "post_requests") and turn.status != "ok" and not late else await self.run_call(call)
            text = result.text() + (prompts.time_note(self.left(), config.WARN_SECONDS, config.WRITE_ONLY_SECONDS) if self.left() < config.SHOW_TIME_BELOW else "") + (prompts.steps_note(self.steps_left()) if self.steps_left() <= config.CLOSING_STEPS else "")
            content = [{"type": "text", "text": text}, *result.content()[1:]] if result.images else text
            turn.replies.append({"role": "tool", "tool_call_id": call.id, "content": content})
            results.append((call.id, text + (f"\n(kèm {len(result.images)} ảnh)" if result.images else "")))
            turn.results[call.id] = result
            turn.log.append(self.log_line(call, result))
            turn.status = result.status if result.status != "ok" else turn.status
            self.gateway.trajectory.add_results(step, results)
            if result.done: self.finished = True; break
        turn.tools = tuple(c.name for c in reply.calls)
        self.stuck = self.stuck + 1 if turn.status == "error" else 0
        for call in reply.calls[len(results):]: turn.replies.append({"role": "tool", "tool_call_id": call.id, "content": "[ok] bỏ qua vì đã kết thúc"})

    def log_line(self, call, result: Result) -> str:
        """Một dòng thay cho cả lượt khi lịch sử bị rút: đủ để tìm lại code và số đã tính."""
        note = str((call.args or {}).get("note", "")).strip()[:2_000 if self.gui else 600]
        files = ", ".join(filter(None, [result.script, *result.files]))
        printed = " ".join(result.body[-250:].split()) if result.script or call.name == "calculate" else ""
        return f"- bước {self.tools.step} {call.name}: [{result.status}] {result.summary}" + (f"; tệp {files}" if files else "") + (f"; ghi nhớ: {note}" if note else "") + (f"; in ra cuối: {printed}" if printed else "")

    async def run_call(self, call) -> Result:
        """Chặn lệnh đã lỗi mà gọi lại y nguyên; các công cụ được phép lặp thì cho qua."""
        key = f"{call.name}{re.sub(r'.note.: ?.(?:[^\"\\]|\\.)*.,?', '', call.raw)}"
        if key in self.failed_calls and call.name in ("run_code", "read_document", "calculate"): return Result("error", prompts.REPEATED)
        if self.gui and not self.reasoned and not self.asked_table and not self.closing and isinstance(acts := (call.args or {}).get("actions"), list) and any(isinstance(a, dict) and DECIDES.match(str(a.get("label") or "").strip()) for a in acts):
            self.asked_table = True  # cú bấm không hoàn tác được đầu tiên lại rơi vào lượt tắt suy luận: trả về một lần để lượt sau có suy luận
            return Result("warning", "CHƯA bấm: nút này không hoàn tác được", next=prompts.BEFORE_CLICK)
        result = await self.tools.call(call.name, call.args, call.raw)
        if result.status == "error": self.failed_calls.add(key)
        elif call.name == "run_code": self.failed_calls.clear()  # code vừa chạy có thể đã tạo tệp hay sửa dữ liệu mà lệnh lỗi trước đó thiếu
        return result

    def shrink(self) -> None:
        """Rút mạnh khi vượt ngữ cảnh: bỏ ảnh, cắt ngắn mọi kết quả còn lại."""
        for turn in self.turns:
            for reply in turn.replies: reply["content"] = clip(self.without_images(reply["content"]), 1_500)

    async def run(self) -> None:
        opening = self.gateway.trajectory.add("user", self.instruction)
        await self.prepare()
        opening["message"] = self.messages()[1]["content"]  # bản đầy đủ model nhận được, vẫn đứng trước bước lập phiếu nhắc
        while not self.finished and self.left() > config.STOP_SECONDS and self.tools.step < config.MAX_STEPS and self.gateway.spent() < config.TOKEN_BUDGET * 1.25: await self.step()


class HarnessAgent(BaseAgent):
    """Agent dự thi. Tham số thử nghiệm qua --ak: round=1|2, main, reader, planner=pro|swift|flash|off, review=off|self|pro, think=auto|always|never."""
    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    def __init__(self, *args, round: int | str = 2, main: str = "", reader: str = "", planner: str = "", review: str = "off", think: str = "auto", **kwargs):
        super().__init__(*args, **kwargs)
        self.round, self.planner, self.review, self.think, self.mode, self.installed = int(round), planner, review, think, "", False
        config.ROLES.update({k: v for k, v in (("main", main), ("reader", reader)) if v})

    @staticmethod
    def name() -> str: return "vnpt-track2-harness"

    def version(self) -> str: return config.VERSION

    async def setup(self, environment) -> None:
        """Không gọi model ở đây. Lỗi thì để run() thử lại, vì hỏng ở setup là mất cả lượt."""
        try:
            TRIAL.set((self.logs_dir, self.model_connection.api_key or ""))
            self.mode = await checks.detect_mode(environment)
            await install(environment)
            self.installed = True
        except Exception as err: log.warning("setup lỗi, sẽ thử lại khi chạy: %s", err)

    def pick_mode(self, instruction: str, contract: checks.Contract) -> str:
        """Dấu hiệu trong máy là chính; máy chưa có dấu hiệu gì thì dựa vào chữ trong đề."""
        if self.mode and self.mode != "file": return self.mode
        if re.search(r"DISPLAY|màn hình ảo", instruction) and not contract.urls: return "gui_x"
        return "gui_api" if re.search(r"gui_token|/v1/screenshot", instruction) else "web" if contract.urls else "file"

    async def run(self, instruction: str, environment, context: AgentContext) -> None:
        start = time.monotonic()
        def left() -> float: return config.RUN_SECONDS - (time.monotonic() - start)
        link = self.model_connection
        models = [m.strip() for m in os.environ.get("VNPTAI_MODELS", "").split(",") if m.strip()] or [link.model_id or ""]
        key = link.api_key or ""
        TRIAL.set((self.logs_dir, key))
        trajectory = Trajectory(self.logs_dir, self.name(), self.version(), self.model_name or models[0], key)
        gateway = Gateway(link.resolved_base_url or "", key, models, make_limiter(self.round), trajectory, left, self.logs_dir)
        contract = checks.build_contract(instruction)
        tools = Tools(environment, self.pick_mode(instruction, contract), contract, instruction, gateway, left, self.logs_dir, self.review)
        loop = Loop(tools, gateway, instruction, left, self.think, self.planner)
        try:
            if not self.installed: await install(environment)
            await loop.run()
        except GatewayDown as err:
            log.warning("dừng vì gateway: %s", err)
            timed_out = isinstance(err.original, openai.APITimeoutError)  # quá giờ không thuộc diện chạy lại, không đổi tên lỗi
            if self.round == 1 and isinstance(err.original, RETRYABLE) and not timed_out and not await tools.outputs_ok(): raise err.original from None
        except Exception: log.exception("lỗi trong harness, giữ kết quả đang có")
        finally:
            trajectory.save()
            self.report(context, gateway, loop)
            if not loop.finished: await self.tidy(tools)

    @staticmethod
    async def tidy(tools: Tools) -> None:
        """Dừng giữa chừng vẫn phải trả tệp đầu vào về nguyên trạng."""
        try:
            if tools.before and tools.contract.files: await asyncio.wait_for(checks.restore(tools.env, tools.before, tools.instruction), 20)
        except Exception as err: log.warning("không khôi phục được tệp đầu vào: %s", err)

    @staticmethod
    def report(context: AgentContext, gateway: Gateway, loop: Loop) -> None:
        used = gateway.trajectory.usage
        context.n_input_tokens, context.n_output_tokens = (sum(u[i] for u in used.values()) for i in (0, 1))
        context.model_usage = {name: ModelUsage(n_input_tokens=a, n_output_tokens=b) for name, (a, b) in used.items()}
        context.metadata = {"mode": loop.tools.mode, "finished": loop.finished, "steps": loop.tools.step, "weighted_tokens": gateway.spent()}
