import json
import os
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import evalhub_reader as reader


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch.dict(os.environ, {
            "EVALHUB_READER_URL": "https://hub.example",
            "EVALHUB_READER_TOKEN": "fixture-token",
            "EVALHUB_READER_TENANT": "vllm",
            "EVALHUB_READER_OWNER": "evaluation-owner",
            "EVALHUB_READER_POLL_TIMEOUT_SECONDS": "25",
            "EVALHUB_READER_DISCOVERY_TIMEOUT_SECONDS": "15",
        }, clear=True))
        self.uid = "root-123"
        self.digest = "sha256:" + "a" * 64
        self.empty = {"total_count": 0, "items": []}
        self.hit = {"total_count": 1, "items": [{"resource": {"id": "job-1"}}]}
        self.benchmark = {"id": "quality", "provider_id": "garak"}
        self.done = {
            "resource": {"id": "job-1", "tenant": "vllm", "owner": "evaluation-owner"},
            "tags": ["modelops-root-123-quality"],
            "custom": {"modelops_intake_uid": self.uid, "modelops_model_digest": self.digest},
            "benchmarks": [self.benchmark],
            "status": {"state": "completed", "benchmarks": [
                dict(self.benchmark, benchmark_index=0, status="completed")]},
            "results": {"benchmarks": [dict(self.benchmark, benchmark_index=0, metrics={"score": 0})]},
        }
        self.now = 0
        self.requests = []
        contexts.enter_context(patch.object(reader.time, "monotonic", side_effect=lambda: self.now))
        contexts.enter_context(patch.object(reader.time, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.assertGreater(seconds, 0)
        self.now += seconds

    def read(self, *responses):
        response_iter = iter(responses)

        def get(opener, url, headers, timeout):
            self.assertGreater(timeout, 0)
            self.requests.append((self.now, url, timeout))
            response = next(response_iter)
            if isinstance(response, Exception):
                raise response
            return json.dumps(response).encode(), response

        with patch.object(reader, "get_document", side_effect=get):
            return reader.read_completed_benchmark(self.uid, self.digest, "quality")

    def test_registration_during_discovery(self):
        result = self.read(self.empty, self.empty, self.hit, self.done)
        self.assertEqual(result["evaluation_id"], "job-1")
        self.assertEqual([time for time, _, _ in self.requests], [0, 10, 15, 15])
        urls = [url for _, url, _ in self.requests[:-1]]
        self.assertEqual(len(set(urls)), 1)
        self.assertEqual(parse_qs(urlsplit(urls[0]).query), {
            "tags": ["modelops-root-123-quality"], "owner": ["evaluation-owner"], "limit": ["25"], "offset": ["0"]})

    def test_empty_after_window_and_legacy_immediate_fallback(self):
        self.assertIsNone(self.read(self.empty, self.empty, self.empty))
        self.assertEqual(self.now, 15)
        del os.environ["EVALHUB_READER_DISCOVERY_TIMEOUT_SECONDS"]
        self.assertIsNone(self.read(self.empty))
        self.assertEqual(self.now, 15)
        with patch.dict(os.environ, {"EVALHUB_READER_DISCOVERY_TIMEOUT_SECONDS": "90"}, clear=True):
            self.assertIsNone(self.read())

    def test_discovery_and_completion_share_deadline(self):
        pending = dict(self.done, status={"state": "running"})
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.TIMEOUT):
            self.read(self.empty, self.empty, self.hit, pending)
        self.assertEqual(self.now, 25)
        os.environ["EVALHUB_READER_POLL_TIMEOUT_SECONDS"] = "3"
        self.assertIsNone(self.read(self.empty, self.empty))
        self.assertEqual(self.now, 28)
        self.assertEqual(self.requests[-1][2], 1.5)

    def test_discovery_does_not_retry_errors_or_ambiguity(self):
        for response, message in [
            ({"total_count": 2, "items": self.hit["items"] * 2}, reader.AMBIGUOUS),
            (dict(self.empty, errors=["partial"]), reader.RESPONSE_ERROR),
            (reader.EvaluationReadError(reader.LOOKUP_ERROR), reader.LOOKUP_ERROR),
        ]:
            with self.subTest(response=response), self.assertRaisesRegex(reader.EvaluationReadError, message):
                self.read(self.empty, response)

    def test_invalid_discovery_configuration(self):
        for value in ("-1", "301", "0.5", "invalid"):
            with self.subTest(value=value), patch.dict(os.environ, EVALHUB_READER_DISCOVERY_TIMEOUT_SECONDS=value):
                with self.assertRaisesRegex(reader.EvaluationReadError, reader.CONFIG_ERROR):
                    self.read()
