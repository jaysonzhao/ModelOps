---
name: modelops-tutorial
description: Deploys and validates the ModelOps LLM onboarding pipeline on OpenShift. Use when setting up the full pipeline, deploying any pipeline component, or troubleshooting execution. Covers compliance scanning, GPU advisor, prompt-injection checks with and without NeMo Guardrails, optional EvalHub Garak submission and reporting, ModelCar publication, automatic promotion handoff, staging performance benchmarking, Model Registry registration, and MaaS deployment. Sub-skills handle individual components.
license: Proprietary
metadata:
  version: "2.0"
---

# ModelOps Tutorial Pipeline Deployment

You are responsible for deploying and validating the ModelOps end-to-end LLM onboarding pipeline on OpenShift. Intake starts a sandbox PipelineRun; verified ModelCar publication then triggers a separate promotion PipelineRun for staging.

The pipeline runs on a single cluster with two namespaces simulating separate environments:
- `vllm` — sandbox for automated governance scans
- `vllm-staging` — staging for human-gated promotion + benchmarking

**Sandbox (`model-intake-pipeline`)**: prepare/import ModelCar into the internal ImageStream → compliance and GPU planning → deploy → shared prompt-injection tests without and with NeMo Guardrails → OpenShift Q&A → optionally submit one Garak EvalHub job (`owasp_llm_top10`, `avid`, `avid_security`, `avid_ethics`, `avid_performance`, `intents`, `quality`, `cwe`, or `quick`) → retrieve and verify its completed result → teardown → publish the verified digest to `quay.io/rh-demos/modelops/<model-name>:<model-version>` → create the handoff.

**Promotion (`model-intake-promotion`)**: dispatcher creates one child run from the verified handoff and digest → GPU planning → human approval → staging deployment → GuideLLM benchmark → registry update → optional MaaS deployment. The internal ImageStream is a sandbox build/governance input; promotion deploys the Quay image.

## Sub-Skills

Each component is a separate skill loaded on demand. Start with `deploy-openshift-pipeline` which orchestrates deployment of all Tekton tasks. Load other skills as their components are needed.

| Skill | File | When to Use |
|-------|------|-------------|
| `deploy-openshift-pipeline` | `skills/deploy-openshift-pipeline/SKILL.md` | **Start here.** Deploying the full pipeline: namespaces, RBAC, PVC, SA, all Tekton tasks/pipeline, triggering runs. Also: troubleshooting GPU advisor, GPU sharing, compliance scans. |
| `configure-s3-storage` | `skills/configure-s3-storage/SKILL.md` | Deploying MinIO S3 storage and creating buckets for pipeline scan reports and benchmark results. |
| `configure-evalhub` | `skills/configure-evalhub/SKILL.md` | Configure EvalHub for the Garak producer/report path and GuideLLM. OpenShift Q&A uses its BYOP endpoint; the prompt-injection guardrail checks use live NeMo Guardrails `/v1/guardrail/checks`. |
| `configure-model-registry` | `skills/configure-model-registry/SKILL.md` | Deploying the OpenShift AI Model Registry (MySQL backend + registry instance). Also: registry connectivity troubleshooting. |
| `configure-maas-platform` | `skills/configure-maas-platform/SKILL.md` | Full MaaS platform setup: Connectivity Link, Authorino TLS, PostgreSQL, monitoring, Gateway, DataScienceCluster enablement, namespaces, RBAC, routing. Also: DNS hijacking, MaaS troubleshooting. |
| `deploy-model-intake-ui` | `skills/deploy-model-intake-ui/SKILL.md` | Building and deploying the model intake web app for form-based pipeline run submission and human approval. Also: approval workflow troubleshooting. |
| `deploy-results-ui` | `skills/deploy-results-ui/SKILL.md` | Deploying the benchmark results viewer (GuideLLM charts + lm-eval tables). |
| `build-modelops-modelcar` | `skills/build-modelops-modelcar/SKILL.md` | Ingest sources, build a ModelCar, and publish a verified Quay digest. |
| `split-modelops-promotion` | `skills/split-modelops-promotion/SKILL.md` | Maintain the sandbox/promotion boundary and automatic handoff. |
| `update-modelops-garak-benchmarks` | `skills/update-modelops-garak-benchmarks/SKILL.md` | Maintain the optional nine-profile EvalHub producer, read-only result reporter, S3 evidence and viewer path. |
| `add-modelops-garak-owasp` | `skills/add-modelops-garak-owasp/SKILL.md` | Maintain legacy direct OWASP PipelineRun clients and historical OWASP report evidence. |

## Deployment Order

One-shot (idempotent) deploy of every phase:

```bash
./deploy-all.sh
# or, skip MaaS / reuse an existing intake-UI image:
./deploy-all.sh --skip-maas --skip-build
```

