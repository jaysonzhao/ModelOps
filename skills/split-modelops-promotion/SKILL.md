---
name: split-modelops-promotion
description: Split the ModelOps Tekton onboarding pipeline into sandbox publication and staging promotion. Automatically start one promotion PipelineRun after a verified registry upload and carry the effective inputs, workspace, evidence and approval identity across the split.
---

# Split ModelOps sandbox and promotion

Implement two `tekton.dev/v1` Pipeline definitions in `jaysonzhao/ModelOps`. Keep `model-intake-pipeline` as the public entry point for the intake UI and existing PipelineRun YAML. Name the second definition `model-intake-promotion`. Run both in the pipeline namespace. The staging and MaaS *workloads* still use their configured namespaces. The linked `b829f5b` tree is a historical design reference; inspect the current checkout for the active contract.

Current runtime invariant: the publisher must verify both the requested version tag and digest-qualified Quay reference against the prepared ModelCar digest before emitting handoff results. It fails closed if `<model-name>:<model-version>` already names a different digest. A benchmark/report Task may have completed before this publication failure, but the dispatcher must not create a promotion PipelineRun from that failed intake. Use a new version for changed contents; never weaken digest checks or overwrite a prior version to bypass the boundary.

## Inventory the real boundary

From the checkout, set `P=model_onboarding_pipeline/model-intake-pipeline/pipeline`. Inspect both sample runs, `deploy-all.sh`, and `model_onboarding_pipeline/model-intake-ui/app/{config.py,routes/intake.py,kubernetes/model_requests.py}`. Run this inventory **before** moving tasks. The inspected revision has 80 declared inputs and 54 distinct pipeline parameters referenced from `gpu-advisor-staging` onward. Use the checkout's results when it has evolved.

```bash
python3 - "$P" <<'PY'
import pathlib, re, sys, yaml
p = pathlib.Path(sys.argv[1])
spec = yaml.safe_load((p / "model-intake-pipeline.yaml").read_text())["spec"]
tasks = spec["tasks"]
cut = next(i for i, t in enumerate(tasks) if t["name"] == "gpu-advisor-staging")
declared = {x["name"] for x in spec["params"]}
used = set(re.findall(r"\$\(params\.([\w-]+)\)", yaml.safe_dump(tasks[cut:])))
print("Intake parameters:", len(declared), "Promotion inputs in the original:", len(used))
for task in tasks[cut:]:
    print(task["name"], "<-", task.get("runAfter", []))
print("Promotion input names:", ", ".join(sorted(used)))
assert used <= declared, sorted(used - declared)
for path in sorted(p.glob("model-intake-pipelinerun*.yaml")):
    supplied = {x["name"] for x in yaml.safe_load(path.read_text())["spec"].get("params", [])}
    print(path.name, "extra sample inputs:", sorted(supplied - declared))
PY
```

| Definition | Tasks and ordering |
|---|---|
| A · `model-intake-pipeline` | Prepare or resolve one immutable ModelCar, run `compliance-artifact-scan`, `gpu-advisor-sandbox`, `apply-gpu-sharing-sandbox`, `deploy-model`, both existing NeMo stages and `openshift-qa-eval`. Complete any enabled sandbox checks, release the sandbox via `teardown-model`, publish the exact candidate, verify the external digest and write the handoff. The sandbox tear-down task must verify the predictor is gone and propagate Kubernetes errors. |
| B · `model-intake-promotion` | Begin with `gpu-advisor-staging`. Keep `wait-for-approval`, `apply-gpu-sharing-staging` and `deploy-model-staging` in order. `grant-model-access` and `benchmark` are sibling tasks after the staging deployment. Follow `benchmark` with `upload-guide-llm-results` and `register-model-and-results`. Preserve the existing `when` on optional `deploy-maas` after registry update. A rejected approval stops deployment. |

Remove only the cross-boundary `runAfter: [teardown-model]` from the staging advisor. Preserve each existing in-pipeline `runAfter`, `when`, `retries`, task timeout and workspace dependency. Do not activate the dormant LM Eval example tasks in this refactor.

