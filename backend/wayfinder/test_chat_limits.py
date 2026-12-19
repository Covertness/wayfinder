import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .models import ChatJob


MODEL_CONFIG = {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test"}
BODY = {"messages": [{"role": "user", "content": "hello"}]}


@patch.dict("os.environ", MODEL_CONFIG)
@patch("wayfinder.tasks.process_chat_job.apply_async")
class ChatSubmissionLimitTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="limit-user")
        self.client.force_login(self.user)

    def submit(self):
        return self.client.post("/wayfinder/chat/", BODY, content_type="application/json")

    def test_outstanding_job_limit_and_per_user_isolation(self, enqueue):
        first = self.submit()
        self.assertEqual(first.status_code, 202)
        for job_status in ("queued", "running"):
            ChatJob.objects.filter(pk=first.json()["id"]).update(status=job_status)
            response = self.submit()
            self.assertEqual(response.status_code, 429)
            self.assertIn("in progress", response.json()["detail"])
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertNotIn("Retry-After", response.headers)
        self.assertEqual(ChatJob.objects.filter(user=self.user).count(), 1)
        self.assertEqual(enqueue.call_count, 1)

        other = User.objects.create_user(username="other-limit-user")
        self.client.force_login(other)
        self.assertEqual(self.submit().status_code, 202)
        self.assertEqual(enqueue.call_count, 2)

    def test_expired_outstanding_jobs_do_not_block(self, enqueue):
        job = ChatJob.objects.create(user=self.user, status="running")
        ChatJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(minutes=31))
        self.assertEqual(self.submit().status_code, 202)
        enqueue.assert_called_once()

    def test_rate_limit_counts_finished_jobs_and_expires(self, enqueue):
        for index in range(5):
            response = self.submit()
            self.assertEqual(response.status_code, 202)
            ChatJob.objects.filter(pk=response.json()["id"]).update(
                status="completed" if index % 2 == 0 else "failed"
            )
        response = self.submit()
        self.assertEqual(response.status_code, 429)
        self.assertIn("Too many", response.json()["detail"])
        self.assertTrue(1 <= int(response.headers["Retry-After"]) <= 60)
        self.assertEqual(enqueue.call_count, 5)
        oldest = ChatJob.objects.filter(user=self.user).order_by("created_at").first()
        ChatJob.objects.filter(pk=oldest.pk).update(created_at=timezone.now() - timedelta(seconds=61))
        self.assertEqual(self.submit().status_code, 202)
        self.assertEqual(enqueue.call_count, 6)

    def test_failed_enqueue_does_not_consume_capacity(self, enqueue):
        enqueue.side_effect = [OSError("broker unavailable"), None]
        self.assertEqual(self.submit().status_code, 503)
        self.assertEqual(self.submit().status_code, 202)
        self.assertEqual(ChatJob.objects.filter(user=self.user).count(), 1)


class ChatSubmissionConcurrencyTests(TransactionTestCase):
    @patch.dict("os.environ", MODEL_CONFIG)
    @patch("wayfinder.tasks.process_chat_job.apply_async")
    def test_concurrent_submissions_only_create_one_job(self, enqueue):
        if connection.vendor != "postgresql":
            self.skipTest("Row-level locking requires PostgreSQL")
        user = User.objects.create_user(username="concurrent-chat-user")
        barrier = threading.Barrier(8)

        def submit():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user=user)
                barrier.wait(timeout=10)
                return client.post("/wayfinder/chat/", BODY, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: submit(), range(8)))
        self.assertEqual(results.count(202), 1)
        self.assertEqual(results.count(429), 7)
        self.assertEqual(ChatJob.objects.filter(user=user).count(), 1)
        self.assertEqual(enqueue.call_count, 1)
