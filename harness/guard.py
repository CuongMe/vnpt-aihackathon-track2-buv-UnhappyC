#!/usr/bin/env python3
"""Chặn lệnh ghi lên ứng dụng web đúng lúc nó sắp được gửi, chỉ có tác dụng trong run_code của đề web.

Harness chép tệp này vào container đề dưới hai tên: sitecustomize.py canh mọi tiến trình Python, curl đứng trước curl thật.
"""
import http.client, os, re, sys

READ_ONLY = {"GET", "HEAD", "OPTIONS"}
HOW = "chưa gửi gì. Muốn ghi lên web thì lưu danh sách yêu cầu vào /tmp/work/ten.json rồi gọi công cụ post_requests"
FLAGS = r"(?:^|\0)-[fgiIjkLNOpqRsSv0-9]*"  # các cờ ngắn không kèm giá trị được viết dính trước cờ cần tìm
_send = http.client.HTTPConnection.putrequest


def putrequest(self, method, url, *args, **kwargs):
    if method.upper() not in READ_ONLY: raise RuntimeError(f"harness chặn {method} http://{self.host}:{self.port}{url}: {HOW}")
    return _send(self, method, url, *args, **kwargs)


def curl_writes(args: list[str]) -> bool:
    """Lệnh curl có dùng phương thức ghi hoặc gửi kèm dữ liệu không. `-G -d` chỉ là tham số tìm kiếm nên được qua."""
    line = "\0".join(args)
    methods = re.findall(rf"{FLAGS}X\0?(\w+)", line) + re.findall(r"(?:^|\0)--request[\0=](\w+)", line)
    body = re.search(rf"{FLAGS}[dFT]|(?:^|\0)--(?:data|form|json|upload-file)", line) and not re.search(rf"{FLAGS}G|(?:^|\0)--get(?:\0|$)", line)
    return bool(body) or any(m.upper() not in READ_ONLY for m in methods)


if __name__ == "sitecustomize": http.client.HTTPConnection.putrequest = putrequest
if __name__ == "__main__":
    if curl_writes(sys.argv[1:]): sys.exit(f"harness chặn lệnh ghi bằng curl: {HOW}")
    os.environ["PATH"] = os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if p != os.path.dirname(os.path.abspath(__file__)))
    os.execvp("curl", ["curl", *sys.argv[1:]])
