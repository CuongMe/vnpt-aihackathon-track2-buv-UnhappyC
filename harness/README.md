# Harness Track 2

**Repo này chỉ chứa harness, không có kit của BTC.** Đứng trong repo mà gọi `track2` sẽ báo `không thấy track2.json`; đặt cả repo vào trong kit sẽ báo `No module named 'harness'`. Cách chắc nhất, đứng ở đâu cũng được:

```bash
THU=1 bash harness/chay.sh <thư mục kit có track2.json>   # chép harness vào kit, cài nếu thiếu, kiểm máy và key, chạy 6 task ví dụ
bash harness/chay.sh <thư mục kit>                        # như trên rồi chạy đủ 100 task, soát, đóng gói (không tự nộp)
```

Không chạy được thì vào thư mục kit và khám: `python -m harness` (kèm `jobs/<tên>` để đọc lỗi của một lượt đã chạy). Lệnh này nói rõ hỏng ở đâu, cách sửa, và không in key.

Muốn tự gõ từng lệnh: chạy trong thư mục gốc của kit, sau khi cài kit (`pip install .`) và tạo `.env.team` theo tài liệu của BTC:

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

## Tối ưu lượt gọi, token, thời gian và độ chính xác

| Cách làm | Tắt để so |
|---|---|
| Đọc sẵn tệp, trang web đầu, màn hình đầu vào tin nhắn đầu tiên | `--ak prefetch=false` |
| Ghi kết quả và `finish` trong cùng một lượt; script lỗi thì `finish` bị bỏ qua | |
| `web` có `follow`: một lượt đi hết phân trang và mở mọi mục khớp regex | |
| Task màn hình: đọc nhiều trang trong một lượt (`each`), chờ màn hình đứng yên rồi chụp, báo vùng thay đổi sau mỗi thao tác, giữ `note` thay cho ảnh cũ | |
| Đo thang tọa độ của từng model bằng một ảnh mẫu, một lần mỗi model | `--ak calibrate=false` |
| Trước thao tác không hoàn tác được, V Pro soát bảng quyết định (`commit_plan`). Web: chặn bằng code; màn hình: yêu cầu trong lời nhắc | `--ak gate=false` (khi đó V Pro lập kế hoạch từ đầu) |
| Đọc sẵn theo thứ tự quy chế, chứng từ, dữ liệu; luôn nêu tên tệp chưa đọc; nhóm từ 8 tệp quét cùng mẫu tên chỉ chép 2 tệp mẫu | |
| Trang quét trùng hệt chỉ chép một lần; cắt lề trắng và nền ảnh trước khi gửi | |
| Người soát độc lập: V Pro, ngữ cảnh mới, chỉ đọc, tối đa 4 lượt; phát hiện không có căn cứ thì bỏ | `--ak review=self` (tự soát) hoặc `review=false` |

## Kiểm bằng code trước khi kết thúc

- `commit_plan` phải nêu mã của mọi mục trong phạm vi; bảng thiếu mã nào thì bị trả lại. Khi `finish`, mã nào không thấy trong thao tác đã gửi hay tệp kết quả thì harness nhắc mở lại.
- Trang quét có chỗ mờ, hoặc số tiền bằng chữ lệch bằng số: V Flash đọc lại riêng trang đó bằng ảnh phóng to (`--ak second=` để tắt).
- Đếm mực đỏ để đối chiếu con dấu.
- Khóa, kiểu dữ liệu, giá trị cho phép của tệp JSON và dòng tiêu đề CSV, so với mẫu ngay trong đề bài.
- Sổ tính sửa từ bản gốc: kê từng ô khác, báo mất sheet và công thức bị thay.
- Số tiền bằng chữ trên trang quét: đổi ra số rồi so với các số trên trang (`box.so_chu`).
- Thao tác web: không gửi trùng, kể cả khi chỉ đổi câu chữ; mất kết nối giữa chừng thì báo không rõ kết quả thay vì tự gửi lại; ghi bằng `curl` hay `requests` bị từ chối.

## Soát chất lượng kết quả

```bash
python -m harness.quality jobs/b0001     # không gọi model; chạy được cả trên job cũ
```

In task nào chắc chắn sai (thiếu tệp, lệch mẫu, lỗi), task nào đáng nghi, và ghi nội dung mọi kết quả vào `chat_luong_<batch>.md` ở thư mục đang đứng (không đụng vào thư mục job, vì thể lệ cấm sửa). Task public không có đáp án nên công cụ này không nói được task nào đúng; chỉ 6 task ví dụ có điểm.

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
| `quality.py`, `__main__.py`, `chay.sh` | Soát kết quả của batch đã chạy; khám vì sao không chạy; chạy trọn quy trình |
| `../tests_harness/gui_sim.py` | App mô phỏng cho task màn hình, dữ liệu lấy từ seed của kit |
| `../docker/` | Bản nháp Docker image cho vòng 2, chưa build thử |
| `context.py`, `trajectory.py`, `prompts.py`, `config.py` | Rút gọn lịch sử, nhật ký, câu lệnh cho model, thông số |

## Đối chiếu tài liệu LLM API v1.2

| Mục | Yêu cầu | Chỗ xử lý |
|---|---|---|
| 2, 4.3 | Chỉ qua gateway BTC, chỉ 3 model được cấp; key, địa chỉ, tên model không ghi cứng | `VAgent.run` đọc `model_connection` và `VNPTAI_MODELS` |
| 3.1 | Rút gọn lịch sử trước khi chạm 64K | `Run.compact`, ngưỡng 28K |
| 3.2 | Một tin nhắn system ở đầu; `extra_body` cho tham số ngoài chuẩn; ghi `id` | `Run.__init__`, `LLM.params`, `Trajectory.model` |
| 3.3 | `enable_thinking` cho Flash/Swift, `reasoning_effort` cho Pro, `max_tokens` từ 8192; `length` thì tắt suy luận | `LLM.params`, `Run.loop` |
| 3.4 | Ảnh base64 đúng định dạng trong tin nhắn user/tool, giảm kích thước, cắt vùng | `box.view`, `Run.transcribe` |
| 3.5 | Kiểm tra `arguments`; mỗi `tool_call_id` một tin nhắn tool; `required` khi model trả lệnh dạng chữ | `Run.parse`, `Run.loop` |
| 4.1 | V Pro lập kế hoạch, V Flash viết lệnh | `Run.commit` (V Pro soát bảng quyết định), `Run.plan` khi `gate=false`; V Flash viết lại script python vừa lỗi (`Run.loop`) |
| 3.6 | Streaming | Không dùng: README của kit yêu cầu `"stream": false` |
| 3.7 | Mã lỗi 400, 403, 429, 500, 503 | `LLM.chat` |
| 3.8 | 20 yêu cầu và 200.000 token mỗi phút, chung mọi task; chia 6:5:4 theo model | `Gate`; hết phần của một model thì chuyển lượt gọi sang model còn phần |
| 4.1 | `AsyncOpenAI` | `LLM.__init__` |
| 4.2 | Timeout mỗi request, tính cả thời gian thử lại, không để harness dừng vì lỗi | `LLM.chat` (`max_retries=0`, tự thử lại theo thời gian còn lại), `VAgent.run` |
| 4.3 | Không để lộ key trong log | `Trajectory.save` và `gateway_error` che key |
| 4.4 | Thông tin để báo lỗi cho BTC | `gateway_errors.jsonl` |
