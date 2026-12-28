"""End-to-end integration tests verifying VNPTDSHAgent against Harbor 0.27.0 & track2/pack.py."""

from __future__ import annotations

import base64
import io
import json
import os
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

from dsh_harness.agent import VNPTDSHAgent, _needs_gui_tools
from dsh_harness.compaction import validate_tool_call_pairing
from dsh_harness.config import HarnessConfig
from dsh_harness.quota import GlobalQuotaLimiter
try:
    from track2 import cli as track2_cli
    from track2 import integrity, pack
except ImportError:
    track2_cli = None  # type: ignore[assignment]
    integrity = None  # type: ignore[assignment]
    pack = None  # type: ignore[assignment]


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
    prompt_tokens: int = 120,
    completion_tokens: int = 25,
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


class MockHarborEnvironment:
    """Mimics Harbor BaseEnvironment (`exec`, `upload_file`, `download_file`)."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.commands: list[str] = []

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> Any:
        assert timeout_sec is None or isinstance(timeout_sec, int)
        self.commands.append(command)
        if "test -f /app/.gui_token" in command:
            return SimpleNamespace(
                return_code=0,
                stdout="gui_local\n" if "/app/.gui_token" in self.files else "x11\n",
                stderr="",
            )
        if "http://gui.local:8000/v1/screenshot" in command:
            img = Image.new("RGB", (1280, 720), color=(40, 80, 120))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return SimpleNamespace(
                return_code=0,
                stdout=base64.b64encode(buf.getvalue()).decode("ascii"),
                stderr="",
            )
        if "http://gui.local:8000/v1/action" in command:
            return SimpleNamespace(return_code=0, stdout='[{"index": 0, "status": 200}]', stderr="")
        if "pdftotext" in command:
            return SimpleNamespace(return_code=0, stdout="Quy che nghi phep: Toi da 12 ngay/nam.\n", stderr="")
        return SimpleNamespace(return_code=0, stdout="ok\n", stderr="")

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        self.files[target_path] = Path(source_path).read_bytes()

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        if source_path not in self.files:
            raise FileNotFoundError(source_path)
        Path(target_path).write_bytes(self.files[source_path])


@pytest.mark.asyncio
async def test_harbor_baseagent_contract_and_track2_pack_compliance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_key = "vnpt-live-secret-key-xyz987654"
    monkeypatch.setenv("VNPTAI_API_KEY", secret_key)
    monkeypatch.setenv(
        "VNPTAI_MODELS",
        "vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro",
    )

    # Simulate real Harbor job/trial directory layout expected by track2/pack.py
    job_dir = tmp_path / "b0001"
    trial_dir = job_dir / "d6.duyet-nghi-phep.s0102__abc123"
    logs_dir = trial_dir / "agent"
    logs_dir.mkdir(parents=True)

    # Real Harbor BaseAgent constructor call (exactly how `track2` invokes it!)
    client = ScriptedClient(
        [
            _resp(
                "chatcmpl-gui-1",
                tool_calls=[
                    _tc("c1", "read_pdf", {"path": "/app/files/quy_che.pdf"}),
                    _tc("c2", "desktop_screenshot", {}),
                ],
                finish_reason="tool_calls",
            ),
            _resp(
                "chatcmpl-gui-2",
                tool_calls=[
                    _tc(
                        "c3",
                        "desktop_action",
                        {
                            "actions": [
                                {"type": "click", "x": 300, "y": 400},
                                {"type": "type", "text": "NP-001"},
                            ],
                            "take_screenshot": True,
                        },
                    ),
                    _tc(
                        "c4",
                        "write_file",
                        {
                            "path": "/app/output/answer.json",
                            "content": '{"da_duyet": ["NP-001"], "tu_choi": {}}',
                        },
                    ),
                ],
                finish_reason="tool_calls",
            ),
            _resp(
                "chatcmpl-gui-3",
                content=f"Đã duyệt NP-001 (leak test {secret_key}).",
                finish_reason="stop",
            ),
        ]
    )

    agent = VNPTDSHAgent(
        logs_dir=logs_dir,
        model_name="openai/vnptai-hackathon-2026/v-swift",
        base_url="https://api.genai.vnpt.vn/llm/v1",
        model_api_key_name="VNPTAI_API_KEY",
        model_api_format="openai_chat_completions",
        quota_limiter=GlobalQuotaLimiter(rpm_limit=100, tpm_limit=1_000_000),
        openai_client=client,
    )

    assert agent.model_connection is not None
    assert agent.model_connection.resolved_base_url == "https://api.genai.vnpt.vn/llm/v1"
    assert agent.model_connection.api_key == secret_key

    env = MockHarborEnvironment(files={"/app/.gui_token": b"gui-tok-123"})
    context = AgentContext()

    await agent.setup(env)
    await agent.run(
        instruction=(
            "Xử lý đơn nghỉ trên trình duyệt Chromium trên màn hình desktop ảo "
            "(http://gui.local:8000, token ở /app/.gui_token) và ghi /app/output/answer.json."
        ),
        environment=env,
        context=context,
    )

    # 1. Verify Harbor AgentContext populated
    assert context.n_input_tokens == 360
    assert context.n_output_tokens == 75
    assert context.metadata["harness_status"] == "completed"
    assert context.metadata["gui_tools_enabled"] is True

    # 2. Verify container output file was written
    assert json.loads(env.files["/app/output/answer.json"].decode("utf-8")) == {
        "da_duyet": ["NP-001"],
        "tu_choi": {},
    }

    # 3. Verify trajectory.json exists at trial/agent/trajectory.json, has response IDs,
    #    has NO leaked API key, and stripped raw base64 screenshots to stay well under 200 MB!
    traj_file = logs_dir / "trajectory.json"
    assert traj_file.is_file()
    raw_traj = traj_file.read_text(encoding="utf-8")
    assert secret_key not in raw_traj
    assert "data:image/png;base64," not in raw_traj
    traj_data = json.loads(raw_traj)
    assert [s["id"] for s in traj_data["steps"]] == [
        "chatcmpl-gui-1",
        "chatcmpl-gui-2",
        "chatcmpl-gui-3",
    ]
    assert validate_tool_call_pairing(client.calls[2]["messages"])

    # 4. Verify real `track2/pack.py` check_job + find_secret when track2 package is installed
    if pack is not None:
        (job_dir / "config.json").write_text("{}", encoding="utf-8")
        (job_dir / "result.json").write_text(json.dumps({"id": "job-1"}), encoding="utf-8")
        (trial_dir / "config.json").write_text(json.dumps({"job_id": "job-1"}), encoding="utf-8")
        (trial_dir / "result.json").write_text(
            json.dumps({"task_name": "btc/d6.duyet-nghi-phep.s0102", "task_checksum": "chk1"}),
            encoding="utf-8",
        )
        errors, warnings = pack.check_job(
            job_dir,
            tasks=["d6.duyet-nghi-phep.s0102"],
            checksums={"d6.duyet-nghi-phep.s0102": "chk1"},
        )
        assert errors == []
        assert warnings == []
        assert pack.find_secret(job_dir, [secret_key]) is None


@pytest.mark.asyncio
async def test_harbor_infra_error_propagates_exact_class_for_auto_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VNPTAI_API_KEY", "sk-test-key-infra")
    monkeypatch.setenv("VNPTAI_MODELS", "vnptai-hackathon-2026/v-swift")

    req = httpx.Request("POST", "https://api.genai.vnpt.vn/llm/v1/chat/completions")
    resp = httpx.Response(status_code=503, request=req, json={"error": {"message": "Down"}})
    err_503 = openai.APIStatusError(message="Service unavailable", response=resp, body={"error": {"message": "Down"}})

    # All attempts fail with 503 -> must raise ServiceUnavailableError (matching track2 INFRA_ERRORS!)
    agent = VNPTDSHAgent(
        logs_dir=tmp_path / "agent",
        model_name="openai/vnptai-hackathon-2026/v-swift",
        base_url="https://api.genai.vnpt.vn/llm/v1",
        model_api_key_name="VNPTAI_API_KEY",
        model_api_format="openai_chat_completions",
        harness_config=HarnessConfig.from_env(task_timeout_sec=30.0),
        quota_limiter=GlobalQuotaLimiter(rpm_limit=100, tpm_limit=1_000_000),
        openai_client=ScriptedClient([err_503] * 6),
    )

    with pytest.raises(Exception) as exc_info:
        await agent.run("Test task", MockHarborEnvironment(), AgentContext())

    expected_infra = (
        track2_cli.INFRA_ERRORS
        if track2_cli is not None
        else ("ServiceUnavailableError", "InternalServerError", "APIConnectionError", "RateLimitError")
    )
    assert type(exc_info.value).__name__ in expected_infra
    assert (tmp_path / "agent" / "trajectory.json").is_file()


def test_gui_tool_detection_and_kit_task_integrity() -> None:
    assert _needs_gui_tools("Tra cứu trên http://shop.local:8080/admin") is False
    assert _needs_gui_tools("Mở Chromium tại http://gui.local:8000, token /app/.gui_token") is True
    assert _needs_gui_tools("Màn hình ảo DISPLAY=:99 và dùng xdotool") is True

    kit_root = Path(__file__).resolve().parent.parent
    if integrity is not None and (kit_root / "CHECKSUMS.json").is_file():
        sums = integrity.load(kit_root)
        assert sums is not None
        assert integrity.split_problems(kit_root / "tasks" / "public", sums["public"]) == []
        assert integrity.split_problems(kit_root / "tasks" / "examples", sums["examples"]) == []