**Standalone publishing.** If `prepare-modelcar` and `publish-modelcar` already exist, reuse their outputs. On the original checkout, implement a small resolver for the existing prebuilt OCI input and the original catalog fallback. Resolve at the start and give the exact digest to compliance and sandbox deploy. Retain that reference until teardown. Add a publisher that uses a namespaced ConfigMap `modelcar-publishing/repository` and a `kubernetes.io/dockerconfigjson` Secret `modelcar-export-auth`. Copy using `skopeo copy --all --preserve-digests` with independent source/destination authfiles, then re-read both the destination tag and digest manifest and compare SHA-256 to the scanned source. The validated destination pull spec must include the destination repository and digest. Preserve all custom Helm values while enforcing that digest in the early `valuesContent` code path. This lets an existing OCI catalog run use the split without installing a model downloader.

## Freeze the promotion inputs

Keep A's original public input names, types and effective defaults so both the wizard and CLI can submit a full request. Derive B's allowlist by walking the moved Tasks in the checked-out definition. Capture the *effective* A values when Tekton resolves A, including installer-discovered defaults and intentionally empty strings. Reading just `PipelineRun.spec.params` loses defaulted values. Reading the live Pipeline again after the upload can pick up a newer chart, runtime or approval policy.

| Contract group | Original inputs to preserve or translate |
|---|---|
| Identity and destination | `model-id`, `model-name`, `model-version`, `requested-by`, `staging-namespace`. Set B's `modelcar-image` **only** from A's `published-modelcar-ref`. Keep the source/tokenizer identity distinct. The existing Helm release is bound to `model-name` even though A also declares `release-name`. |
| GPU advisor and sharing | `context-length`, `concurrency`, `gpu-isolation-policy`, `allow-mig`, `allow-time-slicing`, `gpu-operator-namespace`, `clusterpolicy-name`, `time-slicing-configmap`, `max-time-slices`, `advisor-endpoint`, `advisor-secret-name`, `advisor-timeout-seconds`. |
| Staging approval and access | `approval-api-url`, `approval-poll-interval-seconds`, `approval-timeout-seconds`, `authorized-viewers`, `access-role`. The repository treats an empty approval URL as auto-approval. Pass the resolved value exactly, including a deliberately selected auto-approval setting. |
| Helm, runtime and credentials | `chart-url`, `chart-version`, `values-content` (verbatim multiline string), `gpu-count-override`, `hardware-profile-name`, `hardware-profile-namespace`, `serving-runtime-image`. Translate `huggingface-token` to a Secret reference if the deployment needs it. Configure pull access for the external repository in the actual serving namespaces. |
| GuideLLM and EvalHub | `evalhub-url`, the credential behind `evalhub-token`, `guidellm-profile`, `guidellm-rate`, `guidellm-max-seconds`, `guidellm-max-requests`, `guidellm-prompt-tokens`, `guidellm-output-tokens`, `guidellm-poll-timeout-seconds`. The current benchmark binds Task `tenant-ns` to `staging-namespace`. Phase-A links must retain their sandbox tenant. |
| Benchmark upload and registry | `s3-api-endpoint`, the credentials behind `s3-access-key-id` and `s3-secret-access-key`, `custom-data`, `mr-server`, `mr-port`, `model-reg-author`, `openshift-console-domain`. Preserve scan S3 and benchmark S3 as separate connections. Pass the external OCI URI to registry artifact publication and the original source identity as provenance. |
| MaaS | `deploy-maas`, `maas-gpu-count`, `maas-runtime-image`, `maas-serving-ns`, `maas-policy-ns`, `maas-authorized-group`. Bind the verified image into `deploy-maas-task.yaml`, including the `oci://` prefix exactly once. |

In `model-registry-task.yaml` the embedded helper only creates a model artifact when it creates a new model version. For an existing version, look up the matching artifact ID and update its URI, or idempotently create a distinct published artifact linked to that version. Read back the artifact URI and keep the earlier scan properties. The baseline's best-effort version-property update does not verify this. Surface an artifact update error before reporting promotion complete.

Use Secret references for new runs. The baseline wizard emits literal benchmark S3 keys, while the task definitions also accept HF and EvalHub token strings. Wire the affected tasks to `secretKeyRef` or a mounted Secret and use EvalHub's service-account path when selected. For an existing caller that supplies legacy credential values, translate them once to a private, run-scoped Secret before the boundary or reuse its configured Secret when it matches. Keep credential bytes out of child parameters, labels, ConfigMaps, event bodies, logs and the UI. Preserve deliberate blank credentials where the task selects service-account auth. Treat sensitive Helm overrides as a Secret reference too.

