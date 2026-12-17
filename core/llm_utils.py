from typing import Any


def extract_response_text(response: Any) -> str:
    """按顺序提取模型正文，跳过思考块和工具调用。"""
    texts = []
    for block in getattr(response, "content", None) or ():
        if getattr(block, "type", None) != "text":
            continue
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            texts.append(text)

    if not texts:
        reason = getattr(response, "stop_reason", None)
        raise ValueError(f"大模型未返回有效正文 (stop_reason={reason})")
    return "\n".join(texts).strip()
