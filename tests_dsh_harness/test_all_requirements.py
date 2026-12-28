"""Full compliance suite covering PDF v1.2, Harbor 0.27.0, track2 pack, and all 6 task domains."""

from __future__ import annotations

import asyncio
import io
import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

try:
    import httpx2 as httpx
except ImportError:
    import httpx
import openai
import pytest
from harbor.models.agent.context import AgentContext
from PIL import Image

from dsh_harness.agent import VNPTDSHAgent
from dsh_harness.compaction import CompactionEngine, validate_tool_call_pairing
from dsh_harness.config import HarnessConfig, ModelConnectionInfo
from dsh_harness.gateway import LLMCallRequest, ResilientGatewayClient, sanitize_messages_for_vnpt
from dsh_harness.quota import GlobalQuotaLimiter
from dsh_harness.router import ModelRouter
from dsh_harness.tools import (
    EnvironmentAdapter,
    ToolRegistry,
    parse_tool_arguments,
    register_file_tools,
    register_office_tools,
    register_vision_tools,
)
from dsh_harness.verifier import OutputVerifier, extract_expected_output_files


def _tc(call_id: str, name: str, args: dict[str, Any] | str) -> Any:
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(
            name=name,
            arguments=args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
        ),
    )


def _resp(
    resp_id: str,
    content: str | None = None,
    tool_calls: list[Any] | None = None,
    finish_reason: str = "stop",
    prompt_tokens: int = 100,
    completion_tokens: int = 20,
) -> Any:
    return SimpleNamespace(
        id=resp_id,
        choices=[
            SimpleNamespace(
                index=0,
                message=SimpleNamespace(
                    role="assistant",
                    content=content,
                    reasoning_content=None,
                    tool_calls=tool_calls,
                ),
                finish_reason=finish_reason,
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def _http_err(
    exc_cls: type[openai.APIStatusError],
    status: int,
    body: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> openai.APIStatusError:
    req = httpx.Request("POST", "https://api.genai.vnpt.vn/llm/v1/chat/completions")
    resp = httpx.Response(status_code=status, request=req, json=body, headers=headers)
    return exc_cls(message=json.dumps(body), response=resp, body=body)


class ScriptedClient:
    def __init__(self, actions: list[Any]) -> None:
        self.actions = list(actions)
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        item = self.actions.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        pass


class LocalSubprocessEnv:
    """Runs commands via local subprocess inside a temp sandbox for testing real Python/Office scripts."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})

    async def exec(self, command: str, timeout_sec: int | None = 30) -> Any:
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec or 30)
        return SimpleNamespace(
            return_code=proc.returncode or 0,
            stdout=out.decode("utf-8", errors="replace"),
            stderr=err.decode("utf-8", errors="replace"),
        )

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        self.files[target_path] = Path(source_path).read_bytes()

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        if source_path in self.files:
            Path(target_path).write_bytes(self.files[source_path])
        else:
            Path(target_path).write_bytes(Path(source_path).read_bytes())


@pytest.mark.asyncio
async def test_protected_input_dirs_block_accidental_writes() -> None:
    env = LocalSubprocessEnv(files={"/app/files/quy_che.pdf": b"PDF", "/app/config/app.json": b'{"a":1}'})
    adapter = EnvironmentAdapter(env)
    reg = ToolRegistry(adapter)
    register_file_tools(reg, adapter, protect_input_dirs=True)

    # Writing into /app/files/ MUST be blocked (protects grader `inputs_intact` gate!)
    res_block = await reg.execute_call(
        {
            "id": "c1",
            "function": {
                "name": "write_file",
                "arguments": json.dumps({"path": "/app/files/hack.txt", "content": "bad"}),
            },
        }
    )
    assert res_block.is_error is True
    assert "Refused to modify protected input path" in str(res_block.content)

    # Editing /app/backup/ or /app/du_lieu_cu/ MUST also be blocked
    res_block2 = await reg.execute_call(
        {
            "id": "c2",
            "function": {
                "name": "str_replace_edit",
                "arguments": json.dumps({"path": "/app/du_lieu_cu/old.csv", "old_str": "a", "new_str": "b"}),
            },
        }
    )
    assert res_block2.is_error is True

    # Editing /app/config/app.json (d3.sua-cau-hinh) MUST be allowed!
    res_ok = await reg.execute_call(
        {
            "id": "c3",
            "function": {
                "name": "str_replace_edit",
                "arguments": json.dumps({"path": "/app/config/app.json", "old_str": '"a":1', "new_str": '"a":2'}),
            },
        }
    )
    assert res_ok.is_error is False
    assert env.files["/app/config/app.json"] == b'{"a":2}'


def test_expected_output_extractor_handles_all_6_domains() -> None:
    assert extract_expected_output_files("Ghi câu trả lời vào `/app/output/answer.json`") == [
        "/app/output/answer.json"
    ]
    assert extract_expected_output_files(
        "Ghi `/app/output/lich_phong_van.json` và `/app/output/answer.json`"
    ) == ["/app/output/lich_phong_van.json", "/app/output/answer.json"]
    # X11 GUI tasks explicitly forbid /app/output/
    assert (
        extract_expected_output_files(
            "Bài được chấm theo phần mềm; không cần ghi file nào vào `/app/output/`."
        )
        == []
    )


@pytest.mark.asyncio
async def test_pre_finish_verifier_catches_missing_and_invalid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VNPTAI_API_KEY", "sk-verify-key-123")
    monkeypatch.setenv("VNPTAI_MODELS", "vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash")

    out_json = tmp_path / "answer.json"

    class VerifiableEnv:
        async def exec(self, command: str, timeout_sec: int | None = 30) -> Any:
            # Redirect /app/output/answer.json check to tmp_path/answer.json
            patched = command.replace("/app/output/answer.json", str(out_json))
            proc = await asyncio.create_subprocess_shell(
                patched,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await proc.communicate()
            return SimpleNamespace(
                return_code=proc.returncode or 0,
                stdout=out.decode("utf-8", errors="replace"),
                stderr=err.decode("utf-8", errors="replace"),
            )

        async def upload_file(self, source_path: Path | str, target_path: str) -> None:
            if target_path == "/app/output/answer.json":
                out_json.write_bytes(Path(source_path).read_bytes())

    # Step 0: model tries to finish WITHOUT writing /app/output/answer.json -> verifier blocks it!
    # Step 1: model writes valid JSON to /app/output/answer.json
    # Step 2: model finishes -> verifier passes -> completed!
    client = ScriptedClient(
        [
            _resp("chatcmpl-v-0", content="Xong rồi!", finish_reason="stop"),
            _resp(
                "chatcmpl-v-1",
                tool_calls=[
                    _tc("tc1", "write_file", {"path": "/app/output/answer.json", "content": '{"q1": 100}'})
                ],
                finish_reason="tool_calls",
            ),
            _resp("chatcmpl-v-2", content="Đã ghi và kiểm tra /app/output/answer.json.", finish_reason="stop"),
        ]
    )

    agent = VNPTDSHAgent(
        logs_dir=tmp_path / "agent",
        model_name="openai/vnptai-hackathon-2026/v-swift",
        base_url="https://api.genai.vnpt.vn/llm/v1",
        model_api_key_name="VNPTAI_API_KEY",
        model_api_format="openai_chat_completions",
        quota_limiter=GlobalQuotaLimiter(rpm_limit=100, tpm_limit=1_000_000),
        openai_client=client,
    )
    ctx = AgentContext()
    await agent.run(
        instruction="Tính doanh số rồi ghi vào `/app/output/answer.json`.",
        environment=VerifiableEnv(),
        context=ctx,
    )

    assert out_json.is_file()
    assert json.loads(out_json.read_text(encoding="utf-8")) == {"q1": 100}
    assert ctx.metadata["harness_status"] == "completed"
    assert ctx.model_usage is not None
    assert "vnptai-hackathon-2026/v-swift" in ctx.model_usage
    assert client.calls[1]["tool_choice"] == "required"


@pytest.mark.asyncio
async def test_batch_vision_and_office_docx_tool(tmp_path: Path) -> None:
    # Create 2 images + 1 minimal docx file
    img1 = tmp_path / "p1.png"
    img2 = tmp_path / "p2.jpg"
    Image.new("RGB", (1800, 1200), color=(250, 250, 250)).save(img1, format="PNG")
    Image.new("RGB", (1600, 1000), color=(240, 240, 240)).save(img2, format="JPEG")

    docx_path = tmp_path / "sample.docx"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Quy chế lưu trữ tài liệu chung 2026</w:t></w:r></w:p></w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(docx_path, "w") as z:
        z.writestr("word/document.xml", doc_xml)

    env = LocalSubprocessEnv()
    adapter = EnvironmentAdapter(env)
    reg = ToolRegistry(adapter)
    register_vision_tools(reg, adapter)
    register_office_tools(reg, adapter)

    # Batch inspect 2 images in ONE tool call
    res_vis = await reg.execute_call(
        {
            "id": "v1",
            "function": {
                "name": "inspect_image",
                "arguments": json.dumps({"paths": [str(img1), str(img2)], "question": "Đọc số phiếu"}),
            },
        }
    )
    assert res_vis.is_error is False
    assert isinstance(res_vis.content, list)
    img_blocks = [p for p in res_vis.content if p.get("type") == "image_url"]
    assert len(img_blocks) == 2

    # Read docx via fallback (handles minimal/malformed docx gracefully)
    res_doc = await reg.execute_call(
        {
            "id": "d1",
            "function": {"name": "read_docx", "arguments": json.dumps({"path": str(docx_path)})},
        }
    )
    assert res_doc.is_error is False
    assert "Quy chế lưu trữ tài liệu chung 2026" in str(res_doc.content)

    # Also test reading a REAL docx file from the official starter kit (read-only)
    kit_root = Path(__file__).resolve().parent.parent
    real_docx = (
        kit_root
        / "tasks/public/d3.don-thu-muc-chung.s0100/environment/chia_se/du_an_chung/tai_lieu_06.docx"
    )
    if real_docx.is_file():
        res_real_doc = await reg.execute_call(
            {
                "id": "d2",
                "function": {"name": "read_docx", "arguments": json.dumps({"path": str(real_docx)})},
            }
        )
        assert res_real_doc.is_error is False
        assert len(str(res_real_doc.content).strip()) > 0


@pytest.mark.asyncio
async def test_gateway_pdf_rules_and_error_matrix() -> None:
    cfg = HarnessConfig.from_env()
    conn = ModelConnectionInfo("https://api.genai.vnpt.vn/llm/v1", "sk-test")
    quota = GlobalQuotaLimiter(rpm_limit=100, tpm_limit=1_000_000)

    # Single system message invariant + no images in system
    sanitized = sanitize_messages_for_vnpt(
        [
            {"role": "system", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}, {"type": "text", "text": "S1"}]},
            {"role": "system", "content": "S2"},
            {"role": "user", "content": "Hi"},
        ]
    )
    assert len([m for m in sanitized if m["role"] == "system"]) == 1
    assert sanitized[0]["content"] == "S1\n\nS2"

    # Gateway recovery: length truncation + 500 param error + 400 overflow + 429 retry
    err_400 = _http_err(
        openai.BadRequestError,
        400,
        {"error": {"code": "bad_request", "message": "Input exceeds maximum context length"}},
    )
    err_500 = _http_err(
        openai.InternalServerError,
        500,
        {"error": {"code": "http_500", "message": "Invalid parameter chat_template_kwargs"}},
    )
    err_429 = _http_err(
        openai.RateLimitError,
        429,
        {"error": {"code": "429", "message": "Rate limit"}},
        headers={"retry-after": "0.05"},
    )
    client = ScriptedClient(
        [
            err_400,
            err_500,
            err_429,
            _resp("chatcmpl-len", content="", finish_reason="length"),
            _resp("chatcmpl-ok", content="Success!", finish_reason="stop"),
        ]
    )
    gw = ResilientGatewayClient(connection=conn, config=cfg, quota=quota, client=client)

    compacted = False

    async def _compact() -> list[dict[str, Any]]:
        nonlocal compacted
        compacted = True
        return [{"role": "system", "content": "sys"}, {"role": "user", "content": "short"}]

    res = await gw.chat(
        LLMCallRequest(
            model_short="v-swift",
            messages=[{"role": "user", "content": "Long prompt"}],
            reasoning_level="on",
            fallback_models=["v-flash", "v-pro"],
        ),
        deadline_monotonic=time.monotonic() + 120,
        on_context_overflow=_compact,
    )
    assert compacted is True
    assert res.content == "Success!"
    assert res.response_id == "chatcmpl-ok"
    assert client.calls[0]["stream"] is False
    assert client.calls[0]["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True}
    # After 500 param error, extra_body was stripped
    assert "extra_body" not in client.calls[2]


@pytest.mark.asyncio
async def test_compaction_keeps_tool_call_pairing_intact() -> None:
    cfg = HarnessConfig.from_env(keep_recent_turns=2, prune_after_turns=2)
    conn = ModelConnectionInfo("https://api.genai.vnpt.vn/llm/v1", "sk-test")
    quota = GlobalQuotaLimiter()
    gw = ResilientGatewayClient(
        connection=conn,
        config=cfg,
        quota=quota,
        client=ScriptedClient([_resp("chatcmpl-sum", content="Tóm tắt các bước trước.")]),
    )
    compactor = CompactionEngine(config=cfg, gateway=gw, router=ModelRouter(cfg, quota))

    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
    ]
    for i in range(6):
        cid = f"call_{i}"
        msgs.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": "run_shell", "arguments": '{"command":"ls"}'}}
                ],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": cid, "content": "Z" * 2500})

    out = await compactor.force_compact(msgs, deadline_monotonic=time.monotonic() + 120)
    assert validate_tool_call_pairing(out)
    assert out[0]["role"] == "system"
    assert out[1]["content"] == "task"
    assert len(out) < len(msgs)