Follow this order for a fresh cluster if you prefer to run phases by hand. Each phase is a separate decision point — load the corresponding skill when the previous phase completes.

- [ ] Phase 1: Deploy S3 storage → load `configure-s3-storage`
- [ ] Phase 2: Deploy EvalHub → load `configure-evalhub`
- [ ] Phase 3: Deploy Model Registry → load `configure-model-registry`
- [ ] Phase 4: Deploy MaaS platform → load `configure-maas-platform`
- [ ] Phase 5: Deploy results viewer → load `deploy-results-ui`
- [ ] Phase 6: Deploy model intake UI → load `deploy-model-intake-ui`
- [ ] Phase 7: Deploy pipeline → load `deploy-openshift-pipeline`
- [ ] Phase 8: Trigger pipeline run → covered in `deploy-openshift-pipeline`

## Required Inputs

Key pipeline parameters (set via the model intake UI form or PipelineRun):

- `model-id`: HuggingFace model ID (default: `ibm-granite/granite-3.3-2b-instruct`)
- `modelcar-image`: Optional explicit modelcar OCI image ref
- `model-source`, `source-uri`: Source selector and locator for Hugging Face, S3, HTTPS or OCI inputs
- `run-garak-benchmarks`: Set to `"true"` to submit and report one Garak EvalHub benchmark; default is off
- `garak-benchmark-id` selects one of `owasp_llm_top10`, `avid`, `avid_security`, `avid_ethics`, `avid_performance`, `intents`, `quality`, `cwe`, `quick`. Older callers may pass a single choice through `garak-benchmark-ids`.
- `garak-fail-on-criteria`: Defaults to `"false"`; set to `"true"` to block promotion when a completed report records failed EvalHub criteria. Missing, invalid, or failed evaluations still fail verification.
- `model-name`: Kubernetes-safe deployment identifier (becomes Helm release name + endpoint hostname)
- `model-version`: Registry version label (e.g. `v1`)
- `authorized-viewers`: Comma-separated users/groups for RHOAI dashboard visibility. Prefix with `group:` for OpenShift Groups.
- `maas-authorized-group`: OpenShift Group authorized to access the production MaaS deployment. Default `system:authenticated`. Set to a specific group like `ml-team` to restrict access.
- `approval-api-url`: In-cluster URL of the model intake app for human approval. Empty = auto-approve (dev only).
- `deploy-maas`: Set to `"true"` to include MaaS production deployment as the final phase.

When reporting is enabled, `submit-garak-benchmark` creates a UID- and prepared-ModelCar-digest-bound EvalHub job while the sandbox model is running. `garak-benchmark-reports` is read-only: it finds that exact job (or a verified staged S3 result), records measured values and criteria, and publishes the report. The two prompt-injection guardrail checks use the live NeMo Guardrails endpoint and do not create EvalHub jobs. Explicit legacy PipelineRun callers may still use `run-garak-owasp` and `garak-owasp-profiles`; these are not the current intake form.

## Prerequisites

1. OpenShift cluster logged in via `oc login`
2. Tekton Pipelines operator installed
3. NVIDIA GPU Operator deployed (1+ GPU node), or a reachable remote GPU advisor endpoint
4. OpenShift AI with **trustyai** component `Managed` and **modelregistry** component `Managed` in the DataScienceCluster
5. Helm v3 available
6. Container build/push capability for the model intake UI

## Gotchas

- **MaaS Gateway can hijack `*.apps` DNS**: The `maas-default-gateway` creates a wildcard DNS record that overwrites Route53. See `configure-maas-platform` → references for recovery. Always omit `hostname` in the Gateway listener.
- **Time-slicing is cluster-wide and persistent**: After the pipeline, the GPU time-slicing config remains. Revert with the steps in `deploy-openshift-pipeline` → references.
- **Quay version tag already has another digest**: `publish-modelcar` refuses to change an existing `<model-name>:<model-version>` tag. Use a new `model-version` when the model contents or prepared digest differ; keep the existing tag and digest-qualified artifact intact.
- **approval-api-url must use in-cluster DNS**: The `wait-for-approval` Task runs as a pod. Use `http://model-intake.vllm.svc.cluster.local:8080`, not the public Route.
- **lm-eval tasks are disabled**: Scientific quality evaluation is left to AI engineers after onboarding.
- **`deploy-maas` requires MaaS platform**: The optional Phase 3 only runs when `deploy-maas: 'true'` AND the full platform is set up.

## Safety Rules

- Do not delete PVCs containing benchmark data without confirmation.
- Do not change model registry MySQL credentials without updating all dependent resources.
- Do not leave `approval-api-url` empty in shared/production clusters.
- Do not deploy a model whose GPU advisor plan-status is `BLOCKED`.
- Treat the model-intake app's SQLite data PVC as the source of truth for approval history.
