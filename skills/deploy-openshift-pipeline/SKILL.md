---
name: deploy-openshift-pipeline
description: Deploys the ModelOps LLM onboarding Tekton pipeline and all its dependencies (namespaces, RBAC, ServiceAccount, PVC, ConfigMaps, Tasks, Pipeline) on an OpenShift cluster. Use when setting up the model onboarding pipeline or when any pipeline component needs to be redeployed.
compatibility: Requires oc CLI, OpenShift cluster with Tekton Pipelines operator, NVIDIA GPU Operator, and Helm v3.
---

# Deploy OpenShift Pipeline

Deploys the ModelOps onboarding workflow as two Tekton Pipelines. The sandbox Pipeline prepares a ModelCar from Hugging Face or a supported URI, runs compliance/GPU/prompt-injection/OpenShift Q&A gates and can import selected completed Garak benchmark reports, tears down the sandbox model, publishes the verified image to `quay.io/rh-demos/modelops/<model-name>:<model-version>`, and records a handoff. A dispatcher starts the separate promotion PipelineRun from the digest-qualified Quay reference. Promotion runs staging GPU planning, human approval, deployment, GuideLLM benchmark, registry update and optional MaaS deployment. The legacy OWASP Task remains for explicit older PipelineRun callers; it is not the current intake selection.

## Prerequisites

- OpenShift cluster logged in via `oc login`
- Tekton Pipelines operator installed
- NVIDIA GPU Operator deployed (1+ GPU node), or a reachable remote GPU advisor endpoint for GPU-less clusters
- OpenShift AI with **trustyai** component set to `Managed` in the DataScienceCluster (required for EvalHub)
- Other skills run first: `configure-s3-storage`, `configure-evalhub`, `configure-model-registry`, `configure-maas-platform`, `deploy-model-intake-ui`

## Deployment

### 1. Create Namespaces

```bash
oc new-project vllm || echo "vllm exists"
```

### 2. Create Staging Namespace + RBAC

```bash
oc apply -f model_onboarding_pipeline/model-intake-pipeline/pipeline/staging-namespace.yaml
```

### 3. GPU Time-Slicing RBAC

Required so the pipeline SA can patch the NVIDIA ClusterPolicy and manage the time-slicing ConfigMap:

```bash
oc apply -f model_onboarding_pipeline/model-intake-pipeline/pipeline/gpu-sharing-rbac.yaml
```

If your GPU Operator namespace is not `nvidia-gpu-operator`, edit the Role/RoleBinding namespace in that file and set pipeline params `gpu-operator-namespace`/`clusterpolicy-name` accordingly.

### 3b. EvalHub evaluations RBAC

Required so the pipeline SA can submit intake Garak and promotion GuideLLM jobs (EvalHub SAR on `trustyai.opendatahub.io/evaluations`):

```bash
oc apply -f model_onboarding_pipeline/model-intake-pipeline/pipeline/evalhub-rbac.yaml
```

Without this, the Garak producer or GuideLLM task fails with `403 Forbidden (user=system:serviceaccount:vllm:pipeline, verb=create, resource=evaluations)`. Prompt-injection gates do not create EvalHub jobs. The Garak producer submits a UID and ModelCar digest-bound job; its following report Task uses a separate read-only credential.

GuideLLM workers run in the staging tenant namespace and report status/results to the EvalHub service on TCP 8443. The shared EvalHub namespace NetworkPolicy must allow this callback traffic. `deploy-all.sh` applies `evalhub-tenant-callback-networkpolicy.yaml` scoped to the configured staging namespace; without it, GuideLLM can finish while EvalHub stays `pending` because callback requests time out.

For manual installs, apply the callback policy after setting the staging namespace label:

```bash
STAGING_NS=vllm-staging
sed "s/__STAGING_NAMESPACE__/${STAGING_NS}/g" \
  model_onboarding_pipeline/evalhub/evalhub-tenant-callback-networkpolicy.yaml | \
  oc apply -n redhat-ods-applications -f -
```

### 4. Create ConfigMaps for lm-eval

```bash
oc create configmap mmlu-manifest -n vllm --from-file=model_onboarding_pipeline/model-intake-pipeline/pipeline/mmlu.yaml --dry-run=client -o yaml | oc apply -f -
oc create configmap custom-mmlu -n vllm \
  --from-file=custom-mmlu.yaml=model_onboarding_pipeline/model-intake-pipeline/custom-lm-eval/custom-mmlu.yaml \
  --dry-run=client -o yaml | oc apply -f -
```

### 5. Create Pipeline PVC

```bash
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/pvc.yaml
```

### 6. Create ServiceAccount + RBAC

The pipeline SA needs permissions to deploy Helm charts, create LMEvalJobs, access the model registry, and perform GPU discovery:

```bash
oc create sa pipeline -n vllm --dry-run=client -o yaml | oc apply -f -
oc policy add-role-to-user edit -z pipeline -n vllm
oc adm policy add-cluster-role-to-user cluster-reader -z pipeline -n vllm
oc adm policy add-scc-to-user anyuid -z pipeline -n vllm
```

