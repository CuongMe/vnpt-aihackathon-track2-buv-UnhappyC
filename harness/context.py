"""Quản lý ngữ cảnh: ước lượng token, bỏ ảnh cũ, cắt kết quả cũ, tóm tắt khi vẫn còn dài."""
import json

IMAGE_TOKENS = 1300


def size(messages):
    """Ước lượng token: tiếng Việt khoảng 2,8 ký tự một token; ảnh tính riêng."""
    n = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            for p in c:
                n += IMAGE_TOKENS if p["type"] == "image_url" else len(p["text"]) / 2.8
        else:
            n += len(c or "") / 2.8
        if m.get("tool_calls"):
            n += len(json.dumps(m["tool_calls"], ensure_ascii=False)) / 2.8
    return int(n)


def drop_images(messages, keep):
    seen = 0
    for m in reversed(messages):
        if isinstance(m.get("content"), list) and any(p["type"] == "image_url" for p in m["content"]):
            seen += 1
            if seen > keep:
                text = "\n".join(p["text"] for p in m["content"] if p["type"] == "text")
                m["content"] = text + "\n[ảnh cũ đã bỏ khỏi ngữ cảnh; gọi lại công cụ nếu cần xem]"


def trim_tools(messages, keep_last=6, limit=1500):
    """Giữ đầu và đuôi của kết quả công cụ cũ. Không xóa tin nhắn nên cặp tool_call/tool luôn khớp."""
    tools = [m for m in messages if m["role"] == "tool"]
    for m in tools[:-keep_last] if keep_last else tools:
        c = m["content"]
        if isinstance(c, str) and len(c) > limit:
            m["content"] = c[:limit * 2 // 3] + "\n...[đã rút gọn]...\n" + c[-(limit // 3):]


def split(messages, keep_groups=3):
    """Tách (đầu cố định, phần cũ, phần giữ). Chỉ cắt ngay trước tin nhắn assistant."""
    starts = [i for i, m in enumerate(messages) if m["role"] == "assistant" and i >= 2]
    if len(starts) <= keep_groups:
        return messages[:2], [], messages[2:]
    cut = starts[-keep_groups]
    return messages[:2], messages[2:cut], messages[cut:]


def plain(messages, limit=6000):
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c = "\n".join(p["text"] for p in c if p["type"] == "text")
        c = c or ""
        if len(c) > limit:
            c = c[:limit * 2 // 3] + "\n...\n" + c[-(limit // 3):]
        calls = "".join("\n-> %s %s" % (t["function"]["name"], t["function"]["arguments"][:1500]) for t in m.get("tool_calls") or [])
        out.append("[%s] %s%s" % (m["role"], c, calls))
    return "\n\n".join(out)
