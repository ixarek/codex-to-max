import hashlib
import os
import runpy
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError


SOURCE = Path(__file__).resolve().parents[1] / "bridge.py"


def message(user, mid, content, chat_type="dialog"):
    return {"update_type": "message_created", "message": {
        "sender": {"user_id": user}, "recipient": {"chat_type": chat_type},
        "body": {"mid": mid, "text": content},
    }}


class GatewayTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        state = Path(scratch.name)
        (state / "max-token").write_text("mock-token", encoding="utf-8")
        (state / "webhook-secret").write_text("mock-webhook-secret", encoding="utf-8")
        (state / "pair-sha256").write_text(hashlib.sha256(b"test-pair").hexdigest(), encoding="utf-8")
        original_context = ssl.create_default_context
        def context_without_production_certificate(*args, **kwargs):
            return original_context()
        with patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": scratch.name}), \
             patch("ssl.create_default_context", side_effect=context_without_production_certificate), \
             patch.object(ssl.SSLContext, "load_verify_locations"):
            self.module = runpy.run_path(str(SOURCE))
        self.scope = self.module["enqueue"].__globals__
        self.scope["STATE"] = state
        self.module["initialize"]()

    def test_pairing_and_deduplication(self):
        ingest = self.module["enqueue"]
        for update in (message(1, "group", "/pair test-pair", "chat"), message(1, "wrong", "/pair wrong"),
                       message(5, "owner", "/pair test-pair"), message(1, "denied", "Test"),
                       message(5, "question", "Test"), message(5, "question", "Test")):
            ingest(update)
        with self.module["database"]() as db:
            self.assertEqual(db.execute("SELECT user_id FROM owner").fetchone()[0], 5)
            self.assertEqual([tuple(row) for row in db.execute("SELECT kind, prompt FROM jobs ORDER BY rowid")],
                             [("paired", ""), ("chat", "Test")])

    def test_poll_marks_only_saved_events(self):
        calls = []
        def max_api(path, parameters=None, timeout=None):
            if path == "/subscriptions":
                return {"subscriptions": []}
            calls.append(dict(parameters))
            if len(calls) == 1:
                return {"marker": 42, "updates": [message(5, "owner", "/pair test-pair")]}
            raise HTTPError("https://example.invalid", 409, "closed", {}, None)
        self.scope["api_get"] = max_api
        with self.assertRaises(SystemExit):
            self.module["polling"]()
        self.assertNotIn("marker", calls[0])
        self.assertEqual(calls[1]["marker"], "42")
        with self.module["database"]() as db:
            self.assertEqual(db.execute("SELECT kind FROM jobs").fetchone()[0], "paired")

    def test_webhook_and_polling_are_exclusive(self):
        def max_api(path):
            return {"subscriptions": [{"url": "https://example.invalid/webhook"}]}
        self.scope["api_get"] = max_api
        with self.assertRaisesRegex(SystemExit, "already has a webhook"):
            self.module["polling"]()


if __name__ == "__main__":
    unittest.main()