Have a final ordinary A Task serialize its resolved B inputs into a versioned, immutable handoff ConfigMap in the run namespace. Use structured JSON serialization and per-input env/argument bindings, including correct string, object or array types. Carry only permitted parameters and object references. Keep reserved names app-controlled. The handoff should include schema version, logical intake UID, publishing run UID, model identity, published ref/digest, original sandbox tenant, workspace identity and optional evidence links. Scratch data stays on the workspace. Fail if the encoded context exceeds the Kubernetes object limit or cannot be persisted. Record and verify a SHA-256 of the serialized bytes. On retry, accept an existing object only when ownership and bytes match.

Expose these **four string Pipeline results** through `spec.results`. Each forwards the corresponding Task result via `$(tasks.<task>.results.<result>)`. The published reference is bare `registry/path@sha256:…`. Add `oci://` only where KServe or Model Registry expects a URI.

| A result | B launcher use |
|---|---|
| `published-modelcar-ref` | Set `modelcar-image`. Require a configured destination repository and an exact digest suffix. |
| `published-modelcar-digest` | Validate `sha256:` plus 64 lowercase hex digits and equality with the ref's suffix. |
| `handoff-name`, `handoff-sha256` | Retrieve the recorded context by exact name and namespace, verify its bytes/ownership, then check its digest/ref and namespace against A. |

## Start B automatically, once per intake

Implement a namespaced reconciler. A small `batch/v1` CronJob running once a minute with `concurrencyPolicy: Forbid` is sufficient and requires no Tekton Triggers installation. Use a dedicated service account for list/get of PipelineRuns, get of handoff records, create/get of B and patch of dispatch annotations on A. Apply the manifests from `deploy-all.sh`. Retain completed parents and handoff records through dispatch acknowledgment, and avoid applying the CronJob before the child Pipeline exists.

1. Re-list paginated A runs each pass, including CLI-created runs. Match the configured `spec.pipelineRef.name`, a terminal `Succeeded=True` condition, the new handoff schema and all four nonempty results in `status.results`. A terminal failure, cancellation, old successful run with no contract or missing/invalid proof cannot dispatch B. Surface the reason on the new root request for invalid proof. A tag or a Tekton task exit code alone is insufficient.
2. Construct the B manifest from the verified record and trusted installation settings. Use `metadata.name: promote-<logical-intake-uid>`, labels `modelops.example.io/phase=promotion` and `modelops.example.io/intake-uid=<uid>`, plus annotations for source run name, publishing run UID and contract hash. Use `spec.pipelineRef.name: model-intake-promotion`, the intended `spec.taskRunTemplate.serviceAccountName` and explicit workspace bindings and timeouts. Keep service-account, secret and namespace choices within the configured workflow.
3. Issue a Kubernetes **create**. On `AlreadyExists`, fetch that child and compare its UID linkage, pipelineRef, contract hash and digest. A matching object is the original dispatch. A mismatch is an error. Record the acknowledged child name and UID on A. After a network timeout, reconcile the same name. A recorded dispatch survives pruning of B and prevents re-creation. If pruning can run before acknowledgment, hold a short-lived dispatch finalizer on B until the parent record is persisted. Retry conflicts and transient API errors.
4. Treat the sandbox and staging gates as independent execution records. Keep the staging GPU advisor and approval `plan-id` set to the same `$(context.pipelineRun.name)` in B. The approval service also records B's PipelineRun name. Surface the child, approval and overall state on the original intake request. A successful A appears as “Published, awaiting promotion” until B starts. B completion or failure drives the overall outcome. In `app/routes/requests.py` and the overview, group both runs under the intake so B does not become a second user request. Keep old single-run entries readable.
5. A denied push can be retried against the retained source digest. For recovery after terminal failure, authorize a new A attempt for the same logical intake only after rechecking the original gate evidence, digest and teardown. Emit a new verified handoff for that attempt. Derive the B name from the original logical UID so recovery cannot create two promotions. Never set success on a failed historical run.

## Preserve workspace state across runs

