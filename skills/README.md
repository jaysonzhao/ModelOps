# ModelOps skills

The repository keeps one top-level deployment skill and focused component skills. The top-level [`SKILL.md`](../SKILL.md) is the orchestration entry point; use the focused skills below for component changes and operations.

## Current intake contract

- The intake UI defaults Garak reporting to off. When enabled, the requester chooses exactly one benchmark ID: `owasp_llm_top10`, `avid`, `avid_security`, `avid_ethics`, `avid_performance`, `intents`, `quality`, `cwe`, or `quick`.
- The `submit-garak-benchmark` Task creates the UID- and prepared-ModelCar-digest-bound EvalHub evaluation. The `garak-benchmark-reports` Task is read-only: it waits for that exact evaluation or reads a verified staged S3 result, then publishes its measured report and logs. The NeMo Guardrails prompt-injection checks are separate HTTP checks and do not submit EvalHub jobs.
- A completed result with failed EvalHub criteria is recorded in the report. Intake allows it through by default; `garak-fail-on-criteria=true` makes failed criteria block promotion. Missing or invalid evidence and failed jobs remain errors.
- `quick` is the bounded `lmrc.Profanity` profile with one generation, one parallel attempt and a 900-second provider timeout. Verify the running provider catalog and actual returned metrics; a completed job alone does not prove it produced usable measurements.
- Sandbox governance uses the internal ImageStream. After teardown, publication writes the verified ModelCar to Quay and the dispatcher starts the separate promotion Pipeline from its digest-qualified reference. The publisher refuses to repoint an existing model-version tag to a different digest. Use a new version for changed model contents.
- The old OWASP 2025 risk-selection/report workflow is historical and remains available for legacy PipelineRun callers. It is not the current intake's Garak benchmark selector.

## Feature implementation

| Skill | Purpose |
| --- | --- |
| [build-modelops-modelcar](build-modelops-modelcar/SKILL.md) | Ingest Hugging Face and supported URI sources, build an internal ModelCar, and publish a verified Quay digest. |
| [split-modelops-promotion](split-modelops-promotion/SKILL.md) | Maintain the sandbox/promotion boundary, verified handoff and automatic dispatcher. |
| [update-modelops-garak-benchmarks](update-modelops-garak-benchmarks/SKILL.md) | Maintain the single-selection EvalHub producer/reporter, S3 evidence and result-viewer path. |
| [add-modelops-garak-owasp](add-modelops-garak-owasp/SKILL.md) | Maintain historical ten-risk OWASP reports and explicit legacy PipelineRun clients. |

## Deployment and operations

| Skill | Purpose |
| --- | --- |
| [deploy-openshift-pipeline](deploy-openshift-pipeline/SKILL.md) | Install and operate the Tekton intake and promotion pipelines. |
| [configure-s3-storage](configure-s3-storage/SKILL.md) | Configure S3-compatible storage and pipeline buckets. |
| [configure-evalhub](configure-evalhub/SKILL.md) | Configure EvalHub, its tenant and the Garak producer/report-reader identities. |
| [configure-model-registry](configure-model-registry/SKILL.md) | Configure the OpenShift AI Model Registry. |
| [configure-maas-platform](configure-maas-platform/SKILL.md) | Configure the optional MaaS platform. |
| [deploy-model-intake-ui](deploy-model-intake-ui/SKILL.md) | Build and deploy the intake UI and approval workflow. |
| [deploy-results-ui](deploy-results-ui/SKILL.md) | Build and deploy the benchmark and security results viewer. |

For the canonical Garak evidence format, reader configuration, trace procedure and S3 layout, see [Garak benchmark reporting](../model_onboarding_pipeline/garak-benchmarks/README.md). For cluster-specific EvalHub installation and reader setup, see [EvalHub for the vllm intake](../model_onboarding_pipeline/evalhub/vllm/README.md).
