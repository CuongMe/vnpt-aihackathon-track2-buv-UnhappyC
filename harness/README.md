# Harness Track 2

Chạy trong thư mục gốc của kit, sau khi cài kit (`pip install .`) và tạo `.env.team` theo tài liệu của BTC:

```bash
track2 doctor
python -m harness.check_models   # kiểm cả ba model, 6 request
track2 run -p tasks/examples/d4.tong-tien-hoa-don.s0008 --agent-import-path harness.agent:VAgent   # một task có điểm
track2 run -p tasks/examples --agent-import-path harness.agent:VAgent                              # cả 6 task ví dụ
track2 batch run --batch-id b0001 --agent-import-path harness.agent:VAgent -n 2                    # đủ 100 task
track2 submit pack b0001
```

Kit chỉ hỗ trợ Linux x86_64 hoặc Windows (WSL); macOS không nằm trong danh sách.
Bắt đầu với `-n 2`: hạn mức 200.000 token/phút chia cho mọi task đang chạy, chạy nhiều hơn thì mỗi task còn ít lượt gọi.

Thử cấu hình khác mà không sửa code: `--ak main=v-pro`, `--ak thinking=false`, `--ak effort=low`, `--ak review=false`. Danh sách đầy đủ ở `config.py`.

Test (không cần Docker hay key, nhưng ghi đè thư mục `/app` nên chỉ chạy trong máy ảo hoặc container): `pip install pytest && pytest tests_harness`

## Đo ba tiêu chí vòng 2

```bash
for i in 1 2 3; do track2 run -p tasks/examples --agent-import-path harness.agent:VAgent --job-name lan$i; done
python -m harness.summary jobs/lan1 jobs/lan2 jobs/lan3   # điểm, số task đúng cả ba lượt, token theo model
```

Bỏ bước lập kế hoạch để so: `--ak plan=false`. Khi cần báo lỗi cho BTC, gửi dòng tương ứng trong `agent/gateway_errors.jsonl` của lượt chạy (thời điểm, model, mã HTTP, nội dung lỗi, id).

Test với container thật của BTC mà không cần key: `bash tests_harness/offline.sh`.

## Tệp

| Tệp | Việc |
|---|---|
| `agent.py` | Lớp `VAgent`, vòng lặp, kiểm tra tham số, chống lặp, soát trước khi kết thúc |
| `llm.py` | Gateway, hạn mức chung, thử lại, đổi model |
| `box.py` | Công cụ chạy trong container: đọc tài liệu, ảnh, web, màn hình, kiểm tra kết quả |
| `check_models.py`, `summary.py` | Kiểm ba model bằng key thật; tổng hợp điểm, độ ổn định, token |
| `../docker/` | Bản nháp Docker image cho vòng 2, chưa build thử |
| `context.py`, `trajectory.py`, `prompts.py`, `config.py` | Rút gọn lịch sử, nhật ký, câu lệnh cho model, thông số |

## Đối chiếu tài liệu LLM API v1.2

| Mục | Yêu cầu | Chỗ xử lý |
|---|---|---|
| 2, 4.3 | Chỉ qua gateway BTC, chỉ 3 model được cấp; key, địa chỉ, tên model không ghi cứng | `VAgent.run` đọc `model_connection` và `VNPTAI_MODELS` |
| 3.1 | Rút gọn lịch sử trước khi chạm 64K | `Run.compact`, ngưỡng 40K |
| 3.2 | Một tin nhắn system ở đầu; `extra_body` cho tham số ngoài chuẩn; ghi `id` | `Run.__init__`, `LLM.params`, `Trajectory.model` |
| 3.3 | `enable_thinking` cho Flash/Swift, `reasoning_effort` cho Pro, `max_tokens` từ 8192; `length` thì tắt suy luận | `LLM.params`, `Run.loop` |
| 3.4 | Ảnh base64 đúng định dạng trong tin nhắn user/tool, giảm kích thước, cắt vùng | `box.view`, `Run.transcribe` |
| 3.5 | Kiểm tra `arguments`; mỗi `tool_call_id` một tin nhắn tool; `required` khi model trả lệnh dạng chữ | `Run.parse`, `Run.loop` |
| 4.1 | V Pro lập kế hoạch, V Flash viết lệnh | `Run.plan`; V Flash viết lại script python vừa lỗi (`Run.loop`) |
| 3.6 | Streaming | Không dùng: README của kit yêu cầu `"stream": false` |
| 3.7 | Mã lỗi 400, 403, 429, 500, 503 | `LLM.chat` |
| 3.8 | 20 yêu cầu và 200.000 token mỗi phút, chung mọi task | `Gate` |
| 4.1 | `AsyncOpenAI` | `LLM.__init__` |
| 4.2 | Timeout mỗi request, tính cả thời gian thử lại, không để harness dừng vì lỗi | `LLM.chat` (`max_retries=0`, tự thử lại theo thời gian còn lại), `VAgent.run` |
| 4.3 | Không để lộ key trong log | `Trajectory.save` và `gateway_error` che key |
| 4.4 | Thông tin để báo lỗi cho BTC | `gateway_errors.jsonl` |
