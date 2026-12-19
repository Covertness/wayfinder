import json
import re
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.test import Client, SimpleTestCase, TestCase
from django.utils import timezone as django_timezone

from .chat import GeocodingError, ModelError, QueryError, call_model, execute_query, reverse_geocode, system_prompt
from .models import ChatJob, Location, Visit
from .tasks import cleanup_chat_jobs, process_chat_job


class ModelServiceTests(SimpleTestCase):
    def test_system_prompt_requires_exactly_one_json_object(self):
        prompt = system_prompt("UTC")
        self.assertIn("The entire response must be exactly one valid JSON object.", prompt)
        self.assertIn("Never output multiple JSON objects, whether concatenated or separated", prompt)
        self.assertIn("combine them into one answer string", prompt)

    @patch("wayfinder.chat.build_opener")
    def test_openai_compatible_request_and_response(self, build_opener):
        response = BytesIO(b'{"choices":[{"message":{"content":"{\\"type\\":\\"answer\\",\\"answer\\":\\"ok\\"}"}}]}')
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        build_opener.return_value = opener
        result = call_model([{"role": "user", "content": "hello"}], "https://example.test/v1/", "model", "secret")
        self.assertEqual(result["answer"], "ok")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        payload = json.loads(request.data)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["messages"], [{"role": "user", "content": "hello"}])
        self.assertEqual(payload["model"], "model")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 120)

    @patch.dict("os.environ", {"CHAT_LLM_LOG_PAYLOADS": "true"})
    @patch("wayfinder.chat.build_opener")
    def test_request_and_response_are_logged_with_matching_id_and_redaction(self, build_opener):
        body = json.dumps({
            "choices": [{"message": {"content": '{"type":"answer","answer":"secret"}'}}]
        }).encode()
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(body)
        with self.assertLogs("wayfinder.chat", level="INFO") as logs:
            result = call_model([{"role": "user", "content": "question secret"}],
                                "https://example.test/v1", "model", "secret")
        self.assertEqual(result["answer"], "secret")
        self.assertEqual(len(logs.output), 2)
        self.assertIn("question", logs.output[0])
        self.assertIn("response", logs.output[1])
        self.assertIn("elapsed_ms=", logs.output[1])
        self.assertTrue(all("[REDACTED]" in line and "secret" not in line for line in logs.output))
        ids = [re.search(r"request_id=([0-9a-f]+)", line).group(1) for line in logs.output]
        self.assertEqual(ids[0], ids[1])

    @patch.dict("os.environ", {"CHAT_LLM_LOG_PAYLOADS": "false"})
    @patch("wayfinder.chat.build_opener")
    def test_payload_logging_can_be_disabled(self, build_opener):
        body = b'{"choices":[{"message":{"content":"{\\"type\\":\\"answer\\",\\"answer\\":\\"private answer\\"}"}}]}'
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(body)
        with self.assertLogs("wayfinder.chat", level="INFO") as logs:
            call_model([{"role": "user", "content": "private question"}],
                       "https://example.test/v1", "model", "")
        self.assertNotIn("private question", " ".join(logs.output))
        self.assertNotIn("private answer", " ".join(logs.output))
        self.assertIn("elapsed_ms=", logs.output[1])

    @patch.dict("os.environ", {"CHAT_LLM_LOG_PAYLOADS": "true"})
    @patch("wayfinder.chat.build_opener")
    def test_long_payloads_are_truncated_and_escaped(self, build_opener):
        body = json.dumps({
            "choices": [{"message": {"content": json.dumps({"type": "answer", "answer": "x" * 20000})}}]
        }).encode()
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(body)
        with self.assertLogs("wayfinder.chat", level="INFO") as logs:
            call_model([{"role": "user", "content": "line\n" + "x" * 20000}],
                       "https://example.test/v1", "model", "")
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(all("(truncated)" in line and "\n" not in line for line in logs.output))

    @patch("wayfinder.chat.build_opener")
    def test_invalid_model_response_is_explicit_error(self, build_opener):
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(b"not json")
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(ModelError):
                call_model([], "https://example.test/v1", "model", "")
        self.assertIn("invalid response: JSONDecodeError", logs.output[0])
        self.assertIn("HTTP 200", logs.output[1])
        self.assertIn("not json", logs.output[1])

    @patch("wayfinder.chat.build_opener")
    def test_invalid_message_content_logs_response_and_redacts_key(self, build_opener):
        body = json.dumps({
            "choices": [{"message": {"content": "not JSON: secret"}}]
        }).encode()
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(body)
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(ModelError):
                call_model([], "https://example.test/v1", "model", "secret")
        self.assertIn("invalid response: JSONDecodeError", logs.output[0])
        self.assertIn("not JSON", logs.output[1])
        self.assertIn("[REDACTED]", logs.output[1])
        self.assertNotIn("secret", logs.output[1])

    @patch("wayfinder.chat.build_opener")
    def test_tag_wrapped_json_is_rejected(self, build_opener):
        body = json.dumps({
            "choices": [{"message": {"content": '<query>{"type":"query"}</query>'}}]
        }).encode()
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(body)
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(ModelError):
                call_model([], "https://example.test/v1", "model", "")
        self.assertIn("JSONDecodeError", logs.output[0])
        self.assertIn("<query>", logs.output[1])

    @patch("wayfinder.chat.build_opener")
    def test_malformed_success_response_is_logged_with_limit(self, build_opener):
        body = json.dumps({"unexpected": "x" * 10000}).encode()
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(body)
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(ModelError):
                call_model([], "https://example.test/v1", "model", "")
        self.assertIn("invalid response: KeyError", logs.output[0])
        self.assertIn("(truncated)", logs.output[1])
        self.assertIn("unexpected", logs.output[1])
        self.assertEqual(len(json.loads(logs.output[1].split(": ", 1)[1])), 4096)

    @patch("wayfinder.chat.build_opener")
    def test_http_error_logs_response_and_redacts_key(self, build_opener):
        body = b'{"error":{"message":"Invalid API key secret\\ntry again","code":"invalid_api_key"}}'
        build_opener.return_value.open.side_effect = HTTPError(
            "https://example.test/v1/chat/completions", 401, "Unauthorized", {}, BytesIO(body)
        )
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(ModelError):
                call_model([], "https://example.test/v1", "model", "secret")
        self.assertIn("HTTP 401", logs.output[0])
        self.assertIn("Invalid API key", logs.output[0])
        self.assertIn("invalid_api_key", logs.output[0])
        self.assertIn("[REDACTED]", logs.output[0])
        self.assertNotIn("secret", logs.output[0])
        self.assertNotIn("\n", logs.output[0])

    @patch("wayfinder.chat.build_opener")
    def test_large_http_error_is_bounded(self, build_opener):
        build_opener.return_value.open.side_effect = HTTPError(
            "https://example.test", 500, "error", {}, BytesIO(b"x" * 10000)
        )
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(ModelError):
                call_model([], "https://example.test/v1", "model", "")
        self.assertIn("(truncated)", logs.output[0])
        self.assertEqual(len(json.loads(logs.output[0].split(": ", 1)[1])), 4096)

    @patch("wayfinder.chat.build_opener")
    def test_error_object_in_success_response_is_logged(self, build_opener):
        body = b'{"error":{"message":"model unavailable"}}'
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(body)
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(ModelError):
                call_model([], "https://example.test/v1", "model", "")
        self.assertIn("HTTP 200", logs.output[0])
        self.assertIn("model unavailable", logs.output[0])

    @patch("wayfinder.chat.build_opener")
    def test_network_failure_is_logged_without_url_or_key(self, build_opener):
        build_opener.return_value.open.side_effect = URLError(OSError("secret"))
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(ModelError):
                call_model([], "https://example.test/v1", "model", "secret")
        self.assertIn("OSError", logs.output[0])
        self.assertNotIn("secret", logs.output[0])


