# Harness của đội UnhappyC, VNPT AI Hackathon 2026, Track 2

Đây là harness của đội UnhappyC cho Track 2, "The Builder". Harness điều khiển ba mô hình VNPT AI (V Flash, V Swift và V Pro) làm việc văn phòng trên tệp, ứng dụng web và màn hình ảo. Phiên bản hiện tại là 2.2.7, cũng là bản đội đã nộp cho vòng 2. Bản này đạt 86,3 điểm ở vòng 1.

Kho mã này chứa harness, bộ kiểm thử và dữ liệu đánh giá của đội. Để chạy được, bạn cần thêm bộ kit của ban tổ chức (trong đó có đề ví dụ và đề public) và API key của đội.

Nếu mới dùng lần đầu, hãy bắt đầu từ phần "Chạy thử lần đầu". Nếu đã chạy được harness, phần "Cách làm từng việc" hướng dẫn các việc thường gặp, phần "Tra cứu" liệt kê tùy chọn và tệp, còn phần "Giải thích" nói về cách harness hoạt động và những chỗ còn hạn chế.

## Chạy thử lần đầu

Trong phần này, bạn sẽ cài harness vào kit và giải một đề ví dụ dễ. Bạn cần Linux hoặc WSL, Docker đang chạy, và một bộ kit đã qua được lệnh `track2 doctor` với tệp `.env.team` nằm ở thư mục gốc.

Trước hết, tải harness về và cài Tesseract kèm dữ liệu tiếng Việt. Harness dùng Tesseract để đọc chữ trong ảnh.

```bash
git clone https://github.com/CuongMe/vnpt-aihackathon-track2-buv-UnhappyC.git ~/harness-unhappyc
sudo apt install -y tesseract-ocr tesseract-ocr-vie
```

Tiếp theo, vào thư mục gốc của kit, kích hoạt môi trường đã cài kit rồi chép các tệp vào. Nếu kit đã có sẵn thư mục tên `harness`, `tests` hoặc `evals`, hãy đổi tên chúng trước để hai phiên bản không lẫn vào nhau.

```bash
cd path/to/kit
source .venv/bin/activate
pip install openpyxl pdfplumber
cp -r ~/harness-unhappyc/{harness,tests,evals,evaluate.py} .
```

Giờ thì chạy đề.

```bash
track2 run -p tasks/examples -i d2.tra-nhieu-ma.s0004 --agent-import-path harness.agent:HarnessAgent --ak round=1 -n 1 --job-name first-run
```

Chạy xong, xem điểm bằng lệnh sau.

```bash
grep -o '"reward": *[0-9.]*' jobs/first-run/*__*/result.json
```

Điểm 1.0 nghĩa là đề đã được giải đúng và phần cài đặt của bạn hoạt động tốt.

## Cách làm từng việc

Mọi lệnh đều chạy từ thư mục gốc của kit. Mỗi lần chạy, hãy đặt một `--job-name` mới.

### Chạy tất cả đề ví dụ

Bỏ `-i` để chạy cả sáu đề ví dụ. Đây là những đề duy nhất có bộ chấm trên máy.

```bash
track2 run -p tasks/examples --agent-import-path harness.agent:HarnessAgent --ak round=1 -n 1 --job-name examples
```

### Chạy một đề public

Đề public không kèm bộ chấm. Thay tên đề bằng tên bất kỳ thư mục nào trong `tasks/public`.

```bash
track2 run -p tasks/public -i d2.max-theo-nhom.s0101 --agent-import-path harness.agent:HarnessAgent --ak round=1 -n 1 --job-name public-one
```

### Chấm một lần chạy

`evaluate.py` in mỗi đề một dòng, gồm kết quả, số token, thời gian và số bước. Lệnh này chỉ đọc thư mục job, không gọi mô hình nào.

```bash
python evaluate.py jobs/public-one
```

Với đề ví dụ, lệnh dùng bộ chấm của kit. Với 33 đề public, lệnh dùng đáp án do đội tự làm tay. Các đề public còn lại thì bạn phải tự đọc kết quả và đánh giá.

### Kiểm tra khi sửa mã mà không tốn token

Bộ kiểm gồm kiểm lỗi viết mã, kiểm kiểu dữ liệu, kiểm thử từng phần và quét xem có lộ key không. Tất cả chạy với gateway giả nên không gọi mô hình thật.

```bash
pip install ruff pyright
bash tests/check.sh
```

Thêm `full` để chạy harness trong container thật của đề. Cách này cần Docker và vẫn không tốn token.

