import copy
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import evalhub_reader as reader


class ReadExistingEvaluationTest(unittest.TestCase):
    def setUp(self):
        self.env = {"EVALHUB_READER_URL": "https://evalhub.example", "EVALHUB_READER_TOKEN": "example-secret",
                    "EVALHUB_READER_OWNER": "trusted-owner", "EVALHUB_READER_TENANT": "tenant"}
        self.uid, self.digest = "intake-123", "sha256:" + "1" * 64
        self.config = patch.dict(os.environ, self.env, clear=True)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.benchmark = "owasp_llm_top10"
        self.pages = []

    def job(self, benchmark=None, provider="garak"):
        benchmark = benchmark or self.benchmark
        profile = {"id": benchmark, "provider_id": provider}
        return {"resource": {"id": "run-123", "tenant": "tenant", "owner": "trusted-owner"},
                "tags": [f"modelops-{self.uid}-{benchmark}"],
                "custom": {"modelops_intake_uid": self.uid, "modelops_model_digest": self.digest},
                "benchmarks": [profile.copy()], "status": {"state": "completed", "benchmarks": [
                    dict(profile, status="completed", benchmark_index=0)]},
                "results": {"benchmarks": [dict(profile, benchmark_index=0, metrics={"rate": 0, "count": 8})]}}

    def page(self, *jobs):
        return {"total_count": len(jobs), "limit": 25, "items": list(jobs)}

    def read(self, *responses, benchmark=None):
        iterator = iter(responses)
        def fake(opener, url, headers, timeout=10):
            self.pages.append((url, headers))
            data = json.dumps(next(iterator)).encode()
            return data, reader.parse_document(data)
        clock = [0.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(reader, "get_document", side_effect=fake), patch.object(reader.time, "sleep", side_effect=sleep), \
                patch.object(reader.time, "monotonic", side_effect=lambda: clock[0]):
            return reader.read_completed_benchmark(self.uid, self.digest, benchmark or self.benchmark)

    def test_request_and_completed_numeric_metrics(self):
        for benchmark in reader.BENCHMARKS:
            with self.subTest(benchmark=benchmark):
                self.pages.clear()
                job = self.job(benchmark, "garak-kfp" if benchmark == "intents" else "garak")
                result = self.read(self.page(job), job, benchmark=benchmark)
                query = parse_qs(urlsplit(self.pages[0][0]).query)
                self.assertEqual(query["tags"], [f"modelops-{self.uid}-{benchmark}"])
                self.assertEqual(query["owner"], ["trusted-owner"])
                self.assertEqual([headers["X-Tenant"] for _, headers in self.pages], ["tenant", "tenant"])
                self.assertEqual(result["artifact_uri"], "https://evalhub.example/api/v1/evaluations/jobs/run-123")
                self.assertEqual(result["metrics"], [{"name": "rate", "value": 0}, {"name": "count", "value": 8}])
                self.assertEqual(result["provider_id"], job["benchmarks"][0]["provider_id"])

    def test_large_result_uses_declared_primary_and_preserves_job_link(self):
        job = self.job()
        row = job["results"]["benchmarks"][0]
        row["metrics"] = {f"m{i}": i for i in range(40)}
        row["test"] = {"primary_score_metric": "m23", "primary_score": 23}
        self.assertEqual(self.read(self.page(job), job)["metrics"], [{"name": "m23", "value": 23}])
        del row["test"]
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.INVALID_METRICS):
            self.read(self.page(job), job)

    def test_empty_is_distinct_from_partial_error_or_ambiguity(self):
        self.assertIsNone(self.read(self.page()))
        for page, reason in [
            ({"items": [], "total_count": 70, "next": {"href": "https://elsewhere.example"}}, reader.AMBIGUOUS),
            ({"items": [], "total_count": 0, "errors": ["partial"]}, reader.RESPONSE_ERROR),
            ({"items": [], "total_count": 1}, reader.RESPONSE_ERROR),
            ({"items": [], "total_count": 0, "next": {"href": "/page2"}}, reader.RESPONSE_ERROR),
        ]:
            with self.subTest(page=page), self.assertRaisesRegex(reader.EvaluationReadError, reason):
                self.read(page)

    def test_identity_verified_on_list_and_detail(self):
        job = self.job()
        for section, key, replacement in [
            ("resource", "id", "../jobs"), ("resource", "tenant", "wrong"), ("resource", "owner", "untrusted"),
            ("custom", "modelops_model_digest", self.digest + "a"), ("custom", "modelops_intake_uid", "wrong"),
            ("benchmarks", 0, {"id": "cwe", "provider_id": "garak"}), ("tags", 0, "unrelated"),
        ]:
            changed = copy.deepcopy(job)
            changed[section][key] = replacement
            for responses in [(self.page(changed),), (self.page(job), changed)]:
                with self.subTest(section=section, key=key), self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
                    self.read(*responses)
        changed = self.job(provider="garak-kfp")
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
            self.read(self.page(job), changed)
        changed = copy.deepcopy(job)
        changed["resource"]["id"] = "different-valid-id"
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
            self.read(self.page(job), changed)

    def test_resource_only_list_entry_requires_bound_detail_on_every_poll(self):
        stub = self.page({"resource": {"id": "run-123"}})
        done = self.job()
        pending = copy.deepcopy(done)
        pending["status"]["state"] = "running"
        self.assertEqual(self.read(stub, pending, done)["evaluation_id"], "run-123")
        for key in ("tenant", "owner", "id"):
            wrong = copy.deepcopy(done)
            wrong["resource"][key] = "other"
            with self.subTest(resource=key), self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
                self.read(stub, pending, wrong)
        for key in ("tags", "custom", "benchmarks"):
            wrong = copy.deepcopy(done)
            del wrong[key]
            with self.subTest(detail=key), self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
                self.read(stub, wrong)
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
            self.read(stub, pending, self.job(provider="garak-kfp"))

    def test_pending_completion_timeout_and_terminal_failure(self):
        done = self.job()
        pending = copy.deepcopy(done)
        pending["status"]["state"] = "running"
        self.assertEqual(self.read(self.page(pending), pending, done)["evaluation_id"], "run-123")
        with patch.dict(os.environ, EVALHUB_READER_POLL_TIMEOUT_SECONDS="25"), self.assertRaisesRegex(reader.EvaluationReadError, reader.TIMEOUT):
            self.read(self.page(pending), pending, pending, pending)
        for state in ("failed", "cancelled", "partially_failed"):
            pending["status"]["state"] = state
            with self.assertRaisesRegex(reader.EvaluationReadError, reader.FAILED):
                self.read(self.page(pending), pending)

    def test_failed_per_benchmark_or_malformed_metrics_are_not_accepted(self):
        for field, value in (("id", "avid"), ("provider_id", "untrusted"), ("metrics", {"rate": "0"})):
            job = self.job()
            job["results"]["benchmarks"][0][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(reader.EvaluationReadError, reader.INVALID_METRICS):
                self.read(self.page(job), job)
        job = self.job()
        job["status"]["benchmarks"][0]["status"] = "running"
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.INVALID_METRICS):
            self.read(self.page(job), job)

    def test_https_configuration_partial_config_and_no_redirects(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(self.read())
            os.environ["EVALHUB_READER_CA"] = "partial"
            with self.assertRaisesRegex(reader.EvaluationReadError, reader.CONFIG_ERROR):
                self.read()
        for origin in ("http://evalhub", "https://u:p@evalhub", "https://e/path", "https://e?q=x",
                       "https://e#x", "https://host:65536", "https://e\\x", "https://e/\n"):
            with patch.dict(os.environ, EVALHUB_READER_URL=origin), self.assertRaisesRegex(reader.EvaluationReadError, reader.CONFIG_ERROR):
                self.read()
        for timeout in ("0", "3601", "10.5", "-1", "later"):
            with patch.dict(os.environ, EVALHUB_READER_POLL_TIMEOUT_SECONDS=timeout), self.assertRaisesRegex(reader.EvaluationReadError, reader.CONFIG_ERROR):
                self.read()
        self.assertIsNone(reader.NoRedirect().redirect_request(None, None, 307, "", {}, "https://another.example"))

    def test_get_only_and_fixed_public_error_messages(self):
        url = "https://evalhub.example/api/v1/evaluations/jobs"
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.geturl.return_value = url
        response.status = 200
        response.read.return_value = b'{"id":1}'
        self.assertEqual(reader.get_document(opener, url, {})[1], {"id": 1})
        self.assertEqual(opener.open.call_args.args[0].get_method(), "GET")
        self.assertIsNone(opener.open.call_args.args[0].data)
        response.read.return_value = b'{"id":1,"id":2}'
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.RESPONSE_ERROR):
            reader.get_document(opener, url, {})
        opener.open.side_effect = OSError("sensitive upstream payload")
        with self.assertRaises(reader.EvaluationReadError) as error:
            reader.get_document(opener, url, {})
        self.assertEqual(str(error.exception), reader.LOOKUP_ERROR)


if __name__ == "__main__":
    unittest.main()
