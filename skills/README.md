# ModelOps skills

## Feature implementation

| Skill | Purpose |
| --- | --- |
| [build-modelops-modelcar](build-modelops-modelcar/SKILL.md) | Ingest Hugging Face and supported URI sources, build an internal ModelCar, and publish a verified Quay reference after sandbox teardown. |
| [split-modelops-promotion](split-modelops-promotion/SKILL.md) | Carry the verified digest and request context from the sandbox run into an automatically created promotion run. |
| [add-modelops-garak-owasp](add-modelops-garak-owasp/SKILL.md) | Add the opt-in Garak OWASP LLM 2025 scan, verified S3 evidence, and request/results UI links. |

The OWASP skill includes the reference patch, crosswalk, and converter. The patch targets the baseline commit recorded in its README; the implementation in this repository has since evolved. Review the current files before applying it.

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
