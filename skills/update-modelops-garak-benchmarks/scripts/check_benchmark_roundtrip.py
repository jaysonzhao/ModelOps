"""Publish every benchmark selection to a local HTTP S3 fixture, then open it with the results viewer."""
import argparse
import hashlib
import itertools
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

import boto3
from moto.server import ThreadedMotoServer
import yaml


def check(checkout):
    base = checkout / "model_onboarding_pipeline"
    sys.path.insert(0, str(base / "results-ui"))
    import app as viewer
    ids = ("owasp_llm_top10", "avid", "intents", "quality", "cwe")
    intake, digest = "fixture-root", "sha256:" + "1" * 64
    taskfile = base / "model-intake-pipeline/pipeline/garak-benchmark-reports-task.yaml"
    step = yaml.safe_load(taskfile.read_text())["spec"]["steps"][0]
    worker = base / "owasp-scan/benchmark_reports.py"
    import shlex
    command = step["script"].replace("/opt/modelops/benchmark_reports.py", shlex.quote(str(worker)))
    assert command != step["script"]
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    try:
        endpoint = "http://%s:%d" % server.get_host_and_port()
        auth = {"aws_access_key_id":"offline-access", "aws_secret_access_key":"offline-secret", "region_name":"us-east-1"}
        s3 = boto3.client("s3", endpoint_url=endpoint, **auth)
        src, out = "fixture-input", "fixture-published"
        for bucket in [src, out]:
            s3.create_bucket(Bucket=bucket)
        for index, key in enumerate(ids):
            sample = {"schema":"modelops-garak-benchmark-evidence/1", "status":"completed",
                      "intake_uid":intake, "model_digest":digest, "provider_id":"garak-kfp" if key=="intents" else "garak",
                      "benchmark_id":key, "evaluation_id":"fixture-" + key, "metrics":[{"name":"fixture_metric", "value":index}],
                      "artifact_uri":"s3://fixture-audit/" + key + ".json"}
            s3.put_object(Bucket=src, Key=f"modelops/{intake}/garak-benchmarks/input/{key}.json",Body=json.dumps(sample))
        scopes = [s for n in range(1,6) for s in itertools.combinations(ids,n)]
        with tempfile.TemporaryDirectory() as tmp, patch.object(viewer,"_s3_client",s3), patch.object(viewer,"S3_SECURITY_BUCKET",out):
            api = viewer.app.test_client()
            for index, scope in enumerate([*scopes,ids],1):
                if index == 32:
                    s3.delete_object(Bucket=src, Key=f"modelops/{intake}/garak-benchmarks/input/avid.json")
                task = f"fixture-{index}"
                env=dict(os.environ, PATH=str(Path(sys.executable).parent)+os.pathsep+os.defpath, AWS_EC2_METADATA_DISABLED="true",
                         NO_PROXY="127.0.0.1,localhost", AWS_DEFAULT_REGION="us-east-1",
                         INTAKE_UID=intake, TASK_UID=task, MODEL_DIGEST=digest, BENCHMARK_IDS=",".join(reversed(scope)),
                         SOURCE_BUCKET=src,SOURCE_ENDPOINT=endpoint,SOURCE_ACCESS_KEY="offline-access",SOURCE_SECRET_KEY="offline-secret",
                         S3_BUCKET=out,S3_ENDPOINT=endpoint,AWS_ACCESS_KEY_ID="offline-access",AWS_SECRET_ACCESS_KEY="offline-secret",
                         STATE_RESULT=tmp+"/state",REPORT_RESULT=tmp+"/uri", PUBLISH_SECRET_NAME="fixture-publish")
                subprocess.run(["sh","-c",command],env=env,check=True,timeout=40)
                uri = urlsplit(Path(env["REPORT_RESULT"]).read_text())
                key = uri.path.lstrip("/")
                assert uri.netloc==out and key==f"modelops/{intake}/garak-benchmarks/{task}/manifest.json"
                expected_state = "evidence_gaps" if index == 32 else "complete"
                assert Path(env["STATE_RESULT"]).read_text()==expected_state
                manifest=json.loads(s3.get_object(Bucket=out,Key=key)["Body"].read())
                assert manifest["state"]==expected_state and manifest["selected_benchmarks"]==list(scope)
                for record in manifest["files"]:
                    data=s3.get_object(Bucket=out,Key=record["key"])["Body"].read()
                    assert len(data)==record["bytes"] and hashlib.sha256(data).hexdigest()==record["sha256"]
                response=api.get("/data",query_string={"bucket":out,"file":key})
                assert response.status_code==200, response.data[:200]
                rows=response.get_json()["benchmarkRows"]
                assert [r["benchmark_id"] for r in rows]==list(scope)
                for row in rows:
                    benchmark=row["benchmark_id"]
                    if index==32 and benchmark=="avid":
                        assert row["status"]=="missing"
                    else:
                        assert row["provider_id"]==("garak-kfp" if benchmark=="intents" else "garak")
                        assert row["evaluation_id"]=="fixture-"+benchmark
                        assert row["metrics"][0]["value"]==ids.index(benchmark)
        print("Verified 31 selections and one mixed missing/reported case over HTTP, including manifest hashes and viewer rows.")
    finally:
        server.stop()


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout",type=Path)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    check(parser.parse_args().checkout.resolve())