```bash
bash tests/check.sh full
```

Qua được bộ kiểm nghĩa là mã chạy đúng, chưa nói lên mô hình giải đề tốt đến đâu. Vì vậy, sau đó hãy chạy thật trên vài đề.

### Thử dùng V Pro làm mô hình chính

Thêm `--ak main=pro` vào bất kỳ lệnh `track2 run` nào ở trên.

### Tìm nguyên nhân khi một đề bị sai

Mở thư mục của đề trong `jobs/<job-name>/`. So các tệp trong `artifacts/app/output/` với yêu cầu của đề, rồi đọc `agent/trajectory.json` để tìm bước mà mô hình bắt đầu làm sai. Với đề màn hình, `agent/screens/` cho biết mô hình đã nhìn thấy gì. Khi báo lỗi cho đội, hãy gửi kèm tên đề, phiên bản harness và tệp trajectory.

### Cập nhật lên phiên bản mới

Các lệnh dưới đây xóa bản đang có trong kit, nên hãy lưu lại những chỗ bạn đã sửa trước khi chạy.

```bash
git -C ~/harness-unhappyc pull
rm -rf harness tests evals
cp -r ~/harness-unhappyc/{harness,tests,evals,evaluate.py} .
```

## Tra cứu

### Tùy chọn

| Tùy chọn | Tác dụng |
|---|---|
| `--ak round=1` | Áp dụng hạn mức của vòng 1. Nếu không có, harness coi như đang dùng hạn mức cao hơn của vòng 2. |
| `--ak main=pro` | Dùng V Pro làm mô hình chính. Mặc định là `swift`. |
| `-n 1` | Chạy từng đề một. Mặc định của kit là 2. |
| `-k 3` | Chạy mỗi đề ba lần để kiểm tra độ ổn định. |

### Kết quả của một lần chạy

Mỗi lượt làm bài được lưu ở `jobs/<job-name>/<task>__<id>/`.

| Đường dẫn | Nội dung |
|---|---|
| `result.json` | Thời gian, lỗi, và điểm của đề ví dụ |
| `agent/trajectory.json` | Mọi bước của mô hình và kết quả của công cụ |
| `agent/screens/` | Ảnh chụp màn hình, chỉ có ở đề màn hình |
| `artifacts/app/output/` | Các tệp harness làm ra |

### Các tệp của harness

Điểm vào là `harness.agent:HarnessAgent`. Mọi tệp dưới đây nằm trong `harness/`.

| Tệp | Nhiệm vụ |
|---|---|
| `agent.py` | Vòng lặp chính, giới hạn thời gian, rút gọn lịch sử |
| `model.py` | Gọi mô hình, hạn mức, lỗi gateway, trajectory |
| `tools.py` | Các công cụ mô hình được gọi |
| `documents.py` | Đọc PDF, bản scan, docx và xlsx, đánh số chữ trên ảnh chụp màn hình |
| `checks.py` | Kiểm tra kết quả trước khi kết thúc đề |
| `helpers.py` | Các hàm hỗ trợ dùng được bên trong container của đề |
| `guard.py` | Chặn lệnh ghi lên web gửi thẳng từ mã của mô hình |
| `prompts.py` | Nội dung gửi cho các mô hình |
| `config.py` | Phiên bản, vai trò của từng mô hình, hạn mức và các ngưỡng |

### Các tệp kiểm thử và đánh giá

| Đường dẫn | Nội dung |
|---|---|
| `tests/check.sh` | Chạy toàn bộ phần kiểm không tốn token |
| `tests/test_units.py` | Kiểm thử từng phần, không cần Docker |
| `tests/test_e2e.py` | Chạy cả harness trong container thật của đề, với gateway giả |
| `tests/test_harbor.py` | Như trên nhưng chạy qua Harbor, theo đúng thiết lập của kit |
| `tests/fake_gateway.py`, `tests/docker_env.py` | Mã hỗ trợ cho các bài kiểm thử ở trên |
| `evaluate.py` | Chấm một hoặc nhiều thư mục job |
| `evals/answers/` | Đáp án làm tay cho 33 đề public |
| `evals/sets.json` | Các nhóm đề đã đặt tên. Nhóm `K` gồm bảy đề mà bản 2.2.1 làm sai. Nhóm `R` gồm mười bốn đề chọn từ lần chạy bản 2.2.3, phần lớn là đề chưa xong hoặc sai |
| `evals/probe_rules.py` | Chỉ thử phần ghi chú V Pro viết trước khi làm đề. **Lệnh này gọi mô hình thật và tốn token** |

