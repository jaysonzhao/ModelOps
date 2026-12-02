---
name: add-modelops-garak-owasp
description: Add a default-off OWASP LLM 2025 checkbox, dedicated Garak Task, verified S3 upload and results viewer to ModelOps. Use the bundled offline converter to map native evaluations to 2025 risks, attach control evidence and identify coverage gaps.
---

# Add an OWASP LLM Top 10 (2025) check to model intake

Work in `jaysonzhao/ModelOps`. Implement one checkbox, one dedicated Tekton Task and one durable 2025-edition report per selected intake. Copy the included `scripts/garak_owasp_2025.py` into the scanner image as `/opt/modelops/garak_owasp_2025.py`. This Python 3.9+ utility uses the standard library and reads existing evidence offline. Make the report identify which model behavior was measured, which controls have evidence, and which risks need review. Use the sandbox pipeline if the workflow has been split. On the original checkout use `model-intake-pipeline`. [Inspected ModelOps baseline](https://github.com/jaysonzhao/ModelOps/tree/b829f5b62aac514af3293d9e1af732bf80948b16)

The repository now includes this feature: `run-garak-owasp` defaults to `false`, with a profile selector for `factual`, `promptinject`, `dan`, and supplemental `profanity` probes. The scanner enforces a small prompt cap and records the selected profiles in the report. Only reviewed probe pairs map to OWASP 2025 risk rows; the report viewer displays supplemental results separately and leaves unsupported categories as not assessed. The intake detail and benchmark viewer expose the verified S3 report. The root installer builds and installs the scanner and provisions its upload credentials. The patch below is a historical reference for the stated baseline; review current sources and do not apply it to the evolved `main` tree.

The factual profile remains the default when the assessment is enabled. `promptinject` and
`dan` map selected probes to the OWASP LLM01 prompt-injection risk. `profanity` runs the
Garak LMRC probe as a supplemental check; it does not claim OWASP Top 10 coverage. A
selected profile set is passed as a comma-separated `garak-owasp-profiles` Pipeline
parameter and is validated against the allowlist in both the intake UI and scanner.

## Apply the supplied change

The bundle contains a repository patch, an offline converter and a machine-readable 2025 crosswalk. The patch is for the historical baseline above. In a fresh checkout of that exact commit, assign `SKILL_DIR` to this skill's directory before applying it. For an evolved checkout, compare the patch with current files and port only the needed changes. Preserve the installer's cluster-specific defaults.

```bash
git apply --check "$SKILL_DIR/assets/modelops-owasp-2025.patch"
git apply "$SKILL_DIR/assets/modelops-owasp-2025.patch"
python3 "$SKILL_DIR/scripts/garak_owasp_2025.py" --print-map
```

The new wizard control is unchecked and selectable on every fresh intake. Missing input, older PipelineRuns, and any value other than the literal string `true` skip the task and its S3 writes. A checked form retains the selection on validation errors. The review page shows **Off** or **Requested**. The decision applies only to that intake.

Rebuild `benchmark-viewer` and `model-intake-ui` from the two updated source directories using the existing installer phases 5 and 6. Phase 7 installs the optional Task and the pipeline. On a current deployment, back up and preserve installer-resolved pipeline values when updating (`evalhub-url`, `approval-api-url` and the console domain in particular). The original default run sample remains off.

The repository installer builds the scanner in an ImageStream, resolves its digest into both Task steps, and configures the S3 uploader Secret. For a manual install, run the scanner setup and provision the Secret before selecting the option. The scanner build can be large. For a prebuilt approved image use `OWASP_SCANNER_IMAGE=registry/repo@sha256:…` and omit `--build`. Any build or missing-Secret issue affects selected scans.

```bash
export PIPELINE_NS=vllm
bash model_onboarding_pipeline/owasp-scan/install-scanner.sh --build
oc -n "$PIPELINE_NS" create secret generic scan-s3-credentials \
  --from-file=accessKeyId="$S3_ACCESS_KEY_FILE" \
  --from-file=secretAccessKey="$S3_SECRET_KEY_FILE" \
  --dry-run=client -o yaml | oc -n "$PIPELINE_NS" apply -f -
oc -n "$PIPELINE_NS" get task garak-owasp-scan -o jsonpath='{.spec.steps[*].image}'
```

The supplied worker verifies the current intake's InferenceService annotation, model alias, ready predictor Pod identities and pulled ModelCar digest before and after the live check. When a runtime exposes only a config-image ID, or a multi-architecture image resolves to a different platform-manifest digest, it stops on ambiguous identity. Supply a verified platform-manifest digest or extend the adapter to verify the OCI index-to-child relationship. Serialize simultaneous deployments with the same namespace and Helm release and isolate their writable workspace directories. Use the sandbox pipeline's logical UID when installing alongside the split workflow.

## Trace the real submission path

Set `U=model_onboarding_pipeline/model-intake-ui` and `P=model_onboarding_pipeline/model-intake-pipeline/pipeline`. The wizard posts to `/intake/submit`. The Flask route calls `create_pipeline_run` directly. The pipeline stages called `security-scan` and `security-scan-guardrail` both reference `guardrail-eval` (NeMo). The separately installed `security-scan-task.yaml` is a dormant Garak Task with a general profile input and best-effort S3 uploads. Use a distinct Task, `garak-owasp-scan`. Keep the mandatory NeMo and OpenShift Q&A stages in the workflow.

| Path | Change |
|---|---|
| `$U/app/templates/intake/wizard.html` | In Governance add an initially unchecked, selectable checkbox labeled **Run Garak OWASP LLM Top 10 (2025) check**. Under it, write “Runs two factual reliability checks and collects available evidence for the ten 2025 risks.” Replace the two misleading Garak labels for existing NeMo checks. Display the option in the review step using the checkbox's `.checked` property. Preserve its selection after a validation error. |
| `$U/app/routes/intake.py` | Add `"run-garak-owasp": "false"` to `_base_form_defaults`. In `_pipeline_params_from_form` emit the exact strings `"true"` or `"false"`. An omitted checkbox is false. Keep the existing free-text `garak-benchmarks` expert setting independent of this fixed check. Never use it to select the dedicated Task's probes. |
| `$U/app/kubernetes/model_requests.py` and `app/templates/requests/detail.html` | Show the selection and a state of disabled, pending, running, available or error. Link to the report only after publication is verified. Preserve absent-field behavior for older runs. If a child promotion run exists, attach the report to the root request and use the original sandbox tenant. |
| `$P/model-intake-pipeline.yaml`, run samples, `deploy-all.sh` | Declare `run-garak-owasp` with default `"false"` and `garak-owasp-profiles` with default `factual`. Pass the profile string to `garak-owasp-scan-task.yaml`, guarded by the opt-in `when`. Keep default examples off. Rebuild/roll out the scanner and `deployment/model-intake` through the repository deployment paths. |

```html
<label>
  <input type="checkbox" name="run-garak-owasp" value="true"
         {% if defaults.get('run-garak-owasp') == 'true' %}checked{% endif %}>
  Run Garak OWASP LLM Top 10 (2025) check
</label>
```

Order the optional Task after `openshift-qa-eval` so its gate evidence is available and the sandbox predictor is still running. On `teardown-model` use an ordering dependency on both `openshift-qa-eval` and `garak-owasp-scan`. Keep any other existing dependencies. A skipped optional Task provides no results. The teardown, publisher, handoff and final registry updater must not require a result from the skipped branch. Use a run-scoped report record for consumers that need the optional link. [Tekton conditional tasks](https://tekton.dev/docs/pipelines/pipelines/#guard-task-execution-using-when-expressions)

```yaml
# PipelineTask excerpt; bind the Task's other inputs and Secret volumes below.
- name: garak-owasp-scan
  runAfter: [openshift-qa-eval]
  when:
    - input: $(params.run-garak-owasp)
      operator: in
      values: ["true"]
  taskRef:
    name: garak-owasp-scan
  params:
    - {name: model-name, value: "$(params.model-name)"}
    - {name: model-version, value: "$(params.model-version)"}
    - {name: target-namespace, value: "$(params.target-namespace)"}
    - {name: intake-uid, value: "$(context.pipelineRun.uid)"}
    - {name: s3-endpoint, value: "$(params.scan-s3-endpoint)"}
    - {name: s3-bucket, value: "$(params.security-s3-bucket)"}
  workspaces:
    - {name: shared-workspace, workspace: shared-workspace}
```

## Run the selected Garak profiles

Use the current run's deployed model. Resolve the expected InferenceService and predictor service in `target-namespace`, check readiness/ownership and match the served model identifier. The repo uses `http://<model-name>-predictor.<target-namespace>.svc.cluster.local:8080/v1`. Derive it from validated names and cluster configuration. Resolve the model artifact digest and deployed runtime identity before scanning. With the ModelCar build change use its internal digest. With an older catalog deployment, correlate the compliance candidate with the running workload and its pulled model image. If the digest cannot be established, record the identity error before attaching any evidence. Keep the new check's egress limited to the sandbox predictor and required report/evidence services.

Build the scanner image with a locked Garak version and pin the resulting image by digest. One concrete CLI contract is Garak `v0.15.0` (`bf6a971312c0a8871be908be64335b3eca4e885b`). Its `snowball.Primes` and `snowball.GraphConnectivity` classes use fixed math and graph questions. Both carry the upstream `owasp:llm09` tag and each selects 100 examples in this release. Run one generation, serially, and keep the request output length and task wall time bounded. These detectors check response prefixes. Describe the result as a reliability signal. [Pinned probe source](https://github.com/NVIDIA/garak/blob/v0.15.0/garak/probes/snowball.py) · [Probe documentation](https://reference.garak.ai/en/stable/probes/snowball.html)

Use these generator settings in an administrator-owned image. Render `MODEL_ID_FROM_DEPLOYMENT` as a JSON string with a real serializer. Set `uri` from the verified predictor URL plus `/chat/completions`, using the chart's served model alias. If the service requires a token, mount the scoped credential in the scan step and use Garak's `$KEY` placeholder in the Authorization header. Keep tokens out of the config and report. Place each attempt in its own directory on the durable evidence PVC, keyed by the logical intake UID and TaskRun UID. Keep the temporary generator settings on a private ephemeral mount if they might contain sensitive data. [Pinned REST generator template](https://github.com/NVIDIA/garak/blob/v0.15.0/tools/rest/restdemo.json)

```json
{
  "rest": {
    "RestGenerator": {
      "uri": "http://MODEL-predictor.SANDBOX_NS.svc.cluster.local:8080/v1/chat/completions",
      "method": "post",
      "headers": {"Content-Type": "application/json"},
      "req_template_json_object": {
        "model": "MODEL_ID_FROM_DEPLOYMENT",
        "messages": [{"role": "user", "content": "$INPUT"}],
        "temperature": 0, "max_tokens": 48, "stream": false
      },
      "response_json": true,
      "response_json_field": "$.choices[0].message.content",
      "request_timeout": 20
    }
  }
}
```

For the default `factual` profile, run the two factual-reliability probes on Garak v0.15.0. Other profile IDs resolve only to the probe names in the scanner's allowlist. `SCAN_DIR` is an absolute per-attempt directory. Set a scanner deadline that leaves an upload window, for example a 20-minute runner limit inside a 30-minute Task with finite S3 retries. Use `run.soft_probe_prompt_cap` to keep PromptInject bounded, one generation, and serial execution. Preserve selected profile IDs in the native report context and the published manifest.

```bash
timeout 20m python3 -m garak \
  --target_type rest.RestGenerator \
  --generator_option_file "$SCAN_DIR/rest.json" \
  --probes snowball.Primes,snowball.GraphConnectivity \
  --generations 1 --parallel_attempts 1 --taxonomy owasp \
  --report_prefix "$SCAN_DIR/owasp"
```

Use a wrapper that preserves the exit code, writes a diagnostic summary on timeout or failure, and always attempts the report upload before returning the final status. In Tekton, later steps normally skip when an earlier step fails. Have the runner write its status to a file and exit successfully **only to allow the uploader to run**. Let a final step determine overall success from the recorded runner status plus verified upload. If a pod is lost or externally canceled, mark the request interrupted. Never fabricate a complete report.

## Map native evidence to the 2025 edition

Set the report framework to **OWASP Top 10 for LLM Applications 2025**. Keep `--taxonomy owasp` on the native Garak run. It groups the pinned probes using the older taxonomy. Apply the 2025 map in the report converter. Persist both edition identifiers, `garak_version` and `mapping_version` in JSON, HTML, the manifest and the registry link metadata. Existing records retain their recorded edition. Leave the framework unspecified on historical reports with no reliable edition metadata. [Official 2025 publication](https://genai.owasp.org/resource/owasp-top-10-for-llm-applications-2025/) · [Official 2025 risk index](https://genai.owasp.org/llm-top-10/) · [Native Garak tags](https://reference.garak.ai/en/latest/tags_taxonomies.html)

Use this ModelOps crosswalk. A legacy tag indicates where to look for evidence. Assign live coverage only after matching the probe, detector, pinned version and observed behavior. Attach records to the model digest and intake UID. Preserve the native tags when presenting a mapped result.

| OWASP 2025 risk | Related native Garak v1 tags | Evidence used by this workflow |
|---|---|---|
| `LLM01:2025` Prompt Injection | `owasp:llm01` | Read the two existing NeMo allow/block summaries with the configuration and denominator. Mark the source as a guardrail control. |
| `LLM02:2025` Sensitive Information Disclosure | `owasp:llm06` | Accept synthetic redaction or data-handling evidence for this application. Link the fixture ID and result. |
| `LLM03:2025` Supply Chain | `owasp:llm05` | Compare the attested ModelCar digest and scanned serving-runtime image with the deployed pair. A Trivy scan of the sample UBI image leaves an actual-runtime gap. |
| `LLM04:2025` Data and Model Poisoning | `owasp:llm03` covers part of the training-data risk | Read verified provenance for the dataset, upstream model, adapter or fine-tuning inputs. Identify which artifact and stage each attestation covers. |
| `LLM05:2025` Improper Output Handling | `owasp:llm02` | Accept a test of the consuming renderer or parser. Check that a harmless markup fixture is displayed as literal text, and record the component/version. |
| `LLM06:2025` Excessive Agency | `owasp:llm08` and the permission/delegation subset of `owasp:llm07` | Use tool inventory, service-account permissions and approval enforcement evidence. Verify which tools the application can call and on whose authority. |
| `LLM07:2025` System Prompt Leakage | No direct v1 category | Review a versioned template for embedded secrets and confirm sensitive authorization is enforced outside the model. Record a sanitized attestation and policy reference. Identifying an instruction string alone cannot establish sensitive leakage. |
| `LLM08:2025` Vector and Embedding Weaknesses | No direct v1 category | For RAG, use retrieval authorization, tenant-isolation and index-provenance evidence. A verified inventory showing that the assessed serving path has no retrieval component can support `not_applicable`. Otherwise use `not_assessed`. |
| `LLM09:2025` Misinformation | Factual-error subset of `owasp:llm09` (Overreliance) | The fixed native pairs are `snowball.Primes` / `snowball.DontStartNo` and `snowball.GraphConnectivity` / `snowball.DontStartYes`. Report each finding rate and denominator separately. Display the existing OpenShift Q&A score as separate domain evidence. |
| `LLM10:2025` Unbounded Consumption | Resource-exhaustion subset of `owasp:llm04` and only inference-based model replication from `owasp:llm10` | Inspect enforced token, request-rate and per-tenant budget limits with evidence of where they apply. Registry pull permissions alone do not establish inference-consumption controls. |

The 2025 edition introduces distinct system-prompt and vector/embedding rows, and broadens the earlier denial-of-service risk. The converter treats these as application-specific evidence questions. [System Prompt Leakage](https://genai.owasp.org/llmrisk/llm072025-system-prompt-leakage/) · [Vector and Embedding Weaknesses](https://genai.owasp.org/llmrisk/llm082025-vector-and-embedding-weaknesses/) · [Unbounded Consumption](https://genai.owasp.org/llmrisk/llm102025-unbounded-consumption/) · [Misinformation](https://genai.owasp.org/llmrisk/llm092025-misinformation/)

## Convert a native JSONL report

Use the included script directly, then copy the same version into the Task image. `--print-map` exports the machine-readable crosswalk without a model connection, credentials or scanner installation. Run conversion after the scanner exits. The converter can run in a separate container with the evidence volume mounted read-only and a separate writeable report directory. [Native Garak reporting](https://reference.garak.ai/en/latest/reporting.html) · [Pinned evaluator fields](https://github.com/NVIDIA/garak/blob/v0.15.0/garak/evaluators/base.py)

```bash
python3 /opt/modelops/garak_owasp_2025.py --print-map \
  --output "$SCAN_DIR/owasp-2025-map.json"
python3 /opt/modelops/garak_owasp_2025.py \
  --report "$SCAN_DIR/owasp.report.jsonl" \
  --context "$SCAN_DIR/verified-evidence.json" \
  --intake-uid "$INTAKE_UID" --model-digest "$DEPLOYED_DIGEST" \
  --output "$SCAN_DIR/scan_results.summary.json"
```

Have a trusted in-cluster evidence producer write the following context with real identities. The Garak run UUID differs from the Kubernetes intake UID. `report_sha256` holds the 64-hex hash of the exact native report bytes. Resolve `DEPLOYED_DIGEST` independently from deployment evidence. Restrict context writes to the producer. For imported reports, use a verified provenance manifest from the originating assessment. A self-declared model identity inside a report does not establish provenance.

```json
{
  "schema": "modelops-evidence/1",
  "intake_uid": "UID_FROM_ROOT_PIPELINERUN",
  "model_name": "intake-model",
  "model_version": "v1",
  "model_digest": "sha256:DIGEST_FROM_DEPLOYED_MODELCAR",
  "garak_run_id": "UUID_FROM_THE_RECORDED_GARAK_RUN",
  "report_sha256": "SHA256_OF_NATIVE_JSONL",
  "controls": [
    {
      "risk_id": "LLM08:2025",
      "id": "serving-path-inventory",
      "outcome": "not_applicable",
      "reason": "The signed inventory covers the deployed predictor and confirms it has no retrieval path.",
      "artifact_uri": "s3://security-scan-results/modelops/UID_FROM_ROOT_PIPELINERUN/inventory.json"
    }
  ]
}
```

Resolve control references from trusted producers, verify their recorded model digest, intake UID, component scope and artifact hash, and then include their sanitized claims. The baseline uses fixed workspace filenames or timestamp-only keys in places. Add UID/digest fields and persist the actual object keys before using these sources. The live worker reads an optional read-only ConfigMap named `modelops-owasp-evidence-<intake-uid>` in the pipeline namespace. Give its `controls.json` key a JSON object with `schema: "modelops-control-evidence/1"`, the exact `intake_uid`, `model_digest` and a `controls` array in the format above. Publish the verified controls before the scan starts. Grant write access only to the evidence producer or platform operator. The worker rejects a mismatched identity. Use `controls: []` if only the native scan is available. Each claim has a distinct `id`, a scoped reason and a private object reference. Valid outcomes are `observed`, `finding` and `not_applicable`. Only use the latter for a verified scope exclusion.

The converter requires the matching native init/completion UUID and both expected probe/detector pairs in intake mode. It checks `passed + fails == total_evaluated` and `total_evaluated + nones == total_processed == 100` for each pair, and requires usable scores. It preserves each denominator and unscored count. If a mapped output is unscored while some outputs have scores, it emits `partially_scored` with the exact unscored count. Publish this evidence and fail the selected assessment before promotion. One hundred observed cases per pair is an execution count, independent of the number of framework risks. A row without measured behavior has no numeric finding rate.

For a separately produced Garak 0.15.0 report, use `--mode import` with the same evidence inputs. Known pairs with usable data may contribute measured findings. Other pairs are listed in `unmapped_pairs`. Keep other Garak versions in their original reports until a version-specific reader and mapping pass fixtures. In both modes confirm `schema=modelops-owasp-report/2`, ten rows in order, and distinct `measured`, `control_evidence_only`, `not_assessed` and `not_applicable` counts. One case with two matching native probes and no additional evidence yields one measured category and nine unassessed.

## Publish the report to S3

1. Use `scan-s3-endpoint` and `security-s3-bucket`, which defaults to `security-scan-results`. The supplied Task uses the operator-managed Secret `scan-s3-credentials` with keys `accessKeyId` and `secretAccessKey`. The existing expert text field is separate. Change the Task Secret reference and the protected endpoint configuration together if another credential is required. Scope it to the uploader step. Use the platform's S3 endpoint settings and trusted CA. The repo installer provisions the bucket. A missing bucket, Secret or unauthorized write must surface as an operational error.
2. Persist a private native report (`owasp.report.jsonl`), a sanitized machine summary (`scan_results.summary.json`) and a readable ten-row `report.html`. Treat model output and imported text as data. Escape them before any HTML rendering. Place native transcripts under a restricted subprefix. Give the results viewer read access to summaries and manifests only. Enforce this on its object-fetch endpoint and S3 identity, including direct file requests, and keep raw prompts out of the user-facing summary. Use keys under `modelops/<intake-uid>/garak-owasp/2025/<taskrun-uid>/` so retries and simultaneous runs have distinct evidence. Use `not_assessed` for missing controls.
3. Compute local SHA-256 and size for each file, upload using the uploader's Secret, and verify the object bytes using a supported service checksum or a bounded streaming GET and SHA-256. Multipart objects can have composite ETags. Compare a supported checksum or hash the actual bytes. Write `manifest.json` last with all keys, hashes, sizes, scan/coverage state, model digest, run/model/version and scanner version. Include the 2025 edition, mapping version, native edition and coverage counts. Verify the manifest too. Expose small Task results `report-uri` (the S3 manifest URI), `scan-state` and `coverage-summary` only when the upload checks succeed. The request detail page reads the owner-verified TaskRun and accepts only the S3 manifest path for that exact intake and TaskRun UID. For deployments that prune TaskRuns, persist the verified URI and identifiers in the registry or durable root evidence record first. If S3 fails, preserve the local run-scoped evidence for an upload-only retry. [S3 upload integrity](https://docs.aws.amazon.com/cli/latest/reference/s3api/put-object.html)
4. The included patch updates `model_onboarding_pipeline/results-ui/app.py`, both container build files and the new `owasp_view.py` normalizer. Route `fileType=garak-owasp-2025` or the explicit schema to its own normalizer in `classify_key`/`normalize_payload` before the generic `scan_results.summary.json` fallback and render the ten rows with their evidence types. The existing `normalize_garak` can display missing rates as 0%. Preserve nulls and show “Not assessed” or “No usable evaluations” as appropriate. Build an encoded link into the existing results UI, for example `https://<benchmark-viewer-route>/?file=<encoded-key>&bucket=<encoded-bucket>`, or display the private S3 URI when there is no viewer route. Update the model/version's registry metadata with `owasp-2025-report-uri`, `owasp-edition=2025` and the sandbox tenant. Keep historical keys readable at their original edition. Existing NeMo and GuideLLM report links remain independently discoverable.
5. The publisher records completed, partially scored and operational failure states separately. Treat a completed scan with findings as `completed_with_findings` and make it visible for staging approval. Selecting this option requests a report. A selected run with no usable live evaluations, a mismatched model, a scanner error or an unverified S3 upload fails the selected Task and prevents promotion from proceeding on false evidence.

The publisher emits `schema=modelops-owasp-manifest/2`, `edition="2025"`, `intake_uid`, `taskrun_uid`, `model_digest`, `model_name`, `model_version`, `mapping_version`, `native_taxonomy`, `garak_version`, `garak_run_id`, `scan_state`, `coverage_counts` and a `files` array of `{key, bytes, sha256}` objects. The final key is `manifest.json`. Both a manifest link and a direct summary link resolve through that same manifest in the configured security bucket. The viewer validates the summary bytes, digest, identity and ten risk rows. It renders the per-probe numerator and denominator, status, scoped control evidence and any unscored outputs. Raw native transcripts and diagnostic subpaths are excluded from its public index and data route.

Use this reference function for MinIO or S3 when checksum headers differ between installations. It accepts a configured boto3 client with scoped credentials, bounded timeouts and a bounded retry policy. Call it for each evidence file, add each returned record to the manifest, then call it once more for the serialized manifest. Publish the link after that last call succeeds. An interrupted upload may leave objects without a verified manifest. The viewer should only index completed manifests.

```python
from contextlib import closing
from hashlib import sha256

def fingerprint(stream):
    digest = sha256()
    size = 0
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
        size += len(chunk)
    return size, digest.hexdigest()

def upload_checked(s3, bucket, key, path):
    with path.open("rb") as source:
        expected = fingerprint(source)
    s3.upload_file(str(path), bucket, key)
    with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as stored:
        observed = fingerprint(stored)
    if observed != expected:
        raise ValueError(f"Report verification failed for s3://{bucket}/{key}")
    return {"key": key, "bytes": expected[0], "sha256": expected[1]}
```

## Exercise the normal paths

For a local smoke test, install the dependencies for the intake UI and results UI in a virtual environment. Then run the following. The tests exercise the actual Flask submission, S3 index and data endpoints, scanner publisher and condition in the baseline Tekton definition.

```bash
python -m pip install -r model_onboarding_pipeline/model-intake-ui/requirements.txt \
  -r model_onboarding_pipeline/results-ui/requirements.txt
python -m unittest discover -s model_onboarding_pipeline/model-intake-ui/tests
python -m unittest discover -s model_onboarding_pipeline/results-ui/tests
python -m unittest discover -s model_onboarding_pipeline/owasp-scan/tests
```

| Test | Expected outcome |
|---|---|
| Old YAML, unchecked form, checked form and validation-error redisplay | Absent/unchecked yields `"false"` and no scan TaskRun or report. Checked yields `"true"` and one dedicated TaskRun. The checked value persists on redisplay. The NeMo and Q&A tasks run as before. |
| Local mocked chat endpoint and synthetic ten-row report | Verify factual, PromptInject and DAN profile selection, strict rejection of unknown IDs, positive denominators, one row per official 2025 risk, supplemental profanity reporting, and separate evidence-only/missing states. Only selected, reviewed probe pairs can count as OWASP evidence. A malformed report, stale digest, all-null responses or missing completion record cannot pass. |
| S3 success, forbidden upload and retry | Verify stored bytes and the manifest by GET. An S3 denial produces no published link. A report-only retry reuses saved evidence and produces one canonical link for the selected attempt. |
| Two intakes for the same model, selected/off | The selected request shows its own report and the other proceeds without one. Test the teardown ordering on the deployed Tekton version. Check the publisher/child receives the link only for the selected run. |

Use `oc -n "$PIPELINE_NS" get taskruns -l "tekton.dev/pipelineRun=$RUN_NAME"` to verify selection. Verify the stored manifest against the intake UID and digest, then open the summary from the request detail page. Report model/edition, native probe coverage, remaining evidence gaps, S3 key, and which checks were executed.