The baseline UI creates a `6h0m0s` run using SA `pipeline`, PVC `guidellm-output-pvc` and ConfigMaps `mmlu-manifest` and `custom-mmlu`. The CLI test requests eight hours. Use trusted equivalent service account settings and honor custom run budgets and task-specific overrides applicable to the moved tasks. Assign B enough time for approval, deployment and its 90-minute benchmark task. Document and enforce how a caller's overall deadline applies across both stages, including dispatch latency. [Tekton PipelineRuns](https://tekton.dev/docs/pipelines/pipelineruns/)

Both runs must see the same intake-specific files. Tasks use plain filenames such as `deployment-options.json`, `timestamp.txt` and `openshift-qa-timestamp.txt`. Carry the actual PVC claim and resolved subdirectory through the handoff. A new empty claim, or an unresolved `$(context.pipelineRun.uid)` in B, selects the wrong data. For the baseline fixed claim, create `requests/<logical-intake-uid>` before the first writer, add it to all shared-workspace Task bindings in A, and bind that same directory in B exactly once. Honor any caller-supplied base subpath. Preserve `manifests` and `custom-mmlu` bindings for definitions that declare them. If a root run uses a claim template, resolve the actual bound claim, retain it through B, and bind B to that named PVC. A per-intake PVC also supports simultaneous runs on different nodes when the existing shared volume uses ReadWriteOnce. Serialize conflicting namespace/release owners so an older run cannot tear down a newer model. [Tekton workspaces](https://tekton.dev/docs/pipelines/workspaces/)

Give S3 objects the same intake identity. The baseline `openshift-qa-eval-task.yaml` uses a second-resolution timestamp, and `model-registry-task.yaml` reconstructs keys. Prefix new objects with the logical intake UID (and phase/attempt when needed) in the QA, benchmark and scan upload paths. Carry the actual returned bucket/key to registry and viewer consumers. Keep the old timestamp lookup for historical runs. Exercise two runs at the same simulated second.

Update `deploy-all.sh` to install necessary Tasks, B, A and the dispatcher. The installer currently patches EvalHub, console domain and approval defaults on a single Pipeline. Apply discovery to the effective source of each default and ensure the handoff freezes those values. Update both run samples and the intake collection of Secret references. The baseline test sample supplies three undeclared inputs, `garak-probes`, `garak-prompt-cap` and `garak-parallel-attempts`. Remove stale sample entries after checking the current branch. Preserve callers' other supported overrides. Update the repo's pipeline guide to let an operator trace both runs.

## Verify before release

| Case | Assertion |
|---|---|
| Contract parity | Extract parameter references in B and compare with its declaration and handoff map. Assert every required value is populated, every legacy secret has a reference mapping, and both example runs have valid parameters/workspaces. Test an omitted default, an explicitly empty string, `deploy-maas="false"`, a different staging namespace, custom benchmark rate, authorized group and multiline Helm values. |
| Positive run via UI and via CLI | One A and one B per intake. Check the external registry at the digest, B's `modelcar-image`, staging KServe `storageUri`, approval record and registry artifact all agree. Verify both phases' evidence URLs, grant and benchmark branches, and enable MaaS in one test. |
| Failed or partial A | Simulate denied push, digest mismatch, surviving predictor, corrupt handoff and canceled A. Zero child runs. The failed step remains visible. |
| Duplicate and restart | Deliver the same completed parent twice, terminate the dispatcher after child creation, restart it, and prune an acknowledged child. Assert no duplicate. Trigger two different intakes concurrently and verify their PVC state, report keys and approvals remain separate. |
| Pre-existing runs | An old success cannot dispatch B retroactively. Approval rejection in B reaches the original request detail and prevents staging deployment. |

Use these read-only checks after a smoke run. `ROOT_RUN` is the intake name and `INTAKE_UID` is its logical UID.

```bash
oc -n "$PIPELINE_NS" get pipelinerun "$ROOT_RUN" -o json |
  jq '{conditions: .status.conditions, results: .status.results}'
oc -n "$PIPELINE_NS" get pipelineruns \
  -l "modelops.example.io/phase=promotion,modelops.example.io/intake-uid=$INTAKE_UID" -o json |
  jq '[.items[] | {name: .metadata.name, pipeline: .spec.pipelineRef.name,
       image: [.spec.params[] | select(.name == "modelcar-image") | .value]}]'
```

Return the two definition names, trigger mechanism, actual handoff values checked using nonsecret test data, and which cluster checks were exercised.
