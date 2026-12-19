import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase
from redis.exceptions import ConnectionError

from .geocoding_rate_limit import RateLimitError, acquire_tencent_request_slot, rate_limit_redis


class RateLimiterTests(SimpleTestCase):
    @patch("wayfinder.geocoding_rate_limit.rate_limit_redis")
    def test_redis_failure_prevents_request(self, get_redis):
        get_redis.return_value.eval.side_effect = ConnectionError("unavailable")
        with self.assertRaisesRegex(RateLimitError, "unavailable"):
            acquire_tencent_request_slot()

    @patch("wayfinder.geocoding_rate_limit.time.sleep")
    @patch("wayfinder.geocoding_rate_limit.rate_limit_redis")
    def test_waits_and_retries_until_slot_is_available(self, get_redis, sleep):
        get_redis.return_value.eval.side_effect = [210, 0]
        acquire_tencent_request_slot()
        sleep.assert_called_once_with(0.21)
        self.assertEqual(get_redis.return_value.eval.call_count, 2)

    @patch("wayfinder.geocoding_rate_limit.rate_limit_redis")
    def test_wait_timeout_is_explicit(self, get_redis):
        get_redis.return_value.eval.return_value = 11000
        with self.assertRaisesRegex(RateLimitError, "timed out"):
            acquire_tencent_request_slot()


@skipUnless(os.getenv("CHAT_ASYNC_INTEGRATION_TEST") == "1", "Requires isolated Redis")
class RedisRateLimiterIntegrationTests(SimpleTestCase):
    def test_concurrent_workers_respect_rolling_five_per_second(self):
        from .chat import tencent_geocoding_request
        client = rate_limit_redis()
        from .geocoding_rate_limit import RATE_LIMIT_KEY
        client.delete(RATE_LIMIT_KEY)
        self.addCleanup(client.delete, RATE_LIMIT_KEY)
        barrier = threading.Barrier(10)
        timestamps = []
        lock = threading.Lock()

        class FakeOpener:
            def open(self, request, timeout):
                with lock:
                    timestamps.append(time.monotonic())
                return BytesIO(b'{"status":0}')

        def acquire():
            barrier.wait(timeout=5)
            tencent_geocoding_request("/ws/geocoder/v1/", {"location": "1,2"}, "key", "secret")

        with patch("wayfinder.chat.build_opener", return_value=FakeOpener()):
            with ThreadPoolExecutor(max_workers=10) as pool:
                list(pool.map(lambda _: acquire(), range(10)))
        timestamps.sort()
        self.assertEqual(len(timestamps), 10)
        for index in range(len(timestamps) - 5):
            self.assertGreaterEqual(timestamps[index + 5] - timestamps[index], 1.0)
