"""Run the real reporting command, viewer and promotion gate against loopback HTTPS EvalHub and S3.

Install the repository's viewer requirements and moto[server] in a test environment.
All measurements, jobs and credentials in this script are offline fixtures.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import os
from pathlib import Path
import shlex
import ssl
import subprocess
import sys
import tempfile
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import boto3
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from moto.server import ThreadedMotoServer
import yaml

BASE = Path(__file__).resolve().parents[2]
PIPELINE = BASE / "model-intake-pipeline/pipeline"
WORKER = BASE / "owasp-scan/benchmark_reports.py"
sys.path.insert(0, str(BASE / "results-ui"))
import app as viewer

IDS = ("owasp_llm_top10", "avid", "intents", "quality", "cwe")
DIGEST = "sha256:" + "a" * 64
SRC, OUT = "test-stage", "test-results"
TENANT, OWNER, TOKEN = "test-tenant", "test-producer", "loopback-reader"
JOBS = "/api/v1/evaluations/jobs"


def write_test_certificate(directory):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "loopback-test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(private_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(minutes=30))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(private_key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    (directory / "cert.pem").write_bytes(pem)
    (directory / "key.pem").write_bytes(private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return pem.decode()


class EvalHubFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        server = self.server
        route = urlsplit(self.path)
        server.requests.append(("GET", route.path))
        if self.headers.get("Authorization") != "Bearer " + TOKEN or self.headers.get("X-Tenant") != TENANT:
            return self.send_error(401)
        if route.path == JOBS:
            query = parse_qs(route.query)
            if query.get("tags") != [server.tag] or query.get("owner") != [OWNER]:
                return self.send_error(400)
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query["limit"][0])
            values = list(server.jobs.values())
            obj = {"items": values[offset:offset + limit], "limit": limit, "total_count": len(values)}
        elif route.path in server.jobs:
            obj = server.jobs[route.path]
        else:
            return self.send_error(404)
        raw = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@contextmanager
def evaluation_server(tmp):
    cert = write_test_certificate(tmp)
    server = ThreadingHTTPServer(("127.0.0.1", 0), EvalHubFixture)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp/"cert.pem", tmp/"key.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        server.origin = f"https://127.0.0.1:{server.server_port}"
        yield server, cert
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def populate_jobs(server, case, uid, identifier, count):
    server.tag = f"modelops-{uid}-{identifier}"
    server.jobs, server.requests = {}, []
    for n in range(count):
        job = f"job-{case}-{n}"
        ref = {"id": identifier, "provider_id": "garak-kfp" if identifier == "intents" else "garak",
               "benchmark_index": 0}
        server.jobs[JOBS + "/" + job] = {
            "resource": {"id": job, "owner": OWNER, "tenant": TENANT}, "tags": [server.tag],
            "custom": {"modelops_intake_uid": uid, "modelops_model_digest": DIGEST},
            "benchmarks": [dict(ref, primary_score={"metric": "fixture_test_metric"})],
            "status": {"state": "completed", "benchmarks": [dict(ref, status="completed")]},
            "results": {"benchmarks": [dict(ref, metrics={"fixture_test_metric": 0})]}}


def stage(s3, uid, identifier):
    doc = {"schema": "modelops-garak-benchmark-evidence/1", "status": "completed", "intake_uid": uid,
           "model_digest": DIGEST, "provider_id": "garak", "benchmark_id": identifier, "evaluation_id": "staged",
           "metrics": [{"name": "fixture_test_metric", "value": 0}], "artifact_uri": "s3://test-archive/test.json"}
    s3.put_object(Bucket=SRC, Key=f"modelops/{uid}/garak-benchmarks/input/{identifier}.json",
                  Body=json.dumps(doc).encode())


def get_object(s3, key):
    with s3.get_object(Bucket=OUT, Key=key)["Body"] as stream:
        return stream.read()


def case(s3, endpoint, server, cert, tmp, command, gate, name, identifier, jobs, staged, expected, legacy=False):
    uid = "root-" + name
    task = "task-" + name
    work = tmp / name
    work.mkdir()
    populate_jobs(server, name, uid, identifier, jobs)
    if name == "wrong-digest":
        next(iter(server.jobs.values()))["custom"]["modelops_model_digest"] = "sha256:" + "b" * 64
    if staged:
        stage(s3, uid, identifier)
    env = {"PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
           "PYTHONPATH": os.pathsep.join([str(BASE / "garak-benchmarks"), str(WORKER.parent)]),
           "PYTHONDONTWRITEBYTECODE": "1", "AWS_EC2_METADATA_DISABLED": "true", "AWS_DEFAULT_REGION": "us-east-1",
           "INTAKE_UID": uid, "TASK_UID": task, "MODEL_DIGEST": DIGEST,
           "BENCHMARK_ID": "" if legacy else identifier, "BENCHMARK_IDS": identifier if legacy else "",
           "EVALHUB_READER_URL": server.origin, "EVALHUB_READER_CA": cert, "EVALHUB_READER_TOKEN": TOKEN,
           "EVALHUB_READER_TENANT": TENANT, "EVALHUB_READER_OWNER": OWNER,
           "S3_ENDPOINT": endpoint, "S3_BUCKET": OUT, "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
           "SOURCE_BUCKET": SRC, "SOURCE_ENDPOINT": endpoint, "SOURCE_ACCESS_KEY": "read", "SOURCE_SECRET_KEY": "read",
           "REPORT_RESULT": str(work / "uri"), "STATE_RESULT": str(work / "state")}
    logs = subprocess.run(["sh", "-c", command], env=env, capture_output=True, text=True, timeout=30)
    if expected == "invalid":
        assert logs.returncode != 0 and not (work / "uri").exists(), logs.stdout + logs.stderr
        assert not server.requests and s3.list_objects_v2(Bucket=OUT, Prefix=f"modelops/{uid}/")["KeyCount"] == 0
        return
    assert logs.returncode == 0, logs.stdout + logs.stderr
    assert TOKEN not in logs.stdout + logs.stderr and "BEGIN CERTIFICATE" not in logs.stdout + logs.stderr
    state = (work / "state").read_text()
    want_state = {"evalhub": "complete", "staged": "complete", "missing": "evidence_gaps", "error": "evaluation_error"}
    assert state == want_state[expected], (state, logs.stdout)
    key = f"modelops/{uid}/garak-benchmarks/{task}/manifest.json"
    assert (work / "uri").read_text() == f"s3://{OUT}/{key}"
    manifest = json.loads(get_object(s3, key))
    assert manifest["state"] == state and manifest["selected_benchmarks"] == [identifier]
    assert {item["key"].split("/")[-1] for item in manifest["files"]} == {"summary.json", "report.html"}
    for item in manifest["files"]:
        raw = get_object(s3, item["key"])
        assert item["bytes"] == len(raw) and item["sha256"] == hashlib.sha256(raw).hexdigest()
    response = viewer.app.test_client().get("/data", query_string={"bucket": OUT, "file": key})
    assert response.status_code == 200, response.data[:400]
    row, = response.get_json()["benchmarkRows"]
    assert row["benchmark_id"] == identifier and server.requests[0] == ("GET", JOBS)
    if expected in ("evalhub", "staged"):
        assert row["status"] == "reported" and row["source"] == expected and row["metrics"][0]["value"] == 0, row
        assert row["evaluation_id"] == (f"job-{name}-0" if expected == "evalhub" else "staged")
        if expected == "evalhub":
            assert ("GET", JOBS + "/" + row["evaluation_id"]) in server.requests
            assert row["artifact_uri"] == server.origin + JOBS + "/" + row["evaluation_id"]
    else:
        assert row["status"] == ("evaluation_error" if expected == "error" else "missing")
    decision = subprocess.run(["sh", "-c", gate], env={"BENCHMARK_STATE": state}, capture_output=True, timeout=5)
    assert (decision.returncode == 0) == (state == "complete")
    print(f"{name}: {identifier} -> {expected}, {state}")


def old_report(s3):
    prefix = "modelops/root-old/garak-benchmarks/task-old/"
    info = {"intake_uid": "root-old", "taskrun_uid": "task-old", "model_digest": DIGEST,
            "provider_family": "garak", "selected_benchmarks": ["avid", "cwe"], "state": "evidence_gaps"}
    rows = [{"benchmark_id": name, "status": "missing"} for name in info["selected_benchmarks"]]
    summary = dict(info, schema="modelops-garak-benchmark-report/1", rows=rows)
    files = []
    for filename, raw in (("summary.json", json.dumps(summary).encode()), ("report.html", b"<p>Legacy report</p>")):
        key = prefix + filename
        s3.put_object(Bucket=OUT, Key=key, Body=raw)
        files.append({"key": key, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
    key = prefix + "manifest.json"
    s3.put_object(Bucket=OUT, Key=key,
                  Body=json.dumps(dict(info, schema="modelops-garak-benchmark-manifest/1", files=files)).encode())
    r = viewer.app.test_client().get("/data", query_string={"bucket": OUT, "file": key})
    assert r.status_code == 200 and [row["benchmark_id"] for row in r.get_json()["benchmarkRows"]] == ["avid", "cwe"]


def check():
    task = yaml.safe_load((PIPELINE / "garak-benchmark-reports-task.yaml").read_bytes())
    step, = task["spec"]["steps"]
    command = step["script"].replace("/opt/modelops/benchmark_reports.py", shlex.quote(str(WORKER)))
    assert command != step["script"]
    gate = yaml.safe_load((PIPELINE / "verify-garak-benchmark-result-task.yaml").read_bytes())["spec"]["steps"][0]["script"]
    moto = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    moto.start()
    try:
        address, port = moto.get_host_and_port()
        endpoint = f"http://{address}:{port}"
        s3 = boto3.client("s3", region_name="us-east-1", endpoint_url=endpoint,
                          aws_access_key_id="test", aws_secret_access_key="test")
        for bucket in (OUT, SRC):
            s3.create_bucket(Bucket=bucket)
        with tempfile.TemporaryDirectory() as directory, evaluation_server(Path(directory)) as (fixture, cert), \
                patch.object(viewer, "S3_SECURITY_BUCKET", OUT), patch.object(viewer, "_s3_client", s3):
            for identifier in IDS:
                case(s3, endpoint, fixture, cert, Path(directory), command, gate, "match-" + identifier.replace("_", "-"),
                     identifier, 1, True, "evalhub")
            for params in (("fallback", "quality", 0, True, "staged", True), ("absent", "avid", 0, False, "missing"),
                           ("ambiguous", "intents", 2, True, "error"), ("wrong-digest", "cwe", 1, True, "error"),
                           ("multiple", "quality,cwe", 0, False, "invalid")):
                case(s3, endpoint, fixture, cert, Path(directory), command, gate, *params)
            old_report(s3)
        print("Five singleton IDs, legacy single ID, ambiguous jobs, digest mismatch, fallback, missing, CSV rejection and historical report verified.")
    finally:
        moto.stop()


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    check()
