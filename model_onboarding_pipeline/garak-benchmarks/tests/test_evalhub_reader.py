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

    def read(self, *responses, benchmark=None, observation=None):
        iterator = iter(responses)
        def fake(opener, url, headers, timeout=10):
            self.pages.append((url, headers))
            data = json.dumps(next(iterator)).encode()
            return data, reader.parse_document(data)
        self.elapsed = 0.0
        def sleep(seconds):
            self.elapsed += seconds
        with patch.object(reader, "get_document", side_effect=fake), patch.object(reader.time, "sleep", side_effect=sleep), \
                patch.object(reader.time, "monotonic", side_effect=lambda: self.elapsed):
            return reader.read_completed_benchmark(self.uid, self.digest, benchmark or self.benchmark, observation=observation)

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

    def collection_job(self):
        job = self.job()
        for provider, name, metric, value in [
            ("lighteval", "arc:challenge", "acc", 0.75),
            ("guidellm", "interactive", "ttft_p95_ms", 10),
            ("garak", "avid", "rate", 0.1),
        ]:
            ref = {"provider_id": provider, "id": name}
            index = len(job["benchmarks"])
            job["benchmarks"].append(ref.copy())
            job["status"]["benchmarks"].append(dict(ref, status="completed", benchmark_index=index))
            job["results"]["benchmarks"].append(dict(ref, benchmark_index=index,
                metrics={metric: value, "samples": 32},
                test={"primary_score_metric": metric, "primary_score": value, "threshold": 0.5, "pass": index != 3}))
        job["results"]["test"] = {"pass": True, "score": 0.8, "threshold": 0.5}
        return job

    def test_collection_preserves_separate_ids_scores_and_explicit_verdicts(self):
        for reference in (False, True):
            with self.subTest(collection_ref=reference):
                job = self.collection_job()
                if reference:
                    job.pop("benchmarks")
                    # These are parameter overrides, not the full resolved catalog.
                    job["collection"] = {"id": "domain-acceptance", "benchmarks": [{"provider_id": "lighteval"}]}
                job["results"]["benchmarks"].reverse()
                job["status"]["benchmarks"].reverse()
                evidence = self.read(self.page(job), job)
                self.assertEqual(evidence["benchmark_id"], self.benchmark)
                self.assertEqual(evidence["metrics"], [{"name": "rate", "value": 0}, {"name": "count", "value": 8}])
                self.assertNotIn("benchmark_verdict", evidence)
                self.assertEqual(evidence["evaluation_verdict"], "passed")
                self.assertEqual(evidence["failed_benchmarks"], [{"provider_id": "garak", "benchmark_id": "avid"}])
                self.assertEqual(evidence["companion_results"], [
                    {"provider_id": "lighteval", "benchmark_id": "arc:challenge", "metrics": [{"name": "acc", "value": 0.75}]},
                    {"provider_id": "guidellm", "benchmark_id": "interactive", "metrics": [{"name": "ttft_p95_ms", "value": 10}]}])

    def test_absent_criteria_unknown_verdict_and_selected_failure(self):
        job = self.collection_job()
        job["results"].pop("test")
        selected, capacity, _, other = job["results"]["benchmarks"]
        selected["test"] = {"pass": False, "primary_score_metric": "rate", "primary_score": 0, "threshold": 0.5}
        capacity.pop("test")
        other.pop("test")
        evidence = self.read(self.page(job), job)
        self.assertEqual(evidence["benchmark_verdict"], "failed")
        self.assertEqual(evidence["failed_benchmarks"], [{"provider_id": "garak", "benchmark_id": self.benchmark}])
        self.assertNotIn("evaluation_verdict", evidence)
        self.assertEqual(evidence["companion_results"][0]["metrics"], [{"name": "acc", "value": 0.75},
                                                                       {"name": "samples", "value": 32}])
        job["results"]["test"] = {"pass": "false"}
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.INVALID_METRICS):
            self.read(self.page(job), job)

    def test_collection_waits_for_resolved_membership_and_pins_reference(self):
        job = self.collection_job()
        job.pop("benchmarks")
        job["collection"] = {"id": "release"}
        pending = copy.deepcopy(job)
        pending["status"] = {"state": "pending"}
        pending.pop("results")
        evidence = self.read(self.page(pending), pending, job)
        self.assertEqual(evidence["evaluation_id"], "run-123")
        wrong = copy.deepcopy(job)
        wrong["collection"]["id"] = "different"
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
            self.read(self.page(pending), pending, wrong)
        wrong.pop("collection")
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
            self.read(self.page(pending), wrong)

    def test_mixed_job_rejects_duplicate_selection_missing_rows_and_index_drift(self):
        for key in ("wrong-index", "missing-index", "missing-result", "different-id", "incomplete",
                    "duplicate-provider-id", "ambiguous-garak", "wrong-test-score"):
            with self.subTest(key=key):
                job = self.collection_job()
                progress = job["status"]["benchmarks"]
                results = job["results"]["benchmarks"]
                if key == "wrong-index":
                    results[1]["benchmark_index"], results[2]["benchmark_index"] = 2, 1
                elif key == "missing-index":
                    del progress[1]["benchmark_index"]
                elif key == "missing-result":
                    results.pop()
                elif key == "different-id":
                    results[1]["id"] = "different"
                elif key == "incomplete":
                    progress[2]["status"] = "running"
                elif key == "duplicate-provider-id":
                    for rows in (results, progress, job["benchmarks"]):
                        rows[2].update(provider_id=rows[1]["provider_id"], id=rows[1]["id"])
                elif key == "ambiguous-garak":
                    for rows in (results, progress, job["benchmarks"]):
                        rows[3].update(provider_id="garak-kfp", id=self.benchmark)
                else:
                    results[3]["test"]["primary_score"] = 42
                with self.assertRaises(reader.EvaluationReadError):
                    self.read(self.page(job), job)

    def test_oversized_collection_is_rejected_instead_of_reporting_a_partial_set(self):
        job = self.job()
        for index in range(1, 34):
            ref = {"id": f"capability-{index}", "provider_id": "lighteval"}
            job["benchmarks"].append(ref)
            job["status"]["benchmarks"].append(dict(ref, status="completed", benchmark_index=index))
            job["results"]["benchmarks"].append(dict(ref, benchmark_index=index, metrics={"exact_match": 0}))
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.INVALID_METRICS):
            self.read(self.page(job), job)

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

    def test_five_hour_polling_deadline(self):
        done = self.job(benchmark="quality")
        pending = copy.deepcopy(done)
        pending["status"] = {"state": "running"}
        del pending["results"]
        page = self.page(pending)
        polling_budget = 300 * 60
        total_polls = polling_budget // reader.POLL_SECONDS

        result = self.read(page, *([pending] * (total_polls - 1)), done, benchmark="quality")
        self.assertEqual(result["evaluation_id"], "run-123")
        self.assertEqual(self.elapsed, polling_budget - reader.POLL_SECONDS)

        with self.assertRaisesRegex(reader.EvaluationReadError, reader.TIMEOUT):
            self.read(page, *([pending] * total_polls), benchmark="quality")
        self.assertEqual(self.elapsed, polling_budget)

    def test_structured_details_preserve_numeric_probe_metrics_and_member_timestamps(self):
        job = self.job()
        metric_values = job["results"]["benchmarks"][0]["metrics"]
        job["benchmarks"][0]["primary_score"] = {"metric": "rate"}
        metric_values.update({f"Probe.M{i}_asr": 0.5 for i in range(40)})
        metric_values["probes"] = [{"name": "Probe.M0", "fails": 0, "total": 4, "prompt": "PRIVATE"}]
        metric_values["transcript"] = "PRIVATE"
        job["resource"]["created_at"] = "2026-12-03T10:42:01Z"
        job["status"]["benchmarks"][0].update(started_at="2026-12-03T10:42:03Z", completed_at="PRIVATE")
        observed = {}
        brief = self.read(self.page(job), job, observation=observed)
        self.assertEqual(len(brief["metrics"]), 1)
        self.assertEqual(len(observed["metrics"]), 42)
        self.assertEqual(observed["probes"][0], {"name": "Probe.M0", "rate": 0.5, "fails": 0, "total": 4})
        self.assertEqual(observed["created_at"], job["resource"]["created_at"])
        self.assertEqual(observed["members"][0]["started_at"], "2026-12-03T10:42:03Z")
        self.assertNotIn("PRIVATE", json.dumps(observed))
        self.assertEqual(observed["benchmark_index"], 0)

    def test_explicit_direction_from_scored_result_and_conflicting_declaration(self):
        job = self.job()
        job["results"]["benchmarks"][0]["test"] = {
            "primary_score": 0, "primary_score_metric": "rate", "lower_is_better": True, "threshold": .25, "pass": True}
        result = self.read(self.page(job), job)
        self.assertIs(result["selected_criterion"]["lower_is_better"], True)
        job["benchmarks"][0]["primary_score"] = {"metric": "rate", "lower_is_better": False}
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.INVALID_METRICS):
            self.read(self.page(job), job)

    def test_binding_for_logs_requires_full_job_and_resets_on_provenance_change(self):
        job = self.job()
        job["status"] = {"state": "failed"}
        observed = {}
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.FAILED):
            self.read(self.page(job), job, observation=observed)
        self.assertEqual(observed["state"], "failed")
        job["status"]["state"] = "running"
        wrong = copy.deepcopy(job)
        wrong["custom"]["modelops_model_digest"] = "sha256:" + "b" * 64
        with self.assertRaisesRegex(reader.EvaluationReadError, reader.PROVENANCE_ERROR):
            self.read(self.page(job), job, wrong, observation=observed)
        self.assertFalse(observed)
        with patch.dict(os.environ, EVALHUB_READER_POLL_TIMEOUT_SECONDS="1"), \
                self.assertRaisesRegex(reader.EvaluationReadError, reader.TIMEOUT):
            self.read(self.page(job), job, observation=observed)
        self.assertEqual(observed, {"evaluation_id": "run-123", "provider_id": "garak", "benchmark_index": 0, "state": "running"})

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
        self.assertEqual(reader.configured_reader()[-2], 18000)
        for timeout in ("1", "1800", "3600", "3601", "18000"):
            with self.subTest(timeout=timeout), patch.dict(os.environ, EVALHUB_READER_POLL_TIMEOUT_SECONDS=timeout):
                self.assertEqual(reader.configured_reader()[-2], int(timeout))
        for timeout in ("0", "18001", "360000", "10.5", "-1", "later"):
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
