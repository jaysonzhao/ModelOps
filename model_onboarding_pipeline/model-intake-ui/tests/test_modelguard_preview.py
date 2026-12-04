import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import kubernetes  # noqa: F401
except ModuleNotFoundError:
    # The local suite only exercises Flask routes and service validation; it
    # never calls a Kubernetes API. The production image installs the package.
    kubernetes_stub = types.ModuleType("kubernetes")
    kubernetes_stub.__path__ = []
    client_stub = types.ModuleType("kubernetes.client")
    client_stub.__path__ = []
    exceptions_stub = types.ModuleType("kubernetes.client.exceptions")
    exceptions_stub.ApiException = type("ApiException", (Exception,), {})
    config_stub = types.ModuleType("kubernetes.config")
    config_stub.ConfigException = type("ConfigException", (Exception,), {})
    kubernetes_stub.client = client_stub
    kubernetes_stub.config = config_stub
    sys.modules.update({
        "kubernetes": kubernetes_stub,
        "kubernetes.client": client_stub,
        "kubernetes.client.exceptions": exceptions_stub,
        "kubernetes.config": config_stub,
    })

from app import create_app
from app.services import modelguard


MODEL_ID = "meta-llama/Llama-3.1-8B"
ORIGIN = "https://intake.example.test"


def llama_preview_report():
    findings = [
        ("info", "restricted_uses_notice", "Review restricted use categories."),
        ("warning", "attribution_required", "Include the required attribution."),
        ("warning", "pass_through_obligation", "Pass through the license terms."),
        ("warning", "distribution_restriction", "Include required distribution terms."),
    ]
    issues = [{
        "modelId": MODEL_ID,
        "modelName": "Llama-3.1-8B",
        "licenseId": "llama-3.1-community",
        "licenseName": "Llama 3.1 Community License",
        "severity": severity,
        "category": category,
        "message": message,
        "recommendation": "Review the applicable model license terms.",
        "filePath": "model.py",
        "line": 2,
    } for severity, category, message in findings]
    return {
        "status": "completed",
        "scan": {
            "timestamp": "2026-12-04T01:00:00.000Z",
            "directory": "modelguard-preview",
            "config": {
                "useCase": "commercial", "mau": 500000,
                "outputFormat": "json", "directory": "modelguard-preview", "failOn": "error",
            },
            "models": [{
                "id": MODEL_ID, "name": "Llama-3.1-8B", "source": "huggingface",
                "filePath": "model.py", "line": 2, "confidence": "high",
                "resolvedLicense": "llama-3.1-community",
            }],
            "issues": issues,
            "summary": {"totalModels": 1, "compliant": 0, "warnings": 1, "violations": 0},
        },
        "provenance": {
            "mode": "model-id-preview",
            "sourceRevision": "b11b29e33055c5b1755c3c0c5b1eae8b5287e04b",
            "overlayRevision": "1" * 40,
            "licenseDatabaseSha256": "a" * 64,
        },
    }


class ModelGuardInputTests(unittest.TestCase):
    def test_valid_request_preserves_missing_and_zero_mau(self):
        base = {"model_id": "a/b", "use_case": "commercial"}
        self.assertEqual(modelguard.build_request(base), base)
        self.assertEqual(modelguard.build_request({**base, "mau": 0})["mau"], 0)

    def test_rejects_noncanonical_ids_and_unknown_fields(self):
        base = {"model_id": MODEL_ID, "use_case": "commercial"}
        for model_id in (
            "gpt2", "org/model/tree/main", "https://huggingface.co/org/model", "org/../model",
            "org/model--bad", "org/model.git", "org/model;id", "org/model\n",
        ):
            with self.subTest(model_id=model_id), self.assertRaises(modelguard.LicenseCheckError):
                modelguard.build_request({**base, "model_id": model_id})
        with self.assertRaises(modelguard.LicenseCheckError):
            modelguard.build_request({**base, "extra": "ignored"})

    def test_rejects_invalid_use_cases_and_mau(self):
        base = {"model_id": MODEL_ID, "use_case": "commercial"}
        for value in (True, 1.5, -1, 2**53, "500000"):
            with self.subTest(mau=value), self.assertRaises(modelguard.LicenseCheckError):
                modelguard.build_request({**base, "mau": value})
        with self.assertRaises(modelguard.LicenseCheckError):
            modelguard.build_request({**base, "use_case": "unknown"})

    def test_validates_full_native_issues_and_rejects_zero_model_reports(self):
        expected = {"model_id": MODEL_ID, "use_case": "commercial", "mau": 500000}
        report = modelguard.validate_report(llama_preview_report(), expected)
        self.assertEqual(len(report["scan"]["issues"]), 4)
        self.assertEqual(report["scan"]["summary"]["warnings"], 1)
        report["scan"]["models"] = []
        with self.assertRaises(modelguard.LicenseCheckError):
            modelguard.validate_report(report, expected)

    def test_rejects_inconsistent_native_counts_and_absolute_paths(self):
        expected = {"model_id": MODEL_ID, "use_case": "commercial", "mau": 500000}
        report = llama_preview_report()
        report["scan"]["summary"]["warnings"] = 0
        with self.assertRaises(modelguard.LicenseCheckError):
            modelguard.validate_report(report, expected)
        report = llama_preview_report()
        report["scan"]["models"][0]["filePath"] = "/tmp/model.py"
        with self.assertRaises(modelguard.LicenseCheckError):
            modelguard.validate_report(report, expected)

    def test_proxy_uses_secret_header_and_never_follows_redirects(self):
        class FakeSocket:
            def settimeout(self, _seconds):
                pass

        class FakeResponse:
            def __init__(self, status, body, content_type="application/json"):
                self.status = status
                self.body = body
                self.offset = 0
                self.content_type = content_type

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def getheader(self, name, default=None):
                return self.content_type if name == "Content-Type" else default

            def read1(self, limit):
                data = self.body[self.offset:self.offset + limit]
                self.offset += len(data)
                return data

        class FakeConnection:
            def __init__(self, response, *_args, **_kwargs):
                self.response = response
                self.sock = FakeSocket()
                self.calls = []

            def connect(self):
                pass

            def request(self, method, path, body, headers):
                self.calls.append((method, path, body, headers))

            def getresponse(self):
                return self.response

            def close(self):
                pass

        payload = {"model_id": MODEL_ID, "use_case": "commercial", "mau": 500000}
        with tempfile.TemporaryDirectory() as folder:
            token_file = Path(folder) / "token"
            token_file.write_text("mg_unit_test_fixture\n")
            response = FakeResponse(200, json.dumps(llama_preview_report()).encode())
            connection = FakeConnection(response)
            with patch.object(modelguard.http.client, "HTTPConnection", return_value=connection):
                result = modelguard.check_license(
                    "http://modelguard.modellic.svc.cluster.local/api/license-check",
                    "20", str(token_file), "", payload,
                )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(connection.calls[0][3]["Authorization"], "Bearer mg_unit_test_fixture")

            redirect = FakeConnection(FakeResponse(302, b"", "text/html"))
            with patch.object(modelguard.http.client, "HTTPConnection", return_value=redirect):
                with self.assertRaises(modelguard.LicenseCheckError) as caught:
                    modelguard.check_license(
                        "http://modelguard.modellic.svc.cluster.local/api/license-check",
                        "20", str(token_file), "", payload,
                    )
            self.assertEqual(caught.exception.code, "MODELGUARD_UNAVAILABLE")
            self.assertEqual(len(redirect.calls), 1)


class ModelGuardIntakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = tempfile.TemporaryDirectory()
        db_path = str(Path(cls.db.name) / "intake.db")
        with patch.dict(os.environ, {"DB_PATH": db_path}), \
             patch("app.services.approval_service.DB_PATH", db_path):
            cls.app = create_app()
        cls.app.config.update(INTAKE_PUBLIC_ORIGIN=ORIGIN)
        cls.app.config["TESTING"] = True
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.db.cleanup()

    def test_foldout_is_closed_and_separate_from_pipeline_fields(self):
        response = self.client.get("/intake/llm-model/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('<details id="modelguard-preview"', html)
        self.assertNotIn('<details id="modelguard-preview" open', html)
        self.assertLess(html.index("configiq-preview"), html.index("modelguard-preview"))
        self.assertLess(html.index("modelguard-preview"), html.index("wizard-next"))
        self.assertIn('id="modelguard-inputs"', html)
        self.assertIn("js/modelguard.js", html)
        preview = html[html.index('<details id="modelguard-preview"'):html.index("</details>", html.index('<details id="modelguard-preview"'))]
        self.assertNotRegex(preview, r'\bname="(?:modelguard|license)[^"]*"')

    def test_same_origin_manual_check_and_non_browser_policy(self):
        report = llama_preview_report()
        with patch.object(modelguard, "check_license", return_value=report) as check:
            result = self.client.post(
                "/intake/llm-model/modelguard/check",
                json={"model_id": MODEL_ID, "use_case": "commercial", "mau": 500000},
                headers={"Origin": ORIGIN},
            )
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(len(result.get_json()["scan"]["issues"]), 4)
            self.assertEqual(check.call_count, 1)

            cross_origin = self.client.post(
                "/intake/llm-model/modelguard/check",
                json={"model_id": MODEL_ID, "use_case": "commercial"},
                headers={"Origin": "https://attacker.example"},
            )
            self.assertEqual(cross_origin.status_code, 403)
            self.assertEqual(check.call_count, 1)

            non_browser = self.client.post(
                "/intake/llm-model/modelguard/check",
                json={"model_id": MODEL_ID, "use_case": "commercial"},
            )
            self.assertEqual(non_browser.status_code, 200)
            self.assertEqual(check.call_count, 2)

    def test_rejects_large_invalid_and_non_json_requests_without_checking(self):
        with patch.object(modelguard, "check_license") as check:
            large = self.client.post(
                "/intake/llm-model/modelguard/check", data=b" " * 4097,
                content_type="application/json", headers={"Origin": ORIGIN},
            )
            invalid = self.client.post(
                "/intake/llm-model/modelguard/check", data=b"[]",
                content_type="application/json", headers={"Origin": ORIGIN},
            )
            not_json = self.client.post(
                "/intake/llm-model/modelguard/check", data="{}",
                content_type="text/plain", headers={"Origin": ORIGIN},
            )
            self.assertEqual((large.status_code, invalid.status_code, not_json.status_code), (400, 400, 400))
            check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
