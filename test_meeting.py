import base64
import hashlib
import hmac
import io
import json
import unittest
from unittest.mock import patch

with patch.dict("os.environ", {
    "LINE_CHANNEL_SECRET": "test-secret",
    "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
    "BOOKING_SIMULATION": "0",
}):
    from app import app, line_bot_api


def webhook(text, signature=None, user_id="Utest"):
    body = json.dumps({"events": [{
        "type": "message",
        "timestamp": 1760000000000,
        "source": {"type": "user", "userId": user_id},
        "replyToken": "test-reply",
        "message": {"type": "text", "id": "123", "text": text},
    }]}).encode()
    digest = hmac.digest(b"test-secret", body, hashlib.sha256)
    return app.test_client().post(
        "/webhook", data=body,
        headers={"X-Line-Signature": signature or base64.b64encode(digest).decode()},
        content_type="application/json",
    )


class MeetingWebhookTest(unittest.TestCase):
    @patch("app.line_bot_api.reply_message")
    @patch("meeting.urlopen")
    def test_signed_line_message_uses_model_output(self, request_model, reply):
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True):
            for note, summary in [
                ("阿明週五前交海報。場地待確認。", "阿明｜交海報｜週五前"),
                ("小慧先借投影機，期限沒定。", "小慧｜借投影機｜未指定"),
            ]:
                request_model.return_value = io.BytesIO(json.dumps({
                    "candidates": [{"content": {"parts": [{"text": summary}]}}],
                }).encode())
                response = webhook(f"整理會議：{note}")
                self.assertEqual(response.status_code, 200)
                outbound = request_model.call_args.args[0]
                self.assertTrue(outbound.full_url.endswith(":generateContent"))
                self.assertEqual(outbound.get_header("X-goog-api-key"), "test-key")
                self.assertEqual(json.loads(outbound.data)["contents"][0]["parts"][0]["text"], note)
                token, message = reply.call_args.args
                self.assertEqual(token, "test-reply")
                self.assertIn(summary, message.text)
                self.assertIn("Gemini", message.text)
            self.assertEqual(request_model.call_count, 2)

    @patch("app.line_bot_api.reply_message")
    def test_rejects_invalid_signature(self, reply):
        self.assertEqual(webhook("整理會議：阿明週五交海報", "invalid").status_code, 400)
        reply.assert_not_called()

    @patch("app.line_bot_api.reply_message")
    def test_empty_command_gives_usage(self, reply):
        self.assertEqual(webhook("整理會議").status_code, 200)
        self.assertIn("貼上", reply.call_args.args[1].text)

    @patch("app.line_bot_api.reply_message")
    def test_missing_key_returns_explicit_failure(self, reply):
        with patch.dict("os.environ", clear=True):
            self.assertEqual(webhook("整理會議：阿明週五交海報").status_code, 200)
        self.assertIn("暫時無法", reply.call_args.args[1].text)
        self.assertNotIn("AI 會議紀錄", reply.call_args.args[1].text)

    @patch.object(line_bot_api, "reply_message")
    def test_existing_identity_command(self, reply):
        self.assertEqual(webhook("你是誰").status_code, 200)
        self.assertIn("0126C033", reply.call_args.args[1].text)