class ReverseGeocodingTests(SimpleTestCase):
    def setUp(self):
        patcher = patch("wayfinder.chat.acquire_tencent_request_slot")
        self.rate_limit = patcher.start()
        self.addCleanup(patcher.stop)

    @patch("wayfinder.chat.build_opener")
    def test_converts_wgs84_then_requests_tencent_address(self, build_opener):
        convert = MagicMock()
        convert.__enter__.return_value = BytesIO(b'{"status":0,"locations":[{"lat":39.91,"lng":116.40}]}')
        regeo = MagicMock()
        regeo.__enter__.return_value = BytesIO('{"status":0,"result":{"address":"北京市"}}'.encode())
        build_opener.return_value.open.side_effect = [convert, regeo]
        result = reverse_geocode({"latitude": "39.9000001", "longitude": "116.3900001"}, "key", "test-secret")
        self.assertEqual(result, {"address": "北京市", "provider": "Tencent Maps"})
        first, second = build_opener.return_value.open.call_args_list
        url1 = urlsplit(first.args[0].full_url)
        url2 = urlsplit(second.args[0].full_url)
        self.assertEqual(url1.netloc, "apis.map.qq.com")
        self.assertEqual(url1.path, "/ws/coord/v1/translate")
        self.assertEqual(parse_qs(url1.query)["locations"], ["39.9000001000,116.3900001000"])
        self.assertEqual(parse_qs(url1.query)["type"], ["1"])
        self.assertEqual(parse_qs(url1.query)["key"], ["key"])
        self.assertEqual(parse_qs(url1.query)["sig"], ["98f17e38d0091d7fe6d051172bbc3d1e"])
        self.assertEqual(url2.path, "/ws/geocoder/v1/")
        self.assertEqual(parse_qs(url2.query)["location"], ["39.9100000000,116.4000000000"])
        self.assertEqual(parse_qs(url2.query)["key"], ["key"])
        self.assertEqual(parse_qs(url2.query)["sig"], ["540620114f3e5f84b235ca4203803a10"])
        self.assertNotIn("test-secret", url1.query)
        self.assertNotIn("test-secret", url2.query)
        self.assertEqual(first.kwargs["timeout"], 4)
        self.assertEqual(second.kwargs["timeout"], 4)
        self.assertEqual(self.rate_limit.call_count, 2)

    @patch("wayfinder.chat.tencent_geocoding_request")
    def test_famous_area_is_included_with_position_context(self, request):
        request.side_effect = [
            {"locations": [{"lat": 1, "lng": 2}]},
            {"result": {"address": "Example address", "address_reference": {
                "famous_area": {"title": " Example area ", "_dir_desc": "北", "_distance": 120.5}
            }}},
        ]
        result = reverse_geocode({"latitude": 1, "longitude": 2}, "key", "secret")
        self.assertEqual(result, {
            "address": "Example address", "provider": "Tencent Maps",
            "famous_area": {"title": "Example area", "direction": "北", "distance_meters": 120.5},
        })

    @patch("wayfinder.chat.tencent_geocoding_request")
    def test_missing_or_empty_famous_area_falls_back_to_address(self, request):
        for area in (None, {}, {"title": ""}, {"title": "  "}):
            request.side_effect = [
                {"locations": [{"lat": 1, "lng": 2}]},
                {"result": {"address": "Example address", "address_reference": {"famous_area": area}}},
            ]
            with self.subTest(area=area):
                self.assertEqual(reverse_geocode({"latitude": 1, "longitude": 2}, "key", "secret"),
                                 {"address": "Example address", "provider": "Tencent Maps"})

    @patch("wayfinder.chat.tencent_geocoding_request")
    def test_invalid_famous_area_reports_warning_and_keeps_address(self, request):
        request.side_effect = [
            {"locations": [{"lat": 1, "lng": 2}]},
            {"result": {"address": "Example address", "address_reference": {"famous_area": "invalid"}}},
        ]
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            result = reverse_geocode({"latitude": 1, "longitude": 2}, "key", "secret")
        self.assertEqual(result, {"address": "Example address", "provider": "Tencent Maps"})
        self.assertIn("invalid famous_area", logs.output[0])

    @patch("wayfinder.chat.build_opener")
    def test_rate_limit_failure_does_not_send_request(self, build_opener):
        from .geocoding_rate_limit import RateLimitError
        self.rate_limit.side_effect = RateLimitError("rate limiter unavailable")
        with self.assertRaisesRegex(GeocodingError, "rate limiter unavailable"):
            reverse_geocode({"latitude": 1, "longitude": 2}, "key", "secret")
        build_opener.assert_not_called()

    @patch("wayfinder.chat.build_opener")
    def test_invalid_coordinates_and_missing_key_do_not_call_provider(self, build_opener):
        for coordinates, key in [
            ({"latitude": 91, "longitude": 2}, "key"),
            ({"latitude": 1, "longitude": float("nan")}, "key"),
            ({"latitude": True, "longitude": 2}, "key"),
            ({"latitude": [], "longitude": 2}, "key"),
            ({"latitude": 1, "longitude": 2}, ""),
        ]:
            with self.subTest(coordinates=coordinates), self.assertRaises(GeocodingError):
                reverse_geocode(coordinates, key, "secret")
        with self.assertRaisesRegex(GeocodingError, "signing secret"):
            reverse_geocode({"latitude": 1, "longitude": 2}, "key", "")
        build_opener.assert_not_called()

    @patch("wayfinder.chat.build_opener")
    def test_provider_error_and_malformed_response_are_explicit(self, build_opener):
        for body in [
            b'{"status":0,"locations":"bad"}',
            b'{"status":0,"locations":[{"lat":91,"lng":1}]}',
            b'{"status":123,"message":"invalid key"}',
            b'{"status":true}',
            b'not-json',
        ]:
            build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(body)
            with self.subTest(body=body), self.assertRaises(GeocodingError):
                reverse_geocode({"latitude": 1, "longitude": 2}, "key", "secret")

    @patch("wayfinder.chat.build_opener")
    def test_http_errors_do_not_expose_provider_message_or_key(self, build_opener):
        build_opener.return_value.open.side_effect = HTTPError(
            "https://example.test", 403, "private key", {}, BytesIO(b"private key")
        )
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaisesRegex(GeocodingError, "HTTP 403"):
                reverse_geocode({"latitude": 1, "longitude": 2}, "private key", "private secret")
        self.assertNotIn("private key", " ".join(logs.output))
        self.assertNotIn("private secret", " ".join(logs.output))

    @patch("wayfinder.chat.build_opener")
    def test_network_failure_does_not_log_key_or_coordinates(self, build_opener):
        build_opener.return_value.open.side_effect = URLError("private key")
        with self.assertLogs("wayfinder.chat", level="WARNING") as logs:
            with self.assertRaises(GeocodingError):
                reverse_geocode({"latitude": 12, "longitude": 34}, "private key", "private secret")
        self.assertNotIn("private key", " ".join(logs.output))
        self.assertNotIn("34", " ".join(logs.output))

    @patch("wayfinder.chat.build_opener")
    def test_missing_address_and_oversized_response_are_explicit(self, build_opener):
        convert = MagicMock()
        convert.__enter__.return_value = BytesIO(b'{"status":0,"locations":[{"lat":1,"lng":2}]}')
        regeo = MagicMock()
        regeo.__enter__.return_value = BytesIO(b'{"status":0,"result":{"address":""}}')
        build_opener.return_value.open.side_effect = [convert, regeo]
        with self.assertRaisesRegex(GeocodingError, "did not return an address"):
            reverse_geocode({"latitude": 1, "longitude": 2}, "key", "secret")
        build_opener.return_value.open.side_effect = None
        build_opener.return_value.open.return_value.__enter__.return_value = BytesIO(b"x" * 65537)
        with self.assertRaisesRegex(GeocodingError, "too large"):
            reverse_geocode({"latitude": 1, "longitude": 2}, "key", "secret")


class ChatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="chat-user", password="test-password")
        self.client.force_login(self.user)
        Visit.objects.create(
            time=datetime(2026, 1, 1, tzinfo=timezone.utc),
            arrival_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            departure_date=datetime(2026, 1, 1, 1, tzinfo=timezone.utc),
            latitude="10", longitude="20", altitude=5, battery_level="0.5",
            battery_state="charging", device_id="phone", horizontal_accuracy=5,
            vertical_accuracy=5, wifi="home", duration="1.00",
        )

    def submit_and_complete(self, message):
        with patch("wayfinder.tasks.process_chat_job.apply_async") as enqueue:
            response = self.client.post("/wayfinder/chat/", {"messages": [{"role": "user", "content": message}]}, content_type="application/json")
        self.assertEqual(response.status_code, 202)
        job_id = response.json()["id"]
        enqueue.assert_called_once_with(args=[job_id], queue="chat")
        process_chat_job(job_id)
        return self.client.get(f"/wayfinder/chat/{job_id}/")

    def test_query_filters_and_aggregates(self):
        result = execute_query({
            "table": "visits",
            "filters": [{"field": "device_id", "op": "exact", "value": "phone"}],
            "group_by": ["device_id"],
            "aggregate": {"op": "count", "field": "time"},
        })
        self.assertEqual(result["rows"], [{"device_id": "phone", "value": 1}])
        self.assertFalse(result["truncated"])
        self.assertEqual(
            execute_query({"table": "visits", "aggregate": {"op": "sum", "field": "duration"}})["rows"][0]["value"],
            "1.00",
        )

    def test_query_limit_reports_truncation(self):
        Visit.objects.create(
            time=datetime(2026, 1, 2, tzinfo=timezone.utc),
            arrival_date=datetime(2026, 1, 2, tzinfo=timezone.utc),
            departure_date=datetime(2026, 1, 2, 1, tzinfo=timezone.utc),
            latitude="11", longitude="21", altitude=5, battery_level="0.5",
            battery_state="charging", device_id="phone", horizontal_accuracy=5,
            vertical_accuracy=5, wifi="", duration="1.00",
        )
        result = execute_query({"table": "visits", "fields": ["time"], "limit": 1})
        self.assertEqual(len(result["rows"]), 1)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["rows"][0]["time"].startswith("2026-01-02"))

    def test_coordinate_queries_default_to_newest_without_selecting_time(self):
        for day, latitude in [(1, "10"), (2, "5"), (3, "15")]:
            Location.objects.create(
                time=datetime(2026, 1, day, tzinfo=timezone.utc),
                latitude=latitude, longitude="20", altitude=5, battery_level="0.5",
                battery_state="charging", course=0, course_accuracy=0, device_id="phone",
                horizontal_accuracy=5, motion=[], speed=0, speed_accuracy=0,
                vertical_accuracy=5, wifi="",
            )
        query = {"table": "locations", "fields": ["latitude", "longitude"], "limit": 2}
        result = execute_query(query)
        self.assertTrue(result["truncated"])
        self.assertEqual([float(row["latitude"]) for row in result["rows"]], [15, 5])
        self.assertTrue(all(set(row) == {"latitude", "longitude"} for row in result["rows"]))

        explicit = execute_query({**query, "order_by": ["latitude"]})
        self.assertEqual([float(row["latitude"]) for row in explicit["rows"]], [5, 10])

    def test_visit_queries_default_to_newest_without_selecting_time(self):
        Visit.objects.create(
            time=datetime(2026, 1, 2, tzinfo=timezone.utc),
            arrival_date=datetime(2026, 1, 2, tzinfo=timezone.utc),
            departure_date=datetime(2026, 1, 2, 1, tzinfo=timezone.utc),
            latitude="5", longitude="21", altitude=5, battery_level="0.5",
            battery_state="charging", device_id="phone", horizontal_accuracy=5,
            vertical_accuracy=5, wifi="", duration="1.00",
        )
        result = execute_query({"table": "visits", "fields": ["latitude", "longitude"], "limit": 1})
        self.assertEqual(float(result["rows"][0]["latitude"]), 5)
        self.assertTrue(result["truncated"])
        self.assertNotIn("time", result["rows"][0])
        aggregate = {
            "table": "visits", "group_by": ["latitude"],
            "aggregate": {"op": "count", "field": "time"},
        }
        grouped = execute_query(aggregate)
        self.assertEqual([float(row["latitude"]) for row in grouped["rows"]], [5, 10])
        descending = execute_query({**aggregate, "order_by": ["-latitude"]})
        self.assertEqual([float(row["latitude"]) for row in descending["rows"]], [10, 5])

    def test_unsafe_queries_are_rejected(self):
        for query in [
            {"table": "auth_user", "fields": ["password"]},
            {"table": "visits", "fields": ["user__password"]},
            {"table": "visits", "fields": ["time"], "sql": "DELETE FROM wayfinder_visit"},
            {"table": "visits", "fields": ["time"], "limit": 1000},
            {"table": "visits", "fields": ["time"], "filters": [
                {"field": "time", "op": "exact", "value": "not a date"}
            ]},
        ]:
            with self.subTest(query=query), self.assertRaises(QueryError):
                execute_query(query)
        self.assertEqual(Visit.objects.count(), 1)

    def test_authentication_and_configuration_are_required(self):
        response = Client().post("/wayfinder/chat/", {"messages": [{"role": "user", "content": "hi"}]}, content_type="application/json")
        self.assertIn(response.status_code, (401, 403))
        with patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "", "CHAT_LLM_MODEL": ""}):
            response = self.client.post("/wayfinder/chat/", {"messages": [{"role": "user", "content": "hi"}]}, content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertIn("no-store", response.headers["Cache-Control"])

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test"})
    @patch("wayfinder.chat.call_model")
    def test_multiple_queries_and_final_answer(self, model):
        model.side_effect = [
            {"type": "query", "query": {"table": "visits", "aggregate": {"op": "count", "field": "time"}}},
            {"type": "query", "query": {"table": "visits", "fields": ["time", "latitude"]}},
            {"type": "answer", "answer": "One visit."},
        ]
        response = self.submit_and_complete("How many visits?")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(response.json()["result"]["answer"], "One visit.")
        self.assertEqual(len(response.json()["result"]["queries"]), 2)
        self.assertEqual(response.json()["result"]["queries"][0]["rows"], [{"value": 1}])
        self.assertEqual(model.call_count, 3)
        self.assertIn('"value": 1', model.call_args.args[0][-3]["content"])

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test"})
    @patch("wayfinder.chat.call_model")
    def test_invalid_queries_can_be_corrected_and_loop_is_bounded(self, model):
        model.side_effect = [
            {"type": "query", "query": {"table": "auth_user"}},
            {"type": "answer", "answer": "Cannot access that table."},
        ]
        response = self.submit_and_complete("test")
        self.assertEqual(response.status_code, 200)
        self.assertIn("error", model.call_args.args[0][-1]["content"])
        model.reset_mock()
        model.side_effect = None
        model.return_value = {"type": "query", "query": {"table": "visits", "fields": ["time"]}}
        with patch("wayfinder.chat.execute_query", wraps=execute_query) as query:
            response = self.submit_and_complete("test")
        self.assertEqual(query.call_count, 10)
        self.assertEqual(response.json()["status"], "failed")
        self.assertIn("query limit", response.json()["error"])
        self.assertEqual(model.call_count, 11)

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test"})
    @patch("wayfinder.chat.execute_query")
    @patch("wayfinder.chat.call_model")
    def test_final_round_requires_answer_from_available_results(self, model, query):
        query.return_value = {"rows": [{"value": 1}], "truncated": False}
        requests = []

        def respond(messages, *args):
            requests.append(messages[-1]["content"])
            if len(requests) <= 10:
                return {"type": "query", "query": {"table": "visits", "fields": ["time"]}}
            return {"type": "answer", "answer": "The available data is incomplete."}

        model.side_effect = respond
        response = self.submit_and_complete("test")
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(response.json()["result"]["answer"], "The available data is incomplete.")
        self.assertEqual(len(response.json()["result"]["queries"]), 10)
        self.assertEqual(query.call_count, 10)
        self.assertEqual(model.call_count, 11)
        self.assertNotIn("tool call limit has been reached", requests[-2])
        self.assertIn('"value": 1', requests[-1])
        self.assertIn("Do not request further queries or geocoding", requests[-1])
        self.assertIn('{"type":"answer","answer":"..."}', requests[-1])
        self.assertIn("insufficient or incomplete", requests[-1])
        self.assertIn("The entire response must be exactly one valid JSON object.", requests[-1])
        self.assertIn("Never output multiple JSON objects, whether concatenated or separated", requests[-1])

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test", "TENCENT_MAP_API_KEY": "key", "TENCENT_MAP_SECRET_KEY": "secret"})
    @patch("wayfinder.chat.reverse_geocode")
    @patch("wayfinder.chat.call_model")
    def test_database_and_geocoding_roundtrip(self, model, geocode):
        model.side_effect = [
            {"type": "query", "query": {"table": "visits", "fields": ["latitude", "longitude"]}},
            {"type": "geocode", "coordinates": {"latitude": "10", "longitude": "20"}},
            {"type": "answer", "answer": "The visit was in a place."},
        ]
        geocode.return_value = {"address": "Example address", "provider": "Tencent Maps"}
        response = self.submit_and_complete("Where did I visit?")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["result"]["queries"]), 1)
        self.assertEqual(response.json()["result"]["geocodes"][0]["address"], "Example address")
        self.assertIn("Example address", model.call_args.args[0][-1]["content"])
        geocode.assert_called_once_with({"latitude": "10", "longitude": "20"}, "key", "secret")

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test", "TENCENT_MAP_API_KEY": "key", "TENCENT_MAP_SECRET_KEY": "secret"})
    @patch("wayfinder.chat.tencent_geocoding_request")
    @patch("wayfinder.chat.call_model")
    def test_famous_area_and_priority_instruction_reach_model(self, model, request):
        request.side_effect = [
            {"locations": [{"lat": 1, "lng": 2}]},
            {"result": {"address": "Example address", "address_reference": {
                "famous_area": {"title": "Example area", "_dir_desc": "北", "_distance": 100}
            }}},
        ]
        model.side_effect = [
            {"type": "geocode", "coordinates": {"latitude": 1, "longitude": 2}},
            {"type": "answer", "answer": "Near Example area."},
        ]
        response = self.submit_and_complete("Where?")
        result = response.json()["result"]
        self.assertEqual(result["geocodes"][0]["famous_area"]["title"], "Example area")
        messages = model.call_args.args[0]
        self.assertIn("prefer that name", messages[0]["content"])
        self.assertIn('"famous_area": {"title": "Example area"', messages[-1]["content"])
        self.assertIn('"distance_meters": 100', messages[-1]["content"])

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test", "TENCENT_MAP_API_KEY": "", "TENCENT_MAP_SECRET_KEY": ""})
    @patch("wayfinder.chat.call_model")
    def test_geocoding_failure_is_visible_and_sent_to_model(self, model):
        model.side_effect = [
            {"type": "geocode", "coordinates": {"latitude": 1, "longitude": 2}},
            {"type": "answer", "answer": "Address lookup is unavailable."},
        ]
        response = self.submit_and_complete("Where?")
        self.assertEqual(response.status_code, 200)
        self.assertIn("not configured", response.json()["result"]["geocodes"][0]["error"])
        self.assertIn("not configured", model.call_args.args[0][-1]["content"])

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test", "TENCENT_MAP_API_KEY": "key", "TENCENT_MAP_SECRET_KEY": ""})
    @patch("wayfinder.chat.build_opener")
    @patch("wayfinder.chat.call_model")
    def test_missing_signing_secret_is_visible_without_provider_request(self, model, opener):
        model.side_effect = [
            {"type": "geocode", "coordinates": {"latitude": 1, "longitude": 2}},
            {"type": "answer", "answer": "Address lookup is unavailable."},
        ]
        response = self.submit_and_complete("Where?")
        self.assertIn("signing secret", response.json()["result"]["geocodes"][0]["error"])
        self.assertIn("signing secret", model.call_args.args[0][-1]["content"])
        self.assertIn("Reverse geocoding is not configured", model.call_args.args[0][0]["content"])
        opener.assert_not_called()

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test"})
    @patch("wayfinder.tasks.process_chat_job.apply_async")
    def test_submit_poll_and_user_isolation(self, enqueue):
        response = self.client.post("/wayfinder/chat/", {"messages": [{"role": "user", "content": "hello"}]}, content_type="application/json")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "queued")
        job_id = response.json()["id"]
        enqueue.assert_called_once_with(args=[job_id], queue="chat")
        self.assertIn("no-store", response.headers["Cache-Control"])
        response = self.client.get(f"/wayfinder/chat/{job_id}/")
        self.assertEqual(response.json()["status"], "queued")
        self.assertIn("no-store", response.headers["Cache-Control"])
        other = User.objects.create_user(username="other", password="test-password")
        self.client.force_login(other)
        self.assertEqual(self.client.get(f"/wayfinder/chat/{job_id}/").status_code, 404)
        self.assertIn(Client().get(f"/wayfinder/chat/{job_id}/").status_code, (401, 403))

    @patch.dict("os.environ", {"CHAT_LLM_BASE_URL": "https://example.test/v1", "CHAT_LLM_MODEL": "test"})
    @patch("wayfinder.tasks.process_chat_job.apply_async", side_effect=OSError("broker unavailable"))
    def test_enqueue_failure_is_explicit_and_does_not_leave_job(self, enqueue):
        response = self.client.post("/wayfinder/chat/", {"messages": [{"role": "user", "content": "hello"}]}, content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(ChatJob.objects.exists())

    def test_expiration_prevents_execution_and_cleans_up(self):
        job = ChatJob.objects.create(user=self.user, messages=[{"role": "user", "content": "private"}])
        ChatJob.objects.filter(pk=job.pk).update(created_at=django_timezone.now() - timedelta(minutes=31))
        with patch("wayfinder.chat.run_chat") as run:
            process_chat_job(str(job.pk))
            run.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, "expired")
        self.assertEqual(job.messages, [])
        response = self.client.get(f"/wayfinder/chat/{job.pk}/")
        self.assertEqual(response.json()["status"], "expired")
        cleanup_chat_jobs()
        self.assertFalse(ChatJob.objects.filter(pk=job.pk).exists())

    def test_worker_failure_is_visible_and_clears_input(self):
        job = ChatJob.objects.create(user=self.user, messages=[{"role": "user", "content": "private"}])
        with patch("wayfinder.chat.run_chat", side_effect=RuntimeError("unexpected")):
            process_chat_job(str(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.messages, [])
        self.assertEqual(self.client.get(f"/wayfinder/chat/{job.pk}/").json()["error"], "Chat processing failed. Please try again.")