The `cluster-reader` ClusterRole is required for GPU inventory discovery (needs `nodes` get/list/watch cluster-wide). A namespaced `view` role is NOT sufficient.

### 7. (Optional) GPU Advisor Remote Endpoint Credentials

Only if pointing `advisor-endpoint` at an external agentic skill endpoint:

```bash
oc apply -f model_onboarding_pipeline/model-intake-pipeline/pipeline/gpu-advisor-credentials-secret.yaml
oc create secret generic gpu-advisor-credentials -n vllm \
  --from-literal=api-key='<your-api-key>' \
  --dry-run=client -o yaml | oc apply -f -
```

### 7b. GPU HardwareProfile

The vllm-kserve chart sizes GPUs through an OpenShift AI HardwareProfile. The ODH InferenceService webhook rejects a missing name. The pipeline default is `gpu` in `redhat-ods-applications` (not `gpu-profile`):

```bash
oc apply -n redhat-ods-applications -f model_onboarding_pipeline/model-intake-pipeline/pipeline/gpu-hardware-profile.yaml
```

`./deploy-all.sh` applies this in phase 7. Skip only if a GPU HardwareProfile already exists under a different name and you will pass `hardware-profile-name` on the PipelineRun.

### 7c. ModelCar publication credentials

The installer configures `modelcar-publishing` to `quay.io/rh-demos/modelops` and reads the Quay dockerconfigjson from `~/work/jaysonzhao-secret.yml` by default. Set `MODELOPS_EXPORT_SECRET_FILE` to use another protected file. The installer creates `jaysonzhao-pull-secret`; do not put credential contents in the repository, Pipeline parameters or logs. Staging pull access is copied into its workload namespace by the deploy Task using a dedicated service account.

### 8. Deploy Tekton Tasks and Pipeline

```bash
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/compliance-artifact-scan-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/gpu-advisor-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/approval-gate-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/apply-gpu-sharing-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/deploy-model-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/nemo-guardrails-rbac.yaml
oc apply -f model_onboarding_pipeline/evalhub/nemo-guardrails-config.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/security-scan-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/guardrail-eval-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/openshift-qa-eval-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/teardown-model-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/grant-model-access-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/guidellm-benchmark-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/upload-guidellm-results-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/model-registry-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/deploy-maas-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/prepare-modelcar-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/publish-modelcar-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/create-promotion-handoff-task.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/garak-owasp-scan-task.yaml
PIPELINE_NS=vllm bash model_onboarding_pipeline/garak-benchmarks/install-reporter.sh --build
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/model-intake-pipeline.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/model-intake-promotion.yaml
oc apply -n vllm -f model_onboarding_pipeline/model-intake-pipeline/dispatcher/dispatcher.yaml
```

`deploy-all.sh` also imports pinned helper images, configures the dispatcher, installs the Garak report Task and retains the legacy OWASP scanner image for explicit older callers. It applies the Task definitions above in the correct order.

For an incremental update to an existing live Pipeline, install the report Task first. Use `skills/update-modelops-garak-benchmarks/scripts/install_root_pipeline.py <namespace> <checkout>` for report wiring changes. For the extended Garak report window, run `python3 model_onboarding_pipeline/garak-benchmarks/upgrade-benchmark-pipeline.py <namespace> --apply`; it performs a resourceVersion-guarded server dry run and migrates the standard 15-minute or 70-minute/1h10m timeout to 5h15m while preserving custom timeouts and existing Pipeline settings. Then rerun `configure-reader.sh` with the existing `EVALUATION_OWNER`, discovery interval and `POLL_TIMEOUT_SECONDS=18000`, and run `verify-reader.sh`. The reader polls for up to 300 minutes, the report Task has 5h15m for polling plus startup/publication, the intake UI sets an 8h PipelineRun deadline and the sample PipelineRun uses 6h. Automatic reader-token renewal requests six hours and verifies at least 5h20m was granted. The provider and its producer Job still need their own execution and wait deadlines; the report Task does not start Garak. These changes update the intake Pipeline only and leave `model-intake-promotion` unchanged. Avoid applying the full sample Pipeline over an existing configured Pipeline.

`./deploy-all.sh` then patches live Pipeline defaults: EvalHub host, console domain, and `approval-api-url=http://model-intake.vllm.svc.cluster.local:8080` so `wait-for-approval` does not auto-skip. Pass `--auto-approve` only for unattended dev runs.

Verify:

```bash
oc get tasks -n vllm
oc get pipeline -n vllm
```

### 9. Trigger Pipeline Run

Preferred: use the model-intake web app's "Submit Model" form.

Manual alternative:

```bash
oc create -n vllm -f model_onboarding_pipeline/model-intake-pipeline/pipeline/model-intake-pipelinerun.yaml
```

