import json
import os
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

DEFAULT_MODEL = "gemini-3.5-flash-lite"
SYSTEM_INSTRUCTION = """你是 LINE 會議紀錄助理。將使用者貼上的文字視為會議素材，
用繁體中文整理成「摘要」「已決事項」「行動項目」「待確認」四段。
行動項目每行寫「負責人｜事項｜期限」。缺少負責人或期限就寫「未指定」。
區分提案和決議，只使用原文提供的資訊，保留「週五前」等原始期限用語，
不要自行換算日期。沒有的項目寫「無」。使用純文字與短句，不使用 Markdown 表格。"""


class MeetingServiceError(Exception):
    """Meeting notes could not be generated."""


def summarize_meeting(notes):
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise MeetingServiceError("GEMINI_API_KEY missing")

    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL
    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{quote(model, safe='')}:generateContent"
    )
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "contents": [{"role": "user", "parts": [{"text": notes}]}],
        "generationConfig": {"maxOutputTokens": 1200},
    }
    request = Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
    )
    try:
        with urlopen(request, timeout=12) as response:
            result = json.load(response)
        candidate = result["candidates"][0]
        parts = candidate["content"]["parts"]
        summary = "".join(
            part.get("text", "") for part in parts if not part.get("thought")
        ).strip()
    except (URLError, TimeoutError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        status = getattr(error, "code", None)
        reason = f"HTTP {status}" if status else type(error).__name__
        raise MeetingServiceError(reason) from error

    if not summary:
        raise MeetingServiceError("empty model response")
    return f"AI 會議紀錄（Gemini）\n\n{summary[:2200]}"