## Giải thích

### Harness hoạt động như thế nào

Trước khi mô hình chính đi bước đầu tiên, harness đọc đề bằng mã thông thường. Nó xác định đề cần những tệp kết quả nào và theo khuôn dạng gì, đọc các tài liệu đi kèm, và lập bản đồ ứng dụng web nếu có. Sau đó V Pro viết một ghi chú ngắn về những quy định dễ bỏ sót.

Từ đó, V Swift làm phần lớn công việc, gọi công cụ để chạy mã, đọc tài liệu, gửi biểu mẫu web hoặc thao tác trên màn hình. V Flash đọc các bản scan dài. Khi hạn mức của V Swift buộc phải chờ lâu, V Pro làm thay lượt đó, và ngược lại.

Dữ liệu đã ghi lên web thì không hoàn tác được, nên mô hình không được gửi thẳng từ mã của nó. Mô hình phải dùng một công cụ riêng, công cụ này luôn cho xem trước rồi mới gửi. Khi mô hình báo đã xong, mã sẽ đối chiếu kết quả với các yêu cầu đã xác định lúc đầu và trả lại nếu còn thiếu.

### Vì sao nên chạy từng đề một

Ở vòng 1, mọi đề dùng chung một hạn mức theo API key, và mỗi đề chỉ có 600 giây. Các đề chạy song song sẽ mất nhiều thời gian để chờ nhau. Hai người dùng chung một key cùng lúc cũng gặp tình trạng này, nên hãy hỏi cả đội trước khi chạy.

### Hạn chế đã biết của bản 2.2.7

Hạn chế lớn nhất là thời gian. Trong lần chạy đủ 100 đề public gần nhất, 94 đề làm xong, sáu đề còn lại hết giờ. Khi gateway chậm, các đề màn hình dài bị ảnh hưởng nhiều nhất, vì mỗi lần bấm chuột đều cần thêm một lượt gọi mô hình.

Khi một mô hình lỗi, harness thử lại rồi chuyển sang mô hình khác. Nhưng nếu cả ba cùng lỗi một lúc, harness dừng sau khoảng 20 giây chứ không chờ gateway hoạt động lại.

Ở đề màn hình, harness đánh số lên chữ, nút bấm và ô nhập để mô hình bấm theo số. Nếu con trỏ chuột che mất viền của một nút hoặc ô, mục đó có thể không có trong danh sách cho đến khi con trỏ rời đi.

### Những chỗ kiểm thử và đáp án còn thiếu

Đáp án làm tay là của đội, không phải của ban tổ chức, nên chỉ để tham khảo. Trong lần chạy đủ gần nhất, bản 2.2.7 khớp 29 trên 33 đáp án.

Kiểm thử từng phần và kiểm thử trong container ở `test_e2e.py` đều đạt trên bản 2.2.7. Kiểm thử qua Harbor ở `test_harbor.py` được chạy lần cuối trên một bản cũ hơn.

## Giữ an toàn cho dự án

Kho mã này chỉ chứa harness của đội, bộ kiểm thử và dữ liệu đánh giá của đội. Ở đây không có bộ kit, tệp đề hay bộ chấm của ban tổ chức, cũng không có báo cáo kỹ thuật, Dockerfile hay image của đội. Muốn chạy bất cứ thứ gì, bạn cần bộ kit từ ban tổ chức.

Mã của harness không chứa đáp án có sẵn và không có kịch bản viết riêng cho đề nào. Khi chạy, harness chỉ gọi ba mô hình ban tổ chức cung cấp, qua gateway của ban tổ chức, và chỉ nhận địa chỉ gateway cùng API key vào lúc chạy. Kho mã này không lưu API key nào.

Có một thư mục cần lưu ý. `evals/answers/` chứa đáp án đội tự làm tay cho 33 đề public, trong đó có lặp lại một ít dữ liệu mẫu của các đề này. Chỉ `evaluate.py` và bộ kiểm thử đọc thư mục này. Harness không bao giờ đọc, và các đáp án này không nằm trong bài nộp của đội.

Không bao giờ commit `.env.team` hay API key, và hãy kiểm tra log cùng ảnh chụp màn hình trước khi chia sẻ. Không sửa thư mục job của lô bài bạn định nộp, vì thể lệ cuộc thi cấm việc này. Hãy giữ kho mã ở chế độ riêng tư trong suốt thời gian cuộc thi diễn ra.
