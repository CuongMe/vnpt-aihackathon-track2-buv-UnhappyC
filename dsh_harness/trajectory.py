"""Append-only trajectory.json recorder (kit README + PDF 3.2/4.3 + 200 MB zip budget)."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9._\-+/=]{8,})", re.IGNORECASE)
_ENV_KEY_RE = re.compile(r"(VNPTAI_API_KEY\s*=\s*)(\S+)")
_DATA_URI_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{128,}")


class SecretRedactor:
    """Scrubs API keys, bearer tokens, and huge base64 image payloads before persisting logs."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        self._secrets: list[str] = []
        for s in secrets or []:
            self.add_secret(s)
        env_key = os.environ.get("VNPTAI_API_KEY", "")
        if env_key:
            self.add_secret(env_key)

    def add_secret(self, secret: str) -> None:
        cleaned = (secret or "").strip()
        if len(cleaned) >= 4 and cleaned not in self._secrets:
            self._secrets.append(cleaned)

    def redact_text(self, text: str, *, strip_base64_images: bool = True) -> str:
        result = text
        for secret in self._secrets:
            if secret in result:
                result = result.replace(secret, "[REDACTED]")
        result = _BEARER_RE.sub(r"\1[REDACTED]", result)
        result = _ENV_KEY_RE.sub(r"\1[REDACTED]", result)
        if strip_base64_images:
            result = _DATA_URI_RE.sub("[IMAGE_BASE64_OMITTED_FOR_SIZE]", result)
        return result

    def redact(self, obj: Any, *, strip_base64_images: bool = True) -> Any:
        if isinstance(obj, str):
            return self.redact_text(obj, strip_base64_images=strip_base64_images)
        if isinstance(obj, dict):
            return {
                self.redact(k, strip_base64_images=strip_base64_images): self.redact(
                    v, strip_base64_images=strip_base64_images
                )
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [self.redact(item, strip_base64_images=strip_base64_images) for item in obj]
        if isinstance(obj, tuple):
            return [self.redact(item, strip_base64_images=strip_base64_images) for item in obj]
        return obj


class TrajectoryRecorder:
    """Writes `self.logs_dir / "trajectory.json"` atomically after EVERY step (kit pack.py contract).

    - Records every LLM response `id` alongside content, reasoning_content, tool_calls, and usage.
    - Guarantees zero API key leakage (verified by `track2 submit pack` -> `pack.find_secret()`).
    - Strips base64 image data so 100-task batch zips stay well under the 200 MB limit.
    """

    def __init__(
        self,
        output_path: str | Path | None = None,
        redactor: SecretRedactor | None = None,
        instruction: str = "",
    ) -> None:
        self.output_path = Path(output_path) if output_path else None
        self.redactor = redactor or SecretRedactor()
        self.started_at = time.time()
        self.data: dict[str, Any] = {
            "schema_version": "1.0",
            "started_at": self.started_at,
            "finished_at": None,
            "instruction": self.redactor.redact(instruction),
            "status": "running",
            "final_answer": None,
            "total_usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "llm_calls": 0,
            },
            "usage_by_model": {},
            "steps": [],
            "events": [],
        }
        # Write initial skeleton immediately so trajectory.json exists even on early termination
        self.flush()

    def record_llm_step(
        self,
        *,
        step: int,
        model: str,
        response_id: str | None,
        content: str | None,
        reasoning_content: str | None,
        tool_calls: list[dict[str, Any]] | None,
        finish_reason: str | None,
        usage: dict[str, int] | None,
        latency_ms: int,
        tool_results: list[dict[str, Any]] | None = None,
    ) -> None:
        usage_dict = usage or {}
        p_tok = int(usage_dict.get("prompt_tokens", 0) or 0)
        c_tok = int(usage_dict.get("completion_tokens", 0) or 0)
        t_tok = int(usage_dict.get("total_tokens", 0) or 0)
        self.data["total_usage"]["prompt_tokens"] += p_tok
        self.data["total_usage"]["completion_tokens"] += c_tok
        self.data["total_usage"]["total_tokens"] += t_tok
        self.data["total_usage"]["llm_calls"] += 1

        model_bucket = self.data["usage_by_model"].setdefault(
            model,
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "llm_calls": 0},
        )
        model_bucket["prompt_tokens"] += p_tok
        model_bucket["completion_tokens"] += c_tok
        model_bucket["total_tokens"] += t_tok
        model_bucket["llm_calls"] += 1

        entry = {
            "step": step,
            "timestamp": time.time(),
            "model": model,
            "id": response_id,
            "response_id": response_id,
            "finish_reason": finish_reason,
            "latency_ms": latency_ms,
            "usage": usage_dict,
            "message": {
                "role": "assistant",
                "content": content,
                "reasoning_content": reasoning_content,
                "tool_calls": tool_calls,
            },
            "tool_results": tool_results or [],
        }
        self.data["steps"].append(self.redactor.redact(entry))
        self.flush()

    def attach_tool_results(self, step: int, tool_results: list[dict[str, Any]]) -> None:
        redacted = self.redactor.redact(tool_results)
        for entry in reversed(self.data["steps"]):
            if entry.get("step") == step:
                entry["tool_results"] = redacted
                break
        self.flush()

    def record_event(self, kind: str, detail: dict[str, Any]) -> None:
        event = {"timestamp": time.time(), "kind": kind, "detail": detail}
        self.data["events"].append(self.redactor.redact(event))
        self.flush()

    def finalize(self, *, status: str, final_answer: str | None = None) -> dict[str, Any]:
        self.data["finished_at"] = time.time()
        self.data["status"] = status
        if final_answer is not None:
            self.data["final_answer"] = self.redactor.redact(final_answer)
        self.flush()
        return self.data

    def flush(self) -> None:
        if self.output_path is None:
            return
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.redactor.redact(self.data)
        tmp_path = self.output_path.with_suffix(self.output_path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.output_path)
