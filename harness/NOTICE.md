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

Các ý thiết kế khác, đều viết lại, không chép mã:

| Nguồn | Phần áp dụng |
|---|---|
| "Rethinking Verification in Agent Harnesses" (arXiv 2610.34577) | `Run.critic`: người soát độc lập, ngữ cảnh mới, chỉ thấy đề và kết quả |
| "VeriHarness" (arXiv 2610.00972) | người soát phải nêu mục, giá trị đang có, giá trị đúng, căn cứ |
| "Evidence-First Reflection" (arXiv 2608.24015), VLAA-GUI (arXiv 2604.21375) | báo vùng màn hình thay đổi sau thao tác; nhắc đổi cách khi hai lần liền không có tác dụng |
| "Meta-Harness" (arXiv 2603.28052) | `Run.prefetch`: thu thập môi trường trước vòng lặp |
| LangChain, "Improving Deep Agents with harness engineering" | nhắc khi ghi lại cùng một tệp nhiều lần, nhắc thời gian còn lại |
| Manus, "Context Engineering for AI Agents" | nhắc lại đích của bài mỗi 10 lượt, dùng tệp làm bộ nhớ |

Thư viện dùng khi chạy: `harbor`, `openai` (Apache-2.0). Trong container, khi cần: `pdfplumber` (MIT), `pypdfium2` (BSD-3-Clause/Apache-2.0), `openpyxl` (MIT), `pillow` (MIT-CMU).
