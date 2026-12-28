# `dsh_harness` — VNPT AI Hackathon Track 2 Agent Harness

Harbor 0.27.0 `BaseAgent` harness modeled on DeepSeek Harness (`dsh`) architecture and compliant with VNPT LLM API Compatible v1.2 + Track 2 starter kit requirements.

## Architecture
- `agent.py` (`VNPTDSHAgent`): `BaseAgent` subclass with `MODEL_CONNECTION = Terminus2.MODEL_CONNECTION`, `capabilities = AgentCapabilities(base_url=True)`, populating `context.n_input_tokens`, `context.n_output_tokens`, and `context.model_usage`.
- `config.py`: Dynamic `self.model_connection` & `VNPTAI_MODELS` whitelist (`v-flash`, `v-swift`, `v-pro`).
- `quota.py` (`GlobalQuotaLimiter`): Process-wide async coordinator for shared 20 RPM / 200K TPM (6:5:4 ratio) and minute-boundary 429 cooldown.
- `gateway.py` (`ResilientGatewayClient`): `AsyncOpenAI` client enforcing single `system` message, `extra_body` (`chat_template_kwargs`, `top_k`, `repetition_penalty`), V Pro `reasoning_effort` (`low`/`medium`/`xhigh`), `finish_reason == "length"` recovery, full HTTP 400/403/404/429/500/503 handling, and Harbor `INFRA_ERRORS` propagation.
- `router.py` (`ModelRouter`): Multi-model routing (128K `v-flash` for large contexts/compaction, `v-swift` for standard execution/vision, `v-pro` for complex planning & error escalation).
- `compaction.py` (`CompactionEngine`): 3-tier context compaction preserving `system`, original `instruction`, and atomic `assistant.tool_calls` ↔ `tool.tool_call_id` pairs.
- `loop.py` (`HookPipeline`, `AgentLoop`): Waterfall hooks, stuck detection, V Flash text-to-tool nudge (`tool_choice="required"`), 10-minute deadline management, and pre-finish output verification.
- `verifier.py` (`OutputVerifier`): Programmatic container-side validation of `/app/output/*.json|csv|xlsx` before completion.
- `trajectory.py` (`TrajectoryRecorder`, `SecretRedactor`): Atomic `self.logs_dir/trajectory.json` persistence with response `id`, API key scrubbing, and base64 image stripping (< 200 MB zip budget).
- `tools/`: Sandboxed `EnvironmentAdapter` (`environment.exec/upload_file/download_file`), `run_shell`, `read_file`/`write_file`/`str_replace_edit`/`search_files` (with read-only input-directory guard), `read_pdf`, `inspect_excel`/`read_docx`, batch `inspect_image`, and unified GUI tools (`desktop_screenshot`, `desktop_action` for both `gui.local:8000` and X11 `DISPLAY=:99` with Vietnamese clipboard paste).

## Usage with `track2`
Copy `dsh_harness/` into the Track 2 starter kit root (or ensure it is on `PYTHONPATH`), then run:

```bash
track2 doctor
track2 run -p tasks/examples/d1.tra-cuu-doanh-so.s0001 --agent-import-path dsh_harness.agent:VNPTDSHAgent
track2 batch run --batch-id b0001 --agent-import-path dsh_harness.agent:VNPTDSHAgent -n 2
track2 submit pack b0001
```

## Tests
```bash
PYTHONPATH=. pytest tests_dsh_harness -v
```
