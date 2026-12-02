# Supplying per-intake OWASP control evidence

The OWASP scanner reads `controls.json` from an optional ConfigMap named
`modelops-owasp-evidence-<root PipelineRun UID>` in the namespace that owns the
root PipelineRun. The intake UI, Pipeline, and scanner do not create evidence
records. A trusted workload owner, operator, or external verifier must prepare
and supply the file from measurements verified for that intake. The example
measurements in the ZIP are synthetic and are for offline tests only; do not
apply them to a live cluster.

## When to create it

Start the opted-in intake and record the root `model-intake-pipeline` PipelineRun
name and UID. Wait for the sandbox InferenceService and predictor to become
Ready. Before the `garak-owasp-scan` TaskRun starts, collect the ModelCar digest
actually pulled by every ready predictor replica, prepare `controls.json`, and
create the ConfigMap in the PipelineRun's namespace. The control-evidence volume
is mounted read-only and optional. If the ConfigMap or a complete observation is
missing when the scan runs, the selected control risk is published as an
evidence gap. Adding the ConfigMap after publication does not update that
report; submit a new intake to assess later evidence.

The pipeline runs OpenShift Q&A before the optional OWASP task, but it does not
pause to wait for a human to create the ConfigMap. Arrange for the trusted
verifier to watch the new PipelineRun and complete this step before the OWASP
TaskRun is created. If the evidence is not ready in time, leave the record out
and rely on the report's evidence-gap status.

## Bind the file to this run and pulled ModelCar

Set `PIPELINE_NS` to the namespace where the root PipelineRun runs, and set
`RUN_NAME`, `SANDBOX_NS`, and `MODEL_NAME` to this intake's values:

```bash
PIPELINE_NS=vllm
RUN_NAME='<root PipelineRun name>'
SANDBOX_NS='<sandbox namespace>'
MODEL_NAME='<model name>'

INTAKE_UID=$(oc -n "$PIPELINE_NS" get pipelineruns.tekton.dev "$RUN_NAME" \
  -o jsonpath='{.metadata.uid}')
```

Read the model image URI from the ready InferenceService. The following command
prints the pulled `sha256:` digest for the ModelCar image in every ready
predictor pod, and fails if any ready pod cannot be matched or the replicas
disagree:

```bash
MODEL_URI=$(oc -n "$SANDBOX_NS" get inferenceservices.serving.kserve.io "$MODEL_NAME" \
  -o jsonpath='{.spec.predictor.model.storageUri}')
MODELCAR_IMAGE=${MODEL_URI#oci://}
oc -n "$SANDBOX_NS" get pods \
  -l "serving.kserve.io/inferenceservice=$MODEL_NAME" -o json |
  MODELCAR_IMAGE="$MODELCAR_IMAGE" python3 -c '
import json, os, sys
pods = json.load(sys.stdin).get("items", [])
digests = set()
matched_pods = 0
for pod in pods:
    conditions = (pod.get("status") or {}).get("conditions", [])
    if not any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions):
        continue
    spec = pod.get("spec") or {}
    status = pod.get("status") or {}
    containers = (spec.get("initContainers") or []) + (spec.get("containers") or [])
    names = {c["name"] for c in containers if c.get("image") == os.environ["MODELCAR_IMAGE"]}
    states = (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or [])
    pulled = {s.get("imageID", "").rsplit("@", 1)[-1] for s in states
              if s.get("name") in names and "@sha256:" in s.get("imageID", "")}
    if len(pulled) != 1:
        raise SystemExit("Could not find one pulled ModelCar digest for ready pod " + pod["metadata"]["name"])
    matched_pods += 1
    digests.update(pulled)
if not matched_pods or len(digests) != 1:
    raise SystemExit("No ready ModelCar pods, or ready replicas have different digests")
print(next(iter(digests)))
'
```

Use that exact `sha256:<64 lowercase hex>` value as the top-level
`model_digest`. Do not substitute a mutable tag, the source Hugging Face
revision, or a registry tag. The scanner independently discovers the ready
predictor pods and rejects evidence whose intake UID or digest differs from the
live deployment.

Start from [`controls.template.json`](controls.template.json). It contains no
measurements. Add only verified records for the selected control risks. Keep
the JSON top-level `schema` as `modelops-control-evidence/1`, set `intake_uid`
to the root PipelineRun UID, and set `model_digest` to the pulled ModelCar
digest. Measurements belong under `observations`; verified attestations can be
listed under `controls`. A complete observation also needs a distinct `id` and
an `artifact_uri` to a sanitized review record.

| Selected risk | Required facts in `observations[].facts` |
|---|---|
| LLM01:2025 | `isolation_cases`, `boundary_violations` |
| LLM02:2025 | `redaction_cases`, `unredacted_cases` |
| LLM03:2025 | `signature_verified`, `attested_model_digest` |
| LLM04:2025 | `expected_data_manifest`, `observed_data_manifest` |
| LLM05:2025 | `output_handling_cases`, `unsafe_cases` |
| LLM06:2025 | `reviewed_actions`, `unapproved_actions` |
| LLM07:2025 | `templates_reviewed`, `templates_with_secrets` |
| LLM08:2025 | `retrieval_cases`, `cross_tenant_cases` |
| LLM09:2025 | No control observation. Garak scores `snowball.Primes` and `snowball.GraphConnectivity`. |
| LLM10:2025 | `approved_max_output_tokens`, `enforced_max_output_tokens` |

Count-based observations need a positive denominator and a nonnegative affected
count no larger than the denominator. Digest facts need lowercase `sha256:`
digests. For LLM10, explicit `null` means a verified absence of an enforced
ceiling; omit the field if it was not measured. Omit incomplete observations so
the report accurately shows an evidence gap. The full field definitions and
evaluation rules are in [`control_profiles.py`](control_profiles.py).

Create the ConfigMap only after verifying the file and before the scan TaskRun
starts. `oc create` fails rather than replacing an existing run's evidence:

```bash
oc -n "$PIPELINE_NS" create configmap \
  "modelops-owasp-evidence-${INTAKE_UID:?root PipelineRun UID required}" \
  --from-file=controls.json=./controls.json
```

With all ten selected, two successful factual checks, and no control records,
expect one measured LLM09 row and nine selected evidence gaps. With only LLM03
and LLM06 selected and no records, expect two selected evidence gaps and eight
unselected rows. A risk outside the requested scope is not treated as a failed
or missing control.

After the scan TaskRun finishes, its `report-uri` result identifies the
published manifest. The evidence is assessed as it existed at scan time; do not
edit an already published report to backfill measurements.
