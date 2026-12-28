"""Ghi trajectory.json (chuẩn ATIF của Harbor) sau mỗi bước, có id phản hồi của từng lời gọi model."""
import json
import os
from datetime import datetime, timezone


class Trajectory:
    def __init__(self, path, name, version, model, session, secret):
        self.path, self.secret = path, secret
        self.data = {"schema_version": "ATIF-v1.7", "session_id": session or "run",
                     "agent": {"name": name, "version": version, "model_name": model}, "steps": []}

    def add(self, source, message, **kw):
        step = {"step_id": len(self.data["steps"]) + 1, "timestamp": datetime.now(timezone.utc).isoformat(),
                "source": source, "message": message or "", **{k: v for k, v in kw.items() if v is not None}}
        self.data["steps"].append(step)
        self.save()
        return step

    def model(self, r, short, purpose):
        m = r.choices[0].message
        calls = []
        for c in m.tool_calls or []:
            try:
                args = json.loads(c.function.arguments)
            except (ValueError, TypeError):
                args = None
            calls.append({"tool_call_id": c.id, "function_name": c.function.name,
                          "arguments": args if isinstance(args, dict) else {"_raw": c.function.arguments}})
        u = r.usage
        return self.add("agent", m.content, model_name=r.model or short, tool_calls=calls or None,
                        reasoning_content=getattr(m, "reasoning_content", None) or None,
                        metrics={"prompt_tokens": u.prompt_tokens, "completion_tokens": u.completion_tokens} if u else None,
                        llm_call_count=1,
                        extra={"response_id": r.id, "finish_reason": r.choices[0].finish_reason, "purpose": purpose})

    def observe(self, step, call_id, text):
        ids = {c["tool_call_id"] for c in step.get("tool_calls", [])}
        step.setdefault("observation", {"results": []})["results"].append(
            {**({"source_call_id": call_id} if call_id in ids else {}), "content": text[:20000]})
        self.save()

    def gateway_error(self, item):
        line = json.dumps(item, ensure_ascii=False)
        if self.secret:
            line = line.replace(self.secret, "***")
        with open(os.path.join(os.path.dirname(self.path), "gateway_errors.jsonl"), "a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")

    def save(self):
        text = json.dumps(self.data, ensure_ascii=False, indent=1)
        if self.secret:
            text = text.replace(self.secret, "***")
        tmp = str(self.path) + ".tmp"
        with open(tmp, "w", encoding="utf-8", errors="replace") as f:
            f.write(text)
        os.replace(tmp, self.path)
