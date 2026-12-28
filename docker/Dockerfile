# BẢN NHÁP gói vòng 2: BTC chưa công bố định dạng, cần đối chiếu lại khi có hướng dẫn.
# Build ở gốc kit:  docker build -f docker/Dockerfile -t track2-harness .
# Không đưa key vào image: gateway, key và tên model được truyền lúc chạy (tài liệu LLM API, mục 4.3).
FROM python:3.12-slim
COPY --from=docker:28-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:28-cli /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
WORKDIR /kit
COPY pyproject.toml track2.json CHECKSUMS.json IMAGES.txt RELEASE ./
COPY track2 ./track2
RUN pip install --no-cache-dir .
COPY harness ./harness
ENTRYPOINT ["track2"]