`generateName` requires `oc create` (`oc apply` is rejected). The root sample run keeps `run-garak-benchmarks: 'false'`. To require a completed evaluation, set `run-garak-benchmarks` to `"true"` and choose one `garak-benchmark-id` from `owasp_llm_top10`, `avid`, `avid_security`, `avid_ethics`, `avid_performance`, `intents`, `quality`, `cwe`, `quick`. The reporter matches a trusted EvalHub job or staged result; it does not launch an evaluation. For a long-running profile, configure the independent provider timeout and producer wait to cover the evaluation runtime. The verification Task checks completion before promotion handoff. Explicit older PipelineRun clients may still use `run-garak-owasp` and `garak-owasp-profiles`. After verified ModelCar publication and handoff, the dispatcher starts `model-intake-promotion`; the approval gate remains human-controlled.

Monitor:

```bash
oc get pipelinerun -n vllm -w
```

To enable the MaaS production deployment, set `deploy-maas: 'true'` in the PipelineRun params.

## Post-Deployment Verification

Check all TaskRuns succeed in order:

```bash
oc get taskrun -n vllm --sort-by=.metadata.creationTimestamp
```

Sandbox TaskRuns: `prepare-modelcar`, `compliance-artifact-scan`, `gpu-advisor-sandbox`, `apply-gpu-sharing-sandbox`, `deploy-model`, `security-scan`, `security-scan-guardrail`, `openshift-qa-eval`, optional `garak-benchmark-reports` (or the legacy `garak-owasp-scan`), `teardown-model`, `publish-modelcar`, and `create-promotion-handoff`. Verify the Quay results are digest-qualified and the dispatcher records a child run.

Promotion TaskRuns: `gpu-advisor-staging`, `wait-for-approval`, `apply-gpu-sharing-staging`, `deploy-model-staging`, `grant-model-access`, `benchmark`, `upload-guide-llm-results`, `register-model-and-results`, and `deploy-maas` (if enabled). The child run uses the Quay digest, not the internal ImageStreamTag.

Inspect model registry:

```bash
oc run -n vllm mr-show --image=registry.access.redhat.com/ubi9/ubi-minimal --rm -i --restart=Never -- \
  curl -s http://modelops-registry.rhoai-model-registries.svc.cluster.local:8080/api/model_registry/v1alpha3/registered_models
```

## Gotchas

- **GPU Advisor BLOCKED**: Expected when the cluster lacks enough free GPU memory. Options: add GPUs, lower `context-length`/`concurrency`, enable `allow-time-slicing`, or use a remote advisor endpoint.
- **GPU Advisor discovers no GPUs**: The `pipeline` SA needs cluster-scoped `nodes` read access (the `cluster-reader` ClusterRole in step 6).
- **Remote GPU advisor fails**: Falls back to local heuristic. Check TaskRun logs for `ERROR calling advisor endpoint:`. Increase `advisor-timeout-seconds` if the agent needs more reasoning time.
- **Compliance/artifact scan fails with Trivy errors**: The task sets `HOME=/tmp` + `TRIVY_CACHE_DIR=/tmp/trivycache`. If scanning a real serving-runtime image (e.g. `registry.redhat.io/...`), ensure a pull secret exists on the node.
- **wait-for-approval stuck**: Confirm `approval-api-url` points to the in-cluster Service DNS (`http://model-intake.<ns>.svc.cluster.local:8080`), NOT the public Route.
- **GuideLLM worker completes but EvalHub remains pending**: Check the EvalHub job logs for `Failed to send results to evalhub: timed out`. Ensure the staging namespace has the `evalhub.trustyai.opendatahub.io/tenant` label and the scoped `evalhub-tenant-callback-ingress` NetworkPolicy allows that namespace to reach EvalHub on TCP 8443.
- **Time-slicing persists cluster-wide** after the pipeline. To revert: see `references/gpu-sharing.md`.
- **lm-eval tasks are disabled by default** (commented out in the Pipeline). Re-enable by uncommenting in `model-intake-pipeline.yaml`.
- **`registry.access.redhat.com` 502 / pod not found**: `:latest` defaults to Always-pull. `deploy-model` and `guardrail-eval` set `imagePullPolicy: IfNotPresent`, and the deploy/scan pipeline tasks retry 3 times. The UI "pod not found" message usually means Tekton failed the TaskRun on the first ErrImagePull and deleted the pod.
- **NemoGuardrails `/v1/guardrail/checks` status=error about `openai_api_base`**: Classifier-only configs must use `models: []` (no LLM wrap). Config names must be RFC-1123 (use `deberta`, not `prompt_injection_deberta`).
- **EvalHub `quay.io/eval-hub/community-nemo-guardrails` ErrImagePull**: The community adapter is not publicly pullable. The onboarding gate does not use it; it scores the live NemoGuardrails Service.

## References

- [GPU sharing details and rollback](references/gpu-sharing.md)
- [Compliance/artifact scan troubleshooting](references/troubleshooting-compliance.md)
- [GPU advisor troubleshooting](references/troubleshooting-gpu-advisor.md)
