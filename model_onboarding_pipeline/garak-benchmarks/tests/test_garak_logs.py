"""Operational log archival uses only synthetic byte streams and in-memory API replies."""
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from botocore.exceptions import ClientError

base = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(base / "garak-benchmarks"), str(base / "owasp-scan")]
import garak_logs as logs


class Response(io.BytesIO):
    def __init__(self, data, length=None):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data) if length is None else length)}


class S3:
    def __init__(self):
        self.data = {}
        self.parts = []

    def put_object(self, Key, Body, IfNoneMatch, **kw):
        assert IfNoneMatch == "*"
        if Key in self.data:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.data[Key] = Body.read()

    def get_object(self, Key, **kw):
        return {"Body": io.BytesIO(self.data[Key])}

    def create_multipart_upload(self, **kw):
        return {"UploadId": "upload-1"}

    def upload_part(self, Body, PartNumber, **kw):
        self.parts.append(Body)
        return {"ETag": str(PartNumber)}

    def complete_multipart_upload(self, Key, IfNoneMatch, **kw):
        assert IfNoneMatch == "*"
        self.data[Key] = b"".join(self.parts)


class LogArchiveTest(unittest.TestCase):
    prefix = "modelops/intake/garak-benchmarks/task/"
    labels = dict(app="evalhub", component="evaluation-job", job_id="run-123",
                  provider_id="garak", benchmark_id="quality", benchmark_index="1")

    def setUp(self):
        self.env = {"GARAK_REPORT_NAMESPACE": "vllm", "EVALHUB_READER_TENANT": "vllm", "EVALHUB_READER_TOKEN": "fixture"}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.enterContext(patch.object(logs.ssl, "create_default_context"))
        self.enterContext(patch.object(logs, "configured_reader", return_value=(
            "https://evalhub.invalid/api/v1/evaluations/jobs", None, {}, None, None, 20, 0)))
        self.enterContext(patch.object(logs, "get_stream", side_effect=self.get_stream))
        self.s3 = S3()
        self.calls = []
        self.job = {"metadata": {"namespace": "vllm", "name": "job", "uid": "job-uid", "labels": self.labels}}
        self.pods = [self.pod("pod-a", "uid-a"), self.pod("pod-b", "uid-b")]
        self.pods[1]["status"]["containerStatuses"][0]["restartCount"] = 1
        self.denied = False
        self.replacement = False
        self.native = b"complete native fixture"
        self.native_truncated = False

    def pod(self, name, uid):
        terminated = {"state": {"terminated": {}}}
        return {"metadata": {"name": name, "uid": uid, "namespace": "vllm", "ownerReferences": [
            {"kind": "Job", "apiVersion": "batch/v1", "controller": True, "uid": "job-uid", "name": "job"}]},
            "spec": {"initContainers": [{"name": "init"}], "containers": [{"name": "adapter"}],
                     "ephemeralContainers": [{"name": "observer"}]},
            "status": {"containerStatuses": [dict(terminated, name="adapter")],
                       "initContainerStatuses": [dict(terminated, name="init")],
                       "ephemeralContainerStatuses": [dict(terminated, name="observer")]}}

    def get_stream(self, opener, url, headers):
        path = urlsplit(url).path
        q = parse_qs(urlsplit(url).query)
        self.calls.append((path, q))
        if path.endswith("/jobs"):
            self.assertEqual(dict(x.split("=") for x in q["labelSelector"][0].split(",")), self.labels)
            data = {"items": [self.job], "metadata": {}}
        elif path.endswith("/pods"):
            self.assertEqual(q["labelSelector"], ["job-name=job"])
            if "fieldSelector" in q:
                name = q["fieldSelector"][0].split("=")[1]
                matches = [copy.deepcopy(p) for p in self.pods if p["metadata"]["name"] == name]
                if self.replacement and matches:
                    matches[0]["metadata"]["uid"] = "new-uid"
                data = {"items": matches, "metadata": {}}
            elif "continue" not in q:
                unrelated = self.pod("unrelated", "foreign-uid")
                unrelated["metadata"]["ownerReferences"][0]["uid"] = "another-job"
                data = {"items": [unrelated] + self.pods[:1], "metadata": {"continue": "next"}}
            else:
                data = {"items": self.pods[1:], "metadata": {}}
        elif path.endswith("/log"):
            self.assertNotIn("unrelated", path)
            self.assertEqual(set(q) - {"container", "timestamps", "previous"}, set())
            if self.denied and q["container"] == ["adapter"]:
                raise logs.SourceError("access_denied")
            return Response((path + "/" + q["container"][0] + q.get("previous", [""])[0]).encode() * 24000)
        else:
            self.assertEqual(path, "/api/v1/evaluations/jobs/run-123/benchmarks/1/logs")
            self.assertEqual(q["tail_lines"], ["-1"])
            response = Response(self.native)
            if self.native_truncated:
                response.headers["X-Log-Truncated"] = "true"
            return response
        return Response(json.dumps(data).encode())

    def archive(self):
        return logs.archive_logs(self.s3, "private", self.prefix, "run-123", "quality", "garak", 1)

    def test_all_retained_streams_pagination_owner_and_immutable_retry(self):
        result = self.archive()
        self.assertEqual((result["status"], result["issues"]), ("complete", []))
        self.assertEqual(len(result["streams"]), 7)
        for item in result["streams"]:
            raw = self.s3.data[item["key"]]
            self.assertEqual(item["bytes"], len(raw))
            self.assertEqual(item["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(item["sourceBytes"], len(gzip.decompress(raw)))
        self.assertEqual(self.archive(), result)
        self.s3.data[result["streams"][0]["key"]] = b"different prior object"
        with self.assertRaisesRegex(RuntimeError, "integrity"):
            self.archive()

    def test_partial_native_fallback_when_sidecar_succeeds(self):
        self.denied = True
        self.native_truncated = True
        result = self.archive()
        self.assertEqual(result["status"], "partial")
        self.assertTrue({"access_denied", "evalhub_adapter_snapshot", "evalhub_truncated"}
                        <= {i["reason"] for i in result["issues"]})
        self.assertEqual(gzip.decompress(self.s3.data[self.prefix + "logs/evalhub-api/adapter/current.log.gz"]), self.native)

    def test_identity_and_rotation_gaps(self):
        self.pods[0]["status"]["containerStatuses"][0]["restartCount"] = 3
        self.assertIn("previous_rotated", [i["reason"] for i in self.archive()["issues"]])
        self.s3.data.clear()
        self.replacement = True
        self.native = b""
        result = self.archive()
        self.assertEqual((result["status"], self.s3.data), ("unavailable", {}))
        self.assertIn("identity_mismatch", [i["reason"] for i in result["issues"]])
        self.job["metadata"]["annotations"] = {"eval-hub.github.io/job_id": "some-other-run"}
        self.calls.clear()
        self.archive()
        self.assertFalse(any(path.endswith(("/pods", "/log")) for path, _ in self.calls))

    def test_short_read_and_large_verified_multipart_upload(self):
        response = Response(b"partial bytes", length=140)
        meta, complete = logs.save_stream(response, self.s3, "private", "partial")
        self.assertFalse(complete)
        self.assertEqual(meta["sourceBytes"], 13)
        with patch.object(logs, "CHUNK", 1024):
            body = os.urandom(100000)
            meta, complete = logs.save_stream(Response(body), self.s3, "private", "large")
        self.assertTrue(complete)
        self.assertGreater(len(self.s3.parts), 1)
        self.assertEqual(gzip.decompress(self.s3.data["large"]), body)
        self.assertEqual(meta["sha256"], hashlib.sha256(self.s3.data["large"]).hexdigest())

    def test_namespace_mismatch_disables_all_lookups(self):
        with patch.dict(os.environ, GARAK_REPORT_NAMESPACE="other"):
            self.assertEqual(self.archive()["issues"], [{"reason": "namespace_mismatch"}])
        self.assertEqual(self.calls, [])
