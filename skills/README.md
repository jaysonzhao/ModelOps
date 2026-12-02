# ModelOps skills

## Feature implementation

| Skill | Purpose |
| --- | --- |
| [build-modelops-modelcar](build-modelops-modelcar/SKILL.md) | Ingest Hugging Face and supported URI sources, build an internal ModelCar, and publish a verified Quay reference after sandbox teardown. |
| [split-modelops-promotion](split-modelops-promotion/SKILL.md) | Carry the verified digest and request context from the sandbox run into an automatically created promotion run. |
| [update-modelops-garak-benchmarks](update-modelops-garak-benchmarks/SKILL.md) | Select Garak benchmarks, publish completed results to S3 and view each reported metric. |
| [add-modelops-garak-owasp](add-modelops-garak-owasp/SKILL.md) | Maintain the historical ten-risk OWASP assessment and read its published reports. |

For the current five-choice intake, follow [Garak benchmark reports](../model_onboarding_pipeline/garak-benchmarks/README.md).

The OWASP skill consolidates the original scan and ten-risk/evidence guidance. It includes historical upgrade patches, offline checks, and the live upload verifier. Review the current files before applying any patch. The ModelCar and promotion skills remain separate workflows.

## Deployment and operations

| Skill | Purpose |
| --- | --- |
| [deploy-openshift-pipeline](deploy-openshift-pipeline/SKILL.md) | Install and operate the Tekton sandbox and promotion pipelines. |
| [configure-s3-storage](configure-s3-storage/SKILL.md) | Configure S3-compatible storage and pipeline buckets. |
| [configure-evalhub](configure-evalhub/SKILL.md) | Configure EvalHub for GuideLLM and OpenShift Q&A. |
| [configure-model-registry](configure-model-registry/SKILL.md) | Configure the OpenShift AI Model Registry. |
| [configure-maas-platform](configure-maas-platform/SKILL.md) | Configure the optional MaaS platform. |
| [deploy-model-intake-ui](deploy-model-intake-ui/SKILL.md) | Build and deploy the intake UI and approval workflow. |
| [deploy-results-ui](deploy-results-ui/SKILL.md) | Build and deploy the benchmark and security results viewer. |
