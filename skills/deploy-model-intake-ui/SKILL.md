---
name: deploy-model-intake-ui
description: Deploys the Model Intake web application (Flask + SQLite). This app lets users submit model onboarding requests via a form and approve/reject GPU advisor deployment plans through a browser. Use when setting up the human approval workflow for the ModelOps pipeline.
compatibility: Requires oc CLI and an OpenShift cluster. The prebuilt image is pulled from quay.io/jhurlocker/model-intake-ui.
---

# Deploy Model Intake UI

A Flask web app backed by SQLite (PVC-persisted) that provides:
- A model submission form (creates PipelineRuns via the Kubernetes API)
- Optional Garak EvalHub benchmark reporting: off by default; when enabled, the requester selects exactly one of the nine supported benchmark IDs
- Optional fail-closed handling of reported EvalHub criteria; disabled by default
- A deployment plan approval queue (human review of GPU advisor recommendations)
- Pipeline run status tracking
- JSON API used by the `wait-for-approval` Tekton Task

## Deploy

Build the UI from this repo (required for GPU inventory / Overview telemetry) and apply the manifests:

```bash
./deploy-all.sh --skip-maas   # includes the intake UI build
# or, intake UI only:
oc apply -n vllm -f model_onboarding_pipeline/model-intake-ui/deployment.yaml
oc wait -n vllm --for=condition=Ready pod -l app=model-intake --timeout=240s
```

`deployment.yaml` points at the in-cluster ImageStream `vllm/model-intake-ui:latest`. `deploy-all.sh` creates that ImageStream and runs a binary Docker build from `model_onboarding_pipeline/model-intake-ui/`.

## Access

```bash
oc get route model-intake -n vllm -o jsonpath='{.spec.host}'
```

## Pipeline Integration

The pipeline's `approval-api-url` param should point to the **in-cluster Service DNS name** (not the public Route) so the `wait-for-approval` Task pod can reach it:

`http://model-intake.vllm.svc.cluster.local:8080`

This is set as the default in the pipeline params and in the app's ConfigMap.

The current intake form submits `run-garak-benchmarks=false` unless explicitly enabled. When enabled, it sends one `garak-benchmark-id` and the selected `garak-fail-on-criteria` policy into the root PipelineRun. The producer Task starts the digest-bound EvalHub job; the separate report Task reads and verifies it. A completed job with failed criteria is allowed through by default; enabling the fail-on-criteria option blocks promotion on those criteria. Missing or invalid benchmark evidence remains an error. Keep the selection and policy visible on the review step and request detail.

## Verification

1. Open the app's Route URL in a browser
2. The "Submit Model" form should appear with all pipeline parameters pre-filled
3. After submitting, the run should appear on the "Pipeline Runs" page
4. When `gpu-advisor-staging` runs, the plan should appear on the "Deployment Plans" page with Approve/Reject buttons
5. With Garak enabled, the request detail should show the selected benchmark and report state, and link to the published viewer evidence when available

## Gotchas

- **App can't create PipelineRuns**: Check the `model-intake` ServiceAccount's RBAC (Role `model-intake-tekton`) grants `create`/`get`/`list`/`watch` on `pipelineruns.tekton.dev`. Check logs: `oc logs -n vllm deployment/model-intake`.
- **approval-api-url must be in-cluster DNS**: The Task runs as a pod, not in your browser. Use `http://model-intake.<ns>.svc.cluster.local:8080`, not the public Route.
- **SQLite is single-replica**: The app uses a PVC-backed SQLite file. Do not scale beyond 1 replica.
- **Blank page while clicking menus**: The pod was OOMKilled at 256Mi. Keep the 1Gi memory limit and single gunicorn worker from `deployment.yaml`; do not scale replicas.
- **Auto-approval**: If `approval-api-url` is left empty, the pipeline skips the human gate entirely. This is for dev/test only — never use in shared/production clusters.
- **Plan stuck in pending**: A human must click Approve/Reject at `/plans/<plan_id>`. Nothing approves automatically. If `approval-timeout-seconds` expires, the pipeline fails.

## References

- [Approval workflow troubleshooting](references/troubleshooting-approval.md)
