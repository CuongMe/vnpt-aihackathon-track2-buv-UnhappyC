# Nguồn tham khảo

Harness này viết mới bằng Python. Thiết kế dựa trên ý tưởng của DeepSeek Harness
(https://github.com/deepseek-ai/deepseek-harness, giấy phép MIT, © DeepSeek-AI), không chép mã nguồn:

| Gói của DeepSeek Harness | Phần tương ứng ở đây |
|---|---|
| `bundle/sdk-minimal` | `agent.py`: một vòng lặp, ít công cụ |
| `compaction/compaction-tool-result-pruner` | `context.trim_tools`: giữ đầu và đuôi |
| `compaction/compaction-basic` | `Run.compact`: tóm tắt lịch sử |
| `compaction/compaction-image-offload` | `context.drop_images` |
| `spill/*` | kết quả dài lưu ra `/tmp/.agent/full_*.txt` |
| `guard/repeat-tool-reminder` | nhắc ở lần gọi lặp thứ 3, 5, 8 |

Cách để model tự lọc dữ liệu bằng code và tự giữ sổ tay tham khảo bài "Agent Harness Design: 3 Patterns for Harnessing Claude's Intelligence" của Anthropic
(https://claude.com/resources/articles/harnessing-claudes-intelligence).

Thư viện dùng khi chạy: `harbor`, `openai` (Apache-2.0). Trong container, khi cần: `pdfplumber` (MIT), `pypdfium2` (BSD-3-Clause/Apache-2.0), `openpyxl` (MIT), `pillow` (MIT-CMU).
