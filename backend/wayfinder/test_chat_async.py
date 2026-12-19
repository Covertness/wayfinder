import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import skipUnless
from unittest.mock import patch

from celery.contrib.testing.worker import start_worker
from django.contrib.auth.models import User
from django.test import TransactionTestCase

from core.celery import app


class ModelHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers["Content-Length"])
        self.rfile.read(length)
        time.sleep(31)
        content = json.dumps({"type": "answer", "answer": "Background answer"})
        response = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, format, *args):
        pass


@skipUnless(os.getenv("CHAT_ASYNC_INTEGRATION_TEST") == "1", "Requires an isolated Redis broker")
class ChatAsyncIntegrationTests(TransactionTestCase):
    def test_submit_process_and_poll_with_real_worker(self):
        user = User.objects.create_user(username="async-user", password="test-password")
        self.client.force_login(user)
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {
                "CHAT_LLM_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "CHAT_LLM_MODEL": "test",
                "CHAT_LLM_LOG_PAYLOADS": "false",
            }):
                with start_worker(app, queues=["chat"], perform_ping_check=False, pool="solo"):
                    started = time.monotonic()
                    response = self.client.post(
                        "/wayfinder/chat/",
                        {"messages": [{"role": "user", "content": "hello"}]},
                        content_type="application/json",
                    )
                    self.assertEqual(response.status_code, 202)
                    self.assertLess(time.monotonic() - started, 5)
                    job_id = response.json()["id"]
                    deadline = time.monotonic() + 50
                    seen_running = False
                    while time.monotonic() < deadline:
                        result = self.client.get(f"/wayfinder/chat/{job_id}/").json()
                        if result["status"] == "running":
                            seen_running = True
                        if result["status"] in ("completed", "failed", "expired"):
                            break
                        time.sleep(0.25)
                    self.assertEqual(result["status"], "completed", result)
                    self.assertTrue(seen_running)
                    self.assertGreaterEqual(time.monotonic() - started, 30)
                    self.assertEqual(result["result"]["answer"], "Background answer")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
