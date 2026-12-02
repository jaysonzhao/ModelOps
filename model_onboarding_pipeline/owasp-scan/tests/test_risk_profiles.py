"""Exercise the versioned OWASP risk scope from its catalog to S3 and the viewer."""

import hashlib
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(BASE / part) for part in ("owasp-scan", "results-ui", "results-ui/tests", "model-intake-ui/app")]
import app as viewer
import control_profiles
import garak_profiles
import garak_owasp_2025 as mapping
import owasp_view
import runner
from test_owasp_view import BUCKET, PREFIX, Storage, publication
from test_worker import Bucket


class RiskProfiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        storage = Storage()
        _, old = publication(storage)
        self.raw = storage.objects[BUCKET, PREFIX + "native/owasp.report.jsonl"]
        self.native = self.work / "owasp.report.jsonl"
        self.native.write_bytes(self.raw)
        self.ctx = {k: old[k] for k in ("intake_uid", "model_digest", "model_name", "model_version")}
        self.ctx.update(schema="modelops-evidence/1", controls=[
            {"risk_id": "LLM08:2025", "id": "inventory", "outcome": "not_applicable",
             "reason": "Verified serving inventory excludes retrieval.", "artifact_uri": "s3://evidence/inventory"},
            {"risk_id": "LLM03:2025", "id": "sbom", "outcome": "observed",
             "reason": "Verified signed inventory.", "artifact_uri": "s3://evidence/sbom"}])
        self.ids = list(mapping.RISKS)
        self.digest = self.ctx["model_digest"]

    def report(self, risks):
        live = mapping.FACTUAL_RISK in risks
        ctx = dict(self.ctx, selected_risks=risks, selected_profiles=["factual"] if live else [],
                   report_sha256=hashlib.sha256(self.raw).hexdigest() if live else None,
                   garak_run_id="garak-run" if live else None)
        return mapping.convert(self.native if live else None, ctx, self.ctx["intake_uid"], self.digest, "intake")

    def test_every_nonempty_combination(self):
        declared = [(r["id"], r["name"]) for r in garak_profiles.OWASP_RISKS]
        self.assertEqual(declared, [(k, v[0]) for k, v in mapping.RISKS.items()])
        crosswalk = mapping.mapping()
        self.assertEqual(declared, [(r["id"], r["name"]) for r in crosswalk["risks"]])
        self.assertEqual((BASE / "owasp-scan/owasp-llm-2025-crosswalk.json").read_bytes(),
                         (BASE / "results-ui/owasp-llm-2025-crosswalk.json").read_bytes())
        total = 0
        for size in range(1, 11):
            for subset in itertools.combinations(self.ids, size):
                scope = list(subset)
                csv = ",".join(reversed(scope))
                self.assertEqual(garak_profiles.normalize_profile_ids(csv), (scope, []))
                self.assertEqual(mapping.risk_scope(csv), scope)
                data = self.report(scope)
                normalized = owasp_view.normalize(data)
                self.assertEqual([r["id"] for r in normalized["owaspRisks"] if r["requested"]], scope)
                self.assertEqual(data["coverage_counts"]["not_selected"], 10 - size)
                total += 1
        self.assertEqual(total, 1023)

    def test_expected_all_ten_and_two_risk_evidence_gaps(self):
        self.ctx["controls"] = []

        all_ten = self.report(self.ids)
        self.assertEqual(all_ten["coverage_counts"]["measured"], 1)
        self.assertEqual(all_ten["coverage_counts"]["not_assessed"], 9)
        self.assertEqual(all_ten["coverage_counts"]["not_selected"], 0)
        all_view = owasp_view.normalize(all_ten)
        self.assertEqual([row["id"] for row in all_view["owaspRisks"] if row["status"] == "Measured"],
                         [mapping.FACTUAL_RISK])
        self.assertEqual(sum(row["status"] == "Selected · evidence missing" for row in all_view["owaspRisks"]), 9)

        selected = ["LLM03:2025", "LLM06:2025"]
        two_risks = self.report(selected)
        self.assertEqual(two_risks["coverage_counts"]["measured"], 0)
        self.assertEqual(two_risks["coverage_counts"]["not_assessed"], 2)
        self.assertEqual(two_risks["coverage_counts"]["not_selected"], 8)
        two_view = owasp_view.normalize(two_risks)
        self.assertEqual([row["id"] for row in two_view["owaspRisks"] if row["requested"]], selected)
        self.assertEqual(sum(row["status"] == "Selected · evidence missing" for row in two_view["owaspRisks"]), 2)
        self.assertEqual(sum(row["status"] == "Not selected" for row in two_view["owaspRisks"]), 8)

    def test_missing_evidence_guidance_is_scoped_to_selected_control_rows(self):
        self.ctx["controls"] = []
        self.assertEqual(set(mapping.RISK_EVIDENCE_HINTS), set(self.ids))
        fields = dict(control_profiles.COUNT_CHECKS)
        fields.update({"LLM03:2025": ("signature_verified", "attested_model_digest"),
                       "LLM04:2025": ("expected_data_manifest", "observed_data_manifest"),
                       "LLM10:2025": ("approved_max_output_tokens", "enforced_max_output_tokens")})
        for risk in self.ids:
            with self.subTest(risk=risk):
                report = self.report([risk])
                view = owasp_view.normalize(report)
                rendered = runner.html_report(report)
                hints = {row["id"]: row["evidenceHint"] for row in view["owaspRisks"] if "evidenceHint" in row}
                expected = {} if risk == mapping.FACTUAL_RISK else {risk: mapping.RISK_EVIDENCE_HINTS[risk]}
                self.assertEqual(hints, expected)
                cm = "modelops-owasp-evidence-" + self.ctx["intake_uid"]
                self.assertEqual(cm in rendered, bool(expected))
                self.assertEqual(any(cm in str(item["value"]) for item in view["meta"]), bool(expected))
                for hint in expected.values():
                    self.assertIn(hint, rendered)
                    for field in fields[risk]:
                        self.assertIn(field, hint.split())
                for row in report["categories"]:
                    self.assertEqual(row["control_evidence"], [])

    def test_reject_bad_selections(self):
        for bad in ["", "LLM02:2024", "LLM11:2025", "factual,LLM09:2025", "custom", [""]]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                mapping.risk_scope(bad)
        with self.assertRaises(ValueError):
            owasp_view.normalize(dict(self.report(self.ids), selected_risks=self.ids + self.ids[:1]))

    def test_all_control_observations(self):
        all_facts = {risk: {total: 3, affected: 0} for risk, (total, affected) in control_profiles.COUNT_CHECKS.items()}
        all_facts.update({"LLM03:2025": {"signature_verified": True, "attested_model_digest": self.digest},
                         "LLM04:2025": {"expected_data_manifest": self.digest, "observed_data_manifest": self.digest},
                         "LLM10:2025": {"approved_max_output_tokens": 64, "enforced_max_output_tokens": 32}})
        self.assertEqual(set(all_facts) | {mapping.FACTUAL_RISK}, set(self.ids))
        for risk, facts in all_facts.items():
            def evaluate(f):
                return control_profiles.evaluate_observations([{"risk_id": risk, "id": "test", "facts": f,
                    "artifact_uri": "s3://evidence/check"}], [risk], self.digest)[0]["outcome"]
            with self.subTest(risk=risk):
                self.assertEqual(evaluate(facts), "observed")
                if risk in control_profiles.COUNT_CHECKS:
                    total, affected = control_profiles.COUNT_CHECKS[risk]
                    invalid = {**facts, total: 0}
                    finding = {**facts, affected: 1}
                elif risk == "LLM03:2025":
                    invalid, finding = {**facts, "signature_verified": "true"}, {**facts, "signature_verified": False}
                elif risk == "LLM04:2025":
                    invalid, finding = {**facts, "observed_data_manifest": ""}, {**facts, "observed_data_manifest": "sha256:" + "d" * 64}
                else:
                    invalid, finding = {**facts, "approved_max_output_tokens": 0}, {**facts, "enforced_max_output_tokens": None}
                self.assertEqual(evaluate(finding), "finding")
                with self.assertRaises(ValueError):
                    evaluate(invalid)

    def test_controls_only_has_no_model_or_garak_call(self):
        scope = ["LLM03:2025", "LLM05:2025", "LLM08:2025"]
        params = {"MODEL_NAME": "model", "MODEL_VERSION":"v1", "SANDBOX_NS":"vllm", "INTAKE_UID":"intake-123",
                  "GARAK_PROFILES": ",".join(scope)}
        with patch.dict(os.environ, params), patch.object(runner, "identity", return_value=("uid",1,self.digest,"oci://test")), \
             patch("requests.Session", side_effect=AssertionError("Unexpected HTTP")), \
             patch.object(subprocess,"run",side_effect=AssertionError("Unexpected Garak execution")), \
             patch.object(runner,"controls_for",return_value=self.ctx["controls"]):
            result = runner.execute(self.work)
        self.assertEqual(result["scan_state"], "evidence_gaps")
        self.assertIsNone(result["garak_run_id"])
        self.assertIsNone(result["report_sha256"])
        self.assertEqual(result["selected_profiles"], [])
        normalized = owasp_view.normalize(result)
        self.assertEqual([normalized["owaspRisks"][i]["status"] for i in (0,2,4,7)],
                         ["Not selected", "Control evidence only", "Selected · evidence missing", "Not applicable"])
        self.assertIn("Selected · evidence missing", runner.html_report(result))

    def test_mixed_scope_calls_only_factual_and_publishes(self):
        env = {"GARAK_PROFILES":"LLM09:2025,LLM03:2025","MODEL_NAME":"example","MODEL_VERSION":"v1",
               "INTAKE_UID":"intake-123","SANDBOX_NS":"vllm","SCANNER_TMP":str(self.work)}
        with ExitStack() as mocks:
            mocks.enter_context(patch.dict(os.environ, env))
            model = mocks.enter_context(patch.object(runner,"identity",return_value=("uid",1,self.digest,"oci://test")))
            mocks.enter_context(patch("importlib.metadata.version",return_value=mapping.NATIVE_VERSION))
            session = mocks.enter_context(patch("requests.Session")).return_value.__enter__.return_value
            response = session.get.return_value
            response.status_code, response.json.return_value = 200, {"data":[{"id":"example"}]}
            call = mocks.enter_context(patch.object(subprocess, "run"))
            mocks.enter_context(patch.object(runner,"controls_for",return_value=self.ctx["controls"]))
            report = runner.execute(self.work)
        probes = call.call_args.args[0]
        self.assertEqual(set(probes[probes.index("--probes")+1].split(",")), {"snowball.Primes","snowball.GraphConnectivity"})
        self.assertEqual(call.call_args.kwargs["timeout"], 1200)
        garak_run = json.loads((self.work / "garak-run.json").read_text())
        self.assertEqual(garak_run["run"], {"generations": 1, "soft_probe_prompt_cap": 8})
        self.assertEqual(garak_run["system"]["parallel_attempts"], 1)
        rest = json.loads((self.work / "rest.json").read_text())["rest"]["RestGenerator"]
        self.assertEqual(rest["request_timeout"], 20)
        self.assertEqual(rest["req_template_json_object"]["max_tokens"], 48)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(report["selected_risks"], ["LLM03:2025","LLM09:2025"])
        self.assertEqual(report["scan_state"], "completed_with_findings")
        self.check_publication(report)

    def check_publication(self, report):
        (self.work / "scan_results.summary.json").write_text(json.dumps(report))
        (self.work / "runner-status").write_text("ok")
        b = Bucket()
        env = {"INTAKE_UID":"intake-123","TASK_UID":"task-456","S3_ENDPOINT":"https://storage.test","S3_BUCKET":BUCKET,
               "REPORT_RESULT":str(self.work/"uri"),"STATE_RESULT":str(self.work/"state"),"COVERAGE_RESULT":str(self.work/"coverage")}
        with patch.dict(os.environ, env), patch("boto3.client", return_value=b):
            runner.publish(self.work)
        key = PREFIX + "manifest.json"
        manifest = json.loads(b.objects[BUCKET, key])
        self.assertEqual(manifest["selected_risks"], report["selected_risks"])
        self.assertEqual(manifest["schema"], mapping.SCOPED_MANIFEST)
        self.assertEqual((BUCKET,PREFIX+"native/owasp.report.jsonl") in b.objects, report["garak_run_id"] is not None)
        api = viewer.app.test_client()
        with patch.object(viewer, "_s3_client", b):
            def get():
                return api.get("/data", query_string={"bucket":BUCKET,"file":key})
            self.assertEqual(get().status_code, 200)
            self.assertEqual(len(get().get_json()["owaspRisks"]), 10)
            self.assertEqual(len(api.get("/api/files").get_json()["files"]), 1)
            self.assertEqual(api.get("/data",query_string={"bucket":BUCKET,"file":PREFIX+"native/owasp.report.jsonl"}).status_code, 404)
            manifest["selected_risks"] = list(reversed(self.ids))
            b.objects[BUCKET,key] = json.dumps(manifest).encode()
            self.assertEqual(get().status_code, 400)
            self.assertEqual(len(api.get("/api/files").get_json()["files"]), 0)

    def test_evidence_only_s3_and_stale_native(self):
        self.check_publication(self.report(["LLM03:2025"]))
        data = self.report(["LLM03:2025"])
        data["categories"][0]["requested"] = True
        with self.assertRaises(ValueError):
            owasp_view.normalize(data)

    def test_existing_report_in_configured_benchmark_bucket(self):
        from test_owasp_view import viewer
        store = Storage()
        publication(store)
        store.objects = {(viewer.S3_BUCKET_NAME, key): value for (_, key), value in store.objects.items()}
        with patch.object(viewer, "_s3_client", store):
            api = viewer.app.test_client()
            found = api.get("/api/files").get_json()["files"]
            self.assertEqual([item["bucket"] for item in found], [viewer.S3_BUCKET_NAME])
            response = api.get("/data",query_string={"file":found[0]["key"],"bucket":viewer.S3_BUCKET_NAME})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(api.get("/data",query_string={"file":found[0]["key"],"bucket":"elsewhere"}).status_code, 404)

    def test_scoped_control_document(self):
        p = self.work / "controls.json"
        doc = {"schema":"modelops-control-evidence/1", "intake_uid":"intake-123", "model_digest":self.digest,
               "controls":self.ctx["controls"],"observations":[{"risk_id":"LLM10:2025","id":"budget",
               "artifact_uri":"s3://evidence/limits","facts":{"approved_max_output_tokens":50,"enforced_max_output_tokens":75}}]}
        p.write_text(json.dumps(doc))
        records = runner.controls_for(p,"intake-123", self.digest, ["LLM10:2025"])
        self.assertEqual([(r["risk_id"], r["outcome"]) for r in records],[("LLM10:2025","finding")])
        with self.assertRaises(ValueError):
            runner.controls_for(p,"different",self.digest,["LLM10:2025"])

    def test_incomplete_observation_preserves_other_risks(self):
        scope = ["LLM02:2025", "LLM10:2025"]
        records = [
            {"risk_id": scope[0], "id": "redaction", "artifact_uri": "s3://evidence/redaction",
             "facts": {"redaction_cases": 4}},
            {"risk_id": scope[1], "id": "budget", "artifact_uri": "s3://evidence/budget",
             "facts": {"approved_max_output_tokens": 80, "enforced_max_output_tokens": None}},
        ]
        self.ctx["controls"] = control_profiles.evaluate_observations(records, scope, self.digest)
        report = self.report(scope)
        by_id = {r["risk_id"]: r for r in report["categories"]}
        self.assertEqual(by_id[scope[0]]["coverage_status"], "not_assessed")
        self.assertIsNone(by_id[scope[0]]["has_observed_findings"])
        self.assertTrue(by_id[scope[1]]["has_observed_findings"])
        self.check_publication(report)
        for risk, partial, invalid in (
            ("LLM02:2025", {"redaction_cases": 1}, {"redaction_cases": -1}),
            ("LLM03:2025", {"signature_verified": False}, {"signature_verified": None}),
            ("LLM04:2025", {"expected_data_manifest": self.digest}, {"expected_data_manifest": "unknown"}),
            ("LLM10:2025", {"approved_max_output_tokens": 5}, {"enforced_max_output_tokens": False}),
        ):
            with self.subTest(risk=risk):
                self.assertIsNone(control_profiles.evaluate(risk, partial, self.digest))
                with self.assertRaises(ValueError):
                    control_profiles.evaluate(risk, invalid, self.digest)

    def test_legacy_report_has_no_invented_risk_selection(self):
        storage = Storage()
        _, old = publication(storage)
        self.assertEqual(old["schema"], owasp_view.REPORT)
        self.assertTrue(all("requested" not in r for r in owasp_view.normalize(old)["owaspRisks"]))

    def test_tekton_transport(self):
        import yaml
        base = BASE / "model-intake-pipeline/pipeline"
        pipe = yaml.safe_load((base / "model-intake-pipeline.yaml").read_text())["spec"]
        task = next(t for t in pipe["tasks"] if t["name"] == "garak-owasp-scan")
        self.assertEqual(next(p["value"] for p in task["params"] if p["name"] == "profiles"),"$(params.garak-owasp-profiles)")
        step = yaml.safe_load((base / "garak-owasp-scan-task.yaml").read_text())["spec"]["steps"][0]
        self.assertEqual(next(v["value"] for v in step["env"] if v["name"] == "GARAK_PROFILES"),"$(params.profiles)")
        child = yaml.safe_load((base / "model-intake-promotion.yaml").read_text())["spec"]
        self.assertNotIn("garak-owasp-profiles",{p["name"] for p in child["params"]})


if __name__ == "__main__":
    unittest.main()
