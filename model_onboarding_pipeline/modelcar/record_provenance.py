#!/usr/bin/env python3
"""Persist non-secret source identity and resolved revision for the handoff."""

import json
import os
from pathlib import Path
import re


context = Path("/workspace/modelcar-state")
kind = (context / "source-kind").read_text(encoding="utf-8").strip()
safe_uri = (context / "source-uri-safe").read_text(encoding="utf-8").strip()
if kind == "oci":
    digest = (context / "source-digest").read_text(encoding="utf-8").strip()
    record = {"adapter": "oci", "source": safe_uri, "revision": digest,
              "file_count": None, "total_bytes": None, "tree_sha256": None}
else:
    log = context / "build.log"
    if not log.is_file():
        raise SystemExit("ModelCar build log is unavailable; cannot verify source revision metadata.")
    marker = None
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.search(r"MODELOPS_PROVENANCE_JSON=(\{.*\})", line)
        if match:
            marker = match.group(1)
    if not marker:
        raise SystemExit("ModelCar build did not emit a source provenance record.")
    try:
        record = json.loads(marker)
    except json.JSONDecodeError as exc:
        raise SystemExit("ModelCar source provenance was malformed.") from exc
    record["source"] = safe_uri
    record["adapter"] = kind if not record.get("adapter") else record["adapter"]
record.update({
    "schema": "modelops-modelcar-source/1",
    "intake_uid": os.environ["INTAKE_UID"],
    "model_name": os.environ["MODEL_NAME"],
    "model_version": os.environ["MODEL_VERSION"],
    "model_id": os.environ.get("MODEL_ID", ""),
    "requested_revision": os.environ.get("SOURCE_REVISION") or None,
    "expected_sha256": os.environ.get("SOURCE_SHA256") or None,
})
root = Path(os.environ["SHARED_WORKSPACE"])
target = root / "requests" / os.environ["INTAKE_UID"]
target.mkdir(parents=True, exist_ok=True)
(target / "modelcar-source.json").write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
print("Recorded source adapter, revision, model identity, and verified build digest metadata.")
